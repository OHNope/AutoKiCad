"""PCB MCP tools for the route execution tools workflow slice.

Every ``route_pcb_workspace_*`` tool replays a stored plan by ``plan_id`` (see
:mod:`pcb_plan_apply`); the planners that produce those plans live here and in
:mod:`pcb_routing_plan_tools`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from ..core.read_artifacts import validate_large_response_options
from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_design_rules import local_clearance_regions, resolve_net_clearances
from ..pcb.pcb_object_refs import resolve_pad_ids, resolve_special_profile_pad_refs
from ..pcb.pcb_route_responses import routing_plan_response
from ..pcb.pcb_routing import route_multi_pad_signal
from ..pcb.pcb_routing_gates import require_fine_vias_settled
from ..pcb.pcb_routing_policy import (
    group_net_codes, refuse_plane_connected_nets, require_sized_power_rails, resolve_groups,
    resolve_high_speed_keepout, resolve_route_topology, settle_topology_resolution,
    with_design_rules,
)
from ..pcb.pcb_routing_rules import resolve_route_rules, routing_design_rules, with_net_track_widths
from ..pcb.pcb_special_routing import plan_special_routes
from ..pcb.pcb_tool_contracts import SpecialRoutingProfile
from ..pcb.pcb_via_tiers import net_vias_mm
from ..pcb.pcb_tool_params import (
    HighSpeedKeepout, RouteRules, RouteSearch, SpecialSearch, TopologyStrategy, model_arg,
)
from ..pcb.response_profiles import LargeResponseProfile
from ..app.context import new_context
from ..app.pcb_manual_copper import (ManualCopperIntent, ManualCopperLadder,
                                      record_justification)
from ..app.pcb_routing import route_negotiated, route_net, route_special, route_two_pad, tune_length
from ..pcb.pcb_length_tuning import plan_length_tuning
from ..runtime.projection import ApplyResponseProfile, apply_response
from ..app.pcb_plans import plan_summary, store_plan
from ..runtime.server_core import error_response, resolve_board_path


@mcp.tool()
def route_pcb_workspace_multilayer_signal(
    workspace_path: str, plan_id: str, *,
    dry_run: bool = True, response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Replay a ``plan_pcb_multilayer_signal_route`` plan in its workspace; its two pads must join.

    dry_run defaults to true: preview only.  DRC and the pad connectivity check run on a staged
    copy; refused copper never reaches the candidate.
    """
    try:
        return apply_response(route_two_pad(new_context(), Path(workspace_path), plan_id, dry_run,
                                            "route_pcb_workspace_multilayer_signal"),
                              response_profile)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def route_pcb_workspace_signal(
    workspace_path: str, plan_id: str, *,
    dry_run: bool = True, response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Replay a ``plan_pcb_signal_route`` plan in its workspace; its two pads must join.

    dry_run defaults to true: preview only.  The plan must have been solved against this
    workspace's candidate; a changed candidate, rule set or board constraint refuses the replay
    -- plan again.  DRC and connectivity are judged on a staged copy before anything is written.
    """
    try:
        return apply_response(route_two_pad(new_context(), Path(workspace_path), plan_id, dry_run,
                                            "route_pcb_workspace_signal"), response_profile)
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
                             response_profile: LargeResponseProfile = "compact") -> dict[str, Any]:
    """Plan one deterministic spanning-tree route for a multi-pad ordinary net; apply with ``route_pcb_workspace_net``.

    ``partial_ok`` keeps the edges that routed and reports the rest; the net is still failed and
    such a plan is not applicable.  A net poured on a plane layer is refused
    (``plane_net_use_fanout``).  Omitted ``topology_strategy`` = ``source_rooted_tree`` from a
    ``source_pad_ids`` pad, or for a power-track rail from its power-tree source or single
    ``power_out`` pad, else ``euclidean_mst`` (``topology_resolution`` says which).  ``copper_mode="incremental"`` keeps the net's copper
    and routes only what is missing.  Compact counts the operations; they stay in the stored
    plan (``plan.plan_id``).
    """
    try:
        validate_large_response_options(response_profile, True)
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
            routing_plan_response(board, plan, response_profile,
                                   plan_summary(store_plan(board, "plan_pcb_multi_pad_route", plan))), routing_rules.design_rules)
        if isinstance(response, dict):
            response["topology_resolution"] = topology_resolution
            if keepout_report is not None:
                response["high_speed_keepout"] = keepout_report
        return response
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def route_pcb_workspace_net(
    workspace_path: str, plan_id: str, *,
    dry_run: bool = True, response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Replay a ``plan_pcb_multi_pad_route`` plan in its workspace; every pad must join.

    dry_run defaults to true: preview only.  A plan with any open edge is never applied
    (``plan_not_applicable``).
    """
    try:
        return apply_response(route_net(new_context(), Path(workspace_path), plan_id, dry_run), response_profile)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def route_pcb_workspace_negotiated(
    workspace_path: str, plan_id: str, *,
    dry_run: bool = True, response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Replay a ``plan_pcb_negotiated_routes`` plan in its workspace as one patch.

    dry_run defaults to true: preview only.  The plan names its own nets and was gated by the
    pilot when solved.  DRC (``detail.drc_delta``) and connectivity are judged on a staged copy; a
    refusal writes nothing (``validation_rejected``, ``rejection.check`` names the check).  An
    incomplete plan applies only if solved with ``partial_ok`` and routing at least one
    connection: the routed subset commits with ``complete: false`` and the open connections in
    ``remaining``; otherwise ``plan_not_applicable``.
    """
    try:
        return apply_response(route_negotiated(new_context(), Path(workspace_path), plan_id, dry_run), response_profile)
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
) -> dict[str, Any]:
    """Plan evidence-bound differential, matched, impedance, RF, clock, analog, power, or reference-board bundle routes.

    Apply with ``route_pcb_workspace_special``.  Omitted ``selected_layers`` keeps signals on the
    signal layers and lets a batch of only power (or only ground) nets reach its plane layer;
    special nets may name a plane layer explicitly.  ``via_type`` is ``through``,
    ``blind_buried``, ``microvia`` or ``auto``.  Give either net_pad_groups (pad ids or U1.3
    aliases) or nets (net names, "net:<code>" or codes); a v2 pair whose ``pair_nodes`` name
    every pad needs neither.

    Track width: explicit ``track_width_mm`` wins, else the profile's ``trace_width_mm``, else the
    netclass all selected nets share, else Default; clearance: explicit ``clearance_mm``, else the
    largest netclass clearance of the selected nets when above Default's.
    ``design_rules.sources`` reports each tier.
    Courtyard rules from ``add_local_clearance_rule`` apply inside their footprints, as for the
    ordinary routers (``design_rules.local_clearance_rules``).
    A failed plan (``constraint_not_met``) is evidence only: ``plan.applicable_when_planned``
    false.
    """
    try:
        search = model_arg(SpecialSearch, search)
        board = resolve_board_path(board_path)
        if allow_vias:
            require_fine_vias_settled(board)
        profile, pad_ref_resolution = resolve_special_profile_pad_refs(board, profile)
        nodes = profile.get("pair_nodes")
        if not net_pad_groups and not nets and isinstance(nodes, list) and nodes:
            # The v2 pair's nodes already name every pad, polarity by polarity.
            groups = [[node["positive_pad_id"] for node in nodes],
                      [node["negative_pad_id"] for node in nodes]]
        else:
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
        if clearance_mm is None:
            # KiCad DRC holds the selected nets to their own netclass clearance against each
            # other (P against N at the connector pads), not to Default's.
            classes = resolve_net_clearances(board, values["clearance_mm"], None)
            own = [classes["net_clearances_mm"][str(code)] for code in codes
                   if str(code) in (classes["net_clearances_mm"] or {})]
            if own:
                values["clearance_mm"] = max(own)
                rules["sources"]["clearance_mm"] = "project_netclass_of_selected_nets"
        plan = plan_special_routes(
            board, profile, groups, values["track_width_mm"],
            values["clearance_mm"], search.grid_mm, layer, allow_vias,
            values["via_size_mm"], values["via_drill_mm"],
            search.allow_diagonal, search.topology_strategy, selected_layers, via_type,
            track_width_source=str(rules["sources"].get("track_width_mm") or "default rule"),
        )
        if pad_ref_resolution:
            plan["pad_ref_resolution"] = pad_ref_resolution
        rules["local_clearance_rules"] = [
            {key: region[key] for key in ("footprint", "clearance_mm", "layers")}
            for region in local_clearance_regions(board)]
        return with_design_rules(
            routing_plan_response(board, plan, response_profile,
                                   plan_summary(store_plan(board, "plan_pcb_special_routes", plan))), rules)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def route_pcb_workspace_special(
    workspace_path: str, plan_id: str, *,
    dry_run: bool = True, response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Replay one stored special-route plan after board/workspace/profile binding checks.

    dry_run defaults to true: preview only.  The plan owns its profile, selected pads and
    operations.  The outcome carries connectivity, route metrics, differential quality and the
    DRC delta.  A failed plan returns ``error_code: "plan_not_applicable"`` with its
    ``plan_status``.
    """
    try:
        return apply_response(route_special(new_context(), Path(workspace_path), plan_id, dry_run), response_profile)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_length_tuning(
    board_path: str, group_ids: list[str] | None = None, *, max_height_mm: float = 1.5,
    partial_ok: bool = False,
) -> dict[str, Any]:
    """Plan the least meanders bringing the bound handoff's match groups inside their skew budgets.

    Delay is measured exactly as pcb-review's ``pcb.signal_path.match_group`` measures it, and a
    group already inside its budget asks for nothing.  Only length is added.  A path that cannot
    gain enough is reported in ``groups[].needs[]`` with ``short_mm`` and ``reason``; the plan then
    fails unless ``partial_ok``.  Apply with ``tune_pcb_workspace_length``.
    """
    try:
        board = resolve_board_path(board_path)
        plan = plan_length_tuning(board, group_ids=group_ids, max_height_mm=max_height_mm,
                                  partial_ok=partial_ok)
        envelope = store_plan(board, "plan_pcb_length_tuning", plan)
        return {"success": plan["success"], "status": plan["status"], "groups": plan["groups"],
                "operation_count": len(plan["operations"]),
                **({"failure_reason": plan["failure_reason"]} if not plan["success"] else {}),
                "plan": plan_summary(envelope)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def tune_pcb_workspace_length(
    workspace_path: str, plan_id: str, *,
    dry_run: bool = True, response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Replay a ``plan_pcb_length_tuning`` plan in its workspace.

    dry_run defaults to true.  DRC and a re-measurement of every tuned path on the staged copper
    (it must match the plan) are required.
    """
    try:
        return apply_response(tune_length(new_context(), Path(workspace_path), plan_id, dry_run),
                              response_profile)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def record_pcb_manual_copper_justification(
    workspace_path: str, nets: list[str], region_mm: list[float], intent: ManualCopperIntent,
    failing_plan_ids: list[str], ladder: ManualCopperLadder, geometry_facts: list[str],
    render_path: str, reason: str, judgement: str,
) -> dict[str, Any]:
    """Record why hand copper is drawn; ``apply_pcb_workspace_patch(manual_copper_id=...)`` needs it.

    ``failing_plan_ids`` are stored ``failed``/``partial`` plans of this workspace (a solved one
    is refused); their ``failure_kind`` and open connections on ``nets`` are copied from the plan
    store.  ``ladder`` covers every cheaper repair (``tried`` with its ``plan_ids``, or
    ``not_applicable`` with its ``reason``).  ``geometry_facts`` are what the region slice and the
    ``render_path`` image show; ``reason`` is what no planner can do here, ``judgement`` what the
    hand copper achieves.  Hand copper must stay on ``nets`` inside ``region_mm``.  The record is
    immutable, kept beside the active board, and pcb-review lists its copper as a residual.
    """
    try:
        return record_justification(
            new_context(), Path(workspace_path), nets=nets, region_mm=region_mm, intent=intent,
            failing_plan_ids=failing_plan_ids, ladder=ladder, geometry_facts=geometry_facts,
            render_path=Path(render_path), reason=reason, judgement=judgement)
    except Exception as exc:
        return error_response(exc)


__all__ = [
    "plan_pcb_length_tuning",
    "plan_pcb_multi_pad_route",
    "plan_pcb_special_routes",
    "record_pcb_manual_copper_justification",
    "route_pcb_workspace_multilayer_signal",
    "route_pcb_workspace_negotiated",
    "route_pcb_workspace_net",
    "route_pcb_workspace_signal",
    "route_pcb_workspace_special",
    "tune_pcb_workspace_length",
]
