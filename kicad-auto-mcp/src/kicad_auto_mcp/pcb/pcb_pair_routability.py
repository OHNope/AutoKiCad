"""Placement-time differential-pair routability: P/N order, net turn and inherent skew.

A coupled pair cannot be routed better than its endpoints allow.  The lanes of a coupled route
never cross, so the side the positive lane is on (relative to the direction of travel) is the
same where the pair leaves one footprint and where it enters the next.  When the two ends
disagree, only a 180-degree turn (or a crossing via pair) reconciles them -- the router reports
``polarity_inverted``.  And every 45-degree bend lengthens the outer lane by
``2 * pitch * tan(22.5) = 0.828 * pitch``, so the net turn between leaving one port and entering
the next fixes a skew no routing removes: ``0.828 * pitch * net_turn / 45``.  Both are
properties of the placement; this module reports them while the parts can still be turned.

Model.  A *port* is a footprint's closest positive/negative pad pair.  A coupled pair leaves a
port perpendicular to its axis, on a side its other pads leave open (none within 2 mm past the
pads) and the footprint's body does not cover: a placement-envelope box reaching more than
``BODY_MARGIN_MM`` past the pads blocks, unless a facing pin row lies beyond it -- the body of
an SOIC between its rows is routable, a connector housing is not -- without leaving the board.  A leg runs from one port to the next: it turns from the leaving direction
towards the far port and from there into the entering direction, so its net turn is the sum
of those two signed angles and its gross turn their absolute sum.  Of all exit choices a leg
keeps the one with the least net turn among those that keep the P/N order; it is *inverted*
when keeping the order costs 180 degrees more net turn than the best order-breaking choice.

Legs are the declared ``pair_nodes``/``pair_legs`` of a v2 profile; without them every
footprint carrying both nets is a node and the nodes are chained along the shortest path.  A
footprint carrying both nets that is not a declared node (an ESD array, a common-mode choke
port) is judged as a part the pair passes through: inserted into the nearest leg, each of its
rotations is scored by the turns of the two legs through it.  Two discrete series parts (one
per net) carry no port and are not evaluated.

Every finding suggests poses: a node turned by 90/180/270 degrees about its origin, kept when
it removes an inversion or brings the skew within ``max_skew_mm``, ranked by the gross turn it
leaves.  Rotation preserves which side of a one-sided port the positive pad is on, so an
inversion between two one-sided ports has no rotation fix; the finding then says to mirror or
swap the pins, or to use lane polarity inversion.
"""

from __future__ import annotations

import itertools
import math
from typing import Any

from ..core.geometry import (pad_world_half_extents, place_point, point_in_polygon,
                             point_segment_distance)

#: The skew of one 45-degree bend, per unit of pitch: ``2 * tan(22.5 deg)``.
BEND_SKEW_PER_PITCH = 2.0 * math.tan(math.radians(22.5))
#: How far the footprint's own body may extend past the pads on a side the pair still leaves.
BODY_MARGIN_MM = 1.5
#: How far past the pads the exit must stay on the board.
EDGE_PROBE_MM = 1.0
_COMPASS = ("east", "south-east", "south", "south-west", "west", "north-west", "north",
            "north-east")

Vector = tuple[float, float]


def _sub(a: Vector, b: Vector) -> Vector:
    return a[0] - b[0], a[1] - b[1]


def _cross(a: Vector, b: Vector) -> float:
    """Positive when ``b`` is clockwise of ``a`` on screen (file y points down)."""
    return a[0] * b[1] - a[1] * b[0]


def _unit(v: Vector) -> Vector:
    length = math.hypot(*v)
    return (v[0] / length, v[1] / length) if length > 1e-12 else (0.0, 0.0)


def _angle(a: Vector, b: Vector) -> float:
    """Signed degrees from ``a`` to ``b`` in (-180, 180]; clockwise on screen is positive."""
    return math.degrees(math.atan2(_cross(a, b), a[0] * b[0] + a[1] * b[1]))


def _compass(v: Vector) -> str:
    return _COMPASS[round(math.degrees(math.atan2(v[1], v[0])) / 45.0) % 8]


def _sign(value: float) -> int:
    return 1 if value > 1e-9 else -1 if value < -1e-9 else 0


def _xy(item: dict[str, Any], key: str) -> Vector:
    return float(item[key]["x_mm"]), float(item[key]["y_mm"])


class _Port:
    """One footprint's positive/negative pad pair, posable at any rotation about its origin."""

    def __init__(self, footprint: dict[str, Any], p: dict[str, Any], n: dict[str, Any],
                 own_pads: list[dict[str, Any]]):
        self.footprint, self.p, self.n = footprint, p, n
        self.reference = str(footprint.get("reference") or footprint["object_id"])
        self.origin = _xy(footprint, "position")
        self.rotation = float(footprint.get("rotation_deg") or 0.0) % 360.0
        self.locked = bool(footprint.get("locked"))
        self.p_local, n_local = _xy(p, "local_position"), _xy(n, "local_position")
        self.mid_local = ((self.p_local[0] + n_local[0]) / 2, (self.p_local[1] + n_local[1]) / 2)
        axis = _unit(_sub(n_local, self.p_local))
        normals = ((-axis[1], axis[0]), (axis[1], -axis[0]))
        box = (footprint.get("placement_envelope") or {}).get("local_bbox")
        span = math.dist(self.p_local, n_local) / 2.0
        others = [_xy(pad, "local_position") for pad in own_pads if pad is not p and pad is not n]
        #: ``(local normal, reach)``: the sides the pair can leave on and how far the pads reach.
        self.exits: list[tuple[Vector, float]] = []
        for normal in normals:
            reach = max(self._reach(pad, normal) for pad in (p, n))
            inside = _box_exit_distance(self.mid_local, normal, box) if box else 0.0
            ahead = [_dot(_sub(o, self.mid_local), normal) for o in others
                     if abs(_cross(normal, _sub(o, self.mid_local))) <= span + 0.5]
            own_pad_ahead = any(reach < along <= reach + 2.0 for along in ahead)
            # The body between two facing pin rows (SOIC, QFN rows) is routable copper space;
            # a connector housing with no pins behind it is not.
            facing_row = any(along > reach + 2.0 for along in ahead)
            body_open = inside - reach <= BODY_MARGIN_MM or facing_row
            if body_open and not own_pad_ahead:
                self.exits.append((normal, reach))
        #: No side qualified: both are judged rather than dropping the pair.
        self.unconstrained = not self.exits
        if self.unconstrained:
            self.exits = [(normal, max(self._reach(pad, normal) for pad in (p, n)))
                          for normal in normals]

    def _reach(self, pad: dict[str, Any], local_normal: Vector) -> float:
        world = place_point(*local_normal, (0.0, 0.0), self.rotation)
        half_x, half_y = pad_world_half_extents(pad)
        return _dot(_sub(_xy(pad, "local_position"), self.mid_local), local_normal) + \
            half_x * abs(world[0]) + half_y * abs(world[1])

    def pose(self, rotation: float) -> dict[str, Any]:
        """World geometry at ``rotation``: positive pad, port midpoint, exit headings."""
        return {"p": place_point(*self.p_local, self.origin, rotation),
                "mid": place_point(*self.mid_local, self.origin, rotation),
                "exits": [(place_point(*normal, (0.0, 0.0), rotation), reach)
                          for normal, reach in self.exits]}


def _dot(a: Vector, b: Vector) -> float:
    return a[0] * b[0] + a[1] * b[1]


def _box_exit_distance(point: Vector, direction: Vector, box: dict[str, Any]) -> float:
    """Distance along ``direction`` from ``point`` to where it leaves ``box`` (0 when outside)."""
    lo = (float(box["min_x_mm"]), float(box["min_y_mm"]))
    hi = (float(box["max_x_mm"]), float(box["max_y_mm"]))
    if not all(lo[i] - 1e-9 <= point[i] <= hi[i] + 1e-9 for i in (0, 1)):
        return 0.0
    return min(((hi[i] if direction[i] > 0 else lo[i]) - point[i]) / direction[i]
               for i in (0, 1) if abs(direction[i]) > 1e-12)


def _leg(a: dict[str, Any], b: dict[str, Any], outline: list[Vector] | None
         ) -> dict[str, Any] | None:
    """The leg from pose ``a`` to pose ``b`` at its best exits (``None`` when none is open)."""
    chord = _unit(_sub(b["mid"], a["mid"]))
    options = []
    for (leave, reach_a), (enter, reach_b) in itertools.product(a["exits"], b["exits"]):
        if outline and not all(
                point_in_polygon((pose["mid"][0] + e[0] * (r + EDGE_PROBE_MM),
                                  pose["mid"][1] + e[1] * (r + EDGE_PROBE_MM)),
                                 outline, include_boundary=True)
                for pose, e, r in ((a, leave, reach_a), (b, enter, reach_b))):
            continue
        heading_in = (-enter[0], -enter[1])
        first, second = _angle(leave, chord), _angle(chord, heading_in)
        net = 45.0 * round((first + second) / 45.0)
        side_a = _sign(_cross(leave, _sub(a["p"], a["mid"])))
        side_b = _sign(_cross(heading_in, _sub(b["p"], b["mid"])))
        options.append({"leave": leave, "enter": enter, "net": net,
                        "gross": 45.0 * round((abs(first) + abs(second)) / 45.0),
                        "positive_side": side_a, "consistent": side_a == side_b != 0})
    if not options:
        return None
    rank = lambda o: (abs(o["net"]), o["gross"])  # noqa: E731
    best_any = min(options, key=rank)
    kept = min((o for o in options if o["consistent"]), key=rank, default=None)
    inverted = kept is None or abs(kept["net"]) - abs(best_any["net"]) >= 180.0
    return {"shown": best_any if inverted else kept, "kept": kept, "inverted": inverted}


def _evaluate(ports: list[_Port], rotations: list[float], legs: list[tuple[int, int]],
              pitch: float | None, outline: list[Vector] | None) -> dict[str, Any]:
    poses = [port.pose(rotation) for port, rotation in zip(ports, rotations)]
    rows, total, complete, gross = [], 0.0, True, 0.0
    for first, second in legs:
        leg = _leg(poses[first], poses[second], outline)
        row: dict[str, Any] = {"from": ports[first].reference, "to": ports[second].reference}
        if leg is None:
            rows.append({**row, "status": "no_exit"})
            complete = False
            continue
        shown = leg["shown"]
        row.update(status="polarity_inverted" if leg["inverted"] else "consistent",
                   leave=_compass(shown["leave"]), enter_from=_compass(shown["enter"]),
                   net_turn_deg=shown["net"], gross_turn_deg=shown["gross"])
        gross += shown["gross"]
        if leg["inverted"]:
            complete = False
            if leg["kept"] is not None:
                row["order_kept_net_turn_deg"] = leg["kept"]["net"]
        elif pitch is not None:
            # A clockwise turn shortens the lane on its right: P there is the shorter lane.
            kept = leg["kept"]
            skew = -kept["positive_side"] * BEND_SKEW_PER_PITCH * pitch * kept["net"] / 45.0
            row["inherent_skew_mm"] = round(skew, 4)
            total += skew
        rows.append(row)
    return {"legs": rows, "total_skew_mm": round(total, 4) if complete and pitch else None,
            "inverted": sum(1 for row in rows if row["status"] != "consistent"), "gross": gross}


def _over(result: dict[str, Any], max_skew: float | None) -> int:
    if max_skew is None:
        return 0
    legs = sum(1 for leg in result["legs"] if abs(leg.get("inherent_skew_mm") or 0.0) > max_skew)
    total = result["total_skew_mm"]
    return legs + (1 if total is not None and abs(total) > max_skew else 0)


def _score(result: dict[str, Any], max_skew: float | None) -> tuple[int, int, float]:
    return result["inverted"], _over(result, max_skew), result["gross"]


def _chain(ports: list[_Port]) -> list[_Port]:
    """Ports in the order of the shortest path through all of them (exact up to 7 ports)."""
    if len(ports) <= 2:
        return ports
    mids = [port.pose(port.rotation)["mid"] for port in ports]

    def length(order: tuple[int, ...]) -> float:
        return sum(math.dist(mids[a], mids[b]) for a, b in zip(order, order[1:]))

    if len(ports) <= 7:
        order = min(itertools.permutations(range(len(ports))), key=lambda o: (length(o), o))
    else:
        start = max(range(len(ports)), key=lambda i: sum(math.dist(mids[i], m) for m in mids))
        path, left = [start], set(range(len(ports))) - {start}
        while left:
            path.append(min(left, key=lambda i: (math.dist(mids[path[-1]], mids[i]), i)))
            left.discard(path[-1])
        order = tuple(path)
    if order[0] > order[-1]:
        order = tuple(reversed(order))
    return [ports[i] for i in order]


def _copper(pad: dict[str, Any]) -> bool:
    return bool(pad.get("local_position")) and any(
        str(layer).endswith(".Cu") for layer in pad.get("layers") or [])


def _ports(graph: dict[str, Any], nets: list[str]) -> list[_Port]:
    """One port per footprint carrying copper pads of both nets.

    Net names compare without KiCad's leading ``/`` (the pair intent strips it, pads keep it).
    """
    pads_by_fp: dict[str, list[dict[str, Any]]] = {}
    for pad in graph["objects"]["pads"]:
        if _copper(pad):
            pads_by_fp.setdefault(pad["footprint_id"], []).append(pad)
    footprints = {fp["object_id"]: fp for fp in graph["objects"]["footprints"]}
    positive_net, negative_net = (str(net).lstrip("/") for net in nets)
    ports = []
    for footprint_id, pads in sorted(pads_by_fp.items()):
        positive = [pad for pad in pads if str(pad.get("net_name") or "").lstrip("/") == positive_net]
        negative = [pad for pad in pads if str(pad.get("net_name") or "").lstrip("/") == negative_net]
        if positive and negative and footprint_id in footprints:
            p, n = min(itertools.product(positive, negative),
                       key=lambda pn: (math.dist(_xy(pn[0], "position"), _xy(pn[1], "position")),
                                       pn[0]["object_id"], pn[1]["object_id"]))
            ports.append(_Port(footprints[footprint_id], p, n, pads))
    return ports


def _declared(graph: dict[str, Any], pair: dict[str, Any]
              ) -> tuple[list[_Port], list[tuple[int, int]]] | None:
    """The ports and legs of a profile's ``pair_nodes``/``pair_legs``, when every pad resolves."""
    nodes, legs = pair.get("pair_nodes"), pair.get("pair_legs")
    if not nodes or not legs:
        return None
    pads = {}
    for pad in graph["objects"]["pads"]:
        pads[pad["object_id"]] = pad
        pads.setdefault(f"{pad.get('reference')}.{pad.get('number')}", pad)
    footprints = {fp["object_id"]: fp for fp in graph["objects"]["footprints"]}
    ports = []
    for node in nodes:
        p, n = pads.get(node.get("positive_pad_id")), pads.get(node.get("negative_pad_id"))
        if p is None or n is None or p["footprint_id"] != n["footprint_id"]:
            return None
        own = [pad for pad in graph["objects"]["pads"]
               if pad["footprint_id"] == p["footprint_id"] and _copper(pad)]
        ports.append(_Port(footprints[p["footprint_id"]], p, n, own))
    return ports, [(int(a), int(b)) for a, b in legs]


def _suggestions(ports: list[_Port], legs: list[tuple[int, int]], current: dict[str, Any],
                 pitch: float | None, max_skew: float | None, outline: list[Vector] | None,
                 movable: set[int] | None = None) -> list[dict[str, Any]]:
    """Single-node rotations that improve the pair, best first (at most three)."""
    base = [port.rotation for port in ports]
    score = _score(current, max_skew)
    rows = []
    for index, port in enumerate(ports):
        if movable is not None and index not in movable:
            continue
        for delta in (90.0, 180.0, 270.0):
            rotations = list(base)
            rotations[index] = (port.rotation + delta) % 360.0
            result = _evaluate(ports, rotations, legs, pitch, outline)
            candidate = _score(result, max_skew)
            if candidate[:2] > score[:2] or (candidate[:2] == score[:2]
                                              and candidate[2] >= score[2]):
                continue
            rows.append({"reference": port.reference, "rotate_by_deg": delta,
                         "rotation_deg": rotations[index], "locked": port.locked,
                         "polarity_inverted_legs": result["inverted"],
                         "legs": [{key: leg.get(key) for key in (
                             "from", "to", "status", "net_turn_deg", "inherent_skew_mm")}
                             for leg in result["legs"]],
                         "total_inherent_skew_mm": result["total_skew_mm"],
                         "_key": (candidate, port.locked, min(delta, 360.0 - delta),
                                  port.reference)})
    rows.sort(key=lambda row: row["_key"])
    for row in rows:
        row.pop("_key")
    return rows[:3]


def _through(every: list[_Port], ports: list[_Port], legs: list[tuple[int, int]],
             declared: bool, pitch: float | None, max_skew: float | None,
             outline: list[Vector] | None) -> list[dict[str, Any]]:
    """Each part the pair passes through, with the rotations that reduce its legs' turning.

    Without declared nodes these are the middle ports of the chain; with them, every other
    footprint carrying both nets, inserted between the ends of its nearest declared leg.
    """
    paths: list[tuple[list[_Port], list[tuple[int, int]], int]] = []
    if declared:
        placed = {port.footprint["object_id"] for port in ports}
        for extra in (port for port in every if port.footprint["object_id"] not in placed):
            mid = extra.pose(extra.rotation)["mid"]
            first, second = min(legs, key=lambda leg: point_segment_distance(
                mid, ports[leg[0]].pose(ports[leg[0]].rotation)["mid"],
                ports[leg[1]].pose(ports[leg[1]].rotation)["mid"]))
            paths.append(([ports[first], extra, ports[second]], [(0, 1), (1, 2)], 1))
    else:
        paths = [(ports, legs, index) for index in range(1, len(ports) - 1)]
    rows = []
    for path, path_legs, index in paths:
        current = _evaluate(path, [port.rotation for port in path], path_legs, pitch, outline)
        better = [row for row in _suggestions(path, path_legs, current, pitch, max_skew, outline,
                                              movable={index})
                  if row["polarity_inverted_legs"] == 0 or current["inverted"]]
        row = {"reference": path[index].reference, "legs": current["legs"],
               "suggested_poses": better,
               "as_placed": [{"rotate_by_deg": 0.0, "rotation_deg": path[index].rotation,
                              "polarity_inverted_legs": current["inverted"],
                              "total_inherent_skew_mm": current["total_skew_mm"]}]}
        if better:
            row["message"] = (f"turning {path[index].reference} by "
                              f"{better[0]['rotate_by_deg']:g} degrees leaves the pair passing "
                              f"through it {better[0]['polarity_inverted_legs']} inverted legs, "
                              f"{better[0]['total_inherent_skew_mm']} mm inherent skew and less "
                              "turning")
        rows.append(row)
    return rows


def pair_routability(graph: dict[str, Any], pairs: list[dict[str, Any]],
                     default_track_width_mm: float | None = None) -> dict[str, Any]:
    """Per pair: ports, legs, exits, net turn and inherent skew, plus findings.

    ``pairs`` are :func:`pcb_placement_corridors.routing_intent` rows: ``nets`` [positive,
    negative], the centre pitch (``pitch_mm``, else ``gap_mm`` plus the trace width),
    ``max_skew_mm`` and a v2 profile's ``pair_nodes``/``pair_legs`` when declared.  Findings:
    ``pair_polarity_inverted`` per inverted leg, ``pair_inherent_skew`` when a leg's or the
    whole pair's inherent skew exceeds ``max_skew_mm``, ``pair_intermediate_turns`` when turning
    a part the pair passes through removes turning.  Each carries ``suggested_poses``.
    """
    outline = [(float(point["x_mm"]), float(point["y_mm"])) for point in
               ((graph.get("board") or {}).get("outline_geometry") or {}).get("outer") or []] or None
    reports, findings = [], []
    for pair in pairs:
        nets = list(pair["nets"])
        width = pair.get("trace_width_mm") or default_track_width_mm
        pitch = pair.get("pitch_mm") or (pair["gap_mm"] + width
                                         if pair.get("gap_mm") and width else None)
        max_skew = pair.get("max_skew_mm")
        report: dict[str, Any] = {"pair_id": pair["pair_id"], "nets": nets, "pitch_mm": pitch,
                                  "max_skew_mm": max_skew}
        every = _ports(graph, nets)
        declared = _declared(graph, pair)
        if declared:
            ports, legs = declared
            report["legs_source"] = "declared_pair_nodes"
        else:
            ports = _chain(every)
            legs = [(i, i + 1) for i in range(len(ports) - 1)]
            report["legs_source"] = "footprints_carrying_both_nets"
        if len(ports) < 2:
            reports.append({**report, "status": "unavailable", "reason_code": "input_missing",
                            "reason": "fewer than two footprints carry pads of both nets"})
            continue
        rotations = [port.rotation for port in ports]
        result = _evaluate(ports, rotations, legs, pitch, outline)
        report.update(status="verified", legs=result["legs"],
                      total_inherent_skew_mm=result["total_skew_mm"],
                      ports=[{"reference": port.reference, "positive_pad": port.p["object_id"],
                              "negative_pad": port.n["object_id"], "locked": port.locked,
                              "exits": [_compass(e) for e, _ in port.pose(port.rotation)["exits"]],
                              **({"exits_unconstrained": True} if port.unconstrained else {})}
                             for port in ports])
        if pitch is None:
            report["skew"] = {"status": "unavailable", "reason_code": "input_missing",
                              "reason": "pair pitch unknown"}
        reports.append(report)
        suggested = _suggestions(ports, legs, result, pitch, max_skew, outline) \
            if result["inverted"] or _over(result, max_skew) else []
        through = _through(every, ports, legs, bool(declared), pitch, max_skew, outline)
        # A pair that bounces off a one-sided part's pads leaves it in the other lane order, so
        # passing through such a part can keep the order rotation alone cannot.
        keeps_order = [{"reference": row["reference"], **pose} for row in through
                       for pose in row["suggested_poses"][:1] + row.get("as_placed", [])
                       if pose["polarity_inverted_legs"] == 0]
        for leg in result["legs"]:
            if leg["status"] == "consistent":
                continue
            fixes = [row for row in suggested if row["polarity_inverted_legs"] < result["inverted"]]
            finding = {"kind": "pair_polarity_inverted", "blocking": False,
                       "pair_id": pair["pair_id"], "nets": nets, "leg": leg,
                       "suggested_poses": fixes,
                       "message": (f"{pair['pair_id']}: the P/N order of {leg['from']} and "
                                   f"{leg['to']} disagrees; a coupled route keeps it only by "
                                   "turning 180 degrees more")}
            if keeps_order:
                finding["order_kept_through"] = keeps_order
            if not fixes:
                finding["suggested_action"] = (
                    "no rotation of the ends fixes it (both ports are one-sided): mirror one "
                    "footprint's pinout, swap the P/N pins or use lane polarity inversion"
                    + (f", or route through {keeps_order[0]['reference']}'s pads"
                       if keeps_order else "")
                    + "; otherwise allow inversion_policy turn_back")
            findings.append(finding)
        if _over(result, max_skew):
            worst = max(abs(leg.get("inherent_skew_mm") or 0.0) for leg in result["legs"])
            findings.append({
                "kind": "pair_inherent_skew", "blocking": False, "pair_id": pair["pair_id"],
                "nets": nets, "max_skew_mm": max_skew,
                "total_inherent_skew_mm": result["total_skew_mm"],
                "legs": [leg for leg in result["legs"]
                         if abs(leg.get("inherent_skew_mm") or 0.0) > max_skew] or result["legs"],
                "suggested_poses": [row for row in suggested
                                    if row["polarity_inverted_legs"] <= result["inverted"]
                                    and _over({"legs": row["legs"], "total_skew_mm":
                                               row["total_inherent_skew_mm"]}, max_skew) == 0],
                "message": (f"{pair['pair_id']}: the exits fix a net turn whose bends alone leave "
                            f"{worst:.3f} mm of skew on a leg ({result['total_skew_mm']} mm end "
                            f"to end) against max_skew_mm {max_skew}")})
        for row in through:
            if row["suggested_poses"] and (declared or not suggested):
                findings.append({"kind": "pair_intermediate_turns", "blocking": False,
                                 "pair_id": pair["pair_id"], "nets": nets,
                                 **{k: v for k, v in row.items() if k != "as_placed"},
                                 "message": f"{pair['pair_id']}: {row['message']}"})
    return {"pairs": reports, "findings": findings}
