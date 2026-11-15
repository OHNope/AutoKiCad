from __future__ import annotations

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .pcb_board import read_pcb_graph
from .pcb_generation_input import persist_pcb_generation_input
from .pcb_publication_ledger import predecessor, published_rules_status, restore_reverted_rules
from ..core.library_tables import rebase_project_library_tables
from ..core.fileio import load_project_document, write_json_atomic
from ..core.hash_utils import canonical_json_bytes, file_sha256
from .pcb_board_constraints import _persist_board_routing_constraints
from .pcb_semantic_inputs import _persist_workspace_placement_constraints, _resolve_workspace_placement_constraints, _workspace_semantic_documents, inspect_manual_update_correspondence, inspect_semantic_analysis_handoff
from .pcb_sch_review_gate import inspect_sch_review_gate
from .pcb_design_rules import default_netclass_of, read_netclasses
from .pcb_workspace_manifest import MANIFEST_SCHEMA
from .pcb_workspace_tx import DESIGN_RULE_SIDECARS, workspace_binding_digest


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
    # The router's reader, so layout and routing agree on the project clearance (a zero or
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
                     semantic_handoff_path: Path | None = None,
                     require_template_closure: bool = False,
                     ownership_token: str | None = None) -> dict[str, Any]:
    active = active_board.expanduser().resolve()
    root = workspace_root.expanduser().resolve()
    if not active.is_file() or active.suffix != ".kicad_pcb":
        raise ValueError("active_board must be an existing .kicad_pcb")
    if scope_type not in {"board", "preboard"}:
        raise ValueError("scope_type must be board or preboard")
    template = (template_manifest_path.expanduser().resolve()
                if template_manifest_path is not None else active.parent / "template-manifest.json")
    semantic = semantic_handoff_path.expanduser().resolve() if semantic_handoff_path is not None else None
    if template_manifest_path is not None and not template.is_file():
        raise ValueError("template manifest is missing")
    if semantic is not None and not semantic.is_file():
        raise ValueError("semantic handoff is missing")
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
    if require_template_closure and (not template.is_file() or semantic is None):
        raise ValueError("template manifest and semantic handoff are required for a closed PCB workspace")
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
            "semantic_status": "bound" if semantic is not None else "missing",
        }
        if template.is_file():
            binding["template_manifest"] = _workspace_input_ref(workspace, template, role="template_manifest")
        if semantic is not None:
            binding["semantic_handoff"] = _workspace_input_ref(workspace, semantic, role="semantic_handoff")
        binding["closure_status"] = "complete" if template.is_file() and semantic is not None else (
            "partial" if template.is_file() or semantic is not None else "unbound")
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


def create_workspace_from_manual_update(active_board: Path, schematic: Path, workspace_root: Path,
                                        generation_id: str | None = None,
                                        semantic_analysis_handoff: Path | None = None,
                                        sch_review: Path | None = None,
                                        final_object_binding_receipt: Path | None = None,
                                        template_manifest: Path | None = None,
                                        sch_review_gate_override: Path | None = None,
                                        update_receipt: dict[str, Any] | None = None,
                                        ownership_token: str | None = None) -> dict[str, Any]:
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
    semantic = inspect_semantic_analysis_handoff(
        schematic, semantic_analysis_handoff, final_object_binding_receipt, board=active_board,
    )
    if semantic["state"] in {"blocked", "failed"}:
        return {"success": False, "state": "blocked", "stage": "semantic_analysis_handoff",
                "semantic_analysis": semantic}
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
    created = create_workspace(
        active_board, workspace_root, generation_id, scope_type="board",
        template_manifest_path=template_manifest,
        semantic_handoff_path=semantic_analysis_handoff,
        ownership_token=ownership_token,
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
    write_json_atomic(workspace / "input_closure.json", closure)
    manifest = created["manifest"]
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
        semantic_handoff_path=semantic_analysis_handoff,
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


