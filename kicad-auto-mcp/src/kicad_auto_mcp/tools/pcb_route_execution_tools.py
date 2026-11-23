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
from ..pcb.pcb_design_rules import local_clearance_regions
from ..pcb.pcb_object_refs import resolve_pad_ids, resolve_special_profile_pad_refs
from ..pcb.pcb_route_responses import routing_plan_response
from ..pcb.pcb_routing import route_multi_pad_signal
from ..pcb.pcb_routing_gates import require_fine_vias_settled
from ..pcb.pcb_routing_policy import (
    refuse_plane_connected_nets, require_sized_power_rails, resolve_groups,
    resolve_high_speed_keepout, resolve_route_topology, settle_topology_resolution,
    with_design_rules,
)
from ..pcb.pcb_routing_rules import resolve_route_rules
from ..pcb.pcb_special_routing import plan_special_routes, special_route_rules
from ..pcb.pcb_tool_contracts import SpecialRoutingProfile
from ..pcb.pcb_tool_params import (
    HighSpeedKeepout, RouteRules, RouteSearch, SpecialSearch, TopologyStrategy, TuningPair, model_arg,
)
from ..pcb.response_profiles import LargeResponseProfile
from ..app.context import new_context
from ..app.pcb_manual_copper import (ManualCopperIntent, ManualCopperLadder,
                                      list_manual_copper, record_justification)
from ..app.pcb_manual_copper_evidence import Evidence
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
                              response_profile, artifact_root=Path(workspace_path))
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
                                            "route_pcb_workspace_signal"), response_profile, artifact_root=Path(workspace_path))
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
        return apply_response(route_net(new_context(), Path(workspace_path), plan_id, dry_run), response_profile, artifact_root=Path(workspace_path))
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
        return apply_response(route_negotiated(new_context(), Path(workspace_path), plan_id, dry_run), response_profile, artifact_root=Path(workspace_path))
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
    special nets may name a plane layer explicitly. For pairs, selected_layers bounds every leg
    and fallback. Use layer="auto" for a set, or name its sole layer. Pairs use through vias.  ``via_type`` is ``through``,
    ``blind_buried``, ``microvia`` or ``auto``.  Give either net_pad_groups (pad ids or U1.3
    aliases) or nets (net names, "net:<code>" or codes); a v2 pair whose ``pair_nodes`` name
    every pad needs neither.

    Track width: explicit ``track_width_mm`` wins, else the profile's ``trace_width_mm``, else the
    netclass all selected nets share, else Default; ``design_rules.sources`` reports each tier.
    Clearance is the project's, per net (P against N keeps the pair's netclass clearance), as for
    every router; an explicit ``clearance_mm`` only tightens it.
    Courtyard rules from ``add_local_clearance_rule`` apply inside their footprints to the pairs
    their scope covers, as for the ordinary routers (``design_rules.local_clearance_rules``).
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
        routing_rules = special_route_rules(
            board, read_pcb_graph(board), profile, groups, track_width_mm=track_width_mm,
            clearance_mm=clearance_mm, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm)
        rules = routing_rules.design_rules
        plan = plan_special_routes(
            board, profile, groups, routing_rules, search.grid_mm, layer, allow_vias,
            search.allow_diagonal, search.topology_strategy, selected_layers, via_type,
            track_width_source=str(rules["sources"].get("track_width_mm") or "default rule"),
        )
        if pad_ref_resolution:
            plan["pad_ref_resolution"] = pad_ref_resolution
        rules["local_clearance_rules"] = [
            {key: region[key] for key in ("footprint", "clearance_mm", "scope", "layers")}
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
        return apply_response(route_special(new_context(), Path(workspace_path), plan_id, dry_run), response_profile, artifact_root=Path(workspace_path))
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_length_tuning(
    board_path: str, group_ids: list[str] | None = None, *, max_height_mm: float = 1.5,
    partial_ok: bool = False, pairs: list[TuningPair] | None = None,
    clearance_mm: float | None = None,
) -> dict[str, Any]:
    """Plan the least meanders bringing the bound handoff's match groups inside their skew budgets.

    Delay is measured exactly as pcb-review's ``pcb.signal_path.match_group`` measures it, and a
    group already inside its budget asks for nothing.  Only length is added.  A path that cannot
    gain enough is reported in ``groups[].needs[]`` with ``short_mm`` and ``reason``; the plan then
    fails unless ``partial_ok``.  Apply with ``tune_pcb_workspace_length``.

    A group of differential pairs takes ``pairs`` (each pair's profile and pads, as routed): its
    pairs route again together, innermost first (nested U-turns too, unrouted ones included), with
    coupled bumps up to ``max_height_mm``; ``groups[].pairs`` reports each, ``clearance_mm`` as
    for ``plan_pcb_special_routes``.
    """
    try:
        board = resolve_board_path(board_path)
        plan = plan_length_tuning(board, group_ids=group_ids, max_height_mm=max_height_mm,
                                  partial_ok=partial_ok,
                                  pairs=[model_arg(TuningPair, pair).model_dump() for pair in pairs or []],
                                  clearance_mm=clearance_mm)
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
                              response_profile, artifact_root=Path(workspace_path))
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def list_pcb_manual_copper(workspace_path: str, justification_id: str) -> dict[str, Any]:
    """List the justification, live copper geometry and missing object IDs."""
    try:
        return list_manual_copper(Path(workspace_path), justification_id)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def record_pcb_manual_copper_justification(
    workspace_path: str, nets: list[str], region_mm: list[float], intent: ManualCopperIntent,
    evidence: list[Evidence], geometry_facts: list[str],
    render_path: str, reason: str, judgement: str, ladder: ManualCopperLadder | None = None,
) -> dict[str, Any]:
    """Record why hand copper is drawn; ``apply_pcb_workspace_patch(manual_copper_id=...)`` needs it.

    Cite local plan or finding evidence covering every net. Routing intents require the six-step
    ladder. Return/stitching via intents omit it and cite a stitching plan's unmet target.
    The locked patch and review residual refer back to this record and its render.
    """
    try:
        return record_justification(
            new_context(), Path(workspace_path), nets=nets, region_mm=region_mm, intent=intent,
            evidence=evidence, ladder=ladder, geometry_facts=geometry_facts,
            render_path=Path(render_path), reason=reason, judgement=judgement)
    except Exception as exc:
        return error_response(exc)


__all__ = [
    "plan_pcb_length_tuning",
    "plan_pcb_multi_pad_route",
    "plan_pcb_special_routes",
    "list_pcb_manual_copper",
    "record_pcb_manual_copper_justification",
    "route_pcb_workspace_multilayer_signal",
    "route_pcb_workspace_negotiated",
    "route_pcb_workspace_net",
    "route_pcb_workspace_signal",
    "route_pcb_workspace_special",
    "tune_pcb_workspace_length",
]
