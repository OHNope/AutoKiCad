"""Differential-pair special routes in the routing engine.

A pair with two pads per polarity is one engine ``route_pair`` call: a lane fan-out out of each
end's merge region, then a coupled body whose skew bumps take back (``pcb_routing_engine``).  A
v2 profile's explicit tree (``pair_nodes`` / ``pair_legs``: USB-C A6/B6 duplicates, an ESD
stop, a termination) routes leg by leg, each accepted leg same-net copper the next one may join
and an obstacle to the other polarity.  The trunk -- the legs between ``pair_ends`` -- routes
first, from one end to the other; then every other leg is a stub: its two lanes negotiate as
ordinary nets and tee onto their own trunk copper (a termination is two short single-ended
taps, not a coupled pair), and their length is not pair length.  A leg whose two ends are
duplicate pads of one footprint (:func:`pcb_routing.same_footprint_short_bridge`) is not
coupled either: its two nets negotiate as ordinary nets, as does a leg whose every point lies
within ``escape_radius_mm`` of one of its ends, where the profile claims no coupling.  So does a
pair whose profile states
``coupling: independent_fallback_allowed`` when the coupled route is clearly longer, or does not
route (user decision 2026-10-14, low-speed CAN/RS-485/LIN-class pairs).  Only that field decides
it; ``evidence_refs`` explain the source.

A trunk leg whose ends put the positive pad on opposite sides of the line joining them (a planar
mirror: an XH connector against an MCP2562) cannot stay coupled without a crossing; the coupled
route answers it with a U, a detour round a part or vias on both lanes, or searches until it
fails.  Such a leg routes as one crossing: one net on one layer with no via, the other hopping it
(tried both ways round; the skew within the planning limit first, then the least copper, each via
counted as ``VIA_EQUIVALENT_MM`` of track).  A coupled route that resolves an inversion on a leg
the line test does not call a mirror is weighed against the crossing the same way; one that fails
stays failed.

The hand-written v2 ``topology`` (waypoints, via reservations, layer handoffs) is gone: the
engine finds fan-outs, layer changes and an inverted P/N order itself (user decision
2026-10-11).  A profile's ``coupled_regions`` / ``escape_regions`` stay declarations for the
review and the placement corridors; the router does not read them.

The pair's ``skew.timing`` is a budget in time (``pcb_timing_budget``); the router works to its
planning limit in millimetres (:func:`pair_skew_limit_mm`), the budget less its measurement
margin on the slowest copper layer.  The review judges the result in time.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, get_args

from ..core.geometry import cross, xy
from .pcb_board import read_pcb_graph
from .pcb_routing import (graph_without_net_copper, pair_net_codes, route_negotiated_signals,
                          route_pair, same_footprint_short_bridge)
from .pcb_timing_budget import board_delays, pair_skew_budget, pair_skew_timing, skew_limit_mm
from .pcb_tool_contracts import PairCoupling

#: A pair allowed the independent fallback keeps its coupled route unless that is this much
#: longer than two independent lanes.
COUPLED_LENGTH_SLACK = 0.10
PAIR_COUPLINGS = get_args(PairCoupling)
#: The track length one via costs when an inverted leg's candidates are compared.
VIA_EQUIVALENT_MM = 1.0
#: How far across the line joining a leg's ends a pad axis must stand to give that end a side
#: (sine of the angle; 0.5 is 30 degrees).
MIRROR_MIN_SINE = 0.5


def require_pair_coupling(profile: dict[str, Any], where: str = "profile") -> None:
    """Refuse a differential-pair profile that does not state its coupling, with the fix."""
    if profile.get("coupling") not in PAIR_COUPLINGS:
        raise ValueError(
            f"{where}.coupling must be \"continuous\" (the pair stays coupled end to end) or "
            "\"independent_fallback_allowed\" (a low-speed CAN/RS-485/LIN-class pair that may route "
            "as two independent lanes when the coupled route does not fit or is clearly longer); "
            "evidence_refs notes no longer decide it")


def pair_skew_limit_mm(board: Path, profile: dict[str, Any]) -> float:
    """The length mismatch the router may leave on ``board`` within the pair's time budget."""
    delays = board_delays(board)
    return skew_limit_mm(pair_skew_budget(profile, delays), delays)


def reject_removed_fields(profile: dict[str, Any]) -> None:
    """Refuse a profile in a removed format with the fix: the hand-written v2 ``topology``, a
    differential pair that leaves its coupling to evidence notes, and the fixed ``max_skew_mm``
    that ``skew.timing`` replaced."""
    if profile.get("topology") is not None:
        raise ValueError(
            "special_routing_profile.v2 `topology` was removed: the routing engine finds "
            "fan-outs, layer changes and an inverted P/N order itself. Drop it; keep "
            "pair_nodes/pair_legs for a pair with more than two pads per polarity")
    if profile.get("kind") == "differential_pair":
        require_pair_coupling(profile)
    if profile.get("kind") in ("differential_pair", "length_matched"):
        pair_skew_timing(profile)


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


def graph_with_operations(graph: dict[str, Any], operations: list[dict[str, Any]]
                           ) -> dict[str, Any]:
    """``graph`` with the tracks and vias ``operations`` add (earlier legs of the pair).

    They go in locked: the pair engine treats every unlocked track of the pair's own nets as
    copper it replaces, which made each later leg route straight over the earlier legs' other
    polarity (CAN_H over CAN_L at a shared ESD node, 2026-10-20).  Locked, an earlier leg is
    joinable copper for its own net and an obstacle to the other polarity.
    """
    names = {int(net.get("code") or 0): net.get("name") for net in graph["objects"].get("nets") or []}
    tracks, vias = [], []
    for index, op in enumerate(operations):
        args = op.get("arguments") or {}
        if op.get("op") == "add_track":
            start, end = args["start"], args["end"]
            tracks.append({"object_id": f"pair-leg-track:{index}", "kicad_uuid": f"pair-leg-track:{index}",
                           "start": {"x_mm": start[0], "y_mm": start[1]},
                           "end": {"x_mm": end[0], "y_mm": end[1]}, "layer": args["layer"],
                           "width_mm": args["width_mm"], "net": args["net"],
                           "net_name": names.get(int(args["net"])), "locked": True})
        elif op.get("op") == "add_via":
            at = args["at"]
            vias.append({"object_id": f"pair-leg-via:{index}", "kicad_uuid": f"pair-leg-via:{index}",
                         "position": {"x_mm": at[0], "y_mm": at[1]}, "layers": args["layers"],
                         "size_mm": args["size_mm"], "drill_mm": args["drill_mm"],
                         "via_type": args.get("via_type", "through"), "net": args["net"],
                         "net_name": names.get(int(args["net"])), "locked": True})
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


def _inside_escape(graph: dict[str, Any], groups: list[list[str]], profile: dict[str, Any]) -> bool:
    """Whether every point between the leg's two ends lies within ``escape_radius_mm`` of one of
    them: the profile claims no coupling there, so the leg is two lanes, not a coupled body
    pulled together between two fan-outs (rec11's J3 -> D1)."""
    radius = float(profile.get("escape_radius_mm") or 0.0)
    if radius <= 0:
        return False
    pads = {pad["object_id"]: pad for pad in graph["objects"]["pads"]}
    (p_a, p_b), (n_a, n_b) = ([xy(pads[pad_id]["position"]) for pad_id in group] for group in groups)
    return math.dist(((p_a[0] + n_a[0]) / 2, (p_a[1] + n_a[1]) / 2),
                     ((p_b[0] + n_b[0]) / 2, (p_b[1] + n_b[1]) / 2)) <= 2 * radius


def _leg(board: Path, graph: dict[str, Any], groups: list[list[str]], profile: dict[str, Any],
         limit: float, *, track_width_mm: float, clearance_mm: float, grid_mm: float, layer: str,
         allow_vias: bool, via_size_mm: float, via_drill_mm: float, rules: dict[str, Any]) -> dict[str, Any]:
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
    if _inside_escape(graph, groups, profile):
        return _independent(board, graph, groups, "pair_escape_leg", **flat)
    coupled = route_pair(
        board, groups, track_width_mm, clearance_mm,
        target_spacing_mm=float(profile["target_spacing_mm"]), grid_mm=grid_mm, layer=layer,
        allow_vias=allow_vias, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm,
        skew_limit_mm=limit,
        escape_radius_mm=float(profile.get("escape_radius_mm", 0.0)),
        neck_width_mm=profile.get("minimum_track_width_mm"),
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


def trunk_leg_indices(profile: dict[str, Any]) -> list[int]:
    """The pair_legs between the pair's two ends, in order from the first end: ``pair_ends`` when
    declared, else the two leaves of a leg tree that is a plain path (validation refuses a
    branching tree without ``pair_ends``).  A v1 pair is its one leg."""
    legs = [tuple(leg) for leg in profile.get("pair_legs") or [[0, 1]]]
    nodes = {node for leg in legs for node in leg}
    ends = profile.get("pair_ends") or [node for node in sorted(nodes)
                                         if sum(node in leg for leg in legs) == 1]
    start, goal = ends
    stack: list[tuple[int, list[int]]] = [(start, [])]
    while stack:
        node, walked = stack.pop()
        if node == goal:
            return walked
        for index, (a, b) in enumerate(legs):
            if node in (a, b) and index not in walked:
                stack.append((b if node == a else a, [*walked, index]))
    raise ValueError("pair_ends are not joined by pair_legs")


def _crossing(board: Path, graph: dict[str, Any], groups: list[list[str]], straight: int,
              *, track_width_mm: float, clearance_mm: float, grid_mm: float, layer: str,
              allow_vias: bool, via_size_mm: float, via_drill_mm: float,
              rules: dict[str, Any]) -> dict[str, Any]:
    """An inverted leg as one crossing: ``groups[straight]`` on its pads' layer with no via, then
    the other net hopping it, the straight copper an obstacle on that layer."""
    flat = dict(track_width_mm=track_width_mm, clearance_mm=clearance_mm, grid_mm=grid_mm,
                via_size_mm=via_size_mm, via_drill_mm=via_drill_mm, rules=rules)
    first = _independent(board, graph, [groups[straight]], "pair_crossing_straight",
                         layer=layer, allow_vias=False, **flat)
    if not first.get("success"):
        return first
    operations = [op for op in first.get("operations") or [] if op.get("op") in ("add_track", "add_via")]
    second = _independent(board, graph_with_operations(graph, operations), [groups[1 - straight]],
                          "pair_crossing_hop", layer=layer, allow_vias=allow_vias, **flat)
    if not second.get("success"):
        return second
    routes = [None, None]
    routes[straight], routes[1 - straight] = first["routes"][0], second["routes"][0]
    lengths = [float(route["metrics"]["length_mm"]) for route in routes]
    via_counts = [int(route["metrics"]["via_count"]) for route in routes]
    return {"success": True, "status": "found", "kind": "differential_pair_polarity_crossing",
            "operations": operations + [op for op in second.get("operations") or []
                                        if op.get("op") in ("add_track", "add_via")],
            "routes": routes, "straight_polarity": straight,
            "metrics": {"lengths_mm": lengths, "skew_mm": round(abs(lengths[0] - lengths[1]), 6),
                        "via_counts": via_counts},
            "spacing": {"minimum_mm": None, "maximum_mm": None, "maximum_enforced": False},
            "context": {"continuous_coupling_claimed": False}}


def _mirrored(graph: dict[str, Any], groups: list[list[str]]) -> bool:
    """Whether the leg's ends put the positive pad on opposite sides of the line joining them:
    a planar mirror no coupled route keeps without a crossing, a U or a detour.

    Only an end whose pad axis stands clearly across that line (more than
    ``MIRROR_MIN_SINE`` of the axis off it) has a side; a pair lying along the line leaves on a
    turn the test cannot see, and is never called a mirror."""
    pads = {pad["object_id"]: pad for pad in graph["objects"]["pads"]}
    (p_a, p_b), (n_a, n_b) = ([xy(pads[pad_id]["position"]) for pad_id in group] for group in groups)
    mid_a = ((p_a[0] + n_a[0]) / 2, (p_a[1] + n_a[1]) / 2)
    mid_b = ((p_b[0] + n_b[0]) / 2, (p_b[1] + n_b[1]) / 2)
    chord = math.dist(mid_a, mid_b)
    if chord <= 1e-9:
        return False
    sines = [(cross(mid_a, mid_b, p) - cross(mid_a, mid_b, mid)) / (chord * math.dist(p, mid))
             for p, mid in ((p_a, mid_a), (p_b, mid_b))]
    return all(abs(sine) > MIRROR_MIN_SINE for sine in sines) and sines[0] * sines[1] < 0


def _trunk_leg(board: Path, graph: dict[str, Any], groups: list[list[str]],
               profile: dict[str, Any], limit: float, **flat: Any) -> dict[str, Any]:
    """One trunk leg: one crossing when its ends are a mirror (:func:`_mirrored`), else the
    coupled route -- or a crossing after all when that route resolved an inversion (a U, a via
    swap) and the crossing is cheaper.  A coupled route that simply fails stays failed: only
    ``coupling: independent_fallback_allowed`` lets uncoupled lanes stand in for it.  A crossing
    whose hop needs no via is two independent lanes, not a crossing, and is dropped."""
    def rank(result: dict[str, Any]) -> tuple[bool, float, float]:
        routes = result.get("routes") or []
        skew = float((result.get("metrics") or {}).get("skew_mm") or 0.0)
        cost = sum(float(route["metrics"]["length_mm"]) + VIA_EQUIVALENT_MM * int(route["metrics"]["via_count"])
                   for route in routes)
        return skew > limit, round(cost, 3), skew

    def crossings() -> list[dict[str, Any]]:
        return [result for straight in (0, 1)
                if (result := _crossing(board, graph, groups, straight, **flat)).get("success")
                and result["metrics"]["via_counts"][1 - straight] > 0]

    if _mirrored(graph, groups) and not same_footprint_short_bridge(graph, groups):
        found = crossings()
        if found:
            return min(found, key=rank)
    coupled = _leg(board, graph, groups, profile, limit, **flat)
    if not coupled.get("success") or coupled.get("kind") == "same_footprint_bridge" \
            or coupled.get("inversion") in (None, "none"):
        return coupled
    best = min([coupled, *crossings()], key=rank)
    if best is not coupled:
        best["coupled_alternative"] = {
            "success": coupled.get("success"), "inversion": coupled.get("inversion"),
            "failure_reason": coupled.get("failure_reason"),
            "via_counts": (coupled.get("metrics") or {}).get("via_counts")}
    return best


def route_differential_pair_profile(
        board: Path, profile: dict[str, Any], groups: list[list[str]], *, track_width_mm: float,
        clearance_mm: float, grid_mm: float, layer: str, allow_vias: bool, via_size_mm: float,
        via_drill_mm: float, rules: dict[str, Any]) -> dict[str, Any]:
    """Route the pair ``profile`` describes over ``groups`` (``[[positive], [negative]]``).

    ``rules`` are the pair's folded project rules (``net_clearances_mm``,
    ``min_hole_to_hole_mm``).  One leg answers with its own router's result; a tree answers with
    its trunk legs summed per polarity (stub legs apart, ``stub_lengths_mm``), its spacing
    measured on the coupled legs.
    """
    legs = pair_legs(profile, groups)
    limit = pair_skew_limit_mm(board, profile)
    full = read_pcb_graph(board)
    graph = graph_without_net_copper(full, pair_net_codes(full, groups))
    flat = dict(track_width_mm=track_width_mm, clearance_mm=clearance_mm, grid_mm=grid_mm,
                layer=layer, allow_vias=allow_vias, via_size_mm=via_size_mm,
                via_drill_mm=via_drill_mm, rules=rules)
    if len(legs) == 1:
        return _trunk_leg(board, graph, legs[0], profile, limit, **flat)
    trunk = trunk_leg_indices(profile)
    order = trunk + [index for index in range(len(legs)) if index not in trunk]
    operations: list[dict[str, Any]] = []
    lengths, stubs, vias = [0.0, 0.0], [0.0, 0.0], [0, 0]
    paths: list[list[Any]] = [[], []]
    spacing: list[float] = []
    kinds: list[dict[str, Any]] = []
    for index in order:
        leg = legs[index]
        current = graph_with_operations(graph, operations)
        stub = index not in trunk
        result = (_independent(board, current, leg, "pair_stub", **flat) if stub
                  else _trunk_leg(board, current, leg, profile, limit, **flat))
        if not result.get("success"):
            return {**result, "success": False, "operations": [], "leg_index": index,
                    "failure_reason": f"pair leg {index}: {result.get('failure_reason') or 'not routed'}"}
        added = [op for op in result.get("operations") or [] if op.get("op") in ("add_track", "add_via")]
        kinds.append({"leg_index": index, "kind": result.get("kind"),
                      "role": "stub" if stub else "trunk",
                      **({"inversion": result["inversion"]} if result.get("inversion") else {})})
        operations.extend(added)
        for polarity, route in enumerate((result.get("routes") or [])[:2]):
            (stubs if stub else lengths)[polarity] += float(route["metrics"]["length_mm"])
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
                                    "stub_length_mm": round(stubs[polarity], 6),
                                    "via_count": vias[polarity]}}
                       for polarity, codes in enumerate(nets)],
            "metrics": {"lengths_mm": [round(value, 6) for value in lengths],
                        "stub_lengths_mm": [round(value, 6) for value in stubs],
                        "skew_mm": round(abs(lengths[0] - lengths[1]), 6), "via_counts": vias,
                        "leg_count": len(legs)},
            "legs": kinds,
            "spacing": {"target_mm": float(profile["target_spacing_mm"]),
                        "minimum_mm": min(spacing, default=None),
                        "maximum_mm": max(spacing, default=None),
                        "maximum_enforced": bool(spacing),
                        "measurement_scope": "coupled_pair_legs"},
            "context": {"board_hash": (full.get("source") or {}).get("sha256", "")}}
