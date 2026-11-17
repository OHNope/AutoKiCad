"""The routing entry points the plan tools call, over the routing engine (``routing-engine``).

Each reads the board once, resolves the rules (:class:`RoutingRules`: the caller's, or built from
flat rule arguments), the copper layers it may use (``pcb_layer_roles.resolve_routing_layers``:
plane-typed copper stays reserved) and hands the request to :mod:`pcb_routing_engine`, then stamps
the layer policy and the fine-via report onto the plan.  There is no other router.

``board_graph`` lets a caller route over a graph it changed (a pair's earlier legs); the rules
and the routing roles are still read from ``board``'s project.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_layer_roles import PLANE_ROLES, resolve_routing_layers
from .pcb_placement_fanout import classify_pad_escape_deficits
from .pcb_routing_engine import engine_rules, max_time_budget_ms, routing_timeout_s
from .pcb_routing_engine import explain_connection as explain_connection_engine
from .pcb_routing_engine import explain_obstacle as explain_obstacle_engine
from .pcb_routing_engine import plan_global_routes as plan_global_routes_engine
from .pcb_routing_engine import route_multi_pad as route_multi_pad_engine
from .pcb_routing_engine import route_negotiated as route_negotiated_engine
from .pcb_routing_engine import route_pair as route_pair_engine
from .pcb_routing_engine import route_two_pad as route_two_pad_engine
from .pcb_routing_roles import signal_path_trunks
from .pcb_routing_rules import RoutingRules, resolve_routing_rules
from .pcb_via_tiers import fine_via_report


def _pad_net(graph: dict[str, Any], pad_id: Any) -> int | None:
    for pad in graph.get("objects", {}).get("pads", []) or []:
        if pad.get("object_id") == pad_id:
            return int(pad.get("net") or 0)
    return None


def _call_rules(board: Path, graph: dict[str, Any], rules: RoutingRules | None,
                **arguments: Any) -> RoutingRules:
    """``rules``, or the :meth:`RoutingRules.from_arguments` of a flat-argument caller."""
    given = sorted(name for name, value in arguments.items() if value is not None)
    if rules is not None:
        if given:
            raise ValueError("pass routing rules or flat rule arguments, not both: "
                             + ", ".join(given))
        return rules
    if arguments.get("track_width_mm") is None or arguments.get("clearance_mm") is None:
        raise TypeError("track_width_mm and clearance_mm are required without rules")
    return RoutingRules.from_arguments(board, graph, **arguments)


def failure_reason_or_default(result: dict[str, Any], fallback: str) -> str:
    """A useful failure reason even when the router answers ``null``: the result's own, else its
    evidence's, else one synthesized from its status and failure kind."""
    candidates: list[dict[str, Any]] = [result]
    nested = result.get("routing")
    if isinstance(nested, dict):
        candidates.append(nested)
    routes = result.get("routes")
    if isinstance(routes, list):
        candidates.extend(item for item in routes[:8] if isinstance(item, dict))
    for source in candidates:
        reason = source.get("failure_reason")
        if isinstance(reason, str) and reason.strip():
            return reason
        evidence = source.get("failure_evidence")
        if isinstance(evidence, dict):
            for key in ("reason", "message", "detail"):
                if isinstance(evidence.get(key), str) and evidence[key].strip():
                    return evidence[key]
    status = result.get("status") or next(
        (source.get("status") for source in candidates[1:] if source.get("status")), "unknown")
    kind = result.get("failure_kind") or next(
        (source.get("failure_kind") for source in candidates[1:] if source.get("failure_kind")),
        "unknown")
    return f"{fallback} (status={status}, failure_kind={kind})"


def _stamped(plan: dict[str, Any], policy: dict[str, Any], board: Path, graph: dict[str, Any],
             pad_ids: list[str], layer: str) -> dict[str, Any]:
    """The plan with the layer policy it was searched under and the nets that dropped the fine
    via (``assign_fine_vias``)."""
    plan = {**plan, "layer": layer, "layer_policy": {
        key: policy[key] for key in ("mode", "selected_layers", "plane_role", "layer_roles")
        if key in policy}}
    codes = {code for code in (_pad_net(graph, pad_id) for pad_id in pad_ids) if code}
    report = fine_via_report(Path(board), codes, graph)
    return {**plan, "fine_via": report} if report else plan


def _engine_layers(policy: dict[str, Any], layer: str, allow_vias: bool) -> list[str]:
    """The engine's layer set: the policy's, else one named layer without vias, else every
    non-plane layer."""
    return policy["selected_layers"] or (
        [layer] if layer != "auto" and not allow_vias else
        [name for name, role in policy["layer_roles"].items() if role not in PLANE_ROLES])


def route_two_pad_signal(board: Path, start_pad_id: str, end_pad_id: str,
                         track_width_mm: float | None = None, clearance_mm: float | None = None,
                         grid_mm: float = 0.25, layer: str = "F.Cu",
                         max_expansions: int = 250_000, allow_vias: bool = False,
                         via_size_mm: float | None = None, via_drill_mm: float | None = None,
                         allow_diagonal: bool = True, selected_layers: list[str] | None = None,
                         via_type: str = "through", edge_clearance_mm: float | None = None,
                         net_clearances_mm: dict[str, float] | None = None,
                         net_track_widths_mm: dict[str, float] | None = None,
                         zones_block: bool | None = None, min_hole_to_hole_mm: float | None = None,
                         special: bool = False,
                         local_clearance_regions: list[dict[str, Any]] | None = None,
                         rules: RoutingRules | None = None) -> dict[str, Any]:
    """Route one two-pad connection under ``rules`` (or the flat rule arguments)."""
    graph = read_pcb_graph(Path(board))
    rules = _call_rules(
        board, graph, rules, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
        via_size_mm=via_size_mm, via_drill_mm=via_drill_mm, edge_clearance_mm=edge_clearance_mm,
        net_clearances_mm=net_clearances_mm, net_track_widths_mm=net_track_widths_mm,
        zones_block=zones_block, min_hole_to_hole_mm=min_hole_to_hole_mm,
        local_clearance_regions=local_clearance_regions)
    pads = [start_pad_id, end_pad_id]
    policy = resolve_routing_layers(graph, pads, selected_layers, layer=layer,
                                    allow_vias=allow_vias, special=special)
    plan = route_two_pad_engine(
        Path(board), graph, start_pad_id, end_pad_id, rules=rules,
        layers=_engine_layers(policy, layer, allow_vias), allow_vias=allow_vias, grid_mm=grid_mm,
        max_expansions=max_expansions, allow_diagonal=allow_diagonal, via_type=via_type,
        deadline_ms=max_time_budget_ms(), timeout_s=routing_timeout_s())
    return _stamped(plan, policy, board, graph, pads, layer)


def route_multi_pad_signal(board: Path, pad_ids: list[str], track_width_mm: float | None = None,
                           clearance_mm: float | None = None, grid_mm: float = 0.25,
                           layer: str = "F.Cu", max_expansions: int = 250_000,
                           allow_vias: bool = False, via_size_mm: float | None = None,
                           via_drill_mm: float | None = None,
                           topology_strategy: str = "euclidean_mst", allow_diagonal: bool = True,
                           partial_ok: bool = False, edge_clearance_mm: float | None = None,
                           net_clearances_mm: dict[str, float] | None = None,
                           net_track_widths_mm: dict[str, float] | None = None,
                           zones_block: bool | None = None,
                           source_pad_ids: list[str] | None = None,
                           min_hole_to_hole_mm: float | None = None,
                           selected_layers: list[str] | None = None, via_type: str = "through",
                           special: bool = False, copper_mode: str | None = None,
                           topology_options: dict[str, Any] | None = None,
                           local_clearance_regions: list[dict[str, Any]] | None = None,
                           high_speed_keepout: dict[str, Any] | None = None,
                           rules: RoutingRules | None = None) -> dict[str, Any]:
    """Route one net's tree under ``rules`` (or the flat rule arguments)."""
    graph = read_pcb_graph(Path(board))
    rules = _call_rules(
        board, graph, rules, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
        via_size_mm=via_size_mm, via_drill_mm=via_drill_mm, edge_clearance_mm=edge_clearance_mm,
        net_clearances_mm=net_clearances_mm, net_track_widths_mm=net_track_widths_mm,
        zones_block=zones_block, min_hole_to_hole_mm=min_hole_to_hole_mm,
        local_clearance_regions=local_clearance_regions, high_speed_keepout=high_speed_keepout)
    policy = resolve_routing_layers(graph, pad_ids, selected_layers, layer=layer,
                                    allow_vias=allow_vias, special=special)
    plan = route_multi_pad_engine(
        Path(board), graph, pad_ids, rules=rules, layers=_engine_layers(policy, layer, allow_vias),
        allow_vias=allow_vias, grid_mm=grid_mm, max_expansions=max_expansions,
        allow_diagonal=allow_diagonal, deadline_ms=max_time_budget_ms(),
        timeout_s=routing_timeout_s(), topology_strategy=topology_strategy,
        source_pad_ids=source_pad_ids, topology_options=topology_options,
        copper_mode=copper_mode, partial_ok=partial_ok, via_type=via_type)
    return _stamped(plan, policy, board, graph, pad_ids, layer)


def route_negotiated_signals(board: Path, net_pad_groups: list[list[str]],
                             track_width_mm: float | None = None,
                             clearance_mm: float | None = None, grid_mm: float = 0.25,
                             layer: str = "auto", allow_vias: bool = True,
                             via_size_mm: float | None = None, via_drill_mm: float | None = None,
                             max_expansions_per_connection: int = 250_000,
                             ripup_object_ids: list[str] | None = None,
                             ripup_nets: list[int] | None = None,
                             topology_strategy: str = "euclidean_mst",
                             allow_diagonal: bool = True, partial_ok: bool = False,
                             edge_clearance_mm: float | None = None,
                             net_clearances_mm: dict[str, float] | None = None,
                             net_track_widths_mm: dict[str, float] | None = None,
                             zones_block: bool | None = None,
                             route_order: list[int] | None = None,
                             time_budget_ms: int | None = None,
                             allow_neckdown: bool | None = None,
                             neck_width_mm: float | None = None,
                             net_neck_widths_mm: dict[str, float] | None = None,
                             source_pad_ids: list[str] | None = None,
                             min_hole_to_hole_mm: float | None = None,
                             selected_layers: list[str] | None = None,
                             via_type: str = "through", special: bool = False,
                             copper_mode: str | None = None,
                             topology_options: dict[str, Any] | None = None,
                             local_clearance_regions: list[dict[str, Any]] | None = None,
                             high_speed_keepout: dict[str, Any] | None = None,
                             rules: RoutingRules | None = None,
                             pairs: list[dict[str, Any]] | None = None,
                             board_graph: dict[str, Any] | None = None,
                             cost_terms: dict[str, Any] | None = None) -> dict[str, Any]:
    """Negotiate a batch of nets (and ``pairs``, each one unit) in the engine (PathFinder).

    The engine always keeps other nets' pads escapable and their thermal spokes reserved; it
    necks a pad that cannot be left at the nominal width unless ``allow_neckdown=False``.
    """
    if copper_mode is not None and copper_mode not in {"incremental", "replace"}:
        raise ValueError('copper_mode must be "incremental" or "replace"')
    graph = board_graph if board_graph is not None else read_pcb_graph(Path(board))
    rules = _call_rules(
        board, graph, rules, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
        via_size_mm=via_size_mm, via_drill_mm=via_drill_mm, edge_clearance_mm=edge_clearance_mm,
        net_clearances_mm=net_clearances_mm, net_track_widths_mm=net_track_widths_mm,
        zones_block=zones_block, min_hole_to_hole_mm=min_hole_to_hole_mm,
        local_clearance_regions=local_clearance_regions, high_speed_keepout=high_speed_keepout)
    all_pads = [pad for group in net_pad_groups for pad in group] + [
        pad for pair in pairs or [] for group in pair["net_pad_groups"] for pad in group]
    policy = resolve_routing_layers(graph, all_pads, selected_layers, layer=layer,
                                    allow_vias=allow_vias, special=special)
    plan = route_negotiated_engine(
        Path(board), graph, net_pad_groups, rules=rules,
        layers=_engine_layers(policy, layer, allow_vias), allow_vias=allow_vias, grid_mm=grid_mm,
        max_expansions=max_expansions_per_connection, allow_diagonal=allow_diagonal,
        deadline_ms=time_budget_ms if time_budget_ms is not None else max_time_budget_ms(),
        timeout_s=routing_timeout_s(), topology_strategy=topology_strategy,
        source_pad_ids=source_pad_ids, topology_options=topology_options,
        copper_mode=copper_mode, partial_ok=partial_ok, ripup_object_ids=ripup_object_ids,
        ripup_nets=ripup_nets, route_order=route_order, neck=allow_neckdown is not False,
        neck_width_mm=neck_width_mm, net_neck_widths_mm=net_neck_widths_mm, pairs=pairs,
        cost_terms=cost_terms, via_type=via_type)
    return _stamped(plan, policy, board, graph, all_pads, layer)


def route_pair(board: Path, net_pad_groups: list[list[str]], track_width_mm: float,
               clearance_mm: float, target_spacing_mm: float, grid_mm: float = 0.1,
               layer: str = "auto", allow_vias: bool = True, via_size_mm: float = 0.6,
               via_drill_mm: float = 0.3, max_expansions: int = 250_000,
               edge_clearance_mm: float | None = None,
               net_clearances_mm: dict[str, float] | None = None,
               min_hole_to_hole_mm: float | None = None, skew_limit_mm: float = 0.0,
               escape_radius_mm: float = 0.0, neck_width_mm: float | None = None,
               board_graph: dict[str, Any] | None = None,
               length_target_mm: tuple[float, float] | None = None,
               length_bump_height_mm: float | None = None,
               length_headroom_mm: float = 0.0) -> dict[str, Any]:
    """One differential pair, two pads per polarity, in the engine: lane fan-outs out of each
    end's merge region, then a coupled body at ``target_spacing_mm``, an inverted P/N order
    turned back in a U or swapped through fan-out vias; bumps tune its skew, and coupled bumps
    bring the lanes' mean length into ``length_target_mm`` when given (keeping
    ``length_headroom_mm`` clear past each)."""
    graph = board_graph if board_graph is not None else read_pcb_graph(Path(board))
    rules = RoutingRules.from_arguments(
        Path(board), graph, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
        via_size_mm=via_size_mm, via_drill_mm=via_drill_mm, edge_clearance_mm=edge_clearance_mm,
        net_clearances_mm=net_clearances_mm, zones_block=False,
        min_hole_to_hole_mm=min_hole_to_hole_mm)
    pads = [pad for group in net_pad_groups for pad in group]
    policy = resolve_routing_layers(graph, pads, None, layer=layer, allow_vias=allow_vias,
                                    special=True)
    plan = route_pair_engine(
        Path(board), graph, net_pad_groups, rules=rules,
        layers=_engine_layers(policy, layer, allow_vias), allow_vias=allow_vias, grid_mm=grid_mm,
        max_expansions=max_expansions, deadline_ms=max_time_budget_ms(),
        timeout_s=routing_timeout_s(), pitch_mm=target_spacing_mm,
        skew_limit_mm=skew_limit_mm, escape_radius_mm=escape_radius_mm, neck_width_mm=neck_width_mm,
        length_target_mm=length_target_mm, length_bump_height_mm=length_bump_height_mm,
        length_headroom_mm=length_headroom_mm)
    return {**plan, "layer": layer, "layer_policy": {
        key: policy[key] for key in ("mode", "selected_layers", "plane_role", "layer_roles")
        if key in policy}}


# A pair leg is a bridge obligation, not a coupled pair, only when both polarities are short
# connections between duplicate pads of one footprint (the USB-C bridge: two pads per polarity,
# a millimetre apart).  Pairing those four pads by proximity would invent a cross-polarity
# coupling, and it reverses when the connector rows interleave.
SHORT_BRIDGE_MAX_SPAN_MM = 2.5


def explain_obstacle(board: Path, object_id: str, *, net: int = -1,
                     layers: list[str] | None = None, track_width_mm: float | None = None,
                     clearance_mm: float | None = None, edge_clearance_mm: float | None = None,
                     zones_block: bool = False) -> dict[str, Any]:
    """What the router keeps a track of ``net`` away from around one board object, under the
    rules a plan on ``board`` resolves (explicit arguments win, as for the planners)."""
    graph = read_pcb_graph(Path(board))
    rules = resolve_routing_rules(board, graph, track_width_mm=track_width_mm,
                                  clearance_mm=clearance_mm, edge_clearance_mm=edge_clearance_mm,
                                  zones_block=zones_block)
    return explain_obstacle_engine(Path(board), graph, object_id, rules=rules, net=net,
                                   layers=layers, width_mm=track_width_mm,
                                   timeout_s=routing_timeout_s())


def explain_connection(board: Path, start_pad_id: str, end_pad_id: str, *,
                       track_width_mm: float | None = None, clearance_mm: float | None = None,
                       margin_mm: float = 0.5, max_objects: int = 40) -> dict[str, Any]:
    """The routing engine's corridor analysis of one two-pad connection, under the rules a plan
    on ``board`` resolves; ``design_rules`` names where the width and clearance came from."""
    graph = read_pcb_graph(Path(board))
    rules = resolve_routing_rules(board, graph, track_width_mm=track_width_mm,
                                  clearance_mm=clearance_mm)
    result = explain_connection_engine(Path(board), graph, start_pad_id, end_pad_id, rules=rules,
                                       width_mm=track_width_mm, margin_mm=margin_mm,
                                       max_objects=max_objects, timeout_s=routing_timeout_s())
    sources = rules.design_rules.get("sources") or {}
    result["design_rules"] = {key: sources.get(key) for key in ("track_width_mm", "clearance_mm")}
    return result


def same_footprint_short_bridge(graph: dict[str, Any], groups: list[list[str]]) -> bool:
    """Whether ``groups`` (one two-pad group per polarity) is a same-footprint short bridge."""
    if len(groups) != 2 or any(len(group) != 2 for group in groups):
        return False
    pads = {str(pad.get("object_id")): pad
            for pad in graph.get("objects", {}).get("pads", []) or []}
    selected = [pads.get(str(pad_id)) for group in groups for pad_id in group]
    if any(pad is None for pad in selected):
        return False
    footprints = {str(pad.get("footprint_id") or "") for pad in selected}
    if len(footprints) != 1 or "" in footprints:
        return False
    return all(math.dist(_pad_xy(first), _pad_xy(second)) <= SHORT_BRIDGE_MAX_SPAN_MM
               for first, second in (selected[:2], selected[2:]))


def _pad_xy(pad: dict[str, Any]) -> tuple[float, float]:
    position = pad.get("position") or {}
    return float(position.get("x_mm", 0.0)), float(position.get("y_mm", 0.0))


def graph_without_net_copper(graph: dict[str, Any], net_codes: set[int]) -> dict[str, Any]:
    """``graph`` without the tracks and vias of ``net_codes`` (copper a plan rips up)."""
    if not net_codes:
        return graph
    objects = dict(graph.get("objects") or {})
    for collection in ("tracks", "vias"):
        objects[collection] = [item for item in objects.get(collection, []) or []
                               if int(item.get("net") or 0) not in net_codes]
    return {**graph, "objects": objects}


def pair_net_codes(graph: dict[str, Any], net_pad_groups: list[list[str]]) -> set[int]:
    selected = {str(pad_id) for group in net_pad_groups for pad_id in group}
    return {int(pad.get("net") or 0) for pad in graph.get("objects", {}).get("pads", []) or []
            if str(pad.get("object_id") or "") in selected and int(pad.get("net") or 0) > 0}


def plan_global_routes(board: Path, net_pad_groups: list[list[str]], rules: RoutingRules,
                       coarse_grid_mm: float = 0.0, layers: list[str] | None = None,
                       allow_vias: bool = True, via_cost: int = 4, capacity: int | None = None,
                       max_iterations: int = 8, max_expansions_per_connection: int = 100_000,
                       present_penalty: int = 4, history_penalty: int = 2,
                       resource_feedback: dict[str, int] | None = None,
                       semantic_board: Path | None = None) -> dict[str, Any]:
    """Plan coarse whole-board corridors (the engine's coarse PathFinder) under ``rules``.

    A net on a declared signal path of ``semantic_board``'s bound handoff (default ``board``; a
    scratch copy names its original) plans its branches as one connection onto its trunk.

    ``coarse_grid_mm=0.0`` derives the grid from the selected pads' finest pitch (reported as
    ``metrics.coarse_grid_mm``).  The plan carries ``pad_escape_deficit_analysis`` (a sibling
    of ``layout_feedback``) with each ``pad_escape_deficits`` entry classified
    ``source_envelope`` / ``neighbor_envelope`` and the neighbor blockers named.  The rules may
    come from another board than ``board`` (a scratch copy of it).
    """
    graph = read_pcb_graph(Path(board))
    plan = plan_global_routes_engine(
        graph, net_pad_groups, rules=engine_rules(rules, Path(board), graph), layers=layers,
        allow_vias=allow_vias, coarse_grid_mm=coarse_grid_mm, max_iterations=max_iterations,
        capacity=capacity, via_cost=via_cost, present_penalty=present_penalty,
        history_penalty=history_penalty, resource_feedback=resource_feedback,
        max_expansions_per_connection=max_expansions_per_connection,
        deadline_ms=max_time_budget_ms(), timeout_s=routing_timeout_s(),
        trunks=signal_path_trunks(Path(semantic_board or board), graph))
    deficits = (plan.get("layout_feedback") or {}).get("pad_escape_deficits") or []
    if deficits:
        plan["pad_escape_deficit_analysis"] = classify_pad_escape_deficits(
            graph, deficits, rules.track_width_mm, rules.clearance_mm, rules.net_track_widths_mm)
    return plan
