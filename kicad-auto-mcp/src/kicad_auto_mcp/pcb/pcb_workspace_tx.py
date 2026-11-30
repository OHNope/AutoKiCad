"""The workspace commit protocol: freshness, staging, DRC reference and the journaled commit.

Every apply that writes a generation workspace's candidate is staged first: the candidate and its
rule sidecars are copied under ``.txn/<operation_id>/stage``, the operations run on that copy, and
every check judges the copy.  Only a judged copy is committed (``commit_patch``): candidate,
sidecars, graph, constraints and receipt are written under one journal and ``workspace.json`` is
replaced last, which is the commit point.  The order and the policies live in ``app.pcb_apply``;
this module owns the files.

What the commit guarantees: an exception leaves the workspace as it was and a killed process
leaves it recoverable to before or after the commit (``core.transaction``); it promises nothing
across a power loss.  The DRC state cache and plan snapshots under ``.kicad-auto`` are derived
caches, written outside the commit on purpose.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .pcb_schematic_sync import sync_changes
from ..core.cli import run_pcb_drc
from ..core.zone_fill import fill_pcb_zones
from .pcb_contracts import zone_fill_arguments
from ..core.drc_custom_rules import DrcCustomRulesError
from ..core.errors import KicadAutoError, SemanticBindingInvalid
from ..core.fileio import (is_within, json_text, project_rules_document, write_bytes_atomic,
                           write_json_atomic, write_text_atomic)
from ..core.hash_utils import canonical_json_sha256, digest_hex, file_sha256, sha256_ref
from ..core.library_tables import rebase_project_library_tables
from ..core.outcome import CheckEvidence, Effects, WrittenState
from ..core.transaction import commit_files, staging_dir
from .pcb_board import apply_board_operations, read_pcb_graph
from .pcb_board_constraints import board_routing_constraints_record
from .pcb_design_rules import copy_board_with_rules, design_rules_fingerprint
from .pcb_drc_phase import (_compact_drc_delta, _drc_delta, _drc_summary, assess_drc_phase,
                            drc_delta_blocks)
from .pcb_input_equivalence import active_board_status, schematic_input_status
from .pcb_layer_roles import validate_via_span
from .pcb_plan_region import keep_snapshot
from .pcb_routing_gates import record_drc_evidence
from .pcb_routing_invariants import assert_no_via_in_pad
from .pcb_semantic_inputs import _workspace_semantic_documents
from .response_profiles import persist_json_artifact


DESIGN_RULE_SIDECARS = (".kicad_pro", ".kicad_dru")


# --- board edits ---------------------------------------------------------------------------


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


def write_board_operations(path: Path, operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply ``operations`` to the board at ``path`` and write it: for a planner's scratch copy or a
    staged candidate, never for a committed one."""
    results, serialized = apply_board_operations(
        path, operations, lambda _index, operation, layers: _require_legal_via_span(operation, layers))
    write_text_atomic(path, serialized)
    return results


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
        left, right = _board_rules_view(source), _board_rules_view(reference)
        return left is not None and left == right
    return source.read_bytes() == reference.read_bytes()


# Sections the schematic editor owns: KiCad adds or rewrites them when the project is opened,
# and no board rule lives in them (rec11: an opened project gained ``erc`` and a changed
# ``schematic`` section and staled the workspace).
_SCHEMATIC_EDITOR_SECTIONS = ("erc", "schematic", "sheets")


def _board_rules_view(path: Path) -> dict[str, Any] | None:
    document = project_rules_document(path)
    if document is None:
        return None
    return {key: value for key, value in document.items()
            if key not in _SCHEMATIC_EDITOR_SECTIONS}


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
                       ("semantic_handoff", "semantic_handoff"),
                       ("schematic_update_receipt", "schematic_update_receipt")):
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

    Kept under ``.kicad-auto`` (outside every commit) so a refused apply does not discard the
    evidence and pay for the DRC again.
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
            drc_ref = receipt.get("drc_artifact") or {}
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
        else:
            try:
                _, changed = sync_changes(root, manifest)
                issues.extend(f"schematic_sync:{ref}/{','.join(fields)}" for ref, fields in changed.items())
            except (ValueError, OSError) as exc:
                issues.append(f"sync_record:{exc}")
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
    except (OSError, ValueError, json.JSONDecodeError, SemanticBindingInvalid) as exc:
        issues.append(f"semantic_placement:{exc}")
    return issues


def verify_workspace_inputs(root: Path, manifest: dict[str, Any]) -> None:
    """Refuse a mutation of a workspace whose active board or bound inputs no longer hold."""
    active = active_board_status(root, manifest)
    if not active["fresh"]:
        raise KicadAutoError("workspace_stale", "active board changed"
                             + (f" ({active['difference']})" if "difference" in active else "")
                             + "; workspace is stale", inputs=["active_board"])
    issues = workspace_input_issues(root, manifest)
    if issues:
        raise KicadAutoError("workspace_stale",
                             f"workspace inputs changed ({'; '.join(issues)}); workspace is stale",
                             inputs=issues)




# --- staged apply -----------------------------------------------------------------------------


@dataclass
class StagedApply:
    """What an apply family hands the execution order: the operations to stage and how to judge,
    record and report them.  Built inside the writer lock from the freshly opened workspace.

    ``judges`` run on the staged board, each ``(staged, graph) -> CheckEvidence``.  ``rule_files``
    are sidecar contents (``.kicad_pro``/``.kicad_dru``) written into the stage before the board
    operations. ``finalize_rules`` settles rules on the resulting board before validation.
    ``attach(patch_id, evidence, staged, graph)`` returns extra
    workspace files and patch-record fields once the apply is accepted; ``manifest_edit`` edits
    the new manifest before the commit point.  ``detail(staged, graph)`` is the family's own result
    (distance report, placement verdict ...), on a preview too.
    """

    operations: list[dict[str, Any]]
    plan_id: str | None = None
    plan_digest: str | None = None
    planner: str | None = None
    not_applicable: dict[str, Any] | None = None
    judges: dict[str, Callable[[Path, dict[str, Any]], CheckEvidence]] | None = None
    rule_files: dict[str, bytes] | None = None
    finalize_rules: Callable[[Path], bool] | None = None
    attach: Callable[[str, dict[str, CheckEvidence], Path, dict[str, Any]],
                     tuple[dict[str, bytes], dict[str, Any]]] | None = None
    manifest_edit: Callable[[dict[str, Any], str], dict[str, bytes]] | None = None
    detail: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None
    remaining: list[dict[str, Any]] | None = None
    complete: bool = True
    record: dict[str, Any] | None = None


def stage_candidate(root: Path, candidate: Path, operation_id: str,
                    rule_files: dict[str, bytes] | None) -> Path:
    """A copy of the candidate with its rule sidecars and library tables, plus ``rule_files``."""
    stage = staging_dir(root, operation_id)
    staged = copy_board_with_rules(candidate, stage / candidate.name)
    rebase_project_library_tables(root, stage)
    for suffix, data in (rule_files or {}).items():
        write_bytes_atomic(staged.with_suffix(suffix), data)
    return staged


def mutate_staged(staged: Path, operations: list[dict[str, Any]],
                  guard: Callable[[str, float | None], None] | None
                  ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run ``operations`` on the staged board, refill zones when asked, and re-read it.

    A refill's per-zone receipt (``filled_polygon_sha256`` per zone) rides on the ``fill_zones``
    operation result as ``zone_fill``."""
    results: list[dict[str, Any]] = []
    if operations:
        def before(index: int, operation: dict[str, Any], layers: list[str]) -> None:
            if guard:
                guard("apply_operation", 0.10 + 0.45 * (index / max(1, len(operations))))
            _require_legal_via_span(operation, layers)
        results, serialized = apply_board_operations(staged, operations, before)
        write_text_atomic(staged, serialized)
        fills = [result for result in results if result.get("operation") == "fill_zones"]
        if fills:
            if guard:
                guard("zone_fill", 0.70)
            fills[-1]["zone_fill"] = fill_pcb_zones(staged, **zone_fill_arguments(operations))
    graph = read_pcb_graph(staged)
    assert_no_via_in_pad(graph)
    return results, graph


def drc_evidence(root: Path, manifest: dict[str, Any], candidate: Path, staged: Path,
                 graph: dict[str, Any], operations: list[dict[str, Any]],
                 guard: Callable[[str, float | None], None] | None
                 ) -> tuple[CheckEvidence, dict[str, Any] | None]:
    """The DRC delta of the staged board against the board it would replace, under the staged
    rules.  Returns the evidence and the after-DRC result (None when KiCad could not run).

    A rules change moves the reference too: the old board is checked under the new rules from a
    second staged copy.  Custom rules KiCad cannot load raise; nothing is written.
    """
    rules = design_rules_fingerprint(staged)
    reference_board = candidate
    if design_rules_fingerprint(candidate) != rules:
        reference_board = staged.parent / "reference" / candidate.name
        reference_board.parent.mkdir(parents=True, exist_ok=True)
        copy_board_with_rules(staged, reference_board)
        reference_board.write_bytes(candidate.read_bytes())
        rebase_project_library_tables(root, reference_board.parent)
    try:
        reference = _drc_reference(root, manifest, reference_board,
                                   manifest["candidate_board"]["sha256"], rules)
        if guard:
            guard("drc", 0.90)
        after = run_pcb_drc(staged, should_cancel=(lambda: guard("drc", 0.94)) if guard else None)
    except DrcCustomRulesError:
        raise
    except KicadAutoError as exc:
        if exc.category != "provider":
            raise
        return CheckEvidence(check="drc", status="unavailable", reason_code="provider_failed",
                             provider="kicad-cli", detail={"error_code": exc.code,
                                                           "message": exc.message}), None
    delta = _compact_drc_delta(assess_drc_phase(
        _drc_delta(reference["summary"], _drc_summary(after), after, include_all_named=True),
        after, graph, operations))
    delta["baseline_source"] = reference["source"]
    if reference.get("reason"):
        delta["baseline_unavailable_reason"] = reference["reason"]
    return CheckEvidence(
        check="drc", status="rejected" if drc_delta_blocks(delta) else "verified",
        subject={"board": file_sha256(staged)}, rules_fingerprint=rules, provider="kicad-cli",
        counts={"blocking_introduced": int(delta["blocking_newly_introduced_identity_count"]),
                "blocking_unconnected_increase": int(
                    delta.get("blocking_unconnected_increase_count") or 0),
                "footprint_intrinsic": int(
                    delta.get("newly_introduced_footprint_intrinsic_count") or 0),
                "deferred_zone": int(delta.get("deferred_zone_violation_count") or 0),
                "warnings": int(delta.get("newly_introduced_warning_count") or 0)},
        detail={"drc_delta": delta}), after


_RULE_SUFFIXES = (".kicad_pro", ".kicad_dru")


def changed_rule_files(candidate: Path, staged: Path) -> dict[str, bytes]:
    """The staged sidecars whose bytes differ from the candidate's."""
    changed = {}
    for suffix in _RULE_SUFFIXES:
        source, target = staged.with_suffix(suffix), candidate.with_suffix(suffix)
        if source.is_file() and (not target.is_file() or target.read_bytes() != source.read_bytes()):
            changed[suffix] = source.read_bytes()
    return changed


def apply_effects(operations: list[dict[str, Any]], board: tuple[str, str | None],
                  rules: tuple[str, str | None]) -> Effects:
    """What an apply writes: the board and the project rules as named states, op counts, nets."""
    counts = Counter(str(operation.get("op")) for operation in operations)
    nets = sorted({str(arguments.get("net_name") or arguments.get("net"))
                   for operation in operations
                   if isinstance(arguments := operation.get("arguments") or {}, dict)
                   and (arguments.get("net") is not None or arguments.get("net_name"))})
    written = [WrittenState(name="board", before=board[0], after=board[1])]
    if rules[1] is not None and rules[0] != rules[1]:
        written.append(WrittenState(name="project_rules", before=rules[0], after=rules[1]))
    return Effects(written=written, operations=dict(sorted(counts.items())),
                   affected=[{"kind": "net", "net": net} for net in nets])


def commit_patch(root: Path, manifest: dict[str, Any], candidate: Path, staged: Path,
                 graph: dict[str, Any], *, operation: str, operation_id: str,
                 staged_apply: StagedApply, detail: dict[str, Any],
                 validation: dict[str, Any], evidence: dict[str, CheckEvidence],
                 after_drc: dict[str, Any] | None) -> dict[str, Any]:
    """Commit a judged staged board: every file under one journal, ``workspace.json`` last.

    Returns the receipt ref, the patch id and the after state.
    """
    before_hash = manifest["candidate_board"]["sha256"]
    rules_before = design_rules_fingerprint(candidate)
    rules_after = design_rules_fingerprint(staged)
    after_bytes = staged.read_bytes()
    after_hash = sha256_ref(after_bytes)
    patch_id = f"patch-{len(manifest['patches']) + 1:04d}"
    # Plans solved against the old board stay applicable while their neighbourhood holds.
    keep_snapshot(root, candidate, before_hash)
    drc = evidence.get("drc")
    delta = (drc.detail.get("drc_delta") if drc is not None else None)
    drc_artifact = None
    if after_drc is not None:
        report = after_drc["report"]
        drc_artifact = persist_json_artifact(root, "pcb-apply-drc", {
            "success": True, "schema_version": "pcb_drc_report.v1", "board": str(candidate),
            "board_hash": after_hash, "clean": after_drc["clean"],
            "custom_rules": after_drc.get("custom_rules"),
            "footprint_owners": after_drc.get("footprint_owners"),
            "violations": report.get("violations", []),
            "unconnected_items": report.get("unconnected_items", []), "report": report})
    files: dict[str, bytes] = {}
    record: dict[str, Any] = dict(staged_apply.record or {})
    if staged_apply.attach is not None:
        attached, fields = staged_apply.attach(patch_id, evidence, staged, graph)
        files.update(attached)
        record.update(fields)
    graph_bytes = json_text(graph).encode("utf-8")
    constraints_bytes, constraints_entry = board_routing_constraints_record(root, manifest, graph)
    effects = apply_effects(staged_apply.operations, (before_hash, after_hash),
                            (rules_before, rules_after))
    receipt = {
        "schema_version": "patch_receipt.v3", "patch_id": patch_id, "operation": operation,
        "operation_id": operation_id, "plan_id": staged_apply.plan_id,
        "plan_digest": staged_apply.plan_digest,
        "base_board_sha256": before_hash, "after_board_sha256": after_hash,
        "design_rules_sha256": {"before": rules_before, "after": rules_after},
        "operations": staged_apply.operations,
        "detail": {**detail, "patch_id": patch_id},
        "validation": validation, "effects": effects.model_dump(mode="json"),
        "drc_artifact": drc_artifact,
        "graph_sha256": sha256_ref(graph_bytes),
    }
    receipt_bytes = json_text(receipt).encode("utf-8")
    receipt_name = f"{patch_id}.json"
    receipt_ref = {"artifact_id": f"artifact:{receipt_name}", "schema_version": "patch_receipt.v3",
                   "path": receipt_name, "sha256": sha256_ref(receipt_bytes)}
    updated = json.loads(json.dumps(manifest))
    updated["patches"].append({
        "patch_id": patch_id, "operation": operation, "operation_id": operation_id,
        "plan_id": staged_apply.plan_id, "before_hash": before_hash, "after_hash": after_hash,
        "design_rules_sha256": rules_after, "validation_verdict": validation["verdict"],
        "drc_delta": delta, "artifact": receipt_ref, **record})
    updated["candidate_board"]["sha256"] = after_hash
    updated["pcb_graph"]["source_board_sha256"] = after_hash
    updated["board_constraints"] = constraints_entry
    updated["state"] = "candidate_ready"
    if staged_apply.manifest_edit is not None:
        files.update(staged_apply.manifest_edit(updated, patch_id))
    writes = [(candidate, after_bytes), (root / "pcb_graph.json", graph_bytes),
              (root / "board_constraints.json", constraints_bytes),
              (root / receipt_name, receipt_bytes),
              *[(candidate.with_suffix(suffix), data)
                for suffix, data in changed_rule_files(candidate, staged).items()],
              *[(root / name, data) for name, data in files.items()]]
    commit_files(root, operation_id, writes,
                 (root / "workspace.json", json_text(updated).encode("utf-8")))
    if after_drc is not None:
        record_drc_state(root, after_hash, _drc_summary(after_drc), f"{patch_id}_after",
                         rules_after)
        record_drc_evidence(root, after_hash, after_drc["report"].get("unconnected_items", []),
                            artifact_id=drc_artifact["artifact_id"], clean=after_drc["clean"])
    return {"receipt": receipt_ref, "patch_id": patch_id, "after_hash": after_hash,
            "rules_after": rules_after, "effects": effects, "manifest": updated}
