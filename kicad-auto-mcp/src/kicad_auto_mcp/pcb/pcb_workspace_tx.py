"""The workspace transaction core: open, freshness-check, mutate and verify a candidate board.

Every capability that writes a generation workspace's candidate (placement, routing, repair,
zones, patch macros) goes through ``apply_workspace_patch`` here, so this module sits below all
of them.  ``apply_pcb_operations`` is the board-level transaction: ``pcb`` applies the edit in
memory, and this layer writes it, enforces the copper invariants (via span, no via in a pad),
fills zones, runs DRC, and restores the candidate when anything fails.  ``apply_workspace_patch``
adds the workspace contract around it: manifest and input freshness, the pre-apply DRC
reference, the DRC delta of this apply, the patch receipt and the manifest record.

``workspace_transaction`` is the one persistence boundary: every file a workspace mutation
writes -- candidate, graph, receipts, manifest, gate evidence -- is kept together or undone
together.  ``apply_gated_patch`` is the one acceptance gate for routing applies: copper that
fails DRC or its connectivity check is rolled back, never left behind in a blocked state.

``run_pcb_drc`` is called through this module's namespace (``pcb_patch_macros`` included), so
the transaction has one DRC seam.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Iterator

from ..core.cli import fill_pcb_zones, run_pcb_drc
from ..core.drc_custom_rules import DrcCustomRulesError
from ..core.fileio import (is_within, project_rules_document, write_bytes_atomic,
                           write_json_atomic, write_text_atomic)
from ..core.hash_utils import canonical_json_sha256, digest_hex, file_sha256, sha256_ref
from .pcb_board import apply_board_operations, materialized_board, read_pcb_graph
from .pcb_board_constraints import _persist_board_routing_constraints
from .pcb_design_rules import design_rules_fingerprint
from .pcb_drc_phase import (_compact_drc_delta, _drc_delta, _drc_summary, assess_drc_phase,
                            drc_delta_blocks)
from .pcb_input_equivalence import active_board_status, schematic_input_status
from .pcb_layer_roles import validate_via_span
from .pcb_plan_region import keep_snapshot
from .pcb_routing_gates import record_drc_evidence
from .pcb_routing_invariants import assert_no_via_in_pad
from .pcb_semantic_inputs import _workspace_semantic_documents
from .pcb_workspace_manifest import open_workspace
from .response_profiles import persist_json_artifact


DESIGN_RULE_SIDECARS = (".kicad_pro", ".kicad_dru")


# --- workspace transaction --------------------------------------------------------------------


#: Never captured or removed by a rollback: durable operation receipts (a canceled operation
#: still records why) and the hash-keyed caches whose entries stay true whatever the board is.
_TRANSACTION_EXEMPT = ("operations", ".kicad-auto")


def _transaction_files(root: Path) -> tuple[set[Path], set[Path]]:
    files: set[Path] = set()
    directories: set[Path] = set()
    for path in root.rglob("*"):
        if path.is_symlink() or path.relative_to(root).parts[0] in _TRANSACTION_EXEMPT:
            continue
        (files if path.is_file() else directories).add(path)
    return files, directories


class WorkspaceTransaction:
    """One workspace mutation: every file it writes is kept together or undone together.

    The top-level files (candidate and rule sidecars, ``workspace.json``, the graph, receipts and
    the latest-report files) are captured by content, so a rollback restores whatever the
    mutation overwrote; a file it created anywhere in the workspace is removed.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._saved = {path: (path.read_bytes(), _stat_signature(path))
                       for path in root.iterdir()
                       if path.is_file() and not path.is_symlink()
                       and path.name not in _TRANSACTION_EXEMPT}
        self._files, self._directories = _transaction_files(root)

    def rollback(self) -> None:
        for path, (content, signature) in self._saved.items():
            if not path.is_file() or _stat_signature(path) != signature:
                write_bytes_atomic(path, content)
        files, directories = _transaction_files(self.root)
        for path in files - self._files:
            path.unlink(missing_ok=True)
        for path in sorted(directories - self._directories, key=lambda item: len(item.parts),
                           reverse=True):
            if not any(path.iterdir()):
                path.rmdir()


def _stat_signature(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


_ACTIVE_TRANSACTION: ContextVar[WorkspaceTransaction | None] = ContextVar(
    "workspace_transaction", default=None)


@contextmanager
def workspace_transaction(root: Path) -> Iterator[WorkspaceTransaction]:
    """Run a workspace mutation as one transaction; any exception rolls every write back.

    Re-entrant: a mutation inside an open transaction on the same workspace joins it, so a gate
    that rolls back after a nested apply undoes the nested apply's files too.
    """
    root = root.expanduser().resolve()
    current = _ACTIVE_TRANSACTION.get()
    if current is not None and current.root == root:
        yield current
        return
    transaction = WorkspaceTransaction(root)
    token = _ACTIVE_TRANSACTION.set(transaction)
    try:
        yield transaction
    except BaseException:
        transaction.rollback()
        raise
    finally:
        _ACTIVE_TRANSACTION.reset(token)


# --- board transaction ------------------------------------------------------------------------


def _require_legal_via_span(operation: dict[str, Any], copper_layers: list[str]) -> None:
    """Refuse an ``add_via`` whose type cannot realize its copper span.

    Runs immediately before the operation is applied, where the board edit used to check it, and
    only once the edit's own layer check would pass -- so every refusal and its order are as before.
    """
    if str(operation.get("op") or "") != "add_via":
        return
    arguments = operation.get("arguments") or {}
    layers = [str(x) for x in arguments.get("layers", ["F.Cu", "B.Cu"])]
    if len(layers) != 2 or any(layer not in copper_layers for layer in layers):
        return
    validate_via_span(copper_layers, layers, str(arguments.get("via_type", "through")))


def apply_pcb_operations(path: Path, operations: list[dict[str, Any]], dry_run: bool = True,
                         active_board: Path | None = None, run_drc: bool = True,
                         operation_guard: Callable[[str, float | None], None] | None = None,
                         projection_probe: Callable[[Path], dict[str, Any]] | None = None) -> dict[str, Any]:
    if not operations:
        raise ValueError("operations must not be empty")
    candidate = path.expanduser().resolve()
    active = active_board.expanduser().resolve() if active_board else None
    if active and candidate == active:
        raise ValueError("candidate board must not be the active board")
    active_before = file_sha256(active) if active else None
    before = candidate.read_bytes()
    before_hash = sha256_ref(before)

    def before_operation(index: int, operation: dict[str, Any], copper_layers: list[str]) -> None:
        if operation_guard:
            operation_guard("apply_operation", 0.10 + 0.45 * (index / max(1, len(operations))))
        _require_legal_via_span(operation, copper_layers)

    results, serialized = apply_board_operations(candidate, operations, before_operation)
    needs_zone_fill = any(result["operation"] == "fill_zones" for result in results)
    if dry_run:
        if operation_guard:
            operation_guard("transaction_dry_run", 0.70)
        # The counts and any probe verdict must describe the board the operations produce, not the
        # one still on disk.  Reading the candidate here would answer both questions about the
        # pre-patch board while labelling the answer as a dry-run result for the patch.
        with materialized_board(candidate, serialized) as projected:
            projected_graph = read_pcb_graph(projected)
            assert_no_via_in_pad(projected_graph)
            counts = projected_graph["board"]["counts"]
            probe = projection_probe(projected) if projection_probe else None
        return {"success": True, "dry_run": True, "changed": True,
                "before_hash": before_hash, "operations": results,
                "projection": probe,
                "checks": {"reread": False, "evaluated_on": "projected_post_patch",
                           "counts": counts}}
    try:
        if operation_guard:
            operation_guard("candidate_write", 0.78)
        write_text_atomic(candidate, serialized)
        if operation_guard:
            operation_guard("candidate_roundtrip", 0.84)
        zone_fill = fill_pcb_zones(candidate) if needs_zone_fill else None
        graph = read_pcb_graph(candidate)
        assert_no_via_in_pad(graph)
        checks: dict[str, Any] = {"reread": True, "evaluated_on": "candidate_board",
                                  "counts": graph["board"]["counts"]}
        probe = projection_probe(candidate) if projection_probe else None
        if zone_fill:
            checks["zone_fill"] = zone_fill
        if run_drc:
            if operation_guard:
                operation_guard("drc", 0.92)
            checks["drc"] = run_pcb_drc(
                candidate,
                should_cancel=(lambda: operation_guard("drc", 0.96)) if operation_guard else None,
            )
            if operation_guard:
                operation_guard("drc_complete", 0.98)
        active_after = file_sha256(active) if active else None
        if active and active_before != active_after:
            write_text_atomic(candidate, before.decode("utf-8"))
            raise RuntimeError("active board changed during candidate mutation")
        return {
            "success": True, "dry_run": False, "changed": True, "before_hash": before_hash,
            "after_hash": file_sha256(candidate), "operations": results, "graph": graph,
            "projection": probe, "checks": checks,
            "active_board_hash_before": active_before, "active_board_hash_after": active_after,
        }
    except Exception:
        write_text_atomic(candidate, before.decode("utf-8"))
        raise


# --- workspace binding and freshness ----------------------------------------------------------


def _same_rules_content(source: Path, reference: Path, suffix: str) -> bool:
    """Whether ``source`` still states the rules captured in the workspace's entry copy.

    KiCad rewrites the ``.kicad_pro`` every time the project is opened, so byte identity
    turns "the user looked at the board" into "the design rules changed".  The entry
    baseline holds the bound content; equal parsed content is the same rule set.
    """
    if not reference.is_file():
        return False
    if suffix == ".kicad_pro":
        left, right = project_rules_document(source), project_rules_document(reference)
        return left is not None and left == right
    return source.read_bytes() == reference.read_bytes()


def design_rules_freshness(manifest: dict[str, Any], root: Path | None = None) -> list[str]:
    """The project design-rule files that no longer hold what the workspace bound; empty: fresh.

    A bound file is fresh when its hash matches, or -- given the workspace ``root`` -- when
    its content equals the entry baseline copy.  A sidecar that appeared beside the active
    board after binding (typically a new ``.kicad_dru``) changes what DRC enforces and is
    reported as ``<suffix>:added``.
    """
    stale: list[str] = []
    bound: set[str] = set()
    entry_path = (manifest.get("entry_board") or {}).get("path")
    entry = (root / str(entry_path)) if root is not None and entry_path else None
    for item in (manifest.get("design_rules") or {}).get("files", []):
        suffix = str(item.get("suffix", ""))
        bound.add(suffix)
        source = Path(item.get("source_path", ""))
        if source.is_file() and file_sha256(source) == item.get("sha256"):
            continue
        if (source.is_file() and entry is not None
                and _same_rules_content(source, entry.with_suffix(suffix), suffix)):
            continue
        stale.append(item.get("suffix", str(source)))
    active_path = (manifest.get("active_board") or {}).get("path")
    if active_path:
        active = Path(str(active_path))
        for suffix in DESIGN_RULE_SIDECARS:
            if suffix not in bound and active.with_suffix(suffix).is_file():
                stale.append(f"{suffix}:added")
    return stale


def workspace_binding_digest(binding: dict[str, Any]) -> str:
    body = {key: value for key, value in binding.items() if key != "binding_sha256"}
    return canonical_json_sha256(body)


def workspace_binding_freshness(root: Path, manifest: dict[str, Any]) -> list[str]:
    """The parts of a workspace's immutable entry/template/semantic/scope binding that changed."""
    binding = manifest.get("workspace_binding")
    if not isinstance(binding, dict):
        return []
    issues: list[str] = []
    expected_binding_digest = binding.get("binding_sha256")
    if expected_binding_digest and expected_binding_digest != workspace_binding_digest(binding):
        issues.append("scope_or_binding_digest")
    entry = binding.get("entry_board")
    if isinstance(entry, dict):
        path = root / str(entry.get("path") or "")
        if not path.is_file() or file_sha256(path) != entry.get("sha256"):
            issues.append("entry_board")
    for key, label in (("template_manifest", "template_manifest"),
                       ("semantic_handoff", "semantic_handoff")):
        reference = binding.get(key)
        if not isinstance(reference, dict):
            continue
        raw = Path(str(reference.get("path") or ""))
        path = raw if raw.is_absolute() else root / raw
        expected = reference.get("sha256")
        if not path.is_file() or not expected or file_sha256(path) != expected:
            issues.append(label)
    closure = manifest.get("input_closure")
    if isinstance(closure, dict) and closure.get("path") and closure.get("sha256"):
        path = root / str(closure["path"])
        if not path.is_file() or file_sha256(path) != closure["sha256"]:
            issues.append("input_closure")
    return issues


# --- DRC state cache --------------------------------------------------------------------------


_DRC_STATE_DIR = Path(".kicad-auto") / "drc-state"


def _drc_state_path(root: Path, board_sha256: str) -> Path:
    return root / _DRC_STATE_DIR / f"{digest_hex(board_sha256)}.json"


def record_drc_state(root: Path, board_sha256: str, summary: dict[str, Any], source: str,
                      rules_sha256: str) -> None:
    """Cache one board state's DRC summary by board hash, with the rules it ran under.

    Kept under ``.kicad-auto`` (outside every workspace transaction) so a rolled-back apply
    does not discard the evidence and pay for the DRC again.
    """
    try:
        path = _drc_state_path(root, board_sha256)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, {"schema_version": "pcb_drc_state.v1",
                                 "board_sha256": board_sha256, "source": source,
                                 "summary": summary, "design_rules_sha256": rules_sha256})
    except OSError:
        pass


def _pre_apply_drc_reference(root: Path, manifest: dict[str, Any], board_sha256: str,
                             rules_sha256: str) -> dict[str, Any] | None:
    """The recorded DRC summary of exactly this board state under the current rules, if any.

    Order: hash-keyed state cache, then the latest patch whose after-state is this board (its
    persisted apply DRC artifact).  A candidate rules change (``set_netclass_fields``,
    ``add_local_clearance_rule``) leaves the board hash alone, so a record whose
    ``design_rules_sha256`` differs from ``rules_sha256`` is not a reference.
    """
    cached = _drc_state_path(root, board_sha256)
    if cached.is_file():
        try:
            document = json.loads(cached.read_text(encoding="utf-8"))
            if (document.get("board_sha256") == board_sha256 and
                    isinstance(document.get("summary"), dict) and
                    document.get("design_rules_sha256") == rules_sha256):
                return {"source": "drc_state_cache", "summary": document["summary"]}
        except (OSError, json.JSONDecodeError):
            pass
    for patch in reversed(manifest.get("patches") or []):
        if not isinstance(patch, dict) or patch.get("after_hash") != board_sha256:
            continue
        if patch.get("design_rules_sha256") != rules_sha256:
            break
        receipt_ref = (patch.get("artifact") or {}).get("path")
        if not isinstance(receipt_ref, str):
            break
        try:
            receipt = json.loads((root / receipt_ref).read_text(encoding="utf-8"))
            drc_ref = ((receipt.get("result") or {}).get("drc_artifact") or {})
            relative = drc_ref.get("workspace_relative_path") or drc_ref.get("path")
            if not isinstance(relative, str):
                break
            drc_path = (root / relative).resolve()
            if not is_within(drc_path, root) or not drc_path.is_file():
                break
            payload = json.loads(drc_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            break
        if payload.get("board_hash") != board_sha256:
            break
        summary = _drc_summary({"clean": payload["clean"], "report": payload["report"]})
        record_drc_state(root, board_sha256, summary, f"{patch.get('patch_id')}_after",
                          rules_sha256)
        return {"source": "previous_patch_after", "summary": summary}
    return None


def _drc_reference(root: Path, manifest: dict[str, Any], candidate: Path, board_sha256: str,
                   rules_sha256: str) -> dict[str, Any]:
    """The DRC of the board immediately before this apply, under the rules it is checked by.

    When KiCad cannot produce it (timeout, CLI failure) the reference is empty and says why:
    the gate then counts every after-apply finding as introduced, because a finding nobody can
    show was already there is not waved through.  Custom rules KiCad cannot load fail the apply
    before the board is written.
    """
    recorded = _pre_apply_drc_reference(root, manifest, board_sha256, rules_sha256)
    if recorded is not None:
        return recorded
    try:
        summary = _drc_summary(run_pcb_drc(candidate))
    except DrcCustomRulesError:
        raise
    except Exception as exc:  # KiCadCliError, timeout, malformed board
        return {"source": "none", "summary": _drc_summary(
            {"clean": True, "report": {"violations": [], "unconnected_items": []}}),
            "reason": str(exc)[:300]}
    record_drc_state(root, board_sha256, summary, "pre_apply_drc", rules_sha256)
    return {"source": "pre_apply_drc", "summary": summary}


# --- workspace patch --------------------------------------------------------------------------


_CLOSURE_FILES = (
    ("semantic_handoff", "semantic_handoff_path", "semantic_handoff_sha256"),
    ("final_object_binding_receipt", "final_object_binding_receipt_path",
     "final_object_binding_receipt_sha256"),
    ("sch_review", "sch_review_path", "sch_review_sha256"),
    ("sch_review_gate_override", "sch_review_gate_override_path",
     "sch_review_gate_override_sha256"),
)


def workspace_input_issues(root: Path, manifest: dict[str, Any]) -> list[str]:
    """Every bound input of a workspace that no longer holds, as issue labels; empty when fresh.

    The candidate (``open_workspace``) and the active board (``active_board_status``) are checked
    by their callers; this is everything else a candidate must stay consistent with.
    """
    issues = [f"design_rules:{item}" for item in design_rules_freshness(manifest, root)]
    issues += [f"workspace_binding:{item}" for item in workspace_binding_freshness(root, manifest)]
    closure = manifest.get("input_closure") or {}
    if closure.get("schematic_path"):
        schematic = schematic_input_status(closure)
        if not schematic["fresh"]:
            issues.append(f"schematic:{schematic['reason']}" if "reason" in schematic
                          else "schematic")
    for label, path_key, hash_key in _CLOSURE_FILES:
        if closure.get(path_key):
            path = Path(closure[path_key])
            if not path.is_file() or file_sha256(path) != closure.get(hash_key):
                issues.append(label)
    placement = manifest.get("placement_constraints")
    if isinstance(placement, dict):
        placement_path = (root / str(placement.get("path", ""))).resolve()
        if (not is_within(placement_path, root) or not placement_path.is_file() or
                file_sha256(placement_path) != placement.get("sha256")):
            issues.append("placement_constraints")
    # The handoff hash does not cover the JSON files its artifact map names; re-read them so an
    # edited manifest, guidance or binding file cannot ride an already-persisted patch.
    try:
        _workspace_semantic_documents(root, manifest)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        issues.append(f"semantic_placement:{exc}")
    return issues


def verify_workspace_inputs(root: Path, manifest: dict[str, Any]) -> None:
    """Refuse a mutation of a workspace whose active board or bound inputs no longer hold."""
    active = active_board_status(root, manifest)
    if not active["fresh"]:
        raise ValueError("active board changed"
                         + (f" ({active['difference']})" if "difference" in active else "")
                         + "; workspace is stale")
    issues = workspace_input_issues(root, manifest)
    if issues:
        raise ValueError(f"workspace inputs changed ({'; '.join(issues)}); workspace is stale")


def apply_workspace_patch(workspace: Path, operations: list[dict[str, Any]], dry_run: bool = True,
                          run_drc: bool = True,
                          operation_guard: Callable[[str, float | None], None] | None = None,
                          projection_probe: Callable[[Path], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Apply ``operations`` to a workspace candidate as one patch.

    A dry run evaluates the projected board and writes nothing.  An apply runs inside
    ``workspace_transaction``: candidate, graph, DRC evidence, patch receipt and manifest record
    land together, and any failure leaves the workspace as it was.  A DRC-running apply always
    carries ``drc_delta`` against the board immediately before it.
    """
    root, manifest, candidate = open_workspace(workspace.expanduser().resolve())
    active = Path(manifest["active_board"]["path"])
    verify_workspace_inputs(root, manifest)
    if operation_guard:
        operation_guard("transaction_preflight", 0.84)
    if dry_run:
        result = apply_pcb_operations(candidate, operations, dry_run=True, active_board=active,
                                      run_drc=run_drc, operation_guard=operation_guard,
                                      projection_probe=projection_probe)
        if operation_guard:
            operation_guard("transaction_planned", 0.90)
        return {"success": True, "workspace": str(root), "result": result, "manifest": manifest}
    with workspace_transaction(root):
        return _commit_workspace_patch(root, manifest, candidate, active, operations, run_drc,
                                       operation_guard, projection_probe)


def _commit_workspace_patch(root: Path, manifest: dict[str, Any], candidate: Path, active: Path,
                            operations: list[dict[str, Any]], run_drc: bool,
                            operation_guard: Callable[[str, float | None], None] | None,
                            projection_probe: Callable[[Path], dict[str, Any]] | None
                            ) -> dict[str, Any]:
    current_hash = manifest["candidate_board"]["sha256"]
    # The rules the candidate is checked under; a DRC record made under other rules is no
    # reference for this apply.  The gate judges only what THIS apply introduced, so the
    # reference is the board immediately before it.
    rules_sha256 = design_rules_fingerprint(candidate)
    drc_reference = (_drc_reference(root, manifest, candidate, current_hash, rules_sha256)
                     if run_drc else None)
    # Plans solved against this board stay applicable while their neighbourhood holds.
    keep_snapshot(root, candidate, current_hash)
    result = apply_pcb_operations(candidate, operations, dry_run=False, active_board=active,
                                  run_drc=run_drc, operation_guard=operation_guard,
                                  projection_probe=projection_probe)
    if operation_guard:
        operation_guard("transaction_postcheck", 0.96)
    graph = result["graph"]
    write_json_atomic(root / "pcb_graph.json", graph)
    patch_id = f"patch-{len(manifest['patches']) + 1:04d}"
    after_drc = result["checks"]["drc"] if run_drc else None
    patch_record = {
        "patch_id": patch_id,
        "before_hash": result["before_hash"],
        "after_hash": result["after_hash"],
        "operations": result["operations"],
        "drc_clean": after_drc["clean"] if after_drc is not None else None,
        "design_rules_sha256": rules_sha256,
    }
    receipt_result = {key: value for key, value in result.items() if key != "graph"}
    drc_delta = None
    if after_drc is not None:
        # A delta (newly introduced vs pre-existing) on every DRC-running apply, so a caller
        # can tell "this apply introduced DRC problems" from "the board already had them".
        after_summary = _drc_summary(after_drc)
        drc_delta = _compact_drc_delta(assess_drc_phase(
            _drc_delta(drc_reference["summary"], after_summary, after_drc, include_all_named=True),
            after_drc, graph, operations,
        ))
        drc_delta["baseline_source"] = drc_reference["source"]
        if drc_reference.get("reason"):
            drc_delta["baseline_unavailable_reason"] = drc_reference["reason"]
        record_drc_state(root, result["after_hash"], after_summary, f"{patch_id}_after",
                          rules_sha256)
        # The apply already paid for this DRC.  Persist its complete evidence and carry the
        # ref in the receipt so the next scope-aware adjudication does not shell out to KiCad
        # a second time.
        report = after_drc["report"]
        drc_payload = {
            "success": after_drc["success"], "schema_version": "pcb_drc_report.v1",
            "board": str(candidate), "board_hash": result["after_hash"],
            "clean": after_drc["clean"],
            "custom_rules": after_drc.get("custom_rules"),
            "violations": report.get("violations", []),
            "unconnected_items": report.get("unconnected_items", []),
            "report": report,
        }
        drc_artifact = persist_json_artifact(root, "pcb-apply-drc", drc_payload)
        receipt_result["drc_artifact"] = drc_artifact
        try:
            record_drc_evidence(
                root, result["after_hash"], drc_payload["unconnected_items"],
                artifact_id=drc_artifact.get("artifact_id"), clean=after_drc["clean"],
            )
        except Exception:
            # A ledger is an optimization for later reads; the receipt artifact
            # remains authoritative even when the optional ledger cannot be written.
            pass
    patch_record["drc_delta"] = drc_delta
    receipt_result["drc_delta"] = drc_delta
    receipt_result["graph_artifact"] = {
        "artifact_id": "artifact:pcb_graph.json", "path": "pcb_graph.json",
        "workspace_relative_path": "pcb_graph.json", "sha256": file_sha256(root / "pcb_graph.json"),
        "schema_version": graph.get("schema_version", "pcb_graph.v1"),
    }
    affected_objects: list[dict[str, Any]] = []
    affected_nets: list[dict[str, Any]] = []
    risk_level = "low"
    for operation in operations:
        target = operation.get("target") if isinstance(operation, dict) else None
        if isinstance(target, dict):
            object_id = target.get("object_id") or target.get("object_ref_id")
            if object_id:
                kind = str(object_id).split(":", 1)[0]
                affected_objects.append({"object_ref_id": object_id, "kind": kind,
                                         "kicad_uuid": target.get("kicad_uuid")})
        arguments = operation.get("arguments", {}) if isinstance(operation, dict) else {}
        if isinstance(arguments, dict) and (arguments.get("net") is not None or arguments.get("net_name")):
            net_key = arguments.get("net_name") or f"net:{arguments.get('net')}"
            affected_nets.append({"object_ref_id": str(net_key), "kind": "net",
                                  "net_name": arguments.get("net_name"),
                                  "net": arguments.get("net")})
        if operation.get("op") in {"move_footprint", "rotate_footprint", "place_footprint",
                                    "set_footprint_side"}:
            risk_level = "medium"
        if operation.get("op") in {"add_zone", "update_zone", "remove_zone", "fill_zones",
                                    "add_keepout_area", "add_board_outline", "remove_board_edge"}:
            risk_level = "high"
    receipt = {
        "schema_version": "patch_receipt.v1",
        "patch_id": patch_id,
        "operation_id": getattr(operation_guard, "__self__", None).operation_id
                         if getattr(operation_guard, "__self__", None) is not None and
                         hasattr(getattr(operation_guard, "__self__", None), "operation_id") else None,
        "base_snapshot_id": str(manifest.get("pcb_graph", {}).get("snapshot_id") or
                                 f"board:{result['before_hash']}"),
        "base_board_hash": result["before_hash"],
        "operations": operations,
        "preconditions": [
            {"kind": "board_hash_equals", "parameters": {"sha256": result["before_hash"]}},
            {"kind": "active_board_unchanged", "parameters": {
                "sha256": result.get("active_board_hash_before")}},
        ],
        "affected_objects": affected_objects,
        "affected_nets": affected_nets,
        "risk_level": risk_level,
        # Only ask for rechecks the apply did not already perform.  Listing "drc" after
        # run_drc=true told the caller to re-run the DRC this very patch just ran, and the
        # result -- counts, delta, named new violations -- is already in ``result``.
        "required_rechecks": ["candidate_roundtrip", "active_board_hash"] +
                             ([] if run_drc else ["drc"]),
        "expected_effects": [f"apply:{operation.get('op')}" for operation in operations],
        "result": receipt_result,
    }
    patch_path = root / f"{patch_id}.json"
    write_json_atomic(patch_path, receipt)
    patch_record["artifact"] = {"artifact_id": f"artifact:{patch_path.name}",
                                 "schema_version": "patch_receipt.v1",
                                 "path": patch_path.name,
                                 "workspace_relative_path": patch_path.name,
                                 "sha256": file_sha256(patch_path)}
    manifest["patches"].append(patch_record)
    manifest["candidate_board"]["sha256"] = result["after_hash"]
    manifest["pcb_graph"]["source_board_sha256"] = result["after_hash"]
    # Edge.Cuts/keepout edits change the routing constraint fingerprint; ordinary
    # copper edits do not.  Refreshing the small binding artifact here keeps later
    # route-plan replays tied to the current mechanical boundary without making
    # every copper patch stale.
    manifest = _persist_board_routing_constraints(root, manifest, graph)
    manifest["state"] = "candidate_ready"
    write_json_atomic(root / "workspace.json", manifest)
    return {"success": True, "workspace": str(root), "result": result, "manifest": manifest,
            "drc_delta": drc_delta}


def rejected_apply(root: Path, applied: dict[str, Any], *, gate: str, message: str,
                   **evidence: Any) -> dict[str, Any]:
    """The receipt of an apply its gate refused; the workspace is exactly as it was before."""
    return {"success": False, "dry_run": False, "workspace": str(root), "changed": False,
            "applied": False, "rolled_back": True, "status": f"{gate}_rejected",
            "error_code": f"{gate}_gate_failed", "message": message, "apply": applied,
            **evidence}


#: Judges a written candidate inside the apply's transaction: ``(accepted, evidence)``.
ApplyGate = Callable[[dict[str, Any]], tuple[bool, dict[str, Any]]]


def apply_gated_patch(root: Path, operations: list[dict[str, Any]], *, dry_run: bool,
                      run_drc: bool, gate: ApplyGate | None = None
                      ) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """``apply_workspace_patch`` under the routing acceptance gate: refused copper never stays.

    The DRC gate is ``drc_delta_blocks`` -- the ``blocking_newly_introduced_identity_count``
    (plus unconnected increase on written nets) the receipt reports -- so a receipt can never say
    ``applied: true`` beside a non-zero blocking count.  ``gate(applied)`` then judges the written
    candidate inside the same transaction; whatever it records is undone with the copper when it
    refuses.  Returns ``(applied, evidence, rejection)``; ``rejection`` is ``None`` when the
    copper stays.
    """
    if dry_run:
        return apply_workspace_patch(root, operations, dry_run=True, run_drc=run_drc), None, None
    with workspace_transaction(root) as transaction:
        applied = apply_workspace_patch(root, operations, dry_run=False, run_drc=run_drc)
        delta = applied["drc_delta"]
        if drc_delta_blocks(delta):
            transaction.rollback()
            blocking = int(delta.get("blocking_newly_introduced_identity_count") or 0)
            opens = int(delta.get("blocking_unconnected_increase_count") or 0)
            return applied, None, rejected_apply(
                root, applied, gate="drc", drc_delta=delta,
                message=(f"the apply introduced {blocking} blocking DRC finding(s) and {opens} "
                         "new unconnected item(s) on its nets (drc_delta); the candidate was "
                         "restored"))
        if gate is None:
            return applied, None, None
        accepted, evidence = gate(applied)
        if not accepted:
            transaction.rollback()
            return applied, evidence, rejected_apply(
                root, applied, gate="connectivity", connectivity=evidence,
                message=("the written copper leaves a planned connection open (connectivity); "
                         "the candidate was restored"))
        return applied, evidence, None
