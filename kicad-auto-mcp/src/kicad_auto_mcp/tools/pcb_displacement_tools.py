"""MCP surface for pad-distance and pre-routing displacement diagnostics.

These tools answer which required pads remain far apart and whether the board can legally close
the gap before copper exists, independently of routing-feedback repair planners.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from ..pcb.connector_access import enforce_workspace_connector_anchors, review_component_roles
from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_contracts import (PcbPlacementOperation, PcbPlacementPatchOperation,
                                 dump_pcb_operations)
from ..pcb.pcb_displacement import (
    build_pad_bridge_groups, build_pad_distance_report, plan_pad_distance_refinement,
    project_pad_bridge_groups, project_pad_distance_report,
)
from ..core.hash_utils import file_sha256
from ..sch.generation_artifact_schemas import read_semantic_document
from ..pcb.pcb_object_refs import resolve_footprint_ids, target_needs_alias_resolution
from ..pcb.pcb_pad_aliases import resolve_pcb_patch_operation_targets
from ..pcb.pcb_placement_preview import preview_placement
from ..pcb.pcb_placement_validation import validate_placement
from ..pcb.pcb_pin_field_confirmations import record_pin_field_confirmation
from ..pcb.pcb_plan_apply import plan_placement_constraints
from ..pcb.pcb_semantic_inputs import workspace_placement_constraints
from ..pcb.pcb_tool_contracts import DifferentialPairDeclaration
from ..pcb.pcb_tool_params import PadDistanceSearch, model_arg
from ..pcb.pcb_workspace_helpers import workspace_candidate_board
from ..pcb.response_profiles import (
    LargeResponseProfile, persist_json_artifact, placement_preview_response, placement_gate_response, slim_artifact_ref,
)
from ..app.context import new_context
from ..app.pcb_project_edits import confirm_fine_via_use
from ..app.pcb_plans import plan_summary, store_plan
from ..app.pcb_board_edits import apply_edit, operations_edit, refine_pad_distance
from ..app.policies import PCB_COMPONENT_ROLES, PCB_PLACEMENT, found
from ..pcb.pcb_design_rules import design_rules_fingerprint
from ..runtime.projection import ApplyResponseProfile, apply_response, validation_summary
from ..runtime.server_core import error_response, resolve_board_path


ReportProfile = Literal["compact", "full"]
#: The distance report has a third profile the bridge report does not need: a bridge group already
#: carries its own pad numbers, whereas a ranked connection's coordinates only exist in ``full``.
DistanceReportProfile = Literal["compact", "positions", "full"]
PLACEMENT_OPERATIONS = frozenset({"move_footprint", "rotate_footprint", "place_footprint",
                                  "set_footprint_locked"})
PlacementValidationScope = Literal["auto", "board", "preboard"]


@mcp.tool()
def report_pcb_pad_connection_distances(
    board_path: str, max_connections: int | None = 40,
    long_connection_threshold_mm: float = 25.0,
    include_plane_nets: bool = True,
    response_profile: DistanceReportProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Rank required pad-to-pad connections longest-first, with same-net footprint pads merged.

    Same-net pads on one footprint that share a copper layer (USB_5V on A4/A9, both sides of a
    push button) are collapsed into one terminal, because on-footprint copper joins them for free.
    Read the list top-down: the longest signal connections are the ones most likely to be a
    placement mistake.  ``compact`` returns one line per connection and drops the owed-bridge list
    that ``report_pcb_pad_bridge_groups`` already owns.  ``positions`` adds ``from_xy``/``to_xy``
    and the merged pad numbers to each line, which is what deciding a move needs; prefer it over
    ``full``, which additionally emits two UUID-concatenated identifiers per connection.

    ``artifact_backed`` persists the *complete* report (every connection, unprojected) to
    ``<board>/.kicad-auto/response-artifacts/`` and returns its hash-bound ``artifact`` ref, so a
    multi-hundred-connection report is addressable instead of being hand-transcribed into an
    ``inputs/`` closure.
    """
    try:
        board = resolve_board_path(board_path)
        full = build_pad_distance_report(
            read_pcb_graph(board),
            include_plane_nets=include_plane_nets,
            long_connection_threshold_mm=long_connection_threshold_mm,
            max_connections=max_connections,
        )
        result = project_pad_distance_report(full, response_profile=response_profile)
        if artifact_backed:
            result["artifact"] = persist_json_artifact(board.parent, "pcb-pad-distance-report", full)
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def report_pcb_pad_bridge_groups(
    board_path: str, bridged_only: bool = True,
    response_profile: ReportProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """List the same-footprint pad merges and the on-footprint bridges the router still owes.

    By default only the groups that actually merge two or more pads are returned; a single-member
    group is a pad that is only itself and is neither a merge nor an owed bridge.  Set
    ``bridged_only=False`` to see every group, and ``response_profile='full'`` for pad UUIDs.

    ``artifact_backed`` persists the complete unprojected report to
    ``<board>/.kicad-auto/response-artifacts/`` and returns its hash-bound ``artifact`` ref.
    """
    try:
        board = resolve_board_path(board_path)
        full = build_pad_bridge_groups(read_pcb_graph(board))
        result = project_pad_bridge_groups(
            full, bridged_only=bridged_only, response_profile=response_profile)
        if artifact_backed:
            result["artifact"] = persist_json_artifact(board.parent, "pcb-pad-bridge-groups", full)
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def validate_pcb_placement(
    board_path: str, clearance_mm: float,
    placement_constraints: list[dict[str, Any]] | None = None,
    footprint_ids: list[str] | None = None,
    scope: PlacementValidationScope = "auto",
    track_width_mm: float | None = None,
    net_track_widths_mm: dict[str, float] | None = None,
    layout_feedback: dict[str, Any] | None = None,
    artifact_backed: bool = True,
    include_silk_extent: bool = True,
    declared_pairs: list[DifferentialPairDeclaration] | None = None,
    response_profile: LargeResponseProfile = "compact",
) -> dict[str, Any]:
    """Evaluate the placement gate exactly: envelope/keepout collisions, containment, hard constraints.

    KiCad's courtyards_overlap DRC only compares library courtyards, and imported courtyards often
    exclude their own pads or body, so a clean DRC is not evidence that a placement is legal.  This
    is the check that decides it, and it reports the offending pairs rather than a bare verdict.
    Full includes inter-lane order, all improving poses and predicted via costs.

    The envelope is the courtyard plus every pad, fab body and footprint silk graphic that
    protrudes from it.  ``envelope_diagnostics`` names those library footprints (and courtyards
    that hug their pads); each collision's ``envelope_basis`` (``base_envelope`` /
    ``pad_extension`` / ``fab_extension`` / ``silk_extension``) and ``kicad_courtyard_overlap``
    separate KiCad's bare-courtyard verdict from the extended one.  ``include_silk_extent=false``
    stops silk from blocking and reports it as informative ``silk_clearance_findings`` instead.

    ``net_track_widths_mm`` is an optional ``{net code or net name: width_mm}`` map for the fanout
    feasibility precheck: pads on wide-net nets (e.g. Power at 0.5 mm) get checked at the wider
    width, so the placement gate reserves the wider escape channel these nets actually need.
    Omitted, the project's netclass widths apply (the report says which source was used).

    ``layout_feedback`` is the ``pcb_layout_feedback.v1`` a ``plan_pcb_global_routes`` call
    already returned for the same board.  When supplied, the gate folds the coarse plan's
    ``pad_escape_deficits`` in through the escape-corridor hard constraint: a **neighbor-envelope**
    deficit (a normal-pitch pad whose escape is sealed by a *different* footprint) with capacity 0
    in every direction becomes a blocking ``pad_escape_closed`` finding naming that footprint
    (``escape_capacity_blocked_count`` / ``escape_capacity_findings``).  A **source-envelope**
    deficit stays informative -- ``fanout_feasibility`` already reports the pad's own-footprint
    seal.  Pass the same layout_feedback you are acting on; it is never re-solved here.

    Routing that does not exist yet is reserved as corridors other bodies must keep out of:
    fine-pitch escape regions, differential pairs (from the workspace semantic handoff or
    ``declared_pairs``; a profile's coupled/escape regions are used as given) and power trunks
    wider than the default track.  A pair corridor follows the coarse corridor planner's path at
    this placement (``geometry: coarse_path``; ``straight_band`` plus ``fallback_reason`` when it
    could not plan one).  ``declared_pairs`` is the complete declared set: it is recorded in the
    workspace's ``declared-pairs.json`` so automatic layout and the shortening pass reserve the
    same pairs; ``[]`` clears it, omitting it keeps the recorded set, and a new semantic handoff
    makes it stale (``corridors_reserved.declared_pairs``).  ``corridors_reserved`` summarises the
    corridors and every ``corridor_intrusions`` row names one; only a movable part on a pair
    corridor blocks.  The same pairs get an informative routability check of their ends
    (``pair_routability_findings``: P/N order inverted, inherent skew of the net turn over
    ``skew_limit_mm`` of its skew.timing budget, turns through a part between the ends), each with suggested rotations.
    A pad array of three or more rows yields a blocking ``pin_field_escape_unchecked`` finding:
    its escape capacity is not evaluated.  ``signal_path_feasibility`` (informative) reports what
    the poses already settle for the handoff's signal paths: each match group's tuning debt
    (meander length owed over the octilinear lower bounds), paths whose pads share no copper
    layer, and path pads under another footprint's courtyard.
    """
    try:
        board = resolve_board_path(board_path)
        result = validate_placement(
            board, clearance_mm=clearance_mm,
            placement_constraints=placement_constraints,
            footprint_ids=resolve_footprint_ids(board, footprint_ids),
            scope=scope, track_width_mm=track_width_mm,
            net_track_widths_mm=net_track_widths_mm,
            layout_feedback=layout_feedback,
            include_silk_extent=include_silk_extent,
            declared_pairs=(None if declared_pairs is None
                            else [dict(item) for item in declared_pairs]),
        )
        subject = {"board": result["board_hash"]}
        # The model-facing handle of the judged board (the transport drops a bare digest).
        result["board_ref"] = result["board_hash"]
        result["validation"] = validation_summary(PCB_PLACEMENT.report({"placement": found(
            "placement", not result["gate"]["passed"], subject,
            blocking=result["gate"]["blocking_finding_count"])}, subject, None))
        artifact = (persist_json_artifact(board.parent, "pcb-placement-validation", result)
                    if artifact_backed else None)
        if response_profile != "full":
            result = {"success": True, "schema_version": "pcb_placement_gate_summary.v1",
                      "board_ref": result["board_ref"], "validation": result["validation"],
                      **placement_gate_response(result)}
        if artifact:
            result["artifact"] = slim_artifact_ref(artifact)
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def confirm_pcb_pin_field_escape(board_path: str, reference: str, reason: str) -> dict[str, Any]:
    """Record the user's acceptance of one 3+-row pad array whose escape capacity is unchecked.

    Call only after the user accepted that ``pin_field_escape_unchecked`` finding in chat;
    ``reason`` records their decision.  Stored under
    ``<project>/.kicad-auto/confirmations/pcb-pin-field-escape/`` bound to the footprint's
    reference, library id and pad geometry.  ``validate_pcb_placement`` then keeps the finding
    non-blocking with ``user_accepted`` and pcb-review lists it as a residual risk; another
    library id or pad geometry invalidates it (``confirmation_invalidated``, blocking again).
    """
    try:
        return record_pin_field_confirmation(resolve_board_path(board_path), reference, reason)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def confirm_pcb_fine_via_use(board_path: str, reason: str, reference: str | None = None,
                             nets: list[str] | None = None) -> dict[str, Any]:
    """Record the user's election of the profile's fine via for one footprint or a list of nets.

    Call only after the user explicitly asked for or approved fine vias there in chat, never on
    your own judgement; ``reason`` is their words verbatim.  Give ``reference`` or ``nets``.
    Bound to the profile fine via and the affected footprints' reference, library id and pad
    geometry; a swap invalidates it.  Then apply the returned ``apply_operation``
    (``assign_fine_vias``); pcb-review lists the elected nets as a residual risk.
    """
    try:
        return confirm_fine_via_use(new_context(), resolve_board_path(board_path), reason, reference, nets)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def review_pcb_component_roles(board_path: str, component_roles_path: str) -> dict[str, Any]:
    """Check a board against its component role records. Read-only.

    ``component_roles_path`` is the semantic handoff's ``component_roles.json``
    (``component_roles.v1``, one AI-authored record per part).  Blocking findings: a footprint
    without a record; a record with an open ``needs_user`` question (all of them are returned as
    one ``user_question``); a connector whose opening does not face what its record says
    (``connector.mating_face`` + access intent), sits off its edge or has an obstructed insertion
    zone; an onboard antenna (``antenna_side``) not facing or not reaching its nearest board edge.
    """
    try:
        board = resolve_board_path(board_path)
        roles = read_semantic_document("component_roles", Path(component_roles_path).expanduser())
        graph = read_pcb_graph(board)
        review = review_component_roles(graph, roles)
        review.pop("status")
        subject = {"board": graph["source"]["sha256"]}
        blocking = sum(1 for item in review.get("findings", []) if item.get("blocking"))
        return {"success": True, "validation": validation_summary(PCB_COMPONENT_ROLES.report(
            {"component_roles": found("component_roles", blocking > 0, subject,
                                      blocking=blocking)}, subject, None)), **review}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def apply_pcb_placement_patch(
    workspace_path: str, operations: list[PcbPlacementPatchOperation],
    dry_run: bool = True, run_drc: bool = False,
    validate_placement_clearance_mm: float | None = None,
    track_width_mm: float | None = None,
    net_track_widths_mm: dict[str, float] | None = None,
    response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Move and rotate footprints in a workspace candidate: the placement subset of the patch API.

    dry_run defaults to true: preview only.

    Identical semantics, freshness checks and receipts to ``apply_pcb_workspace_patch``, restricted
    to ``place_footprint``, ``move_footprint``, ``rotate_footprint`` and ``set_footprint_locked``
    (a locked footprint is frozen by every placement planner).  ``rotation_deg`` is an
    absolute angle, not a delta, and ``position`` is an absolute board coordinate for the footprint
    *origin*, which is frequently not its envelope centre.

    Prefer ``place_footprint``: it carries an optional ``position`` and an optional ``rotation_deg``
    in one operation, so posing a footprint costs one operation and one UUID instead of two of each.
    Omitting either half keeps whatever the board already has.

    Supply ``validate_placement_clearance_mm`` to run the placement gate on the board the
    operations produce (``detail.placement_validation``, on a preview too); a failing gate is
    reported, not refused.

    Routine placement round: DRC is off by default (the placement gate is the point, and DRC
    catches little that the gate does not); run an explicit DRC checkpoint after the round.
    """
    try:
        dumped = dump_pcb_operations(operations)
        # The narrowed input schema is what a well-behaved client sees, but it is a client-side
        # contract.  Re-check here so the restriction is a server invariant and this entry point
        # can never become a quiet second route to the full patch allowlist.
        foreign = sorted({str(item.get("op")) for item in dumped
                          if item.get("op") not in PLACEMENT_OPERATIONS})
        if foreign:
            raise ValueError(
                f"apply_pcb_placement_patch accepts only {', '.join(sorted(PLACEMENT_OPERATIONS))}; "
                f"use apply_pcb_workspace_patch for {', '.join(foreign)}")

        if any(target_needs_alias_resolution(item) for item in dumped):
            candidate = workspace_candidate_board(workspace_path)
            dumped = resolve_pcb_patch_operation_targets(read_pcb_graph(candidate), dumped)
        enforce_workspace_connector_anchors(workspace_path, dumped)

        def placement(staged: Path, graph: dict[str, Any]) -> dict[str, Any]:
            # The gate judges the board the patch produces (the staged copy), never the candidate
            # still on disk: a pre-patch verdict reported as the patch's would be a false pass.
            if validate_placement_clearance_mm is None:
                return {"placement_validation": {
                    "status": "not_requested",
                    "reason": "validate_placement_clearance_mm_not_supplied"}}
            if not graph:
                return {}
            # The staged copy lives outside the workspace: the candidate names the workspace whose
            # handoff, netclasses, access rules and confirmations the gate judges against.
            candidate = workspace_candidate_board(workspace_path)
            return {"placement_validation": validate_placement(
                staged, clearance_mm=float(validate_placement_clearance_mm), scope="auto",
                placement_constraints=workspace_placement_constraints(candidate, graph),
                track_width_mm=track_width_mm, net_track_widths_mm=net_track_widths_mm,
                project_board=candidate)}

        return apply_response(apply_edit(new_context(), Path(workspace_path),
                                         "apply_pcb_placement_patch",
                                         operations_edit(dumped, placement),
                                         dry_run=dry_run, run_drc=run_drc), response_profile, artifact_root=Path(workspace_path))
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def preview_pcb_placement(
    board_path: str, operations: list[PcbPlacementOperation], clearance_mm: float,
    placement_constraints: list[dict[str, Any]] | None = None,
    scope: PlacementValidationScope = "auto",
    track_width_mm: float | None = None,
    net_track_widths_mm: dict[str, float] | None = None,
    include_plane_nets: bool = True,
    max_connections: int | None = 40,
    long_connection_threshold_mm: float = 25.0,
    response_profile: LargeResponseProfile = "compact",
    include_silk_extent: bool = True,
    declared_pairs: list[DifferentialPairDeclaration] | None = None,
) -> dict[str, Any]:
    """Measure a proposed placement before committing it: gate, pad distances and resulting pads.

    The pre-commit answer to "is this pose legal".  Every other measurement tool reads a board from
    disk, so the only way to evaluate a pose used to be to apply it first and repair afterwards --
    three patches to decide one move.  This projects the operations onto an in-memory board and runs
    the identical placement gate and pad-distance report against the projection.  The board is not
    written, no workspace freshness is consumed, and ``board_path`` may be any board.
    ``include_silk_extent`` and ``declared_pairs`` have the same meaning as on
    ``validate_pcb_placement`` (given pairs are recorded with the workspace there too).

    Compact returns the gate, per-check counts and up to three blocking findings. The artifact
    contains collisions, corridors, moved footprints and pad poses. Summary previews three collisions, three poses, three nets and
    four connections, with list totals. Full returns the entire preview.
    """
    try:
        board = resolve_board_path(board_path)
        dumped = dump_pcb_operations(operations)
        if any(target_needs_alias_resolution(item) for item in dumped):
            dumped = resolve_pcb_patch_operation_targets(read_pcb_graph(board), dumped)
        result = preview_placement(
            board, dumped,
            clearance_mm=clearance_mm, placement_constraints=placement_constraints, scope=scope,
            track_width_mm=track_width_mm, net_track_widths_mm=net_track_widths_mm,
            include_plane_nets=include_plane_nets, max_connections=max_connections,
            long_connection_threshold_mm=long_connection_threshold_mm,
            include_silk_extent=include_silk_extent,
            declared_pairs=(None if declared_pairs is None
                            else [dict(item) for item in declared_pairs]),
        )
        if result.get("success"):
            # Moved footprints are named by reference; never ship the raw UUID/object id.
            moved = result.get("moved_footprints")
            if isinstance(moved, list):
                result["moved_footprints"] = [
                    {key: value for key, value in item.items()
                     if key not in {"kicad_uuid", "footprint_id"}}
                    for item in moved if isinstance(item, dict)
                ]
            applied = result.get("operations")
            if isinstance(applied, list):
                result["operations"] = [
                    {key: value for key, value in item.items()
                     if key not in {"object_id", "kicad_uuid"}}
                    for item in applied if isinstance(item, dict)
                ]
        projected = placement_preview_response(result, response_profile)
        if response_profile != "full" and result.get("success"):
            ref = slim_artifact_ref(persist_json_artifact(board.parent, "pcb-placement-preview", result))
            projected["artifact"] = ref
        return projected
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def plan_pcb_pad_distance_refinement(
    board_path: str, clearance_mm: float,
    footprint_ids: list[str] | None = None,
    placement_constraints: list[dict[str, Any]] | None = None,
    allow_rotation: bool = False,
    include_plane_nets: bool = False,
    include_silk_extent: bool = True,
    search: PadDistanceSearch | None = None,
) -> dict[str, Any]:
    """Plan legal footprint moves that shorten ranked pad-to-pad connections, without mutating.

    The input placement is both baseline and fallback: a footprint moves only when a candidate pose
    passes collision, keepout, containment and hard-constraint checks and measurably shortens the
    ranked total. Footprints with no such candidate stay exactly where they were placed.
    No pad's escape may end worse than at the input placement (the gate's fan-out check and the
    coarse planner's pad escape deficit); footprints held for that are listed in
    ``frozen_footprints`` with reason ``pad_escape_regression`` and the pads concerned.
    Collisions use the placement gate's envelope (courtyard plus protruding pads and fab body, and
    protruding silk unless ``include_silk_extent=false``); pass the same value the gate will run
    with.
    Footprints with incident copper never move.  On a workspace candidate the workspace's bound
    placement constraints apply; apply the plan with ``refine_pcb_workspace_pad_distance``.

    A bounded congestion term (envelope occupancy on a coarse grid) breaks ties among near-equal
    candidates toward the emptier neighborhood. It is a pure tie-break: it never relaxes a hard
    constraint and never selects a candidate more than ~0.02 mm longer than the shortest.
    """
    try:
        search = model_arg(PadDistanceSearch, search)
        board = resolve_board_path(board_path)
        placement = plan_placement_constraints(board, read_pcb_graph(board),
                                               placement_constraints)
        if "failure" in placement:
            return placement["failure"]
        plan = plan_pad_distance_refinement(
            board, clearance_mm=clearance_mm, grid_mm=search.grid_mm,
            trust_region_mm=search.trust_region_mm,
            max_candidates_per_footprint=search.max_candidates_per_footprint,
            max_rounds=search.max_rounds, min_improvement_mm=search.min_improvement_mm,
            footprint_ids=resolve_footprint_ids(board, footprint_ids),
            placement_constraints=placement["constraints"],
            allow_rotation=allow_rotation, include_plane_nets=include_plane_nets,
            congestion_grid_mm=search.congestion_grid_mm,
            congestion_radius_mm=search.congestion_radius_mm,
            include_silk_extent=include_silk_extent,
        )
        plan.setdefault("context", {}).update(
            {"board_hash": file_sha256(board),
             "design_rules_sha256": design_rules_fingerprint(board),
             **({"placement_constraints_sha256": placement["sha256"]}
                if placement["sha256"] else {})})
        stored = store_plan(board, "plan_pcb_pad_distance_refinement", plan)
        return {**{key: value for key, value in plan.items() if key != "context"},
                "plan": plan_summary(stored)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def refine_pcb_workspace_pad_distance(
    workspace_path: str, plan_id: str, *,
    dry_run: bool = True, run_drc: bool = False,
    response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Replay a ``plan_pcb_pad_distance_refinement`` plan in its workspace.

    dry_run defaults to true: preview only.  Run it before routing; the plan is refused once the
    candidate, its placement constraints or its design rules changed.  ``detail`` carries the
    distance report before and after.
    """
    try:
        return apply_response(refine_pad_distance(new_context(), Path(workspace_path), plan_id, dry_run=dry_run,
                                                  run_drc=run_drc), response_profile, artifact_root=Path(workspace_path))
    except Exception as exc:
        return error_response(exc)
