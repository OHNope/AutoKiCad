"""PCB MCP tools for the route execution tools workflow slice.

Every ``route_pcb_workspace_*`` tool replays a stored plan by ``plan_id`` (see
:mod:`pcb_plan_apply`); the planners that produce those plans live here and in
:mod:`pcb_routing_plan_tools`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_design_rules import local_clearance_regions
from ..pcb.pcb_object_refs import resolve_pad_ids, resolve_special_profile_pad_refs
from ..pcb.pcb_plan_apply import apply_net_plan, apply_two_pad_plan, require_plan_kind
from ..pcb.pcb_route_responses import routing_mutation_response, routing_plan_response
from ..pcb.pcb_routing import route_multi_pad_signal
from ..pcb.pcb_routing_gates import require_fine_vias_settled
from ..pcb.pcb_routing_policy import (
    group_net_codes, refuse_plane_connected_nets, require_sized_power_rails, resolve_groups,
    resolve_high_speed_keepout, resolve_route_topology, settle_topology_resolution,
    with_design_rules,
)
from ..pcb.pcb_routing_rules import resolve_route_rules, routing_design_rules, with_net_track_widths
from ..pcb.pcb_special_routing import plan_special_routes, route_workspace_special
from ..pcb.pcb_tool_contracts import SpecialRoutingProfile
from ..pcb.pcb_via_tiers import net_vias_mm
from ..pcb.pcb_tool_params import (
    HighSpeedKeepout, RouteRules, RouteSearch, SpecialSearch, TopologyStrategy, model_arg,
)
from ..pcb.pcb_workspace_operations import route_workspace_negotiated
from ..pcb.response_profiles import LargeResponseProfile, validate_large_response_options
from ..runtime.server_core import error_response, resolve_board_path


@mcp.tool()
def route_pcb_workspace_multilayer_signal(
    workspace_path: str, plan_id: str, *, expected_plan_sha256: str | None = None,
    dry_run: bool = True, run_drc: bool = True,
    response_profile: LargeResponseProfile = "compact", artifact_backed: bool = True,
) -> dict[str, Any]:
    """Replay a ``plan_pcb_multilayer_signal_route`` plan in its workspace, then check its pads.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = apply_two_pad_plan(Path(workspace_path), plan_id, expected_plan_sha256,
                                    dry_run, run_drc, "route_pcb_workspace_multilayer_signal")
        return routing_mutation_response(workspace_path, result, response_profile,
                                          artifact_backed, kind="pcb-multilayer-route")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def route_pcb_workspace_signal(workspace_path: str, plan_id: str, *,
                               expected_plan_sha256: str | None = None,
                               dry_run: bool = True, run_drc: bool = True,
                               response_profile: LargeResponseProfile = "compact",
                               artifact_backed: bool = True) -> dict[str, Any]:
    """Replay a ``plan_pcb_signal_route`` plan in its workspace, then check its two pads.

    dry_run defaults to true: preview only; check ``applied``.  The plan must have been solved
    against this workspace's candidate; a changed candidate, rule set or board constraint
    refuses the replay -- plan again.
    """
    try:
        result = apply_two_pad_plan(Path(workspace_path), plan_id, expected_plan_sha256,
                                    dry_run, run_drc, "route_pcb_workspace_signal")
        return routing_mutation_response(workspace_path, result, response_profile,
                                          artifact_backed, kind="pcb-signal-route")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_multi_pad_route(board_path: str, pad_ids: list[str], *,
                             rules: RouteRules | None = None,
                             layer: str = "auto", allow_vias: bool = True,
                             topology_strategy: TopologyStrategy | None = None,
                             source_pad_ids: list[str] | None = None,
                             partial_ok: bool = False,
                             copper_mode: Literal["incremental", "replace"] = "incremental",
                             high_speed_keepout: HighSpeedKeepout | None = None,
                             search: RouteSearch | None = None,
                             response_profile: LargeResponseProfile = "compact",
                             artifact_backed: bool = True) -> dict[str, Any]:
    """Plan one deterministic spanning-tree route for a multi-pad ordinary net; apply with ``route_pcb_workspace_net``.

    ``partial_ok`` keeps the edges that routed and reports the rest; the net is still failed and
    such a plan is not applicable.  A net poured on a plane layer is refused
    (``plane_net_use_fanout``).  Omitted ``topology_strategy`` = ``source_rooted_tree`` from a
    ``source_pad_ids`` pad, or for a power-track rail from its power-tree source or single
    ``power_out`` pad, else ``euclidean_mst`` (``topology_resolution`` says which).  ``copper_mode="incremental"`` keeps the net's copper
    and routes only what is missing.  Compact counts the operations; they stay in
    ``plan_artifact``.
    """
    try:
        validate_large_response_options(response_profile, artifact_backed)
        rules, search = model_arg(RouteRules, rules), model_arg(RouteSearch, search)
        keepout_request = (model_arg(HighSpeedKeepout, high_speed_keepout)
                           if high_speed_keepout is not None else None)
        board = resolve_board_path(board_path)
        pad_ids = resolve_pad_ids(board, pad_ids)
        source_pad_ids = resolve_pad_ids(board, source_pad_ids) if source_pad_ids else None
        graph = read_pcb_graph(board)
        if allow_vias:
            require_fine_vias_settled(board, graph)
        refuse_plane_connected_nets(graph, [pad_ids])
        keepout, keepout_report = resolve_high_speed_keepout(
            graph, keepout_request.nets if keepout_request else None,
            keepout_request.keepout_mm if keepout_request else None,
            keepout_request.exempt_nets if keepout_request else None)
        routing_rules = resolve_route_rules(board, graph, rules, high_speed_keepout=keepout)
        require_sized_power_rails(graph, [pad_ids], routing_rules.design_rules,
                                   rules.net_track_widths_mm)
        topology_strategy, source_pad_ids, topology_options, topology_resolution = \
            resolve_route_topology(board, graph, [pad_ids], topology_strategy, source_pad_ids,
                                   routing_rules.net_track_widths_mm,
                                   routing_rules.track_width_mm)
        plan = route_multi_pad_signal(board, pad_ids, grid_mm=search.grid_mm, layer=layer,
                                      max_expansions=search.max_expansions,
                                      allow_vias=allow_vias,
                                      topology_strategy=topology_strategy,
                                      allow_diagonal=search.allow_diagonal,
                                      partial_ok=partial_ok, source_pad_ids=source_pad_ids,
                                      copper_mode=copper_mode,
                                      topology_options=topology_options, rules=routing_rules)
        topology_resolution = settle_topology_resolution(topology_resolution, plan,
                                                          topology_options, graph)
        routing_rules.stamp(plan, board)
        response = with_design_rules(
            routing_plan_response(board, plan, response_profile, artifact_backed,
                                   kind="pcb-multi-pad-route-plan"), routing_rules.design_rules)
        if isinstance(response, dict):
            response["topology_resolution"] = topology_resolution
            if keepout_report is not None:
                response["high_speed_keepout"] = keepout_report
        return response
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def route_pcb_workspace_net(workspace_path: str, plan_id: str, *,
                            expected_plan_sha256: str | None = None,
                            dry_run: bool = True, run_drc: bool = True,
                            response_profile: LargeResponseProfile = "compact",
                            artifact_backed: bool = True) -> dict[str, Any]:
    """Replay a ``plan_pcb_multi_pad_route`` plan in its workspace, then check every pad joins.

    dry_run defaults to true: preview only; check ``applied``.  A plan with any open edge is
    never applied (``plan_not_applicable``).
    """
    try:
        result = apply_net_plan(Path(workspace_path), plan_id, expected_plan_sha256,
                                dry_run, run_drc)
        return routing_mutation_response(workspace_path, result, response_profile,
                                          artifact_backed, kind="pcb-net-route")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def route_pcb_workspace_negotiated(workspace_path: str, plan_id: str, *,
                                   expected_plan_sha256: str | None = None,
                                   dry_run: bool = True, run_drc: bool = True,
                                   response_profile: LargeResponseProfile = "compact",
                                   artifact_backed: bool = True) -> dict[str, Any]:
    """Replay a ``plan_pcb_negotiated_routes`` plan in its workspace as one patch.

    dry_run defaults to true: preview only; check ``applied``.  The plan names its own nets and
    was gated by the pilot when solved.  Connectivity is ``gate.connected``/
    ``gate.per_net_connections``; DRC is ``gate.drc_delta`` (``gate.zones_stale`` = stale fill
    discounted until refill).  A blocking ``gate.drc_delta`` or an open routed connection is
    rolled back (``rolled_back: true``, ``status: "drc_rejected"``/``"connectivity_rejected"``).
    An incomplete plan applies only if solved with ``partial_ok`` and
    routing at least one connection: the routed subset commits with ``status:
    "partially_routed"``, ``complete: false`` and the open ``unrouted_connections``; otherwise
    nothing is written (``error_code: "plan_not_applicable"``).
    """
    try:
        require_plan_kind(plan_id, "route_pcb_workspace_negotiated")
        result = route_workspace_negotiated(Path(workspace_path), plan_id, expected_plan_sha256,
                                            dry_run, run_drc)
        if isinstance(result, dict) and result.get("status") == "not_applied" \
                and result.get("reason") in {"plan_failed", "nothing_routed",
                                             "routing_style_gate_failed"}:
            stored = result.get("plan") if isinstance(result.get("plan"), dict) else {}
            result = {**result, "error_code": "plan_not_applicable",
                      "plan_status": stored.get("status") or "constraint_not_met"}
        return routing_mutation_response(workspace_path, result, response_profile,
                                          artifact_backed, kind="pcb-negotiated-route")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_special_routes(
    board_path: str, profile: SpecialRoutingProfile,
    net_pad_groups: list[list[str]] | None = None, *,
    nets: list[str] | None = None,
    track_width_mm: float | None = None, clearance_mm: float | None = None,
    via_size_mm: float | None = None, via_drill_mm: float | None = None,
    layer: str = "auto", allow_vias: bool = True,
    selected_layers: list[str] | None = None, via_type: str = "through",
    search: SpecialSearch | None = None,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Plan evidence-bound differential, matched, impedance, RF, clock, analog, power, or reference-board bundle routes.

    Apply with ``route_pcb_workspace_special``.  Omitted ``selected_layers`` keeps signals on the
    signal layers and lets a batch of only power (or only ground) nets reach its plane layer;
    special nets may name a plane layer explicitly.  ``via_type`` is ``through``,
    ``blind_buried``, ``microvia`` or ``auto``.  Give either net_pad_groups (pad ids or U1.3
    aliases) or nets (net names, "net:<code>" or codes).

    Track width: explicit ``track_width_mm`` wins, else the profile's ``trace_width_mm``, else the
    netclass all selected nets share, else Default; ``design_rules.sources`` reports each tier.
    Courtyard rules from ``add_local_clearance_rule`` apply inside their footprints, as for the
    ordinary routers (``design_rules.local_clearance_rules``).
    A failed plan (``constraint_not_met``) is evidence only: ``plan_artifact.applicable`` false.
    """
    try:
        search = model_arg(SpecialSearch, search)
        board = resolve_board_path(board_path)
        if allow_vias:
            require_fine_vias_settled(board)
        profile, pad_ref_resolution = resolve_special_profile_pad_refs(board, profile)
        groups = resolve_groups(board, net_pad_groups, nets)
        rules = routing_design_rules(board, track_width_mm=track_width_mm,
                                     clearance_mm=clearance_mm, via_size_mm=via_size_mm,
                                     via_drill_mm=via_drill_mm)
        values = rules["values"]
        graph = read_pcb_graph(board)
        fine = net_vias_mm(board, graph) or {}
        codes = group_net_codes(graph, groups)
        if codes and all(str(code) in fine for code in codes):
            # Every selected net is a fine-via net: the special router drops that via.
            via = fine[str(codes[0])]
            values["via_size_mm"], values["via_drill_mm"] = via["size_mm"], via["drill_mm"]
            rules["sources"]["via_size_mm"] = rules["sources"]["via_drill_mm"] = "fine_via_rule"
        if track_width_mm is None:
            # A special net's width is its own rule, not the Default class: the profile's
            # declared trace width wins, else the netclass every selected net shares (a MIPI
            # pair's 100 ohm class).  Routing a declared 0.2258 mm pair at Default 0.2 mm
            # silently breaks the impedance the profile exists to hold.
            declared = profile.get("trace_width_mm") if isinstance(profile, dict) else None
            per_net = with_net_track_widths(rules, board, None) or {}
            shared = {per_net.get(str(code)) for code in codes}
            if isinstance(declared, (int, float)) and not isinstance(declared, bool) and declared > 0:
                values["track_width_mm"] = float(declared)
                rules["sources"]["track_width_mm"] = "special_profile"
            elif len(shared) == 1 and None not in shared:
                values["track_width_mm"] = float(shared.pop())
                rules["sources"]["track_width_mm"] = "project_netclass_of_selected_nets"
        plan = plan_special_routes(
            board, profile, groups, values["track_width_mm"],
            values["clearance_mm"], search.grid_mm, layer, allow_vias,
            values["via_size_mm"], values["via_drill_mm"],
            search.allow_diagonal, search.topology_strategy, selected_layers, via_type,
        )
        if pad_ref_resolution:
            plan["pad_ref_resolution"] = pad_ref_resolution
        rules["local_clearance_rules"] = [
            {key: region[key] for key in ("footprint", "clearance_mm", "layers")}
            for region in local_clearance_regions(board)]
        return with_design_rules(
            routing_plan_response(board, plan, response_profile, artifact_backed,
                                   kind="pcb-special-route-plan"), rules)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def route_pcb_workspace_special(
    workspace_path: str, plan_id: str, *,
    expected_plan_sha256: str | None = None,
    dry_run: bool = True, run_drc: bool = True,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Replay one stored special-route plan after board/workspace/profile binding checks.

    dry_run defaults to true: preview only; check ``applied``.  The plan owns its profile,
    selected pads and operations.  The receipt includes connectivity, length/skew/vias,
    differential quality and DRC delta.  A failed plan returns
    ``error_code: "plan_not_applicable"`` with its ``plan_status``.
    """
    try:
        require_plan_kind(plan_id, "route_pcb_workspace_special")
        result = route_workspace_special(Path(workspace_path), plan_id, expected_plan_sha256,
                                         dry_run, run_drc)
        return routing_mutation_response(workspace_path, result, response_profile,
                                          artifact_backed, kind="pcb-special-route")
    except Exception as exc:
        return error_response(exc)

__all__ = [
    "plan_pcb_multi_pad_route",
    "plan_pcb_special_routes",
    "route_pcb_workspace_multilayer_signal",
    "route_pcb_workspace_negotiated",
    "route_pcb_workspace_net",
    "route_pcb_workspace_signal",
    "route_pcb_workspace_special",
]
