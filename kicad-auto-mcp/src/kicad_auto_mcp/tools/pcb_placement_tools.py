"""PCB MCP tools for the placement repair workflow slice.

Each ``plan_pcb_*`` repair planner solves the footprint move *and* the reroute of every net it
disturbs, so the stored plan is the whole transaction; each ``repair_pcb_workspace_*`` tool only
replays that plan by ``plan_id`` (see :mod:`pcb_plan_apply`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_object_refs import resolve_footprint_ids
from ..pcb.pcb_placement_loop import plan_placement_repair_loop
from ..pcb.pcb_plan_apply import (
    apply_repair_plan, displacement_plan_receipt, persist_plan, plan_with_reroute,
)
from ..pcb.pcb_repair import plan_joint_displacement, plan_local_displacement
from ..pcb.pcb_route_responses import routing_mutation_response, shape_route_response_object_ids
from ..pcb.pcb_routing_gates import require_fine_vias_settled
from ..pcb.pcb_routing_policy import resolve_groups
from ..pcb.pcb_tool_params import (
    DisplacementSearch, PlacementLoopSearch, RerouteOptions, RouteRules, model_arg,
)
from ..pcb.response_profiles import LargeResponseProfile
from ..runtime.server_core import error_response, resolve_board_path

def _repair_plan(board_path: str, kind: str, groups_input: tuple[Any, Any], rules: Any,
                 allow_vias: bool, search: Any, search_type: type, reroute: Any,
                 style_profile: dict[str, Any] | None, placement_constraints: Any,
                 plan_moves) -> dict[str, Any]:
    board = resolve_board_path(board_path)
    if allow_vias:
        require_fine_vias_settled(board)  # the reroute drops vias
    rules = model_arg(RouteRules, rules)
    search = model_arg(search_type, search)
    groups = resolve_groups(board, *groups_input)
    plan = plan_with_reroute(
        board, groups=groups, placement_constraints=placement_constraints, rules=rules,
        allow_vias=allow_vias, reroute=model_arg(RerouteOptions, reroute),
        grid_mm=search.grid_mm, style_profile=style_profile,
        plan_moves=lambda constraints, routing_rules, compiled: plan_moves(
            board, groups, constraints, routing_rules, compiled, search))
    receipt = displacement_plan_receipt(plan)
    receipt["plan_artifact"] = persist_plan(board, kind, plan)
    return shape_route_response_object_ids(board, receipt)


@mcp.tool()
def plan_pcb_placement_repair_loop(
    board_path: str, net_pad_groups: list[list[str]] | None = None, *,
    nets: list[str] | None = None,
    placement_constraints: list[dict[str, Any]] | None = None,
    rotation_candidates_deg: list[float] | None = None,
    allow_position_swap: bool = False,
    rules: RouteRules | None = None, allow_vias: bool = True,
    style_profile: dict[str, Any] | None = None,
    search: PlacementLoopSearch | None = None,
    reroute: RerouteOptions | None = None,
) -> dict[str, Any]:
    """Iterate congestion-driven displacement and plan the best snapshot plus its reroute.

    Escalates from one footprint to the blocking cluster, stops on no-improvement and rolls back
    to the best round.  The board is never modified; apply with
    ``repair_pcb_workspace_placement_loop``.
    Give either net_pad_groups (pad ids or U1.3 aliases) or nets (net names, "net:<code>" or
    codes); solve against the workspace candidate for an applicable plan.
    """
    try:
        def moves(board, groups, constraints, routing_rules, compiled, search):
            return plan_placement_repair_loop(
                board, groups, routing_rules,
                search.grid_mm, search.coarse_grid_mm, search.trust_region_mm,
                search.max_rounds, search.no_improvement_rounds, search.max_candidates,
                constraints, allow_vias, compiled,
                search.joint_cluster_size, rotation_candidates_deg, allow_position_swap)

        return _repair_plan(board_path, "pcb-placement-repair-loop-plan", (net_pad_groups, nets),
                            rules, allow_vias, search, PlacementLoopSearch, reroute,
                            style_profile, placement_constraints, moves)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def repair_pcb_workspace_placement_loop(
    workspace_path: str, plan_id: str, *, expected_plan_sha256: str | None = None,
    dry_run: bool = True, run_drc: bool = True,
    response_profile: LargeResponseProfile = "compact", artifact_backed: bool = True,
) -> dict[str, Any]:
    """Replay a ``plan_pcb_placement_repair_loop`` plan (moves plus reroute) in its workspace.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = apply_repair_plan(Path(workspace_path), plan_id, expected_plan_sha256,
                                   dry_run, run_drc, "repair_pcb_workspace_placement_loop")
        return routing_mutation_response(workspace_path, result, response_profile,
                                          artifact_backed, kind="pcb-placement-loop")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_local_displacement(
    board_path: str, layout_feedback: dict[str, Any],
    net_pad_groups: list[list[str]] | None = None, *,
    nets: list[str] | None = None,
    footprint_ids: list[str] | None = None,
    placement_constraints: list[dict[str, Any]] | None = None,
    rules: RouteRules | None = None, allow_vias: bool = True,
    style_profile: dict[str, Any] | None = None,
    search: DisplacementSearch | None = None,
    reroute: RerouteOptions | None = None,
) -> dict[str, Any]:
    """Plan a bounded local footprint displacement from routing feedback, plus its reroute.

    A style_profile.v1 prices the move's collateral through its repair_strategy tier.  Apply with
    ``repair_pcb_workspace_local_displacement``.
    Give either net_pad_groups (pad ids or U1.3 aliases) or nets (net names, "net:<code>" or
    codes); solve against the workspace candidate for an applicable plan.
    """
    try:
        def moves(board, groups, constraints, routing_rules, compiled, search):
            return plan_local_displacement(
                board, layout_feedback, groups, routing_rules, search.grid_mm,
                search.coarse_grid_mm, search.trust_region_mm, search.max_candidates,
                resolve_footprint_ids(board, footprint_ids), constraints,
                allow_vias, compiled)

        return _repair_plan(board_path, "pcb-local-displacement-plan", (net_pad_groups, nets),
                            rules, allow_vias, search, DisplacementSearch, reroute,
                            style_profile, placement_constraints, moves)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def repair_pcb_workspace_local_displacement(
    workspace_path: str, plan_id: str, *, expected_plan_sha256: str | None = None,
    dry_run: bool = True, run_drc: bool = True,
    response_profile: LargeResponseProfile = "compact", artifact_backed: bool = True,
) -> dict[str, Any]:
    """Replay a ``plan_pcb_local_displacement`` plan (move plus reroute) in its workspace.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = apply_repair_plan(Path(workspace_path), plan_id, expected_plan_sha256,
                                   dry_run, run_drc, "repair_pcb_workspace_local_displacement")
        return routing_mutation_response(workspace_path, result, response_profile,
                                          artifact_backed, kind="pcb-local-displacement")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_joint_displacement(
    board_path: str, footprint_ids: list[str],
    net_pad_groups: list[list[str]] | None = None, *,
    nets: list[str] | None = None,
    placement_constraints: list[dict[str, Any]] | None = None,
    rotation_candidates_deg: list[float] | None = None,
    allow_position_swap: bool = False,
    rules: RouteRules | None = None, allow_vias: bool = True,
    style_profile: dict[str, Any] | None = None,
    search: DisplacementSearch | None = None,
    reroute: RerouteOptions | None = None,
) -> dict[str, Any]:
    """Plan a bounded joint move/rotation/swap of exact footprints, plus its reroute.

    A joint move destroys the incident copper of every footprint it touches, so the profile's
    repair_strategy tier matters more here than for a single move.  Apply with
    ``repair_pcb_workspace_joint_displacement``.
    Give either net_pad_groups (pad ids or U1.3 aliases) or nets (net names, "net:<code>" or
    codes); solve against the workspace candidate for an applicable plan.
    """
    try:
        def moves(board, groups, constraints, routing_rules, compiled, search):
            return plan_joint_displacement(
                board, resolve_footprint_ids(board, footprint_ids), groups,
                routing_rules, search.grid_mm,
                search.coarse_grid_mm, search.trust_region_mm, search.max_candidates,
                constraints, rotation_candidates_deg, allow_position_swap,
                allow_vias, compiled)

        return _repair_plan(board_path, "pcb-joint-displacement-plan", (net_pad_groups, nets),
                            rules, allow_vias, search, DisplacementSearch, reroute,
                            style_profile, placement_constraints, moves)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def repair_pcb_workspace_joint_displacement(
    workspace_path: str, plan_id: str, *, expected_plan_sha256: str | None = None,
    dry_run: bool = True, run_drc: bool = True,
    response_profile: LargeResponseProfile = "compact", artifact_backed: bool = True,
) -> dict[str, Any]:
    """Replay a ``plan_pcb_joint_displacement`` plan (moves plus reroute) in its workspace.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = apply_repair_plan(Path(workspace_path), plan_id, expected_plan_sha256,
                                   dry_run, run_drc, "repair_pcb_workspace_joint_displacement")
        return routing_mutation_response(workspace_path, result, response_profile,
                                          artifact_backed, kind="pcb-joint-displacement")
    except Exception as exc:
        return error_response(exc)

__all__ = [
    "plan_pcb_joint_displacement",
    "plan_pcb_local_displacement",
    "plan_pcb_placement_repair_loop",
    "repair_pcb_workspace_joint_displacement",
    "repair_pcb_workspace_local_displacement",
    "repair_pcb_workspace_placement_loop",
]
