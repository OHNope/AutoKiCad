"""Differential-pair special routes in the routing engine.

A pair with two pads per polarity is one engine ``route_pair`` call: a lane fan-out out of each
end's merge region, then a coupled body whose skew bumps take back (``pcb_routing_engine``).  A
v2 profile's explicit tree (``pair_nodes`` / ``pair_legs``: USB-C A6/B6 duplicates, an ESD
stop) routes leg by leg, each accepted leg same-net copper the next one may join and an obstacle
to the other polarity.  A leg whose two ends are duplicate pads of one footprint
(:func:`pcb_routing.same_footprint_short_bridge`) is not coupled: its two nets negotiate
as ordinary nets.  So does a pair whose profile states ``coupling: independent_fallback_allowed``
when the coupled route is clearly longer, or does not route (user decision 2026-10-14, low-speed
CAN/RS-485/LIN-class pairs).  Only that field decides it; ``evidence_refs`` explain the source.

The hand-written v2 ``topology`` (waypoints, via reservations, layer handoffs) is gone: the
engine finds fan-outs, layer changes and an inverted P/N order itself (user decision
2026-10-11).  A profile's ``coupled_regions`` / ``escape_regions`` stay declarations for the
review and the placement corridors; the router does not read them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, get_args

from .pcb_board import read_pcb_graph
from .pcb_routing import (graph_without_net_copper, pair_net_codes, route_negotiated_signals,
                          route_pair, same_footprint_short_bridge)
from .pcb_tool_contracts import PairCoupling

#: A pair allowed the independent fallback keeps its coupled route unless that is this much
#: longer than two independent lanes.
COUPLED_LENGTH_SLACK = 0.10
PAIR_COUPLINGS = get_args(PairCoupling)


def require_pair_coupling(profile: dict[str, Any], where: str = "profile") -> None:
    """Refuse a differential-pair profile that does not state its coupling, with the fix."""
    if profile.get("coupling") not in PAIR_COUPLINGS:
        raise ValueError(
            f"{where}.coupling must be \"continuous\" (the pair stays coupled end to end) or "
            "\"independent_fallback_allowed\" (a low-speed CAN/RS-485/LIN-class pair that may route "
            "as two independent lanes when the coupled route does not fit or is clearly longer); "
            "evidence_refs notes no longer decide it")


def reject_removed_fields(profile: dict[str, Any]) -> None:
    """Refuse a profile in a removed format with the fix: the hand-written v2 ``topology``, and
    a differential pair that leaves its coupling to evidence notes."""
    if profile.get("topology") is not None:
        raise ValueError(
            "special_routing_profile.v2 `topology` was removed: the routing engine finds "
            "fan-outs, layer changes and an inverted P/N order itself. Drop it; keep "
            "pair_nodes/pair_legs for a pair with more than two pads per polarity")
    if profile.get("kind") == "differential_pair":
        require_pair_coupling(profile)


def independent_escape_allowed(profile: dict[str, Any]) -> bool:
    """Whether the pair may route as two independent lanes (``coupling`` says so)."""
    return profile["coupling"] == "independent_fallback_allowed"


def pair_legs(profile: dict[str, Any], groups: list[list[str]]) -> list[list[list[str]]]:
    """The pair's legs, each ``[[positive pads], [negative pads]]`` with two pads per polarity."""
    nodes = profile.get("pair_nodes")
    if profile.get("schema_version") == "special_routing_profile.v2" and nodes:
        return [[[nodes[a]["positive_pad_id"], nodes[b]["positive_pad_id"]],
                 [nodes[a]["negative_pad_id"], nodes[b]["negative_pad_id"]]]
                for a, b in profile["pair_legs"]]
    if len(groups) == 2 and all(len(group) == 2 for group in groups):
        return [groups]
    raise ValueError("a differential pair with more than two pads per polarity needs "
                     "special_routing_profile.v2 pair_nodes and pair_legs")


def _graph_with_operations(graph: dict[str, Any], operations: list[dict[str, Any]]
                           ) -> dict[str, Any]:
    """``graph`` with the tracks and vias ``operations`` add (earlier legs of the pair).

    They go in locked: the pair engine treats every unlocked track of the pair's own nets as
    copper it replaces, which made each later leg route straight over the earlier legs' other
    polarity (CAN_H over CAN_L at a shared ESD node, 2026-10-20).  Locked, an earlier leg is
    joinable copper for its own net and an obstacle to the other polarity.
    """
    tracks, vias = [], []
    for index, op in enumerate(operations):
        args = op.get("arguments") or {}
        if op.get("op") == "add_track":
            start, end = args["start"], args["end"]
            tracks.append({"object_id": f"pair-leg-track:{index}", "kicad_uuid": f"pair-leg-track:{index}",
                           "start": {"x_mm": start[0], "y_mm": start[1]},
                           "end": {"x_mm": end[0], "y_mm": end[1]}, "layer": args["layer"],
                           "width_mm": args["width_mm"], "net": args["net"], "locked": True})
        elif op.get("op") == "add_via":
            at = args["at"]
            vias.append({"object_id": f"pair-leg-via:{index}", "kicad_uuid": f"pair-leg-via:{index}",
                         "position": {"x_mm": at[0], "y_mm": at[1]}, "layers": args["layers"],
                         "size_mm": args["size_mm"], "drill_mm": args["drill_mm"],
                         "via_type": args.get("via_type", "through"), "net": args["net"],
                         "locked": True})
    objects = dict(graph["objects"])
    objects["tracks"] = [*objects.get("tracks", []), *tracks]
    objects["vias"] = [*objects.get("vias", []), *vias]
    return {**graph, "objects": objects}


def _independent(board: Path, graph: dict[str, Any], groups: list[list[str]], kind: str,
                 track_width_mm: float, clearance_mm: float, grid_mm: float, layer: str,
                 allow_vias: bool, via_size_mm: float, via_drill_mm: float,
                 rules: dict[str, Any]) -> dict[str, Any]:
    """The pair's two lanes negotiated as ordinary nets, in the pair candidate shape."""
    routed = route_negotiated_signals(
        board, groups, track_width_mm, clearance_mm, grid_mm=grid_mm, layer=layer,
        allow_vias=allow_vias, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm,
        special=True, copper_mode="incremental", board_graph=graph,
        net_clearances_mm=rules.get("net_clearances_mm"),
        min_hole_to_hole_mm=rules.get("min_hole_to_hole_mm"))
    if not routed.get("success"):
        return routed
    routes = routed.get("routes") or []
    lengths = [float((route.get("metrics") or {}).get("length_mm") or 0.0) for route in routes]
    vias = [int((route.get("metrics") or {}).get("via_count") or 0) for route in routes]
    return {**routed, "kind": kind,
            "routes": [{"net": route.get("net"), "net_name": route.get("net_name"),
                        "metrics": {"length_mm": length, "via_count": count}}
                       for route, length, count in zip(routes, lengths, vias)],
            "metrics": {**(routed.get("metrics") or {}), "lengths_mm": lengths,
                        "skew_mm": round(max(lengths) - min(lengths), 6), "via_counts": vias},
            "spacing": {"minimum_mm": None, "maximum_mm": None, "maximum_enforced": False},
            "context": {**(routed.get("context") or {}), "continuous_coupling_claimed": False}}


def _leg(board: Path, graph: dict[str, Any], groups: list[list[str]], profile: dict[str, Any],
         *, track_width_mm: float, clearance_mm: float, grid_mm: float, layer: str,
         allow_vias: bool, via_size_mm: float, via_drill_mm: float, rules: dict[str, Any],
         tune_skew: bool) -> dict[str, Any]:
    flat = dict(track_width_mm=track_width_mm, clearance_mm=clearance_mm, grid_mm=grid_mm,
                layer=layer, allow_vias=allow_vias, via_size_mm=via_size_mm,
                via_drill_mm=via_drill_mm, rules=rules)
    if same_footprint_short_bridge(graph, groups):
        bridge = _independent(board, graph, groups, "same_footprint_bridge", **flat)
        if bridge.get("success"):
            bridge["bridge_obligations"] = [
                {"start_pad_id": group[0], "end_pad_id": group[1], "net": route["net"],
                 "length_mm": route["metrics"]["length_mm"]}
                for group, route in zip(groups, bridge["routes"])]
        return bridge
    coupled = route_pair(
        board, groups, track_width_mm, clearance_mm,
        target_spacing_mm=float(profile["target_spacing_mm"]), grid_mm=grid_mm, layer=layer,
        allow_vias=allow_vias, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm,
        max_skew_mm=float(profile.get("max_skew_mm", 0.0)),
        escape_radius_mm=float(profile.get("escape_radius_mm", 0.0)),
        neck_width_mm=profile.get("minimum_track_width_mm"), tune_skew=tune_skew,
        board_graph=graph, **rules)
    if not independent_escape_allowed(profile):
        return coupled
    independent = _independent(board, graph, groups, "differential_pair_independent_escape", **flat)
    if not independent.get("success"):
        return coupled
    coupled_length = sum(float(route["metrics"]["length_mm"]) for route in coupled.get("routes") or [])
    if coupled.get("success") and \
            coupled_length <= (1 + COUPLED_LENGTH_SLACK) * sum(independent["metrics"]["lengths_mm"]):
        return coupled
    return {**independent,
            "coupled_alternative": {"success": coupled.get("success"),
                                    "length_mm": round(coupled_length, 6) if coupled.get("success") else None,
                                    "failure_reason": coupled.get("failure_reason")}}


def route_differential_pair_profile(
        board: Path, profile: dict[str, Any], groups: list[list[str]], *, track_width_mm: float,
        clearance_mm: float, grid_mm: float, layer: str, allow_vias: bool, via_size_mm: float,
        via_drill_mm: float, rules: dict[str, Any], tune_skew: bool) -> dict[str, Any]:
    """Route the pair ``profile`` describes over ``groups`` (``[[positive], [negative]]``).

    ``rules`` are the pair's folded project rules (``net_clearances_mm``,
    ``min_hole_to_hole_mm``).  One leg answers with its own router's result; a tree answers with
    the legs summed per polarity, its spacing measured on the coupled legs.
    """
    legs = pair_legs(profile, groups)
    full = read_pcb_graph(board)
    graph = graph_without_net_copper(full, pair_net_codes(full, groups))
    if len(legs) == 1:
        return _leg(board, graph, legs[0], profile, track_width_mm=track_width_mm,
                    clearance_mm=clearance_mm, grid_mm=grid_mm, layer=layer,
                    allow_vias=allow_vias, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm,
                    rules=rules, tune_skew=tune_skew)
    operations: list[dict[str, Any]] = []
    lengths, vias = [0.0, 0.0], [0, 0]
    paths: list[list[Any]] = [[], []]
    spacing: list[float] = []
    for index, leg in enumerate(legs):
        result = _leg(board, _graph_with_operations(graph, operations), leg, profile,
                      track_width_mm=track_width_mm, clearance_mm=clearance_mm, grid_mm=grid_mm,
                      layer=layer, allow_vias=allow_vias, via_size_mm=via_size_mm,
                      via_drill_mm=via_drill_mm, rules=rules, tune_skew=tune_skew)
        if not result.get("success"):
            return {**result, "success": False, "operations": [], "leg_index": index,
                    "failure_reason": f"pair leg {index}: {result.get('failure_reason') or 'not routed'}"}
        operations.extend(op for op in result.get("operations") or [] if op.get("op") in ("add_track", "add_via"))
        for polarity, route in enumerate((result.get("routes") or [])[:2]):
            lengths[polarity] += float(route["metrics"]["length_mm"])
            vias[polarity] += int(route["metrics"]["via_count"])
            paths[polarity].extend(route.get("paths") or [])
        measured = result.get("spacing") or {}
        spacing += [value for value in (measured.get("minimum_mm"), measured.get("maximum_mm"))
                    if value is not None]
    nets = [pair_net_codes(full, [group]) for group in groups]
    return {"success": True, "status": "found", "kind": "differential_pair_v2",
            "operations": operations,
            "routes": [{"net": next(iter(codes), 0), "paths": paths[polarity],
                        "metrics": {"length_mm": round(lengths[polarity], 6),
                                    "via_count": vias[polarity]}}
                       for polarity, codes in enumerate(nets)],
            "metrics": {"lengths_mm": [round(value, 6) for value in lengths],
                        "skew_mm": round(abs(lengths[0] - lengths[1]), 6), "via_counts": vias,
                        "leg_count": len(legs)},
            "spacing": {"target_mm": float(profile["target_spacing_mm"]),
                        "minimum_mm": min(spacing, default=None),
                        "maximum_mm": max(spacing, default=None),
                        "maximum_enforced": bool(spacing),
                        "measurement_scope": "coupled_pair_legs"},
            "context": {"board_hash": (full.get("source") or {}).get("sha256", "")}}
