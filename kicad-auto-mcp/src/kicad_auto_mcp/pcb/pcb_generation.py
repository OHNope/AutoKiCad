from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .pcb_board import read_pcb_graph, strip_board_copper
from .pcb_generation_input import persist_pcb_generation_input
from .pcb_publication_ledger import predecessor, published_rules_status, restore_reverted_rules
from ..core.library_tables import rebase_project_library_tables
from ..core.fileio import load_project_document, write_json_atomic
from ..core.hash_utils import canonical_json_bytes, file_sha256
from .pcb_board_constraints import _persist_board_routing_constraints
from .pcb_semantic_inputs import _persist_workspace_placement_constraints, _resolve_workspace_placement_constraints, _workspace_semantic_documents, inspect_manual_update_correspondence, inspect_semantic_analysis_handoff
from .pcb_sch_review_gate import inspect_sch_review_gate
from .pcb_design_rules import default_netclass_of, read_netclasses
from .pcb_schematic_sync import SYNC_FILE, bind_sync, sync_snapshot
from .pcb_workspace_manifest import MANIFEST_SCHEMA
from .pcb_input_equivalence import active_board_status
from .pcb_workspace_tx import (DESIGN_RULE_SIDECARS, workspace_binding_digest,
                               workspace_input_issues)


def _write_immutable_json(path: Path, value: dict[str, Any]) -> None:
    """Write a plan/receipt once; a repeated identical write is idempotent."""
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if canonical_json_bytes(existing) != canonical_json_bytes(value):
            raise ValueError(f"immutable artifact already exists with different content: {path.name}")
        return
    write_json_atomic(path, value)


def _resolve_project_netclass_clearance(root: Path) -> tuple[float | None, str | None]:
    """Read the default netclass clearance from the workspace sidecar when available."""
    project = root / "candidate.kicad_pro"
    if not project.is_file():
        return None, None
    # The rules model's reader, so layout and routing agree on the project clearance (a zero or
    # missing class clearance is no evidence, as in every other reader).
    entry = default_netclass_of(read_netclasses(project))
    value = (entry or {}).get("clearance")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value), "project_netclass"
    return None, None


def resolve_layout_clearance(root: Path, requested: float | None,
                             source: str | None) -> tuple[float, str]:
    if requested is not None:
        if isinstance(requested, bool) or not isinstance(requested, (int, float)) or requested < 0:
            raise ValueError("clearance_mm must be a non-negative number or null")
        if source not in {None, "explicit"}:
            raise ValueError("clearance_source must be explicit when clearance_mm is supplied")
        return float(requested), "explicit"
    if source not in {None, "project_netclass", "kicad_default"}:
        raise ValueError("clearance_source must be project_netclass or kicad_default when clearance_mm is null")
    if source in {None, "project_netclass"}:
        value, resolved_source = _resolve_project_netclass_clearance(root)
        if value is not None:
            return value, resolved_source or "project_netclass"
        if source == "project_netclass":
            raise ValueError("project_netclass clearance is unavailable; use kicad_default or supply clearance_mm")
    return 0.25, "kicad_default"


def copy_design_rule_sidecar(source: Path, target: Path) -> None:
    """Copy one KiCad sidecar, rebinding a project file to its destination name."""
    if source.suffix == ".kicad_pro":
        document = load_project_document(source)
        meta = document.setdefault("meta", {})
        if not isinstance(meta, dict):
            raise ValueError(f"project sidecar meta must be an object: {source}")
        meta["filename"] = target.name
        write_json_atomic(target, document)
        return
    shutil.copy2(source, target)


def copy_entry_board(active: Path, entry: Path) -> None:
    """Preserve the entry board and its design-rule sidecars: the merge base of every later
    rebase and the reference for design-rule freshness."""
    shutil.copy2(active, entry)
    for suffix in DESIGN_RULE_SIDECARS:
        source = active.with_suffix(suffix)
        if source.is_file():
            copy_design_rule_sidecar(source, entry.with_suffix(suffix))


def copy_design_rule_sidecars(active: Path, candidate: Path) -> dict[str, Any]:
    """Carry project design rules into the isolated candidate.

    KiCad resolves netclasses, clearances and custom rules from files that sit beside the board.
    A candidate copied without them is checked against KiCad defaults, so a clean DRC would say
    nothing about the project's real constraints. Rebind project metadata to the candidate's
    basename so KiCad recognizes the copied sidecar as that candidate's project. Record the
    source hashes for freshness.
    """
    files: list[dict[str, Any]] = []
    for suffix in DESIGN_RULE_SIDECARS:
        source = active.with_suffix(suffix)
        if not source.is_file():
            continue
        target = candidate.with_suffix(suffix)
        copy_design_rule_sidecar(source, target)
        files.append({"suffix": suffix, "source_path": str(source), "sha256": file_sha256(source),
                      "candidate_path": target.name})
    has_project = any(item["suffix"] == ".kicad_pro" for item in files)
    return {"source": "project" if has_project else "kicad_defaults", "files": files,
            "limitations": [] if has_project else
            ["No .kicad_pro beside the active board: DRC uses KiCad default rules and netclasses."]}



def _workspace_input_ref(root: Path, path: Path, *, role: str) -> dict[str, Any]:
    resolved = path.expanduser().resolve()
    return {"role": role, "path": str(resolved), "sha256": file_sha256(resolved)}


def create_workspace(active_board: Path, workspace_root: Path, generation_id: str | None = None,
                     candidate_transform: Callable[[Path], dict[str, Any]] | None = None, *,
                     scope_type: str = "board", template_manifest_path: Path | None = None,
                     ownership_token: str | None = None,
                     seed_candidate: Path | None = None) -> dict[str, Any]:
    """An isolated candidate workspace bound to ``active_board``, its semantics unbound.

    A semantic handoff binds only together with its input closure (schematic correspondence,
    review gate), which the semantic entries write on top of this one; a handoff bound without
    a closure would read as bound while every semantic reader saw a board-only entry.

    ``seed_candidate`` (a checked in-progress workspace's candidate) replaces the copied active
    board, and its rule sidecars replace the active project's copies, so the candidate's own rule
    edits survive; the entry board stays a copy of the active board.
    """
    active = active_board.expanduser().resolve()
    root = workspace_root.expanduser().resolve()
    if not active.is_file() or active.suffix != ".kicad_pcb":
        raise ValueError("active_board must be an existing .kicad_pcb")
    if scope_type not in {"board", "preboard"}:
        raise ValueError("scope_type must be board or preboard")
    template = (template_manifest_path.expanduser().resolve()
                if template_manifest_path is not None else active.parent / "template-manifest.json")
    if template_manifest_path is not None and not template.is_file():
        raise ValueError("template manifest is missing")
    if template.is_file():
        try:
            template_document = json.loads(template.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("template manifest must contain valid JSON") from exc
        declared_scope = (template_document.get("scope_type") if isinstance(template_document, dict)
                          else None)
        if declared_scope is None and isinstance(template_document, dict):
            declared_scope = (template_document.get("scope") or {}).get("requested")
        if isinstance(declared_scope, str) and declared_scope.strip():
            normalized_scope = declared_scope.strip().lower()
            if normalized_scope in {"board", "board-scope", "pcb.board"}:
                normalized_scope = "board"
            elif normalized_scope in {"preboard", "preboard-scope", "pcb.preboard"}:
                normalized_scope = "preboard"
            if normalized_scope in {"board", "preboard"} and normalized_scope != scope_type:
                raise ValueError(
                    f"template manifest scope {normalized_scope} does not match workspace scope {scope_type}")
    generation_id = generation_id or f"pcbgen-{uuid.uuid4()}"
    workspace = root / generation_id
    workspace.mkdir(parents=True, exist_ok=False)
    try:
        if ownership_token is not None:
            (workspace / ".entry-owner").write_text(ownership_token, encoding="utf-8")
        candidate = workspace / "candidate.kicad_pcb"
        shutil.copy2(active, candidate)
        # A candidate transform (e.g. copper stripping) mutates the candidate after the
        # copy and before anything reads it, so the candidate hash and the entry baseline
        # both reflect the transformed board. The active board (the caller's original) is
        # never mutated.
        transform_receipt = candidate_transform(candidate) if candidate_transform is not None else None
        design_rules = copy_design_rule_sidecars(active, candidate)
        # Rules an earlier publication wrote and the active project has since lost to a stale
        # KiCad save go back into the candidate, so the next publication writes them again.
        published_rules = published_rules_status(active)
        published_rules["restored"] = restore_reverted_rules(candidate.with_suffix(".kicad_pro"),
                                                             published_rules)
        if seed_candidate is not None:
            shutil.copy2(seed_candidate, candidate)
            for suffix in DESIGN_RULE_SIDECARS:
                if seed_candidate.with_suffix(suffix).is_file():
                    copy_design_rule_sidecar(seed_candidate.with_suffix(suffix),
                                             candidate.with_suffix(suffix))
        # The project's library tables, with ${KIPRJMOD} pinned to the active project, so DRC on the
        # candidate (and on the entry baseline beside it) resolves the same footprint libraries.
        library_tables = rebase_project_library_tables(active.parent, workspace)
        # Preserve an immutable copy of the entry board so the first DRC-running apply
        # can report a baseline delta (introduced vs pre-existing) without DRC'ing the
        # active board a second time.  The baseline is recorded lazily on the first
        # apply to keep workspace creation free of an expensive KiCad DRC round-trip.
        entry = workspace / "entry.kicad_pcb"
        copy_entry_board(active, entry)
        graph = read_pcb_graph(candidate)
        write_json_atomic(workspace / "pcb_graph.json", graph)
        active_hash = file_sha256(active)
        candidate_hash = file_sha256(candidate)
        entry_hash = file_sha256(entry)
        binding: dict[str, Any] = {
            "schema_version": "pcb_workspace_input_binding.v1",
            "scope_type": scope_type,
            "entry_board": {"path": "entry.kicad_pcb", "sha256": entry_hash},
            "template_status": "bound" if template.is_file() else "missing",
            "semantic_status": "missing",
        }
        if template.is_file():
            binding["template_manifest"] = _workspace_input_ref(workspace, template, role="template_manifest")
        binding["closure_status"] = "partial" if template.is_file() else "unbound"
        binding["binding_sha256"] = workspace_binding_digest(binding)
        manifest = {
            "schema_version": MANIFEST_SCHEMA,
            "generation_id": generation_id,
            "milestone": "m0",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "active_board": {"path": str(active), "sha256": active_hash},
            "candidate_board": {"path": "candidate.kicad_pcb", "sha256": candidate_hash},
            "entry_board": {"path": "entry.kicad_pcb", "sha256": entry_hash},
            "workspace_binding": binding,
            "pcb_graph": {"path": "pcb_graph.json", "source_board_sha256": candidate_hash},
            "design_rules": design_rules,
            "published_project_rules": published_rules,
            "predecessor": predecessor(active, active_hash),
            "library_tables": library_tables,
            "state": "candidate_ready",
            "patches": [],
        }
        manifest = _persist_board_routing_constraints(workspace, manifest, graph)
        if transform_receipt is not None:
            manifest["transform"] = {"kind": "strip_board",
                                     "receipt": transform_receipt}
        write_json_atomic(workspace / "workspace.json", manifest)
        _, _, manifest = persist_pcb_generation_input(workspace, manifest)
        return {"success": True, "workspace": str(workspace), "manifest": manifest}
    except BaseException:
        shutil.rmtree(workspace, ignore_errors=True)
        raise


#: Inputs a seeded entry binds anew; any other stale input of the seed refuses it.
_SEED_REBOUND_ISSUES = ("workspace_binding:", "semantic_handoff", "final_object_binding_receipt",
                        "sch_review", "schematic", "semantic_placement:",
                        "placement_constraints")


def inspect_seed_workspace(seed: Path, active_board: Path) -> dict[str, Any]:
    """Whether an in-progress workspace may seed a new semantic entry, and its provenance.

    The seed must belong to the same active board, be a board-scope workspace entered with a
    semantic closure, hold its candidate exactly as recorded, and be fresh against the active
    board and the project design rules.  Its semantic inputs (handoff, binding receipt, review,
    schematic, placement constraints) may be stale: those are what the new entry binds again.
    """
    root = seed.expanduser().resolve()
    manifest_path = root / "workspace.json"

    def refused(reason: str, **detail: Any) -> dict[str, Any]:
        return {"ok": False, "reason": reason, "workspace": str(root), **detail}

    if not manifest_path.is_file():
        return refused("seed_not_a_workspace")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if Path(str((manifest.get("active_board") or {}).get("path"))).resolve() != active_board.resolve():
        return refused("seed_active_board_differs",
                       seed_active_board=(manifest.get("active_board") or {}).get("path"))
    if (manifest.get("workspace_binding") or {}).get("scope_type") != "board":
        return refused("seed_scope_not_board")
    if manifest.get("state") in {"published_to_active", "corrupt"}:
        return refused("seed_state", state=manifest.get("state"))
    closure_ref = manifest.get("input_closure") or {}
    closure_path = root / str(closure_ref.get("path") or "input_closure.json")
    if not closure_ref.get("sha256") or not closure_path.is_file() \
            or file_sha256(closure_path) != closure_ref["sha256"]:
        return refused("seed_has_no_semantic_closure")
    sync = manifest.get("schematic_sync") or {}
    if (sync.get("path") != SYNC_FILE or not (root / SYNC_FILE).is_file()
            or file_sha256(root / SYNC_FILE) != sync.get("sha256")):
        return refused("seed_has_no_valid_schematic_sync")
    candidate = root / manifest["candidate_board"]["path"]
    candidate_sha256 = file_sha256(candidate) if candidate.is_file() else None
    if candidate_sha256 != manifest["candidate_board"]["sha256"]:
        return refused("seed_candidate_changed_outside_a_transaction")
    active = active_board_status(root, manifest)
    if not active["fresh"]:
        return refused("seed_active_board_stale", difference=active.get("difference"))
    blocking = [issue for issue in workspace_input_issues(root, manifest)
                if not issue.startswith(_SEED_REBOUND_ISSUES)]
    if blocking:
        return refused("seed_inputs_stale", issues=blocking)
    closure = json.loads(closure_path.read_text(encoding="utf-8"))
    patches = manifest.get("patches") or []
    last = patches[-1] if patches and isinstance(patches[-1], dict) else {}
    return {"ok": True, "workspace": str(root), "candidate": candidate,
            "schematic_sha256": closure_ref.get("schematic_sha256"),
            "electrical_fingerprint": (closure.get("semantic_analysis_handoff") or {}).get(
                "electrical_fingerprint"),
            "receipt": {"generation_id": manifest.get("generation_id"), "workspace": str(root),
                        "workspace_json_sha256": file_sha256(manifest_path),
                        "candidate_sha256": candidate_sha256,
                        "input_closure_sha256": closure_ref["sha256"],
                        "semantic_handoff_sha256": closure_ref.get("semantic_handoff_sha256"),
                        "patch_count": len(patches), "last_patch_id": last.get("patch_id")}}


def _seed_circuit_match(seed: dict[str, Any], semantic: dict[str, Any]) -> str | None:
    """How the new handoff is shown to describe the seed's circuit, or None when it is not."""
    if seed["schematic_sha256"] and seed["schematic_sha256"] == semantic.get("schematic_sha256"):
        return "schematic_sha256"
    if seed["electrical_fingerprint"] and \
            seed["electrical_fingerprint"] == semantic.get("electrical_fingerprint"):
        return "electrical_fingerprint"
    return None


def _reset_flags(reset: Any) -> tuple[bool, bool]:
    if (not isinstance(reset, dict) or set(reset) != {"copper", "outline"}
            or not all(isinstance(value, bool) for value in reset.values())):
        raise ValueError('reset must be {"copper": bool, "outline": bool}')
    if not (reset["copper"] or reset["outline"]):
        raise ValueError("reset must clear the copper, the outline or both")
    return reset["copper"], reset["outline"]


@contextmanager
def _reset_preview(active: Path, copper: bool, outline: bool
                   ) -> Iterator[tuple[Path, dict[str, Any]]]:
    """The active board as a reset entry starts from, with the strip receipt.

    It sits beside the active board with copies of its rule sidecars, so the board-outline
    decision and the project rules resolve for it exactly as they do for the active board, and
    only the stripped geometry differs when the entry judges readiness on it.
    """
    fd, name = tempfile.mkstemp(prefix=f".{active.name}.reset-", suffix=".kicad_pcb",
                                dir=active.parent)
    os.close(fd)
    preview = Path(name)
    try:
        shutil.copy2(active, preview)
        receipt = strip_board_copper(preview, strip_copper=copper, strip_outline=outline)
        copy_design_rule_sidecars(active, preview)
        yield preview, receipt
    finally:
        preview.unlink(missing_ok=True)
        for suffix in DESIGN_RULE_SIDECARS:
            preview.with_suffix(suffix).unlink(missing_ok=True)


def create_workspace_from_manual_update(active_board: Path, schematic: Path, workspace_root: Path,
                                        generation_id: str | None = None,
                                        semantic_analysis_handoff: Path | None = None,
                                        sch_review: Path | None = None,
                                        final_object_binding_receipt: Path | None = None,
                                        template_manifest: Path | None = None,
                                        sch_review_gate_override: Path | None = None,
                                        update_receipt: dict[str, Any] | None = None,
                                        ownership_token: str | None = None,
                                        seed_workspace: Path | None = None,
                                        reset: dict[str, bool] | None = None) -> dict[str, Any]:
    """The semantic board-scope entry; ``reset`` restarts it from the active board stripped.

    ``reset`` clears the candidate's copper, Edge.Cuts outline or both, as
    ``create_pcb_workspace_from_board`` does, and readiness is judged on that stripped board
    (an outline it no longer has cannot close the outline blocker).  The schematic
    correspondence is still checked on the active board.  A seed already is an in-progress
    candidate, so stripping it would only restart from the active board: the two are refused
    together.
    """
    arguments = (active_board, schematic, workspace_root, generation_id, semantic_analysis_handoff,
                 sch_review, final_object_binding_receipt, template_manifest,
                 sch_review_gate_override, update_receipt, ownership_token)
    if reset is None:
        return _manual_update_entry(*arguments, seed_workspace=seed_workspace)
    if seed_workspace is not None:
        return {"success": False, "state": "blocked", "stage": "reset",
                "message": "reset and seed_workspace are exclusive: a reset restarts from the "
                           "active board, a seed continues an in-progress candidate"}
    copper, outline = _reset_flags(reset)
    with _reset_preview(active_board.expanduser().resolve(), copper, outline) as (preview, receipt):
        def transform(candidate: Path) -> dict[str, Any]:
            shutil.copy2(preview, candidate)
            return receipt
        return _manual_update_entry(*arguments, readiness_board=preview,
                                    candidate_transform=transform)


def _manual_update_entry(active_board: Path, schematic: Path, workspace_root: Path,
                         generation_id: str | None, semantic_analysis_handoff: Path | None,
                         sch_review: Path | None, final_object_binding_receipt: Path | None,
                         template_manifest: Path | None, sch_review_gate_override: Path | None,
                         update_receipt: dict[str, Any] | None, ownership_token: str | None, *,
                         seed_workspace: Path | None = None, readiness_board: Path | None = None,
                         candidate_transform: Callable[[Path], dict[str, Any]] | None = None,
                         ) -> dict[str, Any]:
    seed = inspect_seed_workspace(seed_workspace, active_board) if seed_workspace else None
    if seed is not None and not seed["ok"]:
        return {"success": False, "state": "blocked", "stage": "seed_workspace", "seed": seed}
    if sch_review is None:
        return {
            "success": False, "state": "blocked", "stage": "sch_review_required",
            "message": "publish a passing $sch-review bound to this schematic before PCB generation",
        }
    review_gate = inspect_sch_review_gate(schematic, sch_review, sch_review_gate_override)
    if not review_gate["ok"]:
        return {"success": False, "state": "blocked", "stage": "sch_review_gate",
                "sch_review": review_gate}
    if semantic_analysis_handoff is None:
        return {
            "success": False, "state": "blocked", "stage": "semantic_analysis_required",
            "message": "run sch-semantic-analysis and supply its fresh handoff before PCB generation",
        }
    # PCB-only blockers the board itself now closes (outline, pair geometry) do not need a new
    # semantic analysis; ``readiness.resolved_by_board`` records each one and its evidence.
    board = seed["candidate"] if seed is not None else readiness_board or active_board
    semantic = inspect_semantic_analysis_handoff(
        schematic, semantic_analysis_handoff, final_object_binding_receipt, board=board,
    )
    if semantic["state"] in {"blocked", "failed"}:
        return {"success": False, "state": "blocked", "stage": "semantic_analysis_handoff",
                "semantic_analysis": semantic}
    circuit_match = _seed_circuit_match(seed, semantic) if seed is not None else None
    if seed is not None and circuit_match is None:
        # Same circuit, possibly new semantics: anything else is a new design, not a re-entry.
        return {"success": False, "state": "blocked", "stage": "seed_workspace",
                "seed": {**seed, "ok": False, "reason": "seed_circuit_differs",
                         "candidate": str(seed["candidate"])}}
    if not semantic["readiness"]["pcb_ready"]:
        return {
            "success": False,
            "state": "blocked",
            "stage": "pcb_readiness",
            "semantic_analysis": semantic,
            "blocking_reasons": semantic["readiness"]["pcb_blockers"],
        }
    correspondence = inspect_manual_update_correspondence(schematic, active_board)
    if not correspondence["correspondence_ok"]:
        return {"success": False, "state": "blocked", "stage": "input_correspondence",
                "correspondence": correspondence}
    if seed is not None:
        seeded = inspect_manual_update_correspondence(schematic, seed["candidate"])
        if not seeded["correspondence_ok"]:
            return {"success": False, "state": "blocked", "stage": "seed_correspondence",
                    "correspondence": seeded}
    created = create_workspace(
        active_board, workspace_root, generation_id, candidate_transform, scope_type="board",
        template_manifest_path=template_manifest,
        ownership_token=ownership_token,
        seed_candidate=seed["candidate"] if seed is not None else None,
    )
    workspace = Path(created["workspace"])
    coverage = semantic["coverage"]
    resolved_by_board = {entry["item"] for entry in
                         semantic["readiness"].get("resolved_by_board", [])}
    semantic_status = "available" if coverage["status"] == "complete" else "partial"
    base_scopes = ["isolated_workspace", "pcb_graph_inspection"]
    allowed_scopes = list(dict.fromkeys(base_scopes + coverage["covered_scopes"]))
    closure = {
        "schema_version": "pcb_generation_manual_input_closure.v1",
        "entry_kind": "manual_schematic_update",
        "correspondence": correspondence,
        "semantic_analysis_handoff": semantic,
        "semantic_manifest": semantic["artifacts"]["semantic_manifest"],
        "semantic_status": semantic_status,
        "reconstructable_from_files": ["components", "footprints", "pin_pad_mapping", "nets",
                                        "board_geometry", "existing_copper"],
        "not_reconstructable_from_files": ["functional_block_membership", "decoupling_service",
                                             "constraint_provenance", "mechanical_anchor_intent",
                                             "special_net_classification", "user_confirmations"],
        "allowed_scopes": allowed_scopes,
        "degraded_scopes": coverage["degraded_scopes"],
        "blocked_scopes": coverage["blocked_scopes"],
        "unresolved_semantic_items": [item for item in coverage["unresolved_items"]
                                      if item not in resolved_by_board],
        "resolved_by_board": semantic["readiness"].get("resolved_by_board", []),
    }
    if review_gate.get("override"):
        closure["sch_review_gate_override"] = review_gate["override"]
    if update_receipt:
        closure["entry_kind"] = "native_schematic_update"
        closure["schematic_update_receipt"] = update_receipt
    # Which proof admitted the review: identical bytes, or a presentation-only edit.
    closure["sch_review_equivalence"] = review_gate["equivalence"]
    if seed is not None:
        # Provenance only: nothing reads the seed again, and its patches are never replayed.
        # The candidate carries copper made under other semantics, so pcb-review must run again.
        closure["seed_workspace"] = {**seed["receipt"], "circuit_match": circuit_match,
                                     "pcb_review_required": True}
    write_json_atomic(workspace / "input_closure.json", closure)
    manifest = created["manifest"]
    snapshot = (json.loads((Path(seed["workspace"]) / SYNC_FILE).read_text()) if seed
                else sync_snapshot(schematic))
    bind_sync(workspace, manifest, snapshot)
    if seed is not None:
        manifest["seed_workspace"] = closure["seed_workspace"]
    manifest["input_closure"] = {"path": "input_closure.json",
                                 "schematic_path": correspondence["schematic"]["path"],
                                 "schematic_sha256": correspondence["schematic"]["sha256"],
                                 "board_sha256": correspondence["board"]["sha256"],
                                 "semantic_status": semantic_status,
                                 "semantic_analysis_id": semantic["analysis_id"],
                                 "semantic_handoff_path": semantic["path"],
                                 "semantic_handoff_sha256": semantic["sha256"],
                                 "final_object_binding_receipt_path": (
                                     semantic["final_object_binding_receipt"] or {}).get("path"),
                                 "final_object_binding_receipt_sha256": (
                                     semantic["final_object_binding_receipt"] or {}).get("sha256"),
                                 "sch_review_id": review_gate["review_id"],
                                 "sch_review_path": review_gate["path"],
                                 "sch_review_sha256": review_gate["sha256"]}
    if review_gate.get("override"):
        override = review_gate["override"]
        manifest["input_closure"]["sch_review_gate_override_path"] = override["path"]
        manifest["input_closure"]["sch_review_gate_override_sha256"] = override["sha256"]
    write_json_atomic(workspace / "workspace.json", manifest)
    manifest["input_closure"]["sha256"] = file_sha256(workspace / "input_closure.json")
    manifest.setdefault("workspace_binding", {})["semantic_handoff"] = _workspace_input_ref(
        workspace, Path(semantic_analysis_handoff), role="semantic_handoff")
    manifest["workspace_binding"]["semantic_status"] = "bound"
    if update_receipt:
        manifest["workspace_binding"]["schematic_update_receipt"] = update_receipt
    manifest["workspace_binding"]["closure_status"] = (
        "complete" if manifest["workspace_binding"].get("template_status") == "bound" else "partial")
    manifest["workspace_binding"]["binding_sha256"] = workspace_binding_digest(
        manifest["workspace_binding"])
    return compile_entry_placement_constraints(workspace, manifest, closure)


def create_preboard_workspace_from_semantic_input(
    active_board: Path, schematic: Path, workspace_root: Path,
    generation_id: str | None = None,
    semantic_analysis_handoff: Path | None = None,
    final_object_binding_receipt: Path | None = None,
    require_confirmation_state: bool = True,
    template_manifest: Path | None = None,
    update_receipt: dict[str, Any] | None = None,
    review_gate: dict[str, Any] | None = None,
    ownership_token: str | None = None,
) -> dict[str, Any]:
    """Create a semantic-bound workspace for relative placement before board framing.

    This is intentionally narrower than ``create_workspace_from_manual_update``: it requires a
    fresh semantic handoff and exact schematic/PCB correspondence, but it does not claim the
    schematic has passed the full sch-review-to-release gate.  The resulting closure only grants
    the pre-board placement scopes; board containment, edge access, routing and publication still
    require their normal later gates.

    ``require_confirmation_state`` defaults to ``True`` (fail closed, as before).  Pass ``False``
    for an imported board with no generation pipeline: the handoff then binds without a
    ``confirmation_state_sha256`` and the closure records ``confirmation_state.status == "absent"``
    so no reader mistakes the imported handoff for a user-confirmed one.
    """
    if semantic_analysis_handoff is None:
        return {
            "success": False, "state": "blocked", "stage": "semantic_analysis_required",
            "message": "supply a fresh semantic-analysis handoff for pre-board placement",
        }
    semantic = inspect_semantic_analysis_handoff(
        schematic, semantic_analysis_handoff, final_object_binding_receipt,
        require_confirmation_state=require_confirmation_state,
    )
    if semantic["state"] not in {"ready", "partial"}:
        return {"success": False, "state": "blocked", "stage": "semantic_analysis_handoff",
                "semantic_analysis": semantic,
                "message": "pre-board placement requires a ready or partial semantic handoff"}
    correspondence = inspect_manual_update_correspondence(schematic, active_board)
    if not correspondence["correspondence_ok"]:
        return {"success": False, "state": "blocked", "stage": "input_correspondence",
                "correspondence": correspondence}

    created = create_workspace(
        active_board, workspace_root, generation_id, scope_type="preboard",
        template_manifest_path=template_manifest,
        ownership_token=ownership_token,
    )
    workspace = Path(created["workspace"])
    coverage = semantic["coverage"]
    semantic_status = "available" if coverage["status"] == "complete" else "partial"
    closure = {
        "schema_version": "pcb_generation_preboard_input_closure.v1",
        "entry_kind": "preboard_relative_placement",
        "correspondence": correspondence,
        "semantic_analysis_handoff": semantic,
        "semantic_manifest": semantic["artifacts"]["semantic_manifest"],
        "semantic_status": semantic_status,
        "reconstructable_from_files": ["components", "footprints", "pin_pad_mapping", "nets",
                                        "board_geometry", "existing_copper"],
        "not_reconstructable_from_files": ["functional_block_membership", "decoupling_service",
                                             "constraint_provenance", "mechanical_anchor_intent",
                                             "special_net_classification", "user_confirmations"],
        # Scope-consistency note (P5, record-only): the routing template manifest
        # declares ``pcb.preboard_routing`` as an allowed scope, but a pre-board
        # workspace only grants placement scopes (``pcb.preboard_global_layout``,
        # ``pcb.preboard_relative_displacement``).  Routing a pre-board workspace
        # would run without an Edge.Cuts outline and without a DRC baseline, so the
        # grant list intentionally stops at placement; the manifest's extra scope is
        # documented here rather than silently granted.
        "allowed_scopes": [
            "isolated_workspace", "pcb_graph_inspection", "pcb.preboard_global_layout",
            "pcb.preboard_relative_displacement",
        ],
        "degraded_scopes": coverage["degraded_scopes"],
        "blocked_scopes": coverage["blocked_scopes"],
        "unresolved_semantic_items": coverage["unresolved_items"],
    }
    if update_receipt:
        closure["entry_kind"] = "native_schematic_update"
        closure["schematic_update_receipt"] = update_receipt
        closure["sch_review_equivalence"] = review_gate["equivalence"]
    write_json_atomic(workspace / "input_closure.json", closure)
    manifest = created["manifest"]
    bind_sync(workspace, manifest, sync_snapshot(schematic))
    manifest["input_closure"] = {
        "path": "input_closure.json",
        "schematic_path": correspondence["schematic"]["path"],
        "schematic_sha256": correspondence["schematic"]["sha256"],
        "board_sha256": correspondence["board"]["sha256"],
        "semantic_status": semantic_status,
        "semantic_analysis_id": semantic["analysis_id"],
        "semantic_handoff_path": semantic["path"],
        "semantic_handoff_sha256": semantic["sha256"],
        "final_object_binding_receipt_path": (
            semantic["final_object_binding_receipt"] or {}).get("path"),
        "final_object_binding_receipt_sha256": (
            semantic["final_object_binding_receipt"] or {}).get("sha256"),
    }
    if update_receipt:
        manifest["input_closure"]["sch_review_path"] = review_gate["path"]
        manifest["input_closure"]["sch_review_sha256"] = review_gate["sha256"]
    write_json_atomic(workspace / "workspace.json", manifest)
    manifest["input_closure"]["sha256"] = file_sha256(workspace / "input_closure.json")
    manifest.setdefault("workspace_binding", {})["semantic_handoff"] = _workspace_input_ref(
        workspace, Path(semantic_analysis_handoff), role="semantic_handoff")
    manifest["workspace_binding"]["semantic_status"] = "bound"
    if update_receipt:
        manifest["workspace_binding"]["schematic_update_receipt"] = update_receipt
    manifest["workspace_binding"]["closure_status"] = (
        "complete" if manifest["workspace_binding"].get("template_status") == "bound" else "partial")
    manifest["workspace_binding"]["binding_sha256"] = workspace_binding_digest(
        manifest["workspace_binding"])

    return compile_entry_placement_constraints(workspace, manifest, closure)


def compile_entry_placement_constraints(workspace: Path, manifest: dict[str, Any],
                                         closure: dict[str, Any]) -> dict[str, Any]:
    """Compile and persist the semantic placement constraints once, at workspace entry.

    A workspace must not look semantic-bound while carrying an empty or diagnostically invalid
    placement artifact.  Every placement planner re-compiles it against the current board and
    fails closed on any critical diagnostic, so the one diagnostic entry tolerates is a
    ``nearest`` connector edge on a board that has no outline yet: the outline is drawn after
    entry.
    """
    graph = read_pcb_graph(workspace / manifest["candidate_board"]["path"])
    resolved = _resolve_workspace_placement_constraints(workspace, manifest, graph, None)
    manifest = _persist_workspace_placement_constraints(workspace, manifest, resolved)
    if resolved["semantic_required"] and not resolved["constraints"]:
        return {"success": False, "state": "blocked", "stage": "placement_constraints",
                "reason": "placement_constraints_missing", "workspace": str(workspace),
                "manifest": manifest, "input_closure": closure,
                "placement_constraints": resolved}
    has_outline = bool((graph.get("board") or {}).get("outline_bbox"))
    blocking = [item for item in resolved["critical_diagnostics"]
                if has_outline or not isinstance(item, dict)
                or item.get("reason") != "connector_edge_unresolved"]
    if resolved["semantic_required"] and blocking:
        return {"success": False, "state": "blocked", "stage": "placement_constraints",
                "reason": "placement_constraints_diagnostic", "workspace": str(workspace),
                "manifest": manifest, "input_closure": closure,
                "placement_constraints": resolved}
    _, _, manifest = persist_pcb_generation_input(
        workspace, manifest, constraints=resolved,
        semantic_documents=_workspace_semantic_documents(workspace, manifest)[0],
    )
    return {"success": True, "state": "candidate_ready", "workspace": str(workspace),
            "manifest": manifest, "input_closure": closure,
            "placement_constraints": resolved}


