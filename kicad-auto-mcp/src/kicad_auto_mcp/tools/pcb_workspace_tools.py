"""PCB MCP tools for the workspace tools workflow slice."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from ..pcb.connector_access import enforce_workspace_connector_anchors
from ..runtime.mcp_runtime import mcp
from ..core.operation_control import cancel_operation
from ..pcb.pcb_board import read_pcb_graph, strip_board_copper
from ..pcb.pcb_artifacts import artifact_ref
from ..pcb.pcb_contracts import (BoardOutlineSource, PcbPatchOperation, PcbWorkspacePatchOperation,
                                 dump_pcb_operations)
from ..pcb.pcb_generation import (
    create_preboard_workspace_from_semantic_input, create_workspace,
    create_workspace_from_manual_update, resolve_layout_clearance,
)
from ..pcb.pcb_workspace_manifest import workspace_of
from ..pcb.pcb_workspace_tx import apply_pcb_operations, apply_workspace_patch
from ..pcb.pcb_sch_review_gate import create_sch_review_gate_override
from ..pcb.pcb_layout import plan_pcb_layout
from ..pcb.pcb_workspace_layout import layout_workspace
from ..pcb.pcb_workspace_rebase import rebase_workspace
from ..pcb.pcb_workspace_operations import (
    create_workspace_gnd_zone, create_workspace_zones, draw_workspace_board_outline,
)
from ..pcb.pcb_lifecycle import (
    checkpoint_workspace, confirm_active_publication, inspect_workspace,
    publish_candidate_to_active, publish_generation_bundle, resume_workspace,
)
from ..pcb.pcb_object_refs import target_needs_alias_resolution
from ..pcb.pcb_pad_aliases import resolve_pcb_patch_operation_targets
from ..pcb.pcb_postfill import analyze_postfill
from ..pcb.pcb_plan_apply import (apply_via_plan, persist_plan, plan_fanout, plan_stitching,
                                  stitching_summary)
from ..pcb.pcb_route_responses import routing_mutation_response
from ..pcb.pcb_routing_gates import require_fine_vias_settled
from ..pcb.pcb_spatial_diagnostics import shape_postfill_aliases
from ..pcb.pcb_tool_contracts import ClearanceSource
from ..pcb.pcb_tool_params import HighSpeedKeepout, LayoutSearch, StitchPattern, model_arg
from ..pcb.pcb_workspace_helpers import (
    resolve_zone_target, workspace_candidate_board, workspace_entry_receipt,
)
from ..core.project_records import clean_project_records, reset_project_history
from ..pcb.response_profiles import (
    LargeResponseProfile, pcb_workspace_creation_response, persist_json_artifact, postfill_response,
    slim_artifact_ref, validate_large_response_options, with_apply_receipt,
)
from ..runtime.server_core import error_response, resolve_board_path, resolve_schematic_path
from ..pcb.pcb_patch_macros import apply_patch_with_macros
from ..pcb.pcb_track_overlap import plan_collinear_overlap_cleanup


@mcp.tool()
def cancel_pcb_generation_operation(operation_id: str,
                                    workspace_path: str | None = None) -> dict[str, Any]:
    """Request cooperative cancellation of one PCB generation operation."""
    try:
        status = cancel_operation(operation_id, Path(workspace_path) if workspace_path else None)
        return {"success": status.get("status") != "unknown", **status}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def apply_pcb_generation_patch(board_path: str, operations: list[PcbPatchOperation], dry_run: bool = True,
                               active_board_path: str | None = None, run_drc: bool = True,
                               response_profile: LargeResponseProfile = "compact",
                               artifact_backed: bool = True) -> dict[str, Any]:
    """Apply allowlisted M0 PCB operations to an isolated candidate board.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        active = resolve_board_path(active_board_path) if active_board_path else None
        board = resolve_board_path(board_path)
        dumped = dump_pcb_operations(operations)
        if any(target_needs_alias_resolution(item) for item in dumped):
            dumped = resolve_pcb_patch_operation_targets(read_pcb_graph(board), dumped)
        result = apply_pcb_operations(board, dumped, dry_run, active, run_drc)
        return routing_mutation_response(board_path, result, response_profile, artifact_backed,
                                     kind="pcb-generation-patch")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_initial_layout(board_path: str,
                            board_outline_source: BoardOutlineSource | None = None,
                            preboard: bool = False, clearance_mm: float | None = None,
                            clearance_source: ClearanceSource | None = None,
                            placement_constraints: list[dict[str, Any]] | None = None,
                            constraints_artifact_ref: dict[str, Any] | str | None = None,
                            search: LayoutSearch | None = None,
                            operation_id: str | None = None,
                            max_runtime_ms: float | None = None,
                            response_profile: LargeResponseProfile = "compact",
                            artifact_backed: bool = True) -> dict[str, Any]:
    """Plan placement; on a workspace candidate the plan is bound there for ``layout_pcb_workspace``.

    A board-aware plan needs ``board_outline_source`` naming the authoritative outline;
    ``preboard=true`` must omit it.  ``clearance_mm`` null resolves from the project Default
    netclass (``clearance_source`` = ``project_netclass`` or ``kicad_default``).  On a workspace
    candidate the workspace's bound semantic constraints apply (or ``constraints_artifact_ref``),
    the immutable ``pcb_layout_plan.v1`` is returned as ``plan_id``, and ``operation_id``/
    ``max_runtime_ms`` make the run cancellable.  Any other board gets a preview-only plan.
    """
    try:
        validate_large_response_options(response_profile, artifact_backed)
        search = model_arg(LayoutSearch, search)
        board = resolve_board_path(board_path)
        workspace = workspace_of(board)
        if workspace is not None:
            root = workspace[0]
            result = layout_workspace(
                root, clearance_mm, search.grid_mm, search.seed, search.force_iterations,
                search.anneal_iterations, dry_run=True, run_drc=False,
                placement_constraints=placement_constraints,
                board_outline_source=board_outline_source, preboard=preboard,
                clearance_source=clearance_source, operation_id=operation_id,
                max_runtime_ms=max_runtime_ms, constraints_artifact_ref=constraints_artifact_ref)
            return routing_mutation_response(root, result, response_profile, artifact_backed,
                                              kind="pcb-layout-plan")
        if operation_id is not None or max_runtime_ms is not None \
                or constraints_artifact_ref is not None:
            raise ValueError("operation_id, max_runtime_ms and constraints_artifact_ref need a "
                             "workspace candidate board")
        if preboard and board_outline_source is not None:
            return {"success": False, "status": "needs_user",
                    "reason": "preboard_outline_source_forbidden",
                    "message": "pre-board layout must omit board_outline_source"}
        if not preboard and board_outline_source is None:
            return {"success": False, "status": "needs_user",
                    "reason": "board_outline_source_missing",
                    "message": "board_outline_source must explicitly identify the authoritative source"}
        clearance, source = resolve_layout_clearance(board.parent, clearance_mm, clearance_source)
        result = plan_pcb_layout(board, clearance, search.grid_mm, search.seed,
                                 search.force_iterations, search.anneal_iterations,
                                 placement_constraints, board_outline_source, preboard,
                                 clearance_source=source)
        if result.get("success") and artifact_backed:
            candidate = result.get("candidate")
            algorithm = candidate.get("algorithm") if isinstance(candidate, dict) else None
            parameters = algorithm.get("parameters") if isinstance(algorithm, dict) else None
            constraints = parameters.get("placement_constraints") if isinstance(parameters, dict) else None
            if isinstance(constraints, list):
                result["constraints_artifact_ref"] = persist_json_artifact(
                    board.parent, "placement-constraints",
                    {"schema_version": "placement_constraints.v1", "constraints": constraints},
                )
        if not result.get("success") or response_profile == "full":
            return {**result, "response_profile": response_profile,
                    "artifact_backed": artifact_backed}
        return routing_mutation_response(board_path, result, response_profile, artifact_backed,
                                          kind="pcb-layout-plan")
    except Exception as exc:
        if "board outline" in str(exc) or "board_outline_source" in str(exc):
            return {"success": False, "status": "needs_user",
                    "reason": "board_outline_source_missing", "message": str(exc)}
        return error_response(exc)

@mcp.tool()
def create_pcb_generation_workspace(active_board_path: str, workspace_root: str,
                                    generation_id: str | None = None,
                                    response_profile: LargeResponseProfile = "compact",
                                    scope_type: Literal["board", "preboard"] = "board",
                                    template_manifest_path: str | None = None,
                                    semantic_handoff_path: str | None = None,
                                    require_template_closure: bool = False) -> dict[str, Any]:
    """Create an isolated M0 candidate workspace bound to the active board hash.

    The compact profile returns the workspace path, the board hashes and the
    artifact refs; the full manifest stays on disk in ``workspace.json``.
    """
    try:
        validate_large_response_options(response_profile, True)
        result = create_workspace(
            resolve_board_path(active_board_path), Path(workspace_root), generation_id,
            scope_type=scope_type,
            template_manifest_path=(Path(template_manifest_path)
                                    if template_manifest_path else None),
            semantic_handoff_path=(Path(semantic_handoff_path)
                                   if semantic_handoff_path else None),
            require_template_closure=require_template_closure,
        )
        return workspace_entry_receipt(result, response_profile)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def create_pcb_workspace_from_board(
    board_path: str, workspace_root: str, generation_id: str | None = None,
    strip_copper: bool = True, strip_outline: bool = False,
    template_manifest_path: str | None = None,
    semantic_handoff_path: str | None = None,
    require_template_closure: bool = False,
    response_profile: LargeResponseProfile = "compact",
) -> dict[str, Any]:
    """Copy a placed board into a board-scope workspace, stripping copper by default.

    The bulk counterpart to hand-driving 1000+ UUID-keyed ``remove_track``/``remove_via``
    operations: this copies ``board_path`` into the workspace and removes **all** copper
    (tracks, arcs, vias, zones) and, when ``strip_outline``, every Edge.Cuts primitive, so
    the candidate is a placed-but-unrouted board ready for a routing pass.  Footprints,
    keepouts and the netlist are untouched -- the board keeps its nets, it just has no copper.
    The original board is never mutated; the DRC baseline records the stripped candidate.

    The compact profile returns the workspace path, the board hashes and the strip receipt;
    the full manifest stays on disk in ``workspace.json``.
    """
    try:
        validate_large_response_options(response_profile, True)
        board = resolve_board_path(board_path)
        result = create_workspace(
            board, Path(workspace_root), generation_id,
            candidate_transform=lambda candidate: strip_board_copper(
                candidate, strip_copper=strip_copper, strip_outline=strip_outline),
            scope_type="board",
            template_manifest_path=(Path(template_manifest_path)
                                    if template_manifest_path else None),
            semantic_handoff_path=(Path(semantic_handoff_path)
                                   if semantic_handoff_path else None),
            require_template_closure=require_template_closure,
        )
        return workspace_entry_receipt(result, response_profile)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def create_pcb_generation_workspace_from_manual_update(
    active_board_path: str, schematic_path: str, workspace_root: str,
    generation_id: str | None = None,
    semantic_analysis_handoff_path: str | None = None,
    sch_review_path: str | None = None,
    sch_review_gate_override_path: str | None = None,
    final_object_binding_receipt_path: str | None = None,
    template_manifest_path: str | None = None,
    response_profile: LargeResponseProfile = "compact",
) -> dict[str, Any]:
    """Bind a fresh sch review, semantic handoff and manually updated PCB into a workspace.

    A failed review is accepted only with a hash-bound override from
    ``confirm_sch_review_gate_override`` (semantic design-intent gap only).

    The compact profile returns the workspace path, the board hashes, the input
    closure summary and the artifact refs; the full manifest stays on disk in
    ``workspace.json``.
    """
    try:
        validate_large_response_options(response_profile, True)
        semantic_handoff = (Path(semantic_analysis_handoff_path)
                            if semantic_analysis_handoff_path else None)
        review = Path(sch_review_path) if sch_review_path else None
        binding = (Path(final_object_binding_receipt_path)
                   if final_object_binding_receipt_path else None)
        result = create_workspace_from_manual_update(
            resolve_board_path(active_board_path), resolve_schematic_path(schematic_path), Path(workspace_root),
            generation_id, semantic_handoff, review,
            final_object_binding_receipt=binding,
            template_manifest=(Path(template_manifest_path)
                               if template_manifest_path else None),
            sch_review_gate_override=(Path(sch_review_gate_override_path)
                                      if sch_review_gate_override_path else None),
        )
        return workspace_entry_receipt(result, response_profile)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def confirm_sch_review_gate_override(
    schematic_path: str, sch_review_path: str,
    expected_schematic_sha256: str, expected_sch_review_sha256: str,
    reason: str,
) -> dict[str, Any]:
    """Record the user's explicit permission to enter PCB generation past a semantic review gap.

    Eligible only when every sch_review blocker comes from the semantic.design_intent preflight
    scope: a failed, partial or unknown worker result, or a user decline recorded by
    ``sch-review --stage decline-preflight``. ERC, static, library, grid, netlist and round-trip
    blockers, semantic findings with a verdict, incomplete coverage and open confirmations are
    refused. ``reason`` is the user's instruction, verbatim. A schematic edited since review
    qualifies only when its projection shows no circuit change and the deterministic checks still
    pass. Writes a separate immutable artifact; the sch_review manifest is never rewritten.
    """
    try:
        return create_sch_review_gate_override(
            resolve_schematic_path(schematic_path), Path(sch_review_path).expanduser().resolve(),
            expected_schematic_sha256, expected_sch_review_sha256, reason,
        )
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def create_pcb_generation_preboard_workspace(
    active_board_path: str, schematic_path: str, workspace_root: str,
    generation_id: str | None = None,
    semantic_analysis_handoff_path: str | None = None,
    final_object_binding_receipt_path: str | None = None,
    require_confirmation_state: bool = True,
    template_manifest_path: str | None = None,
    response_profile: LargeResponseProfile = "compact",
) -> dict[str, Any]:
    """Create a semantic-bound isolated workspace for placement before Edge.Cuts exists.

    The compiled placement constraints and the input closure are written into the workspace; the
    compact profile returns their hash-bound references and counts rather than inlining them.
    A blocked entry always returns full detail regardless of profile.

    ``require_confirmation_state`` defaults to ``True`` (fail closed, as before).  Pass ``False``
    for an imported board that has no generation pipeline: the handoff then binds without a
    ``confirmation_state_sha256`` and the closure records ``confirmation_state.status == "absent"``
    so no reader mistakes the imported handoff for a user-confirmed one.
    """
    try:
        handoff = (Path(semantic_analysis_handoff_path)
                   if semantic_analysis_handoff_path else None)
        binding = (Path(final_object_binding_receipt_path)
                   if final_object_binding_receipt_path else None)
        return pcb_workspace_creation_response(
            create_preboard_workspace_from_semantic_input(
                resolve_board_path(active_board_path), resolve_schematic_path(schematic_path), Path(workspace_root),
                generation_id, handoff, binding,
                require_confirmation_state=require_confirmation_state,
                template_manifest=(Path(template_manifest_path)
                                   if template_manifest_path else None),
            ),
            response_profile,
        )
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def inspect_pcb_generation_workspace(workspace_path: str) -> dict[str, Any]:
    """Inspect candidate/active/input freshness and publication state for one PCB workspace."""
    try:
        return inspect_workspace(Path(workspace_path))
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def resume_pcb_generation_workspace(workspace_path: str,
                                    rebase_active_changes: bool = False) -> dict[str, Any]:
    """Resume one fresh PCB generation workspace without changing its board.

    Freshness is by content: a KiCad re-save or a zone refill of the active board, and a
    schematic edit that leaves the circuit (connectivity, net names, part fields) unchanged, keep
    the workspace fresh.  A workspace made stale only by active-board rule edits (fabrication
    profile, stackup, layer roles: ``general``/``layers``/``setup`` and ``.kicad_pro``/
    ``.kicad_dru``) or presentation edits (non-copper graphics, title block, footprint text
    fields) returns ``rebase`` with ``eligible`` and what would merge;
    ``rebase_active_changes=True`` three-way merges them into the candidate (base = the entry
    copy; an item both sides changed differently is a conflict and nothing is written),
    re-takes the entry copy, re-runs DRC (``rebase.drc``) and resumes.  Any other active-board
    change or a changed circuit needs a new workspace.  A rebased candidate needs a new
    pcb-review before publication.

    Returns a compact status receipt; the full manifest stays in ``workspace.json``.
    """
    try:
        root = Path(workspace_path)
        result = resume_workspace(root)
        rebase = None
        if not result.get("success"):
            rebase = rebase_workspace(root, apply=rebase_active_changes)
            if not rebase.get("applied"):
                return {**result, "rebase": rebase}
            result = resume_workspace(root)
        manifest = result.get("manifest") if isinstance(result.get("manifest"), dict) else {}
        return {
            "success": True,
            "status": result.get("status"),
            "workspace": result.get("workspace"),
            "generation_id": manifest.get("generation_id"),
            "state": manifest.get("state"),
            "patch_count": len(manifest.get("patches") or []),
            "checkpoint_count": len(manifest.get("checkpoints") or []),
            "library_tables": [{key: item[key] for key in ("table", "status") if key in item}
                               for item in result.get("library_tables") or []],
            **({"rebase": rebase} if rebase else {}),
        }
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def checkpoint_pcb_generation_workspace(workspace_path: str,
                                        checkpoint_id: str | None = None,
                                        review_vector: dict[str, Any] | None = None,
                                        dry_run: bool = True,
                                        response_profile: LargeResponseProfile = "compact",
                                        artifact_backed: bool = True) -> dict[str, Any]:
    """Create an immutable checkpoint; compact mode returns only its receipt and artifact refs.

    dry_run defaults to true: preview only; check ``applied``.  ``checkpoint_id`` (default
    ``snapshot-<uuid>``) is recorded as ``snapshot_id`` in the receipt and the manifest.
    """
    try:
        validate_large_response_options(response_profile, artifact_backed)
        result = checkpoint_workspace(Path(workspace_path), checkpoint_id, review_vector, dry_run)
        if response_profile == "full":
            return {**result, "response_profile": "full", "artifact_backed": artifact_backed}
        snapshot = result.get("snapshot") if isinstance(result.get("snapshot"), dict) else {}
        board = snapshot.get("board") if isinstance(snapshot.get("board"), dict) else {}
        graph = snapshot.get("pcb_graph") if isinstance(snapshot.get("pcb_graph"), dict) else {}
        # The checkpoint identity is ``snapshot_id``; the board/graph sha256 hashes are
        # backend binding tokens the model never reads, so they stay out of the envelope.
        receipt: dict[str, Any] = {
            "schema_version": "board_checkpoint_receipt.v1",
            "snapshot_id": snapshot.get("snapshot_id"),
            "parent_snapshot_id": snapshot.get("parent_snapshot_id"),
            "review_vector_status": snapshot.get("review_vector_status"),
        }
        compact: dict[str, Any] = {
            "success": bool(result.get("success")), "dry_run": bool(result.get("dry_run")),
            "workspace": result.get("workspace"), "response_profile": response_profile,
            "artifact_backed": artifact_backed, "checkpoint_receipt": receipt,
        }
        with_apply_receipt(compact)
        if artifact_backed:
            root = Path(workspace_path).expanduser().resolve()
            def checkpoint_artifact(raw: dict[str, Any]) -> dict[str, Any]:
                raw_path = raw.get("path")
                if isinstance(raw_path, str):
                    candidate = (root / raw_path).resolve()
                    if candidate.is_file():
                        return artifact_ref(
                            root, candidate,
                            artifact_id=f"artifact:{candidate.relative_to(root).as_posix()}",
                            schema_version=raw.get("schema_version"),
                        )
                    relative = Path(raw_path).as_posix()
                    return {**raw, "artifact_id": f"artifact:{relative}",
                            "workspace_relative_path": relative}
                return raw
            compact["artifacts"] = {
                "snapshot": slim_artifact_ref(checkpoint_artifact(board)),
                "graph": slim_artifact_ref(checkpoint_artifact(graph)),
            }
            if not dry_run:
                compact["artifacts"]["response"] = slim_artifact_ref(persist_json_artifact(
                    Path(workspace_path), "checkpoint-response", result,
                ))
        return compact
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def publish_pcb_generation_bundle(workspace_path: str, review_manifest_path: str,
                                  expected_candidate_sha256: str | None = None,
                                  dry_run: bool = True) -> dict[str, Any]:
    """Publish an immutable PCB generation bundle bound to a review manifest and candidate hash.

    dry_run defaults to true: preview only; check ``applied``.

    ``expected_candidate_sha256`` is optional: when omitted the server re-hashes the
    candidate against the workspace manifest itself, so the model never has to relay a
    hash.  Returns the publication receipt; the full manifest and the bundle artifact
    stay on disk under ``published/<id>/``.
    """
    try:
        result = publish_generation_bundle(Path(workspace_path), Path(review_manifest_path),
                                           expected_candidate_sha256, dry_run)
        if not result.get("success"):
            return result
        publication = result.get("publication") if isinstance(result.get("publication"), dict) else {}
        bundle = result.get("bundle") if isinstance(result.get("bundle"), dict) else {}
        gate = bundle.get("gate_result") if isinstance(bundle.get("gate_result"), dict) else {}
        receipt: dict[str, Any] = {
            "success": True, "dry_run": bool(result.get("dry_run")),
            "publication": {key: publication.get(key) for key in (
                "publication_id", "release_ready", "review_status")},
        }
        if bundle:
            receipt["bundle_receipt"] = {
                "schema_version": bundle.get("schema_version"),
                "generation_id": bundle.get("generation_id"),
                "milestone": bundle.get("milestone"),
                "publication_state": bundle.get("publication_state"),
                "gate_result": {key: gate.get(key) for key in
                                ("status", "release_ready", "reasons")},
            }
        return with_apply_receipt(receipt)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def confirm_pcb_active_publication(workspace_path: str, review_manifest_path: str, reason: str,
                                   include_project_rules: bool = False) -> dict[str, Any]:
    """Record the user's explicit approval of one active-board publication.

    Call only after the user approved the ``publish_pcb_candidate_to_active`` dry run in chat;
    ``reason`` records that decision.  The confirmation is stored under
    ``<project>/.kicad-auto/confirmations/pcb-active-publications/`` bound to this workspace,
    candidate, review manifest, current active board and ``include_project_rules``.  Pass the
    returned ``confirmation_id`` to the real publication; it is accepted once.
    """
    try:
        return confirm_active_publication(Path(workspace_path), Path(review_manifest_path),
                                          reason, include_project_rules)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def publish_pcb_candidate_to_active(workspace_path: str, review_manifest_path: str,
                                    confirmation_id: str | None = None,
                                    expected_candidate_sha256: str | None = None,
                                    expected_active_sha256: str | None = None,
                                    include_project_rules: bool = False,
                                    dry_run: bool = True,
                                    response_profile: LargeResponseProfile = "compact",
                                    artifact_backed: bool = True) -> dict[str, Any]:
    """Explicitly publish a release-approved candidate to active PCB with backup and audit.

    dry_run defaults to true: preview only; check ``applied``.  The dry run needs no
    confirmation; a real publication needs ``confirmation_id`` from
    ``confirm_pcb_active_publication`` for the same workspace, candidate, review, active board
    and ``include_project_rules`` (``publication_confirmation_invalid`` otherwise: unknown,
    used, or bound to something else).

    The ``expected_*_sha256`` tokens are optional: when omitted the server re-hashes the
    candidate and active boards against the workspace manifest itself.  ``project_rules_diff``
    always reports, per JSON path and grouped, what a three-way merge (base = workspace entry,
    candidate, active) of ``.kicad_pro`` plus ``.kicad_dru`` would change in the active project;
    ``include_project_rules=True`` writes it (``project_rules_written``), rolled back with the
    board, and fails ``project_rules_conflict`` when both sides changed a path differently.
    An already-published board is not re-copied (``board_already_published``).
    ``changed`` is ``board_changed or project_rules_changed``.  A review whose
    ``input_hashes.design_rules`` no longer matches the candidate's rules fails
    ``review_stale_design_rules``: re-review, then publish.

    The active board is written in KiCad's own file format when KiCad's re-save keeps every
    reviewed node; otherwise the reviewed bytes are published (``native_format`` says which),
    so ``active_after_sha256`` may differ from the reviewed hash.  A post-publication DRC with
    errors or unconnected items rolls everything back (``post_publication_drc_failed``).

    A real publication fails ``kicad_project_open`` while KiCad holds a lock on the project,
    board or schematic (``kicad_open_lock_files`` in the dry run).  Every publication appends
    the rule paths it wrote to ``<project>/.kicad-auto/pcb-publications.json``.  The compact
    receipt carries the hash binding (candidate, review, reviewed board, active before/after),
    the confirmation, ``backup``, ``post_publish_drc`` and the ``audit`` file reference.
    """
    try:
        result = publish_candidate_to_active(
            Path(workspace_path), Path(review_manifest_path), expected_candidate_sha256,
            expected_active_sha256, confirmation_id, dry_run,
            include_project_rules=include_project_rules,
        )
        return _publication_receipt(workspace_path, result, response_profile, artifact_backed)
    except Exception as exc:
        return error_response(exc)


def _publication_receipt(workspace_path: str, result: dict[str, Any],
                         response_profile: LargeResponseProfile,
                         artifact_backed: bool) -> dict[str, Any]:
    validate_large_response_options(response_profile, artifact_backed)
    artifact = (persist_json_artifact(Path(workspace_path), "pcb-active-publication", result)
                if artifact_backed else None)
    if response_profile == "full":
        return with_apply_receipt({**result, "response_profile": "full",
                                    "artifact_backed": artifact_backed,
                                    "response_artifact": artifact})
    audit = result.get("audit") if isinstance(result.get("audit"), dict) else {}
    source = audit or result.get("plan") or {}
    receipt: dict[str, Any] = {
        "success": bool(result.get("success")), "dry_run": bool(result.get("dry_run")),
        "response_profile": response_profile, "artifact_backed": artifact_backed,
        "board_changed": source.get("board_changed"),
        "project_rules_changed": source.get("project_rules_changed"),
        "changed": bool(source.get("board_changed") or source.get("project_rules_changed")),
    }
    for key in ("board_already_published", "include_project_rules", "confirmation_id",
                "candidate_sha256", "review_sha256", "reviewed_board_sha256",
                "active_before_sha256", "active_after_sha256", "backup", "native_format",
                "kicad_open_lock_files", "project_rules_diff", "publication_ledger"):
        if source.get(key) is not None:
            receipt[key] = source[key]
    if audit.get("project_rules_written") is not None:
        receipt["project_rules_written"] = [
            {"suffix": record["suffix"], "paths": record.get("paths", [])}
            for record in audit["project_rules_written"]]
    if audit:
        receipt["post_publish_drc"] = audit.get("drc_summary")
        receipt["audit"] = result.get("audit_artifact")
    if artifact:
        receipt["response_artifact"] = slim_artifact_ref(artifact)
    return with_apply_receipt(receipt)

@mcp.tool()
def clean_kicad_auto_records(project_root: str, include_published_history: bool = False,
                             dry_run: bool = True) -> dict[str, Any]:
    """Delete unprotected records; dry-run by default and preserve semantic control-plane data.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        return with_apply_receipt(
            clean_project_records(Path(project_root), include_published_history, dry_run))
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def reset_kicad_auto_history(project_root: str, dry_run: bool = True) -> dict[str, Any]:
    """Retain active schematic semantics, detach active pointers, and clear run history.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        return with_apply_receipt(reset_project_history(Path(project_root), dry_run))
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def apply_pcb_workspace_patch(workspace_path: str, operations: list[PcbWorkspacePatchOperation],
                              dry_run: bool = True, run_drc: bool = True,
                              response_profile: LargeResponseProfile = "compact",
                              artifact_backed: bool = True) -> dict[str, Any]:
    """Apply an allowlisted PCB patch after workspace freshness checks.

    dry_run defaults to true: preview only; check ``applied``.  Macro ops
    ``remove_net_copper``, ``add_local_clearance_rule``, ``set_netclass_fields`` and
    ``assign_fine_vias`` expand server-side (receipt: ``macro_receipts``).

    ``assign_fine_vias {clearance_mm}`` re-runs the placement gate's via-tier check on the
    candidate and writes its ``via_tier_assignment.fine_via_nets`` as one ``.kicad_dru`` rule:
    DRC admits the fine via on exactly those nets and every router drops it there.  Apply it,
    without asking the user, whenever the gate reports ``fine_via_assignment_status: pending``.

    ``set_netclass_fields {netclass, fields, create?, copy_from?, patterns?}`` edits the
    candidate ``.kicad_pro`` only, never the active project. ``fields`` are mm in KiCad
    names (track_width, clearance, via_diameter, via_drill, diff_pair_width/gap/via_gap).
    Every value it sets must meet its Board Setup floor (min_track_width, min_clearance,
    min_via_diameter, min_through_hole_diameter, min_via_annular_width), otherwise the
    patch fails with ``netclass_below_fab_floor`` listing every violation.
    ``candidate_rules`` gives the per-field diff, ``below_floor`` (values still under a
    floor), ``invalidates_stored_route_plans`` and the ``rules-NNNN`` receipt.
    ``publish_pcb_candidate_to_active(include_project_rules=true)`` carries the change.
    """
    try:
        dumped = dump_pcb_operations(operations)
        if any(target_needs_alias_resolution(item) for item in dumped):
            candidate = workspace_candidate_board(workspace_path)
            dumped = resolve_pcb_patch_operation_targets(read_pcb_graph(candidate), dumped)
        enforce_workspace_connector_anchors(workspace_path, dumped)
        result = apply_patch_with_macros(Path(workspace_path), dumped, dry_run, run_drc)
        response = routing_mutation_response(workspace_path, result, response_profile,
                                              artifact_backed, kind="pcb-workspace-patch")
        if isinstance(response, dict):
            for key in ("macro_receipts", "candidate_rules", "project_rules_changed"):
                if result.get(key) is not None:
                    response[key] = result[key]
        return response
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def draw_pcb_workspace_board_outline(workspace_path: str, outline: list[list[float]],
                                     width_mm: float = 0.05, replace_existing: bool = False,
                                     dry_run: bool = True, run_drc: bool = True,
                                     response_profile: LargeResponseProfile = "compact",
                                     artifact_backed: bool = True,
                                     corner_radius_mm: float = 0.0) -> dict[str, Any]:
    """Draw a closed Edge.Cuts outline in an isolated PCB workspace.

    ``corner_radius_mm`` > 0 rounds an axis-aligned rectangle's four corners with tangent arcs.
    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = draw_workspace_board_outline(Path(workspace_path), outline, width_mm,
                                              replace_existing, dry_run, run_drc,
                                              corner_radius_mm)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                     kind="pcb-board-outline")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def create_pcb_workspace_gnd_zone(workspace_path: str, layer: str = "B.Cu",
                                  outline: list[list[float]] | None = None,
                                  clearance_mm: float = 0.25, min_thickness_mm: float = 0.25,
                                  thermal_gap_mm: float = 0.3,
                                  thermal_bridge_width_mm: float = 0.3,
                                  pad_connection: Literal["thermal", "solid", "none",
                                                          "thru_hole_only"] = "thermal",
                                  fill: bool = True, dry_run: bool = True,
                                  run_drc: bool = True,
                                  response_profile: LargeResponseProfile = "compact",
                                  artifact_backed: bool = True) -> dict[str, Any]:
    """Create a GND copper zone and optionally fill it with KiCad's native zone filler.

    dry_run defaults to true: preview only; check ``applied``.

    ``pad_connection`` is the thermal *mode*, which ``thermal_gap_mm`` and
    ``thermal_bridge_width_mm`` (the thermal *dimensions*) cannot express.  ``thermal``
    keeps KiCad's spoke reliefs; ``solid`` floods pads with no relief, which is the
    repair for a ``starved_thermal`` DRC violation that no gap/bridge value can fix
    because the pad simply has no room for the required spokes; ``none`` leaves pads
    unconnected to the pour; ``thru_hole_only`` reliefs THT pads and floods SMD pads.

    KiCad has no per-zone minimum spoke count -- ``min_resolved_spokes`` is a
    board-level design constraint in the project file, not a zone property (checked
    against pcbnew's ZONE API on KiCad 10), so it is not exposed here.
    """
    try:
        result = create_workspace_gnd_zone(Path(workspace_path), layer, outline, clearance_mm,
                                           min_thickness_mm, thermal_gap_mm,
                                           thermal_bridge_width_mm, fill, dry_run, run_drc,
                                           pad_connection=pad_connection)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                     kind="pcb-gnd-zone")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def create_pcb_workspace_zones(workspace_path: str, zones: list[dict[str, Any]],
                               fill: bool = True, dry_run: bool = True, run_drc: bool = True,
                               response_profile: LargeResponseProfile = "compact",
                               artifact_backed: bool = True) -> dict[str, Any]:
    """Create several net zones (GND and/or power rails) in one workspace mutation.

    dry_run defaults to true: preview only; check ``applied``.

    One zone per entry: each ``zones`` entry carries ``net_name`` (required) and optional
    ``layer`` (default ``"B.Cu"``), ``outline`` (default: the board-bounds rectangle),
    ``pad_connection`` and the per-zone ``clearance_mm`` / ``min_thickness_mm`` /
    ``thermal_gap_mm`` / ``thermal_bridge_width_mm`` overrides.  A zone always has exactly one
    net and one connection mode, so a per-region solid/thermal split is expressed by multiple
    non-overlapping zones on the same layer.  Same-layer outlines must not overlap with positive
    area (shared edges are fine); different nets overlapping would short, same net double-fills.

    Those eight keys are the whole entry schema: an entry carrying any other key is rejected
    naming the accepted set, and a rejection names the offending ``zones[i]`` (with the board's
    own net names or copper layers when the value is what failed), so the schema costs at most
    one failed call to learn rather than one per guess.

    ``pad_connection="auto"`` classifies the net's pads inside the outline — small or clustered
    SMD pads flood solid, large/isolated SMD and through-hole pads get thermal spokes, and the
    exact ``{SMD -> solid, THT -> thermal}`` split resolves to ``thru_hole_only`` — and reports
    per-pad evidence in ``auto_evidence``.
    """
    try:
        result = create_workspace_zones(Path(workspace_path), zones, fill=fill, dry_run=dry_run,
                                        run_drc=run_drc)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                     kind="pcb-zones")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def update_pcb_workspace_zone(workspace_path: str, target: dict[str, Any],
                              parameters: dict[str, Any], refill: bool = True,
                              dry_run: bool = True, run_drc: bool = True,
                              response_profile: LargeResponseProfile = "compact",
                              artifact_backed: bool = True) -> dict[str, Any]:
    """Update one exact zone and optionally refill it in the isolated workspace.

    dry_run defaults to true: preview only; check ``applied``.

    ``target`` names the zone by ``{"object_id": "zone:<net>:<layer>:<i>"}``, ``i`` counting
    same-net+layer zones from 1 (the only GND pour on B.Cu is ``zone:GND:B.Cu:1``) -- the compact
    alias ``read_pcb_generation_graph_slice(kinds=["zones"],
    projection="zone_ref_compact")`` returns -- or by an exact ``zone:<uuid>`` object id or
    ``kicad_uuid``.  The alias is resolved against the workspace candidate; an alias that
    names no zone, more than one zone, or a non-zone object fails closed with a typed
    ``error_code`` and nothing is applied.

    ``parameters`` accepts ``outline``, ``layer``, ``min_thickness_mm``, ``thermal_gap_mm``,
    ``thermal_bridge_width_mm`` and ``pad_connection``
    (``thermal``/``solid``/``none``/``thru_hole_only``).  ``pad_connection`` switches an
    already-poured zone's thermal *mode* in place -- the repair for ``starved_thermal``
    when no gap/bridge dimension can satisfy the required spoke count -- and keeps the
    zone's existing pad clearance.  Every update invalidates the fill, so leave
    ``refill=True`` unless a later call re-pours.

    KiCad's zone filler is all-or-nothing, so the refill re-pours every zone in one
    call. The receipt's ``checks.zone_fill.zones[]`` carries a ``filled_polygon_sha256``
    for every zone; compare the untouched layer's hashes against the previous fill to
    prove that layer serialized identically (no separate per-layer refill is needed).
    """
    try:
        target = resolve_zone_target(workspace_candidate_board(workspace_path), target)
        operations = [{"op": "update_zone", "target": target, "arguments": parameters}]
        if refill:
            operations.append({"op": "fill_zones"})
        result = apply_workspace_patch(Path(workspace_path), operations, dry_run, run_drc)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                     kind="pcb-zone-update")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def analyze_pcb_postfill(board_path: str, reference_net_name: str = "GND",
                         signal_net_names: list[str] | None = None,
                         minimum_neck_mm: float = 0.2,
                         maximum_return_distance_mm: float = 1.0,
                         sample_step_mm: float = 0.5,
                         response_profile: LargeResponseProfile = "compact",
                         artifact_backed: bool = True) -> dict[str, Any]:
    """Analyze persisted filled copper for islands, necks, pad coverage and sampled return paths.

    An island is a filled polygon no same-net pad, via or track touches.  ``compact`` returns
    findings, outline-free polygon rows and one return-path rollup per net; ``summary`` adds
    centroid/bounds and the discontinuous track rows; ``full`` adds 32-vertex outlines and every
    sampled track.  The complete report is always in the ``artifact``.

    ``connectivity.served_pad_count`` is a geometric point-in-polygon count of reference-net pad
    centres, not a connectivity ratio -- a pad joined by a thermal spoke whose centre sits outside
    the pour still counts as unserved.  It ships alongside the accurately named
    ``pad_centre_in_filled_polygon_count`` and ``is_connectivity_measure: false``; for the
    electrical verdict use ``check_pcb_target_pad_connectivity`` or an apply receipt's pad checks.

    ``estimated_minimum_neck_mm`` is the polygon's narrowest copper passage: the shortest line
    that leaves one copper wall and meets the opposite wall head-on (within 20 degrees), with
    KiCad's zero-width fracture bridges and nanometre rounding steps removed first;
    ``minimum_neck_at_mm`` is that line's midpoint.  Wedge tips -- the cusp where two clearance
    circles meet -- are dead ends, not passages, and do not count.  A neck is below requirement
    when it is narrower than ``minimum_neck_mm`` by more than KiCad's 0.005 mm arc tolerance.
    A sharp hole corner facing a wall can pinch below the zone's own ``min_thickness``, which
    KiCad enforces as an opening width; ``minimum_neck_mm`` is a review threshold, so a neck
    below it is a ``should`` finding unless a fabrication or datasheet rule sets the width.

    ``artifact_backed`` persists the complete report to ``<board>/.kicad-auto/response-artifacts/``
    and returns its hash-bound ``artifact`` ref.
    """
    try:
        board = resolve_board_path(board_path)
        result = analyze_postfill(board, reference_net_name, signal_net_names,
                                  minimum_neck_mm, maximum_return_distance_mm, sample_step_mm)
        if result.get("success"):
            shape_postfill_aliases(board, result)
        if artifact_backed and result.get("success"):
            result["artifact"] = slim_artifact_ref(persist_json_artifact(board.parent, "pcb-postfill", result))
        return postfill_response(result, response_profile)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def add_pcb_workspace_arc_track(workspace_path: str, start: list[float], mid: list[float],
                                end: list[float], width_mm: float, layer: str,
                                net: int, dry_run: bool = True,
                                run_drc: bool = False,
                                response_profile: LargeResponseProfile = "compact",
                                artifact_backed: bool = True) -> dict[str, Any]:
    """Add one exact circular arc track to an isolated candidate workspace.

    dry_run defaults to true: preview only; check ``applied``.

    Routine single-track mutation: DRC is off by default (the copper is checked
    at a routing/zone checkpoint or the final run). Pass ``run_drc=True`` to
    DRC this one mutation.
    """
    try:
        result = apply_workspace_patch(Path(workspace_path), [{"op": "add_arc_track", "arguments": {
            "start": start, "mid": mid, "end": end, "width_mm": width_mm,
            "layer": layer, "net": net,
        }}], dry_run, run_drc)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                     kind="pcb-arc-track")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def add_pcb_workspace_advanced_via(workspace_path: str, at: list[float],
                                   size_mm: float, drill_mm: float,
                                   layers: list[str], net: int,
                                   via_type: str = "through", dry_run: bool = True,
                                   run_drc: bool = False,
                                   response_profile: LargeResponseProfile = "compact",
                                   artifact_backed: bool = True) -> dict[str, Any]:
    """Add an exact through, blind/buried, or adjacent-layer microvia in a candidate workspace.

    dry_run defaults to true: preview only; check ``applied``.

    Routine single-via mutation: DRC is off by default (checked at a routing/zone
    checkpoint or the final run). Pass ``run_drc=True`` to DRC this one mutation.
    """
    try:
        result = apply_workspace_patch(Path(workspace_path), [{"op": "add_via", "arguments": {
            "at": at, "size_mm": size_mm, "drill_mm": drill_mm, "layers": layers,
            "net": net, "via_type": via_type,
        }}], dry_run, run_drc)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                     kind="pcb-advanced-via")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_stitching_vias(board_path: str, net_name: str = "GND", *,
                            spacing_mm: float | None = None,
                            max_concern_frequency_hz: float | None = None,
                            via_size_mm: float = 0.6, via_drill_mm: float = 0.3,
                            layers: list[str] | None = None,
                            keepout_polygons_mm: list[list[list[float]]] | None = None,
                            priority_footprint_refs: list[str] | None = None,
                            pattern: StitchPattern | None = None) -> dict[str, Any]:
    """Plan GND stitching vias on a filled copper pour; apply with ``stitch_pcb_workspace_vias``.

    Pure geometric post-processing after zone fill: grid-scatter through-vias over the GND
    pour at λ/20–λ/10 spacing (from ``max_concern_frequency_hz``, or ``spacing_mm``), filter
    each site against pads / foreign-net copper / via-via drill spacing / drill holes /
    keepouts, then add the priority passes (signal layer-change via proximity, board edge ring,
    explicit-ref via fences). Still-unserved filled polygons get a bounded local search using the
    same collision checks; ``region_counts.polygon_fallback`` reports those additions. Search
    exhaustion does not prove a pocket unroutable.  The plan ends with a zone refill, because
    adding vias invalidates the pour.  The antenna keepout has no board primitive: pass it as
    ``keepout_polygons_mm`` (board-space polygons) or rely on ``forbid.vias``/``copperpour``
    keepout objects.
    """
    try:
        board = resolve_board_path(board_path)
        require_fine_vias_settled(board)
        plan = plan_stitching(
            board, net_name=net_name, spacing_mm=spacing_mm,
            max_concern_frequency_hz=max_concern_frequency_hz, via_size_mm=via_size_mm,
            via_drill_mm=via_drill_mm, layers=layers, keepout_polygons_mm=keepout_polygons_mm,
            priority_footprint_refs=priority_footprint_refs,
            pattern=model_arg(StitchPattern, pattern))
        reference = persist_plan(board, "pcb-stitching-via-plan", plan)
        if not plan.get("success"):
            return {"success": False, "status": plan.get("status"), "reason": plan.get("reason"),
                    "net_name": net_name, "matched_codes": plan.get("matched_codes"),
                    "target_layers": plan.get("target_layers"), "plan_artifact": reference}
        return {"success": True, "status": plan["status"], "net_name": net_name,
                "stitching": stitching_summary(plan),
                "counts": {"operations": len(plan["operations"])}, "plan_artifact": reference}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def stitch_pcb_workspace_vias(workspace_path: str, plan_id: str, *,
                              expected_plan_sha256: str | None = None,
                              dry_run: bool = True, run_drc: bool = True,
                              response_profile: LargeResponseProfile = "compact",
                              artifact_backed: bool = True) -> dict[str, Any]:
    """Replay a ``plan_pcb_stitching_vias`` plan (vias plus zone refill) in its workspace.

    dry_run defaults to true: preview only; check ``applied``.  A real apply refills the zones
    and runs DRC in the same patch.
    """
    try:
        result = apply_via_plan(Path(workspace_path), plan_id, expected_plan_sha256, dry_run,
                                run_drc, "stitch_pcb_workspace_vias")
        plan = result.pop("plan", None) or {}
        if plan.get("success"):
            result["stitching"] = stitching_summary(plan)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                          kind="pcb-stitch-vias")
    except Exception as exc:
        return error_response(exc)

_FANOUT_SUMMARY_ROWS = 24


def _plane_fanout_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """Counts plus one small row per pad that did not get a clean planned via."""
    pads = [row for row in plan.get("pads") or [] if isinstance(row, dict)]
    open_rows = []
    for row in pads:
        if row.get("status") in ("planned", "already_served"):
            continue  # counted in ``counts``; only rows that need a decision are listed
        item = {"pad": row.get("pad"), "status": row.get("status")}
        for key in ("stub_beyond_pad_mm", "reason"):
            if row.get(key) is not None:
                item[key] = row[key]
        if isinstance(row.get("blocked_by"), dict) and row["blocked_by"]:
            item["blocked_by"] = dict(list(row["blocked_by"].items())[:3])
        open_rows.append(item)
    # Unserved and degraded first: those are what the caller has to act on.
    rank = {"unserved": 0, "degraded": 1, "skipped": 2}
    open_rows.sort(key=lambda item: rank.get(str(item.get("status")), 4))
    summary = {"net_name": plan.get("net_name"), "counts": plan.get("counts"),
               "vias_planned": plan.get("vias_planned"),
               "planned_count": sum(1 for row in pads if row.get("status") == "planned"),
               "pads": open_rows[:_FANOUT_SUMMARY_ROWS]}
    if len(open_rows) > _FANOUT_SUMMARY_ROWS:
        summary["pads_truncated"] = len(open_rows) - _FANOUT_SUMMARY_ROWS
    if plan.get("high_speed_keepout"):
        summary["high_speed_keepout"] = plan["high_speed_keepout"]
    if plan.get("fine_via"):
        summary["fine_via"] = plan["fine_via"]
    return summary


@mcp.tool()
def plan_pcb_plane_fanout(board_path: str, net_name: str, *,
                          pad_aliases: list[str] | None = None,
                          via_size_mm: float | None = None,
                          via_drill_mm: float | None = None,
                          track_width_mm: float | None = None,
                          max_reach_mm: float = 2.0,
                          cluster_mm: float = 1.5, degraded_stub_mm: float = 1.0,
                          high_speed_keepout: HighSpeedKeepout | None = None) -> dict[str, Any]:
    """Plan a plane net's SMD-pad stubs and through vias; apply with ``fanout_pcb_workspace_plane_vias``.

    For a net that owns a zone on a plane layer (GND on In1, +3V3 on In2), or on a board with no
    plane layer (2-layer) a net poured on its copper layers, where a pad the same-side pour
    reaches is already served; run it after placement, before ordinary signals.  Pads already tied to a via are left alone.  Each other
    SMD pad gets a dogbone via at its edge (reached within ``max_reach_mm``) on an octilinear
    stub, straight or a 45-degree dogleg, never any-angle; non-decoupling
    same-net pads within ``cluster_mm`` may share a via or be joined pad to pad; decoupling caps
    get their own via on the side facing the partner-net via.  Via size from the netclass; stub
    width ``min(pad minor, 0.5 mm)`` unless ``track_width_mm``.  ``high_speed_keepout`` keeps the
    new vias away from those nets unless ``net_name`` is exempt (default ``["GND"]``: the
    reference plane's vias are the pairs' return path).  Served means tied to a via or the plane
    through real copper; a same-footprint bridge-group sibling does not count.  Pads are named by
    unique alias (``J1.obj1`` when a number repeats), as ``pad_aliases`` takes.
    ``plane_fanout.pads`` lists only degraded (stub > ``degraded_stub_mm``), unserved (with
    ``reason``) and skipped rows and counts the rest.  The plan ends with a zone refill.  Use
    this, not the negotiated router, for plane nets.
    """
    try:
        board = resolve_board_path(board_path)
        require_fine_vias_settled(board)
        plan = plan_fanout(
            board, net_name=net_name, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm,
            track_width_mm=track_width_mm, max_reach_mm=max_reach_mm, pad_aliases=pad_aliases,
            cluster_mm=cluster_mm, degraded_stub_mm=degraded_stub_mm,
            high_speed_keepout=(model_arg(HighSpeedKeepout, high_speed_keepout)
                                if high_speed_keepout is not None else None))
        reference = persist_plan(board, "pcb-plane-fanout-plan", plan)
        response = {key: plan[key] for key in ("success", "status", "reason", "message")
                    if key in plan}
        response.update({"plane_fanout": _plane_fanout_summary(plan),
                         "counts": {"operations": len(plan.get("operations") or [])},
                         "plan_artifact": reference})
        return response
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def fanout_pcb_workspace_plane_vias(workspace_path: str, plan_id: str, *,
                                    expected_plan_sha256: str | None = None,
                                    dry_run: bool = True, run_drc: bool = True,
                                    response_profile: LargeResponseProfile = "compact",
                                    artifact_backed: bool = True) -> dict[str, Any]:
    """Replay a ``plan_pcb_plane_fanout`` plan (stubs, vias, zone refill) in its workspace.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = apply_via_plan(Path(workspace_path), plan_id, expected_plan_sha256, dry_run,
                                run_drc, "fanout_pcb_workspace_plane_vias")
        plan = result.pop("plan", None) or {}
        result["plane_fanout"] = {key: plan.get(key) for key in (
            "net_name", "plane_layers", "counts", "pads", "vias_planned", "stub_width_policy",
            "degraded_stub_mm", "high_speed_keepout")}
        response = routing_mutation_response(workspace_path, result, response_profile,
                                              artifact_backed, kind="pcb-plane-fanout")
        if response_profile != "full" and isinstance(response, dict):
            # The shaped envelope drops the per-pad report; re-attach a bounded summary.
            response["plane_fanout"] = _plane_fanout_summary(plan)
        return response
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def add_pcb_workspace_board_outline_arc(workspace_path: str, start: list[float],
                                        mid: list[float], end: list[float],
                                        width_mm: float = 0.05,
                                        dry_run: bool = True,
                                        run_drc: bool = True,
                                        response_profile: LargeResponseProfile = "compact",
                                        artifact_backed: bool = True) -> dict[str, Any]:
    """Add one UUID-backed Edge.Cuts arc to an isolated candidate workspace.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = apply_workspace_patch(Path(workspace_path), [{"op": "add_board_outline_arc",
            "arguments": {"start": start, "mid": mid, "end": end,
                          "width_mm": width_mm}}], dry_run, run_drc)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                     kind="pcb-board-outline-arc")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def layout_pcb_workspace(workspace_path: str, plan_id: str, *, dry_run: bool = True,
                         run_drc: bool = True, operation_id: str | None = None,
                         max_runtime_ms: float | None = None,
                         response_profile: LargeResponseProfile = "compact",
                         artifact_backed: bool = True) -> dict[str, Any]:
    """Replay a ``plan_pcb_initial_layout`` plan in its workspace without re-legalizing.

    dry_run defaults to true: preview only; check ``applied``.  The server re-verifies the plan's
    base board, constraints and generation input against the workspace; a stale plan is refused.
    """
    try:
        result = layout_workspace(Path(workspace_path), dry_run=dry_run, run_drc=run_drc,
                                  plan_id=plan_id, operation_id=operation_id,
                                  max_runtime_ms=max_runtime_ms)
        return routing_mutation_response(workspace_path, result, response_profile, artifact_backed,
                                          kind="pcb-layout")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def cleanup_pcb_workspace_track_overlaps(workspace_path: str, nets: list[str] | None = None,
                                         dry_run: bool = True, run_drc: bool = False,
                                         response_profile: LargeResponseProfile = "compact",
                                         artifact_backed: bool = True) -> dict[str, Any]:
    """Collapse same-net collinear overlapping track segments to their union copper.

    Removes members already covered by same-or-wider collinear copper and re-adds only the
    uncovered pieces of partly covered ones; locked copper is never touched.  ``nets``
    (names or codes) limits the scope.  dry_run defaults to true: preview only; check
    ``applied``.  The response carries per-group summed vs union length.
    """
    try:
        graph = read_pcb_graph(workspace_candidate_board(workspace_path))
        plan = plan_collinear_overlap_cleanup((graph.get("objects") or {}).get("tracks") or [], nets)
        if not plan["operations"]:
            return {"success": True, "applied": False, "candidate_modified": False,
                    "status": "no_overlaps", "workspace": workspace_path, "groups": []}
        result = apply_workspace_patch(Path(workspace_path), plan["operations"], dry_run, run_drc)
        response = routing_mutation_response(workspace_path, result, response_profile,
                                              artifact_backed, kind="pcb-track-overlap-cleanup")
        if isinstance(response, dict):
            response["overlap_cleanup"] = {"groups": plan["groups"],
                                           "summary": plan["report"]["summary"]}
        return response
    except Exception as exc:
        return error_response(exc)


__all__ = [
    "add_pcb_workspace_advanced_via",
    "add_pcb_workspace_arc_track",
    "add_pcb_workspace_board_outline_arc",
    "analyze_pcb_postfill",
    "apply_pcb_generation_patch",
    "apply_pcb_workspace_patch",
    "cancel_pcb_generation_operation",
    "checkpoint_pcb_generation_workspace",
    "clean_kicad_auto_records",
    "cleanup_pcb_workspace_track_overlaps",
    "create_pcb_generation_preboard_workspace",
    "create_pcb_generation_workspace",
    "create_pcb_generation_workspace_from_manual_update",
    "confirm_sch_review_gate_override",
    "create_pcb_workspace_from_board",
    "create_pcb_workspace_gnd_zone",
    "create_pcb_workspace_zones",
    "draw_pcb_workspace_board_outline",
    "fanout_pcb_workspace_plane_vias",
    "inspect_pcb_generation_workspace",
    "layout_pcb_workspace",
    "plan_pcb_initial_layout",
    "plan_pcb_plane_fanout",
    "plan_pcb_stitching_vias",
    "publish_pcb_candidate_to_active",
    "publish_pcb_generation_bundle",
    "reset_kicad_auto_history",
    "resume_pcb_generation_workspace",
    "stitch_pcb_workspace_vias",
    "update_pcb_workspace_zone",
]
