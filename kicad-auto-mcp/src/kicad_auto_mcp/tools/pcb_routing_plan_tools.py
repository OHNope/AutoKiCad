"""PCB MCP tools for the routing plan tools workflow slice."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from ..core.hash_utils import sha256_ref
from ..core.read_artifacts import validate_large_response_options
from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_layer_roles import resolve_routing_layers
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_acid_angle import detect_acid_angles, resolve_dimensions
from ..pcb.pcb_connector_underbody import board_connector_underbody
from ..pcb.pcb_footprint_wrap import detect_footprint_wraps
from ..pcb.pcb_net_selection import resolve_net_codes
from ..pcb.pcb_object_refs import resolve_object_ids, resolve_pad_id, resolve_pad_ids
from ..pcb.pcb_render import render_pcb_region as render_pcb_region_core
from ..pcb.pcb_review_helpers import (
    DEFAULT_ACID_GEOMETRY_HALF_SIZE_MM, DEFAULT_ACID_GEOMETRY_WIDTH_PX,
    attach_local_geometry_screenshots,
)
from ..pcb.pcb_route_responses import evaluator_response, routing_plan_response, shape_route_response_object_ids
from ..pcb.pcb_routing_engine import local_channels, max_time_budget_ms
from ..pcb.pcb_routing_review import evaluate_differential_pairs, evaluate_route_quality
from ..pcb.pcb_routing import (
    failure_reason_or_default, pair_net_codes, plan_global_routes, route_negotiated_signals,
    route_two_pad_signal,
)
from ..pcb.pcb_route_guides import guides_request, planes_request
from ..pcb.pcb_routing_errors import fail_closed_incomplete_route
from ..pcb.pcb_routing_gates import (
    PILOT_MAX_NETS, PilotPassRequired, recommend_pilot_budget, record_pilot,
    require_fine_vias_settled, require_pilot,
)
from ..pcb.pcb_routing_policy import (
    group_net_codes, pilot_verdict, preflight_differential_pair_declarations,
    refuse_plane_connected_nets, require_sized_power_rails, require_time_budget_within_transport,
    resolve_groups, resolve_high_speed_keepout, resolve_negotiated_route_order, resolve_region,
    resolve_route_topology, routing_scope_audit, settle_topology_resolution, with_design_rules,
    with_guidance_usable,
)
from ..pcb.pcb_routing_rules import (resolve_route_rules, resolve_routing_rules,
                                     routing_design_rules)
from ..pcb.pcb_spatial_diagnostics import (
    connection_spatial_context_shaped, obstacle_shaped, with_seal_lever_analysis,
)
from ..pcb.pcb_pad_aliases import resolve_pad_refs
from ..pcb.pcb_style import compile_style_profile, registry_manifest
from ..pcb.pcb_timing_budget import board_delays, pair_skew_budget, skew_limit_mm
from ..pcb.pcb_tool_contracts import DifferentialPairDeclaration, ParallelCriterion
from ..pcb.pcb_tool_params import (
    EscapeOptions, GlobalSearch, HighSpeedKeepout, NegotiatedPair, NegotiatedSearch, RouteRules,
    RouteSearch, TopologyStrategy, model_arg,
)
from ..pcb.response_profiles import LargeResponseProfile
from ..app.policies import PCB_DIFFERENTIAL_PAIRS, ROUTE_QUALITY, advisory_unavailable, found
from ..core.outcome import CheckEvidence
from ..runtime.projection import validation_summary
from ..app.pcb_plans import plan_summary, store_plan
from ..runtime.server_core import error_response, resolve_board_path


def _two_pad_plan(board_path: str, start_pad_id: str, end_pad_id: str, rules: Any,
                  search: Any, *, layer: str, allow_vias: bool,
                  selected_layers: list[str] | None = None,
                  via_type: str = "through") -> tuple[Path, dict[str, Any], dict[str, Any]]:
    """Solve one two-pad route under the shared rule resolution and stamp its bindings."""
    rules, search = model_arg(RouteRules, rules), model_arg(RouteSearch, search)
    board = resolve_board_path(board_path)
    if allow_vias:
        require_fine_vias_settled(board)
    start_pad_id = resolve_pad_id(board, start_pad_id)
    end_pad_id = resolve_pad_id(board, end_pad_id)
    routing_rules = resolve_route_rules(board, read_pcb_graph(board), rules)
    plan = route_two_pad_signal(
        board, start_pad_id, end_pad_id, grid_mm=search.grid_mm, layer=layer,
        max_expansions=search.max_expansions, allow_vias=allow_vias,
        allow_diagonal=search.allow_diagonal, selected_layers=selected_layers,
        via_type=via_type, rules=routing_rules)
    routing_rules.stamp(plan, board)
    return board, plan, routing_rules.design_rules


@mcp.tool()
def plan_pcb_signal_route(board_path: str, start_pad_id: str, end_pad_id: str, *,
                          rules: RouteRules | None = None, layer: str = "auto",
                          allow_vias: bool = True, search: RouteSearch | None = None,
                          response_profile: LargeResponseProfile = "compact") -> dict[str, Any]:
    """Plan one deterministic two-pad route; apply it with ``route_pcb_workspace_signal``.

    ``layer="auto"``/``allow_vias=True`` match the negotiated router.  Forcing one layer on a
    two-layer board is a restriction, not a safe default (measured: 18/25 connections in 156 s
    without vias versus 20/25 in 8.8 s with them); pass ``layer="F.Cu"``, ``allow_vias=false``
    only when single-layer copper is the requirement.  Solve against the workspace candidate to
    get an applicable plan.  Compact keeps the verdict and counts the operations; they stay in
    the stored plan (``plan.plan_id``; ``summary`` inlines them).
    """
    try:
        validate_large_response_options(response_profile, True)
        board, plan, resolved = _two_pad_plan(board_path, start_pad_id, end_pad_id, rules,
                                              search, layer=layer, allow_vias=allow_vias)
        return with_design_rules(
            routing_plan_response(board, plan, response_profile,
                                   plan_summary(store_plan(board, "plan_pcb_signal_route", plan))), resolved)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_multilayer_signal_route(
    board_path: str, start_pad_id: str, end_pad_id: str, selected_layers: list[str], *,
    via_type: str = "through", rules: RouteRules | None = None,
    search: RouteSearch | None = None,
    response_profile: LargeResponseProfile = "compact",
) -> dict[str, Any]:
    """Plan a route across an explicit copper-layer set; apply with ``route_pcb_workspace_multilayer_signal``.

    Plane-typed layers (default In1.Cu ground, In2.Cu power) accept only their own nets.
    ``via_type``: ``through``, ``blind_buried``, ``microvia`` or ``auto`` (legal class per
    transition).
    """
    try:
        validate_large_response_options(response_profile, True)
        board, plan, resolved = _two_pad_plan(
            board_path, start_pad_id, end_pad_id, rules, search, layer="auto",
            allow_vias=True, selected_layers=selected_layers, via_type=via_type)
        return with_design_rules(
            routing_plan_response(board, plan, response_profile,
                                   plan_summary(store_plan(board, "plan_pcb_multilayer_signal_route", plan))), resolved)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_global_routes(board_path: str,
                           net_pad_groups: list[list[str]] | None = None,
                           *,
                           nets: list[str] | None = None,
                           track_width_mm: float | None = None,
                           clearance_mm: float | None = None,
                           via_size_mm: float | None = None,
                           layers: list[str] | None = None, allow_vias: bool = True,
                           resource_feedback: dict[str, int] | None = None,
                           search: GlobalSearch | None = None,
                           response_profile: LargeResponseProfile = "compact") -> dict[str, Any]:
    """Estimate coarse corridors and congestion for selected ordinary signal nets (no copper).

    ``success`` reports whether the coarse plan is conflict-free, which is not the same question as
    whether its output is usable: a ``congested`` plan still emits corridors, a route order and
    the overflowing cells (``overflow_resource_feedback``, passed back as ``resource_feedback``).
    Read ``guidance_usable`` to tell those apart.  The compact profile summarizes the per-net corridor geometry behind counts
    and leaves it addressable through ``response_artifact``.

    Give either net_pad_groups (pad ids or U1.3 aliases) or nets (net names, "net:<code>" or codes),
    which the server expands against this board.  Omitted widths/clearance/via size resolve from
    the project's netclasses (``design_rules.sources``).
    """
    try:
        validate_large_response_options(response_profile, True)
        search = model_arg(GlobalSearch, search)
        board = resolve_board_path(board_path)
        groups = resolve_groups(board, net_pad_groups, nets)
        graph = read_pcb_graph(board)
        if allow_vias:
            require_fine_vias_settled(board, graph)
        routing_rules = resolve_routing_rules(board, graph, track_width_mm=track_width_mm,
                                              clearance_mm=clearance_mm, via_size_mm=via_size_mm)
        plan = plan_global_routes(
            board, groups, routing_rules, search.coarse_grid_mm, layers, allow_vias,
            search.via_cost, search.capacity, search.max_iterations,
            search.max_expansions_per_connection, search.present_penalty,
            search.history_penalty, resource_feedback,
        )
        if plan.get("success") is False and plan.get("status") != "congested":
            plan["failure_reason"] = failure_reason_or_default(plan, "global route planning failed")
            plan["failure_kind"] = plan.get("failure_kind") or "geometry"
        plan["routing_scope"] = routing_scope_audit(
            graph, set(group_net_codes(graph, groups)),
        )
        return with_design_rules(
            routing_plan_response(board, with_guidance_usable(plan),
                                   response_profile, kind="pcb-global-route-report"), routing_rules.design_rules)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def plan_pcb_negotiated_routes(board_path: str,
                               net_pad_groups: list[list[str]] | None = None,
                               *,
                               nets: list[str] | None = None,
                               route_order: list[str] | None = None,
                               rules: RouteRules | None = None,
                               layer: str = "auto", allow_vias: bool = True,
                               selected_layers: list[str] | None = None,
                               via_type: str = "through",
                               partial_ok: bool = False,
                               copper_mode: Literal["incremental", "replace"] = "incremental",
                               ripup_object_ids: list[str] | None = None,
                               ripup_nets: list[str] | None = None,
                               topology_strategy: TopologyStrategy | None = None,
                               source_pad_ids: list[str] | None = None,
                               style_profile: dict[str, Any] | None = None,
                               escape: EscapeOptions | None = None,
                               high_speed_keepout: HighSpeedKeepout | None = None,
                               search: NegotiatedSearch | None = None,
                               differential_pairs: list[NegotiatedPair] | None = None,
                               time_budget_ms: int = 100_000,
                               adaptive_pilot_retry: bool = False,
                               response_profile: LargeResponseProfile = "compact") -> dict[str, Any]:
    """Plan bounded negotiated routes for selected ordinary nets; apply with ``route_pcb_workspace_negotiated``.

    Choose ``nets`` or ``net_pad_groups`` (``U1.3`` aliases).  Compact output keeps verdicts and
    repair evidence; ``unrouted_connections`` is the canonical open list.  ``partial_ok`` lets the
    apply commit the routed subset.  More than three nets requires the board-hash pilot.  Hard
    fabrication rules go in ``rules``; ``style_profile`` carries soft costs only.
    ``time_budget_ms`` must stay 10 s under the transport timeout
    (``KICAD_AUTO_ROUTING_TIMEOUT_S``, default 120 s).  Omit ``selected_layers`` to keep
    signals off plane-typed copper; an explicit plane layer for an ordinary signal fails closed.
    ``via_type``: ``through``, ``blind_buried``, ``microvia`` or ``auto``.  A net poured on a plane
    layer is refused (``plane_net_use_fanout``).  ``source_pad_ids`` root only the nets that
    contain them; a power-track rail is also rooted at its power-tree source or single
    ``power_out`` pad.  Omitted ``topology_strategy`` = ``source_rooted_tree`` for rooted nets,
    ``euclidean_mst`` for the rest.  ``copper_mode="incremental"`` keeps a net's copper and routes
    only missing connections (``replace`` re-routes it).  Locked copper always survives.
    ``differential_pairs`` negotiate with the nets, each pair as one coupled unit (routing engine).
    Details: skills/pcb-generation/references/routing-tool-semantics.md.
    """
    try:
        validate_large_response_options(response_profile, True)
        require_time_budget_within_transport(time_budget_ms)
        rules = model_arg(RouteRules, rules)
        escape = model_arg(EscapeOptions, escape)
        search = model_arg(NegotiatedSearch, search)
        keepout_request = (model_arg(HighSpeedKeepout, high_speed_keepout)
                           if high_speed_keepout is not None else None)
        board = resolve_board_path(board_path)
        groups = resolve_groups(board, net_pad_groups, nets)
        graph = read_pcb_graph(board)
        pairs = _negotiated_pairs(board, graph, differential_pairs)
        if allow_vias:
            require_fine_vias_settled(board, graph)
        refuse_plane_connected_nets(graph, groups)
        keepout, keepout_report = resolve_high_speed_keepout(
            graph, keepout_request.nets if keepout_request else None,
            keepout_request.keepout_mm if keepout_request else None,
            keepout_request.exempt_nets if keepout_request else None)
        routing_rules = resolve_route_rules(board, graph, rules, high_speed_keepout=keepout)
        board_sha256 = str(graph.get("source", {}).get("sha256", ""))
        resolved, values = routing_rules.design_rules, routing_rules.values
        per_net = routing_rules.net_track_widths_mm
        net_codes = group_net_codes(graph, groups)
        pilot_parameters = {"grid_mm": search.grid_mm, "layer": layer, "allow_vias": allow_vias,
                            "selected_layers": selected_layers, "via_type": via_type,
                            "track_width_mm": values["track_width_mm"],
                            "clearance_mm": values["clearance_mm"],
                            "time_budget_ms": time_budget_ms}
        # Hard precondition, not advice: a full-board solve at unproven parameters is
        # the largest measured waste in this stage, so it is refused rather than warned.
        pilot_retry = None
        try:
            pilot = require_pilot(board.parent, board_sha256, len(groups) + 2 * len(pairs),
                                  parameters=pilot_parameters, net_codes=net_codes)
        except PilotPassRequired as exc:
            if not adaptive_pilot_retry:
                raise
            recommendation = recommend_pilot_budget(graph, len(groups))
            pilot_retry = {
                "attempted": True, "recommendation": recommendation,
                "net_count": min(PILOT_MAX_NETS, len(groups)),
            }
            pilot_attempt = plan_pcb_negotiated_routes(
                str(board), net_pad_groups=groups[:PILOT_MAX_NETS], route_order=route_order,
                rules=rules, layer=layer, allow_vias=allow_vias,
                selected_layers=selected_layers, via_type=via_type, partial_ok=partial_ok,
                copper_mode=copper_mode, topology_strategy=topology_strategy,
                source_pad_ids=source_pad_ids, style_profile=style_profile, escape=escape,
                high_speed_keepout=keepout_request, search=search,
                time_budget_ms=min(recommendation["recommended_time_budget_ms"],
                                   max_time_budget_ms()),
                adaptive_pilot_retry=False, response_profile="full",
            )
            pilot_retry["attempt_result"] = {
                "success": pilot_attempt.get("success"),
                "status": pilot_attempt.get("status"),
                "metrics": pilot_attempt.get("metrics"),
            }
            try:
                pilot = require_pilot(board.parent, board_sha256, len(groups) + 2 * len(pairs),
                                      parameters=pilot_parameters, net_codes=net_codes)
            except PilotPassRequired:
                raise exc
        order_resolution = resolve_negotiated_route_order(
            board, graph, groups, route_order, search.route_order_policy, search.bus_groups,
            pairs=[sorted(pair_net_codes(graph, pair["net_pad_groups"])) for pair in pairs])
        require_sized_power_rails(graph, groups, resolved, rules.net_track_widths_mm)
        if style_profile is not None:
            compile_style_profile(style_profile)  # validated; the engine prices by routing role
        if ripup_object_ids:
            # Blocker evidence names copper by its compact id (track:SIG:F.Cu:...);
            # the sidecar's rip-up target resolver speaks canonical segment:/via: ids.
            ripup_object_ids = resolve_object_ids(board, ripup_object_ids)
        # Net-scoped rip-up: the sidecar removes the named nets' *entire* copper before
        # negotiation, so an agent never hand-enumerates (or replays stale) copper UUIDs.
        ripup_nets_codes = resolve_net_codes(board, ripup_nets) if ripup_nets else None
        source_pad_ids = resolve_pad_ids(board, source_pad_ids) if source_pad_ids else None
        topology_strategy, source_pad_ids, topology_options, topology_resolution = \
            resolve_route_topology(board, graph, groups, topology_strategy, source_pad_ids,
                                   per_net, values["track_width_mm"])
        plan = route_negotiated_signals(
            board, groups, grid_mm=search.grid_mm, layer=layer, allow_vias=allow_vias,
            max_expansions_per_connection=search.max_expansions_per_connection,
            ripup_object_ids=ripup_object_ids, ripup_nets=ripup_nets_codes,
            topology_strategy=topology_strategy, allow_diagonal=search.allow_diagonal,
            partial_ok=partial_ok, route_order=order_resolution["route_order"] or None,
            time_budget_ms=time_budget_ms, allow_neckdown=escape.allow_neckdown,
            neck_width_mm=escape.neck_width_mm, source_pad_ids=source_pad_ids,
            selected_layers=selected_layers, via_type=via_type, copper_mode=copper_mode,
            topology_options=topology_options, rules=routing_rules, pairs=pairs or None,
            cost_terms=_cost_terms(graph, search, pairs),
        )
        topology_resolution = settle_topology_resolution(topology_resolution, plan,
                                                          topology_options, graph)
        plan = fail_closed_incomplete_route(plan, partial_ok)
        if isinstance(plan, dict):
            # The escape request is part of the plan's identity: two calls that differ only in
            # neck width are two plans, even when the engine refused both the same way.
            plan["escape"] = {"allow_neckdown": escape.allow_neckdown,
                              "neck_width_mm": escape.neck_width_mm}
        routing_rules.stamp(plan, board)
        if isinstance(plan, dict):
            plan["routing_scope"] = routing_scope_audit(
                graph, set(group_net_codes(graph, groups)),
            )
        response = with_design_rules(
            routing_plan_response(board, plan, response_profile,
                                   plan_summary(store_plan(board, "plan_pcb_negotiated_routes", plan))), resolved)
        if isinstance(response, dict):
            response["pilot"] = pilot
            if pilot_retry is not None:
                response["pilot_retry"] = pilot_retry
            response["route_order_resolution"] = order_resolution
            response["topology_resolution"] = topology_resolution
            if keepout_report is not None:
                response["high_speed_keepout"] = keepout_report
            if len(groups) <= PILOT_MAX_NETS:
                # A small solve *is* the pilot -- recorded from its own outcome, so the
                # gate cannot be satisfied by asserting viability the solve did not show.
                record_pilot(
                    board.parent, board_sha256, net_count=len(groups),
                    parameters=pilot_parameters,
                    verdict=pilot_verdict(plan),
                    artifact_id=(response.get("plan") or {}).get("plan_id"),
                    net_codes=net_codes,
                )
        return response
    except Exception as exc:
        return error_response(exc)

def _cost_terms(graph: dict[str, Any], search: NegotiatedSearch,
                pairs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The request's ``guides``/``plane_damage`` as engine cost terms (``None`` when neither)."""
    terms: dict[str, Any] = {}
    if search.guides is not None:
        pair_nets = {code for pair in pairs for code in pair_net_codes(graph, pair["net_pad_groups"])}
        guides = guides_request(graph, search.guides.model_dump(), pair_nets)
        if guides is not None:
            terms["guides"] = guides
    if search.plane_damage is not None:
        terms["planes"] = planes_request(graph, search.plane_damage.model_dump())
    return terms or None


def _negotiated_pairs(board: Path, graph: dict[str, Any],
                      pairs: list[NegotiatedPair] | None) -> list[dict[str, Any]]:
    """The engine's pair entries: pads resolved, two per polarity, the skew budget's planning
    limit enforced."""
    out = []
    delays = board_delays(board) if pairs else None
    for pair in [model_arg(NegotiatedPair, p) for p in pairs or []]:
        groups = [resolve_pad_refs(graph, list(group)) for group in pair.net_pad_groups]
        if any(len(group) != 2 for group in groups):
            raise ValueError("a negotiated differential pair has two pads per polarity")
        out.append({"net_pad_groups": groups, "pitch_mm": pair.target_spacing_mm,
                    "skew_limit_mm": skew_limit_mm(pair_skew_budget({"skew": dict(pair.skew)}, delays),
                                                   delays),
                    "escape_radius_mm": pair.escape_radius_mm,
                    "neck_width_mm": pair.minimum_track_width_mm,
                    "enforce_skew": True})
    return out


@mcp.tool()
def explore_pcb_local_channels(
    board_path: str, start_pad_id: str, end_pad_id: str, *, selected_layers: list[str] | None = None,
    rules: RouteRules | None = None, margin_mm: Annotated[float, Field(ge=0)] = 4.0,
    pitch_mm: Annotated[float, Field(gt=0)] = 0.75, high_speed_keepout: HighSpeedKeepout | None = None,
    ripup_object_ids: list[str] | None = None, ripup_nets: list[str] | None = None,
    use_connected_copper: bool = False, time_budget_ms: Annotated[int, Field(gt=0)] = 7000,
) -> dict[str, Any]:
    """Return up to three sampled Delaunay channels for two pads, exit blockers and through-via
    sites. Set use_connected_copper to include existing component endpoints. Pass one candidate's
    guides to negotiated search.guides. An empty sampled window is inconclusive."""
    try:
        board = resolve_board_path(board_path)
        graph = read_pcb_graph(board)
        pads = resolve_pad_refs(graph, [start_pad_id, end_pad_id])
        refuse_plane_connected_nets(graph, [pads])
        policy = resolve_routing_layers(graph, pads, selected_layers)
        layers = policy["selected_layers"] if policy["selected_layers"] is not None else list(policy["layer_roles"])
        keepout = model_arg(HighSpeedKeepout, high_speed_keepout) if high_speed_keepout is not None else None
        protection, _ = resolve_high_speed_keepout(
            graph, keepout.nets if keepout else None, keepout.keepout_mm if keepout else None,
            keepout.exempt_nets if keepout else None)
        resolved = resolve_route_rules(board, graph, model_arg(RouteRules, rules), high_speed_keepout=protection)
        require_time_budget_within_transport(time_budget_ms)
        pool = local_channels(board, graph, pads, layers, resolved, margin_mm, pitch_mm, time_budget_ms,
                              resolve_object_ids(board, ripup_object_ids) if ripup_object_ids else [],
                              resolve_net_codes(board, ripup_nets) if ripup_nets else [],
                              use_connected_copper=use_connected_copper)
        return with_design_rules(shape_route_response_object_ids(board, pool), resolved.design_rules)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def explain_pcb_obstacle(board_path: str, object_id: str, net: int = -1,
                         track_width_mm: float | None = None, clearance_mm: float | None = None,
                         layers: list[str] | None = None,
                         edge_clearance_mm: float | None = None,
                         zones_block: bool = False) -> dict[str, Any]:
    """Report the keep-out the routing engine enforces around one board object.

    A DRC report names a violation's uuid and position but not the object's size or its
    orientation in world space, and a blocked route names its blockers without saying how far it
    had to stay from them.  This answers it from the routing engine's own legality check, so the
    answer is what the router tested: for every copper item the object owns (a footprint owns its
    pads, their reserved thermal spokes and its keep-outs), every layer and every rule
    (``clearance`` incl. courtyard rules, ``thermal_spoke``, ``hole_clearance``, ``keepout``), a
    row with ``required_mm`` and the region a track *centre* of net ``net`` may not enter: the
    true shape (``circle`` / ``segment`` / ``polygon``) grown by ``inflate_mm`` or ``radius_mm``,
    plus its box ``blocked_rect_mm``.

    ``object_id`` may be a ``reference.number`` pad alias (``U1.3``), a ``reference`` footprint
    (``U1``), a compact ``track:/via:`` id, a canonical ``kind:<uuid>`` object id, or a bare
    KiCad uuid; the response names objects by human aliases only.  ``net`` is the routed net's
    code: its own copper is no obstacle (``modelled: false``).  The rules resolve like a plan's
    (project netclasses and rules; explicit ``track_width_mm`` / ``clearance_mm`` /
    ``edge_clearance_mm`` / ``zones_block`` win), so pass what the failing plan used.
    """
    try:
        board = resolve_board_path(board_path)
        shaped = obstacle_shaped(
            board, object_id, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
            net=net, layers=layers, edge_clearance_mm=edge_clearance_mm, zones_block=zones_block)
        return {"success": True, **shaped}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def explain_pcb_connection_spatial_context(
    board_path: str,
    start_pad_id: str,
    end_pad_id: str,
    track_width_mm: float | None = None,
    clearance_mm: float | None = None,
    margin_mm: float = 0.5,
    max_objects: int = 40,
) -> dict[str, Any]:
    """Return bounded corridor-rect spatial context for one two-pad connection.

    When the routing engine reports a blocked connection, the agent receives object IDs and
    verdicts but **no geometry** -- it cannot see where the two pads are, what is inside the
    corridor between them, or whether an existing trace/foreign pad/keepout is sealing the
    channel.  This tool closes that gap with decision-scoped, bounded spatial context from the
    routing engine's own legality check: the corridor rectangle, the other-net keep-outs in it
    (as ``explain_pcb_obstacle`` reports them), and the verdict.

    The rules resolve like a plan's: the net's netclass width and clearance, explicit
    ``track_width_mm`` / ``clearance_mm`` winning.  ``margin_mm`` inflates the corridor rect
    beyond ``track_width/2 + clearance`` (default 0.5).  ``max_objects`` caps the returned
    intersecting objects; the nearest the centreline (``distance_from_centerline_mm``, copper
    edge to centreline) are kept and ``truncated: true`` is set when any are dropped.

    The ``analysis`` block does the reasoning so the AI does not need to enumerate everything:
    ``required_width_mm`` (track + 2*clearance), ``available_window_mm`` (the free gap across the
    corridor's middle, copper edge to copper edge, best layer), ``verdict`` -- ``pass`` when the
    straight track is legal on some layer; when it is refused on every layer, ``sealed`` if the
    middle gap is narrower than required, else ``tight`` (the blocker is off the middle, a jog
    usually routes) -- ``min_clearance_mm``, the top 3 ``primary_blockers``, and
    ``placement_variable_hint``: true when a blocker's owner footprint differs from both
    connection pads' footprints (a foreign pad or footprint keepout; a courtyard never blocks).

    For a ``sealed`` verdict, ``analysis.lever_analysis`` additionally names the repair lever
    that closes the seal, so the AI stops guessing which of neckdown / rip-up / displacement /
    "no lever" applies.  The classifier is deterministic and priority-ordered:

    * ``{"recommended_lever": "neckdown", ...}`` -- the window is narrower than the full-width
      band but a legal neck fits; ``evidence`` carries ``window_mm``, ``required_full_width_mm``,
      ``recommended_neck_mm`` (the widest legal neck), ``layer`` and the pad-pair ``connection``.
    * ``{"recommended_lever": "rip_up", ...}`` -- a foreign copper trunk (track/via/zone) or a
      foreign pad on a trunk-carrying net holds the channel; ``evidence`` carries the
      ``blocking_nets``, compact ``blocker_ids`` and, when a blocking net's copper also lives on
      another layer, ``layer_handoff`` (the layer to re-route it on).
    * ``{"recommended_lever": "displacement", ...}`` -- ``placement_variable_hint`` is true;
      ``evidence`` names the ``blocking_footprint`` to move.
    * ``{"recommended_lever": "none", ...}`` -- a genuine seal with no legal lever (e.g. a
      same-footprint fine-pitch bridge where even a 0.05 mm neck cannot fit the window);
      ``evidence.reason`` says why.

    ``pass``/``tight`` verdicts carry ``lever_analysis: null`` -- no lever applies.  Every
    object is named by its human alias -- pads as ``reference.number`` (``J1.1``), footprints as
    ``reference`` (``U1``), and copper as compact ``track:/via:`` ids -- never by a raw
    ``pad:<uuid>``/``footprint:<uuid>``.  Pads are input as ``reference.number`` too.
    """
    try:
        board = resolve_board_path(board_path)
        values = routing_design_rules(board, track_width_mm=track_width_mm,
                                      clearance_mm=clearance_mm)["values"]
        shaped, _raw = connection_spatial_context_shaped(
            board, start_pad_id, end_pad_id,
            track_width_mm, clearance_mm, margin_mm, max_objects,
        )
        shaped = with_seal_lever_analysis(shaped, board,
                                           values["track_width_mm"], values["clearance_mm"])
        return {"success": True, **shaped}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def pcb_routing_style_registry() -> dict[str, Any]:
    """Return the bounded routing factor registry, its review-reason map and the default profile."""
    try:
        return registry_manifest()
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def compile_pcb_style_profile(style_profile: dict[str, Any]) -> dict[str, Any]:
    """Validate a style_profile.v1 against the registry and return its compiled tiers."""
    try:
        return {"success": True, **compile_style_profile(style_profile)}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def evaluate_pcb_acid_angles(
    board_path: str, track_width_mm: float | None = None,
    clearance_mm: float | None = None,
    angle_window_deg: list = [[5.0, 43.0]],
    probe_length_mm: float = 2.0,
    render_local_geometry: bool = True,
    local_geometry_half_size_mm: float = DEFAULT_ACID_GEOMETRY_HALF_SIZE_MM,
    width_px: Annotated[int, Field(gt=0)] = DEFAULT_ACID_GEOMETRY_WIDTH_PX,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Detect pads where two incident tracks meet at a bad angle (acid angles).

    The user's junction rule: the angle between two tracks leaving the same pad
    must be 45 degrees (or 135), never 90, and never an acute V.  A pad whose
    directly-attached tracks contain an acute pair is a default violation,
    distinct from a run bend.  The optional right-angle house-rule window
    ``[75, 105]`` can be added explicitly to ``angle_window_deg``.  Mid-run
    45/135-degree branches are never examined -- detection is strictly per-pad,
    per copper layer.  Read-only
    and deterministic; the board is never modified.

    Each violation is classified by repair lever:

    ``routing`` -- a 45-degree re-escape is geometrically possible at the current
    placement: a bisector corridor from the pad is clear of the pin field and
    foreign pads.  The fix is a search-level re-escape or a stub-then-branch:
    pull one track out as a short single stub and branch 45/135 degrees off-pad.

    ``displacement`` -- only a 90-degree exit fits: the 45-degree corridor is
    sealed by the pad's own footprint envelope or neighboring geometry (a
    fine-pitch pin field, an adjacent pad, a crowded neighbourhood).  The fix is
    to move/rotate the component, or to re-topologize the net so the pad is not
    the branch point (leave from another pad of the same net label).

    Each ``violating_pairs[]`` entry names the two tracks that make the junction
    (``track_a`` / ``track_b`` with compact ``track:<net>:<layer>:<x1>,<y1>->
    <x2>,<y2>`` aliases, layer, net, width and endpoints), the junction angle,
    whether it is ``acute``, and a ``severity`` (``high`` for an acute V, the
    fabrication acid angle; ``medium`` for the right-angle house rule) -- so a
    caller can rip exactly one of the two tracks and re-route it to a legal
    45/135 exit.

    ``track_width_mm`` / ``clearance_mm`` default to the sibling ``.kicad_pro``
    Default netclass (falling back to 0.25/0.2) and only size the corridor probe;
    detection itself is purely geometric on the board's own track directions.
    ``angle_window_deg`` is one ``[lo, hi]`` window or a list of windows; the
    default ``[[5, 43]]`` catches acute V's (severity high).  Pass
    ``[[5, 43], [75, 105]]`` to include the right-angle house rule (severity
    medium), leaving the legal octilinear junctions 45/135/180 in the gaps.

    Each ``violations[]`` entry carries a ``local_geometry_screenshot``: one
    cropped region per violation, centred on the violating pad, labelled with
    the component references, the pad alias and the net name -- and deliberately
    no track text (the copper is drawn by the SVG export; tracks are the
    router's concern, not a label the AI needs to read).  Three violations
    therefore return three screenshots.  ``render_local_geometry`` turns this
    off; ``local_geometry_half_size_mm`` / ``width_px`` size the crop.  A missing
    render prerequisite (inkscape / kicad-cli) degrades to a
    recorded error on the violation, never a failed detection.
    """
    try:
        board = resolve_board_path(board_path)
        width, clearance = resolve_dimensions(board, track_width_mm, clearance_mm)
        result = detect_acid_angles(
            board, track_width_mm=width, clearance_mm=clearance,
            angle_window_deg=angle_window_deg, probe_length_mm=probe_length_mm,
        )
        if render_local_geometry:
            attach_local_geometry_screenshots(
                board, result, half_size_mm=local_geometry_half_size_mm,
                width_px=width_px,
            )
        return evaluator_response(board, result, response_profile, artifact_backed,
                                   kind="pcb-acid-angle-evaluation")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def render_pcb_region(
    board_path: str,
    region_mm: list[float] | None = None,
    center_mm: list[float] | None = None,
    half_size_mm: float | None = None,
    layers: list[str] | None = None,
    annotate: dict[str, Any] | None = None,
    output_dir: str | None = None,
    output_format: Literal["png", "svg"] = "png",
    width_px: Annotated[int, Field(gt=0)] = 800,
    theme: str | None = None,
    background: Annotated[str, Field(pattern=r"^(dark|light|none|#[0-9A-Fa-f]{6})$")] = "dark",
    black_and_white: bool = False,
    layer_opacity: Annotated[float, Field(gt=0, le=1)] = 0.85,
    legend: bool = True,
    zones: bool = False,
    courtyard: bool = True,
) -> dict[str, Any]:
    """Render a cropped board region to an SVG/PNG with model-facing labels.

    The visual complement to the structured diagnostics: where
    ``explain_pcb_connection_spatial_context`` / ``report_pcb_congestion_region``
    return numbers, this returns a picture of the region, labelled so a decision
    loop (congestion, rip-up, displacement, acid angle) can decide from the
    image alone.  Read-only; the board is never modified.

    ``region_mm`` is ``[min_x, min_y, max_x, max_y]`` in board millimetres, or
    give ``center_mm`` plus ``half_size_mm`` for a square centred on a pad.
    ``layers`` names the copper layers to show (default ``["F.Cu", "B.Cu"]``),
    drawn in the given order with the last one on top.

    The plot keeps the KiCad theme's layer colours (F.Cu red, B.Cu blue, ...)
    over a ``background`` (``"dark"`` like the PCB editor, ``"light"``,
    ``"none"``, or an explicit ``#RRGGBB``), each layer at ``layer_opacity`` so
    copper underneath stays visible, with a layer-colour ``legend`` in the
    corner.  ``theme`` names a KiCad colour theme; ``black_and_white=True``
    restores the flat monochrome plot.  Filled copper zones are omitted unless
    ``zones=True`` -- a ground pour otherwise floods the region in one colour
    and hides the tracks and gaps being inspected.  No silkscreen, board edge or
    fab layer is plotted either -- only the copper layers you name, plus the
    courtyard overlay.

    ``annotate`` selects the labels baked into the image:
    ``{"footprints": true | [refs], "pads": true | [aliases],
    "nets": [net names], "tracks": true | [aliases],
    "pad_clearance": true | [aliases] | false, "font_size_mm": float}``.

    Pad and track text is lettered INSIDE the copper it names -- centred in the
    pad, rotated along the track, sized to fit -- the way the PCB editor letters
    them.  So it occupies no space of its own, never overprints a neighbour and
    never has to be thinned away; a pad or track too small to letter is left
    unlettered rather than shouted over its neighbours.  ``pads: true`` letters
    every pad with its ``ref.number`` alias; naming ``nets`` adds the net name
    as a second line on the matching pads and letters it along the copper that
    carries it (``tracks: false`` keeps only the pad labels).  Only footprint
    reference designators float free, so a component whose envelope intrudes but
    whose origin sits outside is still labelled on the region edge.

    Two different boundaries, deliberately distinct: ``courtyard`` (default on)
    plots the real F.CrtYd/B.CrtYd polygons as the COMPONENT boundary, and
    ``pad_clearance`` (default on) traces each PAD's clearance ring at its local clearance when specified.  A footprint's bounding box is never drawn -- it is not
    the component's envelope, since a T-shaped courtyard's bbox claims free area
    as occupied.  Labels use ``reference.number`` aliases and net names, never
    raw uuids.

    Returns a compact receipt with the produced ``output.svg`` /
    ``output.png`` paths (``output_format`` ``"png"`` default, ``"svg"``
    without rasterizing), the label counts and any region warnings.  PNG
    rasterization needs ``inkscape``.
    """
    try:
        board = resolve_board_path(board_path)
        region = resolve_region(region_mm, center_mm, half_size_mm)
        return render_pcb_region_core(
            board, region_mm=region, layers=layers, annotate=annotate,
            output_dir=output_dir, output_format=output_format, width_px=width_px,
            theme=theme, background=background, black_and_white=black_and_white,
            layer_opacity=layer_opacity, legend=legend, zones=zones,
            courtyard=courtyard,
        )
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def evaluate_pcb_route_quality(
    board_path: str, style_profile: dict[str, Any] | None = None,
    nets: list[int] | None = None, fragment_threshold_mm: float = 0.5,
    parallel_min_overlap_mm: float = 2.0, length_ratio_threshold: float = 1.6,
    exempt_differential_pairs: bool = True,
    differential_pairs: list[list[int]] | None = None,
    parallel_criterion: ParallelCriterion = "fixed",
    parallel_height_multiplier: float = 2.0,
    include_acid_angles: bool = False,
    include_footprint_wraps: bool = True,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Score routed copper into board-level metrics and factor-mapped review reasons.

    Identified differential pairs are exempted from the parallel-run proxy by
    default, because their two polarities are foreign nets running deliberately
    close; pass ``differential_pairs`` to state the net-code pairs explicitly.
    ``parallel_criterion="stackup_relative"`` replaces the fixed window with one
    scaled by the board's own dielectric heights where the stackup supplies them,
    and reports which layers it could not cover.

    ``include_acid_angles=True`` appends an informative ``acid_angles`` block to
    the response (pads whose incident tracks form a fabrication acid angle -- an
    acute V -- with the routing/displacement lever classification, per-pair
    severity, and the two tracks that make each junction).  The separate
    right-angle house rule can be requested by calling the dedicated evaluator
    with its ``[75, 105]`` window explicitly.  It is non-blocking and off by
    default: the route-quality gate itself is unchanged, and the block is a
    separate review surface.

    ``connector_underbody`` (always, non-blocking, ``should``) reports copper under a connector
    body worth a second look: component-side track (another net's, or the connector's own beyond
    its pad field), untented vias, and pairs that do not end there.  Connectors come from the
    bound component roles; without them it is ``unchecked``.

    ``include_footprint_wraps`` (default on) appends a non-blocking ``footprint_wraps``
    block: a net's track that hugs a footprint at clearance over >= 1/3 of its pad hull
    and turns a corner.  Each wrap names the hugging tracks, a ``region_mm`` for
    ``render_pcb_region``, 2-pad rotation evidence and ``suggested_levers``; it sets
    ``requires_agent_decision`` and never changes the gate.
    """
    try:
        result = evaluate_route_quality(
            resolve_board_path(board_path), style_profile, nets,
            fragment_threshold_mm=fragment_threshold_mm,
            parallel_min_overlap_mm=parallel_min_overlap_mm,
            length_ratio_threshold=length_ratio_threshold,
            exempt_differential_pairs=exempt_differential_pairs,
            differential_pairs=differential_pairs,
            parallel_criterion=parallel_criterion,
            parallel_height_multiplier=parallel_height_multiplier,
        )
        if include_acid_angles:
            board = resolve_board_path(board_path)
            width, clearance = resolve_dimensions(board, None, None)
            result["acid_angles"] = detect_acid_angles(
                board, track_width_mm=width, clearance_mm=clearance,
            )
        board = resolve_board_path(board_path)
        evidence: dict[str, CheckEvidence] = {}
        if include_footprint_wraps:
            try:
                result["footprint_wraps"] = detect_footprint_wraps(board, nets=nets)
                evidence["footprint_wraps"] = CheckEvidence(
                    check="footprint_wraps",
                    status="rejected" if result["footprint_wraps"].get("wraps") else "verified",
                    counts={"wraps": len(result["footprint_wraps"].get("wraps") or [])})
            except Exception as exc:  # advisory: an unavailable block never fails the evaluation
                evidence["footprint_wraps"] = advisory_unavailable("footprint_wraps", exc)
        try:
            result["connector_underbody"] = board_connector_underbody(board, differential_pairs)
            evidence["connector_underbody"] = result["connector_underbody"].pop("evidence")
        except Exception as exc:  # advisory: an unavailable block never fails the evaluation
            evidence["connector_underbody"] = advisory_unavailable("connector_underbody", exc)
        result["validation"] = validation_summary(ROUTE_QUALITY.report(
            evidence, {"board": sha256_ref(board.read_bytes())}, None, not_requested=set() if include_footprint_wraps
            else {"footprint_wraps"}))
        return evaluator_response(resolve_board_path(board_path), result, response_profile,
                                   artifact_backed, kind="pcb-route-quality-evaluation")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def evaluate_pcb_differential_pairs(
    board_path: str, declared_pairs: list[DifferentialPairDeclaration] | None = None,
    project_path: str | None = None, design_rules_path: str | None = None,
    nets: list[int] | None = None, sample_step_mm: float = 0.1,
    coupling_window_mm: float | None = None,
    assumed_max_skew_mm: float = 1.0, assumed_uncoupled_span_mm: float = 5.0,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Review pair length/skew/vias/coupling; full findings stay in an artifact.

    Declare non-KiCad suffix pairs with ``{"nets": [positive, negative],
    "profile": special_routing_profile}``; its skew is judged in time against
    ``skew.timing`` (``assumed_max_skew_mm`` only observes undeclared pairs).
    Malformed declarations fail preflight.
    Compact is the default; use full only for explicit debugging.
    """
    try:
        validate_large_response_options(response_profile, True)
        preflight_differential_pair_declarations(declared_pairs)
        result = evaluate_differential_pairs(
            resolve_board_path(board_path), declared_pairs,
            Path(project_path).expanduser().resolve() if project_path else None,
            Path(design_rules_path).expanduser().resolve() if design_rules_path else None,
            nets, sample_step_mm=sample_step_mm,
            coupling_window_mm=coupling_window_mm,
            assumed_max_skew_mm=assumed_max_skew_mm,
            assumed_uncoupled_span_mm=assumed_uncoupled_span_mm,
        )
        metrics = result["metrics"]
        subject = {"board": str(result.get("board_hash") or "")}
        evidence = (CheckEvidence(check="differential_pairs", status="unavailable",
                                  reason_code="input_missing", subject=subject,
                                  counts={"unknown_pairs": metrics["unknown_pair_count"]})
                    if metrics["unknown_pair_count"] and not metrics["violation_pair_count"] else
                    found("differential_pairs", metrics["violation_pair_count"] > 0, subject,
                          violation_pairs=metrics["violation_pair_count"]))
        response = evaluator_response(resolve_board_path(board_path), result, response_profile,
                                      artifact_backed, kind="pcb-differential-pair-evaluation")
        response["validation"] = validation_summary(PCB_DIFFERENTIAL_PAIRS.report(
            {"differential_pairs": evidence}, subject, None))
        return response
    except Exception as exc:
        return error_response(exc)

__all__ = [
    "compile_pcb_style_profile",
    "evaluate_pcb_acid_angles",
    "evaluate_pcb_differential_pairs",
    "evaluate_pcb_route_quality",
    "explain_pcb_connection_spatial_context",
    "explain_pcb_obstacle",
    "explore_pcb_local_channels",
    "pcb_routing_style_registry",
    "plan_pcb_global_routes",
    "plan_pcb_multilayer_signal_route",
    "plan_pcb_negotiated_routes",
    "plan_pcb_signal_route",
    "render_pcb_region",
]
