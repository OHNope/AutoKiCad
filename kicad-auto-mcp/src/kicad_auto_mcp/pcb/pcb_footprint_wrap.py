"""Footprint-wrap detector: a net's track that hugs a footprint around a corner.

A *wrap* is routed copper that runs right at clearance distance from a footprint over a large
part of its outline and turns at least one of its corners.  It usually means the part blocks the
natural path of that net: a 2-pin part placed the wrong way round (its two nets cross), or a
neighbour that forces the track around.  Rotating the part, nudging one to three neighbours, or
rerouting often removes it.  The detector only *reports*; the decision belongs to the agent, which
looks at the region and picks a lever (see pcb-generation `references/routing-tool-semantics.md`).

Definition, per footprint F, net N and copper layer L where F has pads:

* ``H`` is the convex hull of F's pad copper on L (pad rectangles turned by their own angle;
  round and oval pads as polygons).  Single-pad footprints (test points, fiducials, mounting
  holes) are skipped.
* The hug ring ``R`` is ``H`` offset outward by the effective clearance ``c`` = the largest
  netclass clearance among N, F's pad nets and the board default.  ``R`` is sampled every
  ``sample_step_mm``.
* A sample is *covered* when a track of N on L, of width ``w``, has its centreline within
  ``w/2 + clamp(w, 0.1, 0.25)`` of the sample and runs within 30 degrees of the ring tangent
  there.  Segments whose copper reaches one of F's own pads (pad entries, fanout stubs, a track
  passing over a pad) never count, and the tangent rule keeps a track that merely crosses towards
  the part from counting.
* The hug is the longest contiguous covered stretch of ``R`` (gaps up to ``gap_bridge_mm`` are
  bridged, so a chamfered corner does not split it).  ``coverage`` is its length over ``R``'s
  perimeter; ``normal_span_deg`` is how far the ring's outward normal turns along it.
* ``wrap`` <=> ``coverage >= min_coverage`` (1/3) and ``normal_span_deg >= min_normal_span_deg``
  (85, i.e. one full right-angle corner with sampling slack).  The corner rule stops a straight
  track running along one long side of a connector or resistor from counting.

Each finding carries cheap evidence for the agent (whether N lands on F, the hugging tracks as
compact aliases, a render/slice region, and for 2-pad parts whether a 180-degree turn would
uncross the airwires or shorten them) plus ``suggested_levers`` and
``requires_agent_decision: true``.  The block is informative and never changes a gate verdict.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..core.geometry import (Point, Polygon, place_point, point_in_polygon, point_segment_distance,
                             polygon_edges, segment_distance, segments_cross, xy)
from .pcb_board import read_pcb_graph
from .pcb_pad_aliases import _track_compact_alias, _via_compact_alias
from .pcb_acid_angle import resolve_dimensions
from .pcb_design_rules import resolve_net_clearances

SCHEMA = "pcb_footprint_wrap.v1"

DEFAULT_MIN_COVERAGE = 1.0 / 3.0
DEFAULT_MIN_NORMAL_SPAN_DEG = 85.0
DEFAULT_SAMPLE_STEP_MM = 0.05
DEFAULT_GAP_BRIDGE_MM = 0.3
#: Hug tolerance beyond ``w/2``: the track width clamped to this band, so a wide power track
#: does not count as hugging from a millimetre away.
MIN_HUG_TOLERANCE_MM = 0.1
MAX_HUG_TOLERANCE_MM = 0.25
#: A covering segment must run within this angle of the ring tangent.
TANGENT_MAX_DEG = 30.0
#: Airwire targets per pad considered by the 2-pad rotation evidence.
ROTATION_TARGETS_PER_PAD = 3
#: Region margin around the footprint and its hugging tracks.
REGION_MARGIN_MM = 0.5
_PAD_ATTACH_TOL_MM = 0.01


# --- geometry ------------------------------------------------------------------------------

def _pad_polygon(pad: dict[str, Any]) -> Polygon:
    """World copper outline of a pad: its size rectangle (or circle/oval) turned by its angle."""
    centre = xy(pad["position"])
    size = pad.get("size") or {}
    half_x = float(size.get("x_mm") or 0.0) / 2.0
    half_y = float(size.get("y_mm") or 0.0) / 2.0
    rotation = float(pad.get("rotation_deg") or 0.0)
    shape = str(pad.get("shape") or "")
    if shape in {"circle", "oval"}:
        radius = min(half_x, half_y)
        cx, cy = max(half_x - radius, 0.0), max(half_y - radius, 0.0)
        local: list[Point] = []
        for end_x, end_y in ((cx, cy), (-cx, -cy)) if (cx or cy) else ((0.0, 0.0),):
            local.extend((end_x + radius * math.cos(math.radians(a)),
                          end_y + radius * math.sin(math.radians(a))) for a in range(0, 360, 30))
    else:
        local = [(-half_x, -half_y), (half_x, -half_y), (half_x, half_y), (-half_x, half_y)]
    return [place_point(x, y, centre, rotation) for x, y in local]


def _convex_hull(points: list[Point]) -> Polygon:
    """Monotone-chain hull with positive (counter-clockwise in x/y numbers) orientation."""
    unique = sorted(set((round(x, 6), round(y, 6)) for x, y in points))
    if len(unique) < 3:
        return unique

    def turn(o: Point, a: Point, b: Point) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[Point] = []
    for point in unique:
        while len(lower) >= 2 and turn(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    upper: list[Point] = []
    for point in reversed(unique):
        while len(upper) >= 2 and turn(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    return lower[:-1] + upper[:-1]


def _ring_samples(hull: Polygon, offset: float, step: float
                  ) -> tuple[list[tuple[Point, Point, float]], float]:
    """Sample the hull offset by ``offset``: ``[(point, outward_normal, turned_deg)]``, perimeter.

    ``turned_deg`` is the outward normal's cumulative turn from the first sample, which is
    monotonic around a convex ring, so the normal span of a stretch is a subtraction.
    """
    count = len(hull)
    normals: list[Point] = []
    for index in range(count):
        (x1, y1), (x2, y2) = hull[index], hull[(index + 1) % count]
        length = math.hypot(x2 - x1, y2 - y1) or 1.0
        normals.append(((y2 - y1) / length, -(x2 - x1) / length))
    pieces: list[tuple[str, Any, float]] = []
    for index in range(count):
        corner = hull[index]
        before, after = normals[index - 1], normals[index]
        start = math.atan2(before[1], before[0])
        sweep = (math.atan2(after[1], after[0]) - start) % (2.0 * math.pi)
        if sweep > 1e-9:
            pieces.append(("arc", (corner, start, sweep), offset * sweep))
        nxt = hull[(index + 1) % count]
        edge = math.hypot(nxt[0] - corner[0], nxt[1] - corner[1])
        pieces.append(("line", (corner, nxt, after), edge))
    perimeter = sum(length for _, _, length in pieces)
    total = max(16, int(math.ceil(perimeter / step)))
    spacing = perimeter / total
    samples: list[tuple[Point, Point, float]] = []
    position, consumed, turned = 0.5 * spacing, 0.0, 0.0
    for kind, data, length in pieces:
        while position < consumed + length and len(samples) < total:
            t = (position - consumed) / length if length else 0.0
            if kind == "arc":
                corner, start, sweep = data
                angle = start + t * sweep
                normal = (math.cos(angle), math.sin(angle))
                point = (corner[0] + offset * normal[0], corner[1] + offset * normal[1])
                samples.append((point, normal, math.degrees(turned + t * sweep)))
            else:
                first, second, normal = data
                point = (first[0] + t * (second[0] - first[0]) + offset * normal[0],
                         first[1] + t * (second[1] - first[1]) + offset * normal[1])
                samples.append((point, normal, math.degrees(turned)))
            position += spacing
        consumed += length
        if kind == "arc":
            turned += data[2]
    return samples, perimeter


def _longest_run(covered: list[bool], bridge: int) -> tuple[int, int]:
    """Longest cyclic run of covered samples, bridging gaps of at most ``bridge`` samples.

    Returns ``(start_index, length)`` in samples; ``length`` includes bridged gaps.
    """
    total = len(covered)
    if all(covered):
        return 0, total
    if not any(covered):
        return 0, 0
    origin = covered.index(False)
    order = [(origin + k) % total for k in range(total)]
    best = (0, 0)
    run_start: int | None = None
    run_end = 0
    gap = 0
    for position, index in enumerate(order):
        if covered[index]:
            if run_start is None:
                run_start = position
            elif gap > bridge:
                if run_end - run_start > best[1]:
                    best = (run_start, run_end - run_start)
                run_start = position
            run_end, gap = position + 1, 0
        else:
            gap += 1
    if run_start is not None and run_end - run_start > best[1]:
        best = (run_start, run_end - run_start)
    return order[best[0]], best[1]


# --- board model --------------------------------------------------------------------------

def _pad_copper_layers(pad: dict[str, Any], copper_layers: list[str]) -> list[str]:
    layers = [str(layer) for layer in pad.get("layers") or []]
    if "*.Cu" in layers:
        return list(copper_layers)
    if "F&B.Cu" in layers:
        return [layer for layer in copper_layers if layer in {"F.Cu", "B.Cu"}]
    return [layer for layer in layers if layer in copper_layers]


def _segments(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Straight pieces of every track and arc (an arc as its start-mid-end polyline)."""
    objects = graph.get("objects", {})
    pieces: list[dict[str, Any]] = []
    for item in objects.get("tracks", []):
        pieces.append({"item": item, "a": xy(item["start"]), "b": xy(item["end"])})
    for item in objects.get("arcs", []):
        points = [xy(item["start"])] + ([xy(item["mid"])] if item.get("mid") else []) \
            + [xy(item["end"])]
        pieces.extend({"item": item, "a": first, "b": second}
                      for first, second in zip(points, points[1:]))
    return [piece for piece in pieces
            if int(piece["item"].get("net") or 0) > 0 and piece["a"] != piece["b"]]


def _hug_tolerance(width: float) -> float:
    return min(max(MIN_HUG_TOLERANCE_MM, width), MAX_HUG_TOLERANCE_MM)


def _touches_pad(piece: dict[str, Any], polygon: Polygon) -> bool:
    """The segment's copper reaches the pad: a pad entry, fanout stub or pass-through."""
    reach = float(piece["item"].get("width_mm") or 0.0) / 2.0 + _PAD_ATTACH_TOL_MM
    (ax, ay), (bx, by) = piece["a"], piece["b"]
    if (max(ax, bx) + reach < min(p[0] for p in polygon)
            or min(ax, bx) - reach > max(p[0] for p in polygon)
            or max(ay, by) + reach < min(p[1] for p in polygon)
            or min(ay, by) - reach > max(p[1] for p in polygon)):
        return False
    if point_in_polygon(piece["a"], polygon, include_boundary=True):
        return True
    return min(segment_distance(piece["a"], piece["b"], a, b)
               for a, b in polygon_edges(polygon)) <= reach


def _netclass_clearances(board: Path) -> tuple[float, dict[int, float]]:
    """Board default clearance plus the per-net netclass clearances above it."""
    _width, clearance = resolve_dimensions(board, None, None)
    per_net = resolve_net_clearances(board, clearance, None).get("net_clearances_mm") or {}
    return float(clearance), {int(code): float(value) for code, value in per_net.items()}


def _rotation_evidence(footprint: dict[str, Any], own_pads: list[dict[str, Any]],
                       polygons: dict[int, Polygon], clearance: float,
                       pads_by_net: dict[int, list[dict[str, Any]]]) -> dict[str, Any] | None:
    """For a 2-pad part: would a 180-degree turn uncross its airwires or shorten them?

    Each pad's airwire runs to the nearest same-net pad on another footprint.  A *conflict* is
    the two airwires crossing, or one airwire passing within clearance of the part's other pad
    (the part itself blocks that net's straight path).  Both are compared before and after a
    180-degree turn about the footprint origin.
    """
    if len(own_pads) != 2 or any(int(pad.get("net") or 0) <= 0 for pad in own_pads):
        return None
    origin = xy(footprint["position"])
    targets: list[list[tuple[Point, str]]] = []
    for pad in own_pads:
        here = xy(pad["position"])
        others = [(xy(other["position"]), f"{other.get('reference')}.{other.get('number')}")
                  for other in pads_by_net.get(int(pad["net"]), [])
                  if other.get("footprint_id") != footprint["object_id"]]
        others.sort(key=lambda item: math.dist(here, item[0]))
        targets.append(others[:ROTATION_TARGETS_PER_PAD])
    if not all(targets):
        return None
    t1, t2 = targets[0][0][0], targets[1][0][0]

    def turn(point: Point) -> Point:
        return 2.0 * origin[0] - point[0], 2.0 * origin[1] - point[1]

    def over(start: Point, end: Point, polygon: Polygon) -> bool:
        return min(segment_distance(start, end, a, b) for a, b in polygon_edges(polygon)) \
            < clearance

    def score(first: Point, second: Point, poly1: Polygon, poly2: Polygon) -> tuple[int, float]:
        conflicts = int(segments_cross(first, t1, second, t2)) + int(over(first, t1, poly2)) \
            + int(over(second, t2, poly1))
        return conflicts, math.dist(first, t1) + math.dist(second, t2)

    current = [xy(pad["position"]) for pad in own_pads]
    shapes = [polygons[id(pad)] for pad in own_pads]
    conflicts_now, nearest_now = score(*current, *shapes)
    conflicts_turned, nearest_turned = score(
        *(turn(point) for point in current), *([turn(p) for p in shape] for shape in shapes))
    uncrosses = conflicts_turned < conflicts_now
    shortens = nearest_turned < nearest_now - 0.05
    return {
        "pads": [{"pad": f"{footprint['reference']}.{pad.get('number')}",
                  "net_name": str(pad.get("net_name") or ""),
                  "nearest_targets": [alias for _, alias in group]}
                 for pad, group in zip(own_pads, targets)],
        "airwire_conflicts": {"current": conflicts_now, "rotated_180": conflicts_turned},
        "nearest_airwire_sum_mm": {"current": round(nearest_now, 3),
                                   "rotated_180": round(nearest_turned, 3)},
        "rotate_180_uncrosses": uncrosses,
        "rotate_180_shortens": shortens,
        "rotate_180_helps": uncrosses or (shortens and conflicts_turned <= conflicts_now),
    }


def _rip_set(footprint: dict[str, Any], own_pads: list[dict[str, Any]], layer: str,
             wrap_net: int, hugging: list[dict[str, Any]], context: dict[str, Any]
             ) -> tuple[list[str], list[dict[str, Any]]]:
    """Copper to rip before re-posing F, and the pad sets to reroute afterwards.

    For the wrapping net and every net on F's pads: the tracks on ``layer`` reachable from F's
    pads (and, for the wrapping net, from the hugging tracks) through connected copper.  The walk
    stops at a node on another footprint's pad or on a via of that net and goes no further.
    """
    copper = context["copper_layers"]
    on_layer = [pad for pad in own_pads if layer in _pad_copper_layers(pad, copper)]
    nets = sorted({wrap_net} | {int(pad.get("net") or 0) for pad in on_layer} - {0})
    rip: list[str] = []
    reconnect: list[dict[str, Any]] = []
    for net in nets:
        pieces = [piece for piece in context["segments_by_layer"].get(layer, [])
                  if int(piece["item"]["net"]) == net]
        mine = [(pad, _pad_polygon(pad)) for pad in on_layer if int(pad.get("net") or 0) == net]
        foreign = [(pad, _pad_polygon(pad)) for pad in context["pads_by_net"].get(net, [])
                   if pad.get("footprint_id") != footprint["object_id"]
                   and layer in _pad_copper_layers(pad, copper)]
        vias = context["vias_by_net"].get(net, [])
        stops: dict[str, str] = {}

        def foreign_pad(point: Point) -> str | None:
            return next((f"{pad.get('reference')}.{pad.get('number')}" for pad, polygon in foreign
                         if point_in_polygon(point, polygon, include_boundary=True,
                                             tolerance=1e-6)), None)

        def stop(point: Point) -> bool:
            if (alias := foreign_pad(point)) is not None:
                stops[alias] = "pad"
                return True
            for via in vias:
                if math.dist(point, xy(via["position"])) <= float(via.get("size_mm") or 0) / 2:
                    stops[_via_compact_alias(via)] = "via"
                    return True
            return False

        queue = [piece for piece in pieces
                 if any(_touches_pad(piece, polygon) for _, polygon in mine)]
        queue += hugging if net == wrap_net else []
        queue = list({id(piece): piece for piece in queue}.values())
        seen = {id(piece) for piece in queue}
        while queue:
            piece = queue.pop(0)
            rip.append(_track_compact_alias(piece["item"]))
            for other in pieces:
                if id(other) in seen:
                    continue
                touch = [end for end in (piece["a"], piece["b"])
                         if point_segment_distance(end, other["a"], other["b"]) <= 1e-4]
                touch += [end for end in (other["a"], other["b"])
                          if point_segment_distance(end, piece["a"], piece["b"]) <= 1e-4]
                if touch and not all(stop(end) for end in touch):
                    seen.add(id(other))
                    queue.append(other)
                elif touch and foreign_pad(touch[0]) is not None and \
                        foreign_pad(touch[0]) == foreign_pad(other["a"]) == foreign_pad(other["b"]):
                    seen.add(id(other))  # a remnant inside the stop pad; the walk ends there
                    rip.append(_track_compact_alias(other["item"]))
            for end in (piece["a"], piece["b"]):
                stop(end)  # record where the walk ends, for the reconnect set
        if not seen:
            continue
        reconnect.append({
            "net_name": str(pieces[0]["item"].get("net_name") or "") if pieces else "",
            "pads": [f"{footprint['reference']}.{pad.get('number')}" for pad, _ in mine]
            + sorted(key for key, kind in stops.items() if kind == "pad"),
            "vias": sorted(key for key, kind in stops.items() if kind == "via"),
        })
    return list(dict.fromkeys(rip)), reconnect


# --- detector ------------------------------------------------------------------------------

def detect_footprint_wraps(
    board: Path, *,
    graph: dict[str, Any] | None = None,
    min_coverage: float = DEFAULT_MIN_COVERAGE,
    min_normal_span_deg: float = DEFAULT_MIN_NORMAL_SPAN_DEG,
    sample_step_mm: float = DEFAULT_SAMPLE_STEP_MM,
    gap_bridge_mm: float = DEFAULT_GAP_BRIDGE_MM,
    nets: list[int] | None = None,
) -> dict[str, Any]:
    """Report every (footprint, net) whose track wraps the footprint; read-only.

    ``nets`` restricts the examined nets to these codes.  See the module docstring for the
    definition and thresholds.
    """
    if not 0.0 < min_coverage <= 1.0:
        raise ValueError("min_coverage must be in (0, 1]")
    if sample_step_mm <= 0.0 or gap_bridge_mm < 0.0:
        raise ValueError("sample_step_mm must be > 0 and gap_bridge_mm >= 0")
    board = Path(board)
    graph = graph if graph is not None else read_pcb_graph(board)
    objects = graph.get("objects", {})
    copper_layers = [str(layer) for layer in graph.get("board", {}).get("copper_layers", [])]
    default_clearance, net_clearance = _netclass_clearances(board)
    wanted = set(int(code) for code in nets) if nets else None
    segments_by_layer: dict[str, list[dict[str, Any]]] = {}
    for piece in _segments(graph):
        if wanted is None or int(piece["item"]["net"]) in wanted:
            segments_by_layer.setdefault(str(piece["item"].get("layer")), []).append(piece)
    pads_by_footprint: dict[str, list[dict[str, Any]]] = {}
    pads_by_net: dict[int, list[dict[str, Any]]] = {}
    vias_by_net: dict[int, list[dict[str, Any]]] = {}
    for via in objects.get("vias", []):
        vias_by_net.setdefault(int(via.get("net") or 0), []).append(via)
    for pad in objects.get("pads", []):
        pads_by_footprint.setdefault(str(pad.get("footprint_id")), []).append(pad)
        if int(pad.get("net") or 0) > 0:
            pads_by_net.setdefault(int(pad["net"]), []).append(pad)
    sin_tangent = math.sin(math.radians(TANGENT_MAX_DEG))

    def clearance_of(code: int) -> float:
        return max(default_clearance, net_clearance.get(code, default_clearance))

    best: dict[tuple[str, int], dict[str, Any]] = {}
    examined = 0
    for footprint in objects.get("footprints", []):
        own_pads = pads_by_footprint.get(str(footprint["object_id"]), [])
        if len(own_pads) < 2:
            continue
        polygons = {id(pad): _pad_polygon(pad) for pad in own_pads}
        pad_clearance = max(clearance_of(int(pad.get("net") or 0)) for pad in own_pads)
        for layer in copper_layers:
            layer_pads = [pad for pad in own_pads
                          if layer in _pad_copper_layers(pad, copper_layers)]
            if len(layer_pads) < 2:
                continue
            hull = _convex_hull([point for pad in layer_pads for point in polygons[id(pad)]])
            if len(hull) < 3:
                continue
            xs, ys = [p[0] for p in hull], [p[1] for p in hull]
            near: dict[int, list[dict[str, Any]]] = {}
            for piece in segments_by_layer.get(layer, []):
                item = piece["item"]
                width = float(item.get("width_mm") or 0.0)
                reach = max(pad_clearance, clearance_of(int(item["net"]))) + width \
                    + _hug_tolerance(width)
                (ax, ay), (bx, by) = piece["a"], piece["b"]
                if (max(ax, bx) < min(xs) - reach or min(ax, bx) > max(xs) + reach
                        or max(ay, by) < min(ys) - reach or min(ay, by) > max(ys) + reach):
                    continue
                if any(_touches_pad(piece, polygons[id(pad)]) for pad in layer_pads):
                    continue  # a pad entry, fanout stub or pass-through of F itself
                near.setdefault(int(item["net"]), []).append(piece)
            for code, pieces in near.items():
                examined += 1
                clearance = max(pad_clearance, clearance_of(code))
                samples, perimeter = _ring_samples(hull, clearance, sample_step_mm)
                covered: list[bool] = []
                hits: list[dict[str, Any] | None] = []
                for point, normal, _turned in samples:
                    hit = None
                    for piece in pieces:
                        width = float(piece["item"].get("width_mm") or 0.0)
                        (ax, ay), (bx, by) = piece["a"], piece["b"]
                        length = math.hypot(bx - ax, by - ay)
                        if abs((bx - ax) * normal[0] + (by - ay) * normal[1]) > \
                                sin_tangent * length:
                            continue
                        if point_segment_distance(point, piece["a"], piece["b"]) <= \
                                width / 2.0 + _hug_tolerance(width):
                            hit = piece
                            break
                    covered.append(hit is not None)
                    hits.append(hit)
                spacing = perimeter / len(samples)
                start, length = _longest_run(covered, int(gap_bridge_mm / spacing + 1e-9))
                if length == 0:
                    continue
                run = [(start + k) % len(samples) for k in range(length)]
                span = 360.0 if length == len(samples) else \
                    (samples[run[-1]][2] - samples[run[0]][2]) % 360.0
                coverage = length / len(samples)
                # One finding per (footprint, net): a qualifying layer beats a merely larger hug.
                rank = (coverage >= min_coverage and span >= min_normal_span_deg, coverage)
                key = (str(footprint["object_id"]), code)
                if key in best and best[key]["rank"] >= rank:
                    continue
                best[key] = {"rank": rank, "footprint": footprint, "net": code, "layer": layer,
                             "coverage": coverage, "normal_span_deg": span,
                             "hug_length_mm": length * spacing, "perimeter_mm": perimeter,
                             "clearance_mm": clearance,
                             "pieces": [hits[i] for i in run if hits[i] is not None],
                             "own_pads": own_pads, "polygons": polygons}

    findings: list[dict[str, Any]] = []
    for entry in best.values():
        if entry["rank"][0]:
            findings.append(_finding(entry, pads_by_net, {
                "copper_layers": copper_layers, "segments_by_layer": segments_by_layer,
                "pads_by_net": pads_by_net, "vias_by_net": vias_by_net}))
    findings.sort(key=lambda item: (-item["coverage"], item["reference"], item["net_name"]))
    return {
        "schema_version": SCHEMA,
        "success": True,
        "board_hash": graph.get("source", {}).get("sha256"),
        "informative": True,
        "participates_in_gate": False,
        "config": {
            "min_coverage": round(min_coverage, 4),
            "min_normal_span_deg": min_normal_span_deg,
            "sample_step_mm": sample_step_mm, "gap_bridge_mm": gap_bridge_mm,
            "hug_tolerance": f"track width clamped to [{MIN_HUG_TOLERANCE_MM}, "
                             f"{MAX_HUG_TOLERANCE_MM}] mm beyond w/2",
            "tangent_max_deg": TANGENT_MAX_DEG,
            "default_clearance_mm": default_clearance,
            "hull": "convex hull of pad copper per layer",
        },
        "examined_pairs": examined,
        "wrap_count": len(findings),
        "requires_agent_decision": bool(findings),
        "wraps": findings,
    }


def _finding(entry: dict[str, Any], pads_by_net: dict[int, list[dict[str, Any]]],
             context: dict[str, Any]) -> dict[str, Any]:
    footprint, code, own_pads = entry["footprint"], entry["net"], entry["own_pads"]
    reference = str(footprint.get("reference") or "")
    net_name = next((str(piece["item"].get("net_name") or "") for piece in entry["pieces"]), "")
    connected = [f"{reference}.{pad.get('number')}" for pad in own_pads
                 if int(pad.get("net") or 0) == code]
    aliases: list[str] = []
    xs: list[float] = []
    ys: list[float] = []
    for piece in entry["pieces"]:
        alias = _track_compact_alias(piece["item"])
        if alias not in aliases:
            aliases.append(alias)
            xs.extend((piece["a"][0], piece["b"][0]))
            ys.extend((piece["a"][1], piece["b"][1]))
    bbox = footprint.get("bbox") or {}
    if bbox:
        xs.extend((bbox["min_x_mm"], bbox["max_x_mm"]))
        ys.extend((bbox["min_y_mm"], bbox["max_y_mm"]))
    region = [round(min(xs) - REGION_MARGIN_MM, 3), round(min(ys) - REGION_MARGIN_MM, 3),
              round(max(xs) + REGION_MARGIN_MM, 3), round(max(ys) + REGION_MARGIN_MM, 3)]
    rotation = _rotation_evidence(footprint, own_pads, entry["polygons"], entry["clearance_mm"],
                                  pads_by_net)
    rip_tracks, reconnect = _rip_set(footprint, own_pads, entry["layer"], code,
                                     entry["pieces"], context)
    levers = ["move_neighbors", "reroute", "accept"]
    if rotation and rotation["rotate_180_helps"]:
        levers.insert(0, "rotate_footprint")
    elif len(own_pads) <= 4:
        levers.insert(1, "rotate_footprint")
    return {
        "reference": reference,
        "net": code,
        "net_name": net_name,
        "layer": entry["layer"],
        "coverage": round(entry["coverage"], 3),
        "normal_span_deg": round(entry["normal_span_deg"], 1),
        "hug_length_mm": round(entry["hug_length_mm"], 3),
        "ring_perimeter_mm": round(entry["perimeter_mm"], 3),
        "clearance_mm": entry["clearance_mm"],
        "net_connects_footprint": bool(connected),
        "connected_pads": connected,
        "pad_count": len(own_pads),
        "hugging_tracks": aliases,
        "region_mm": region,
        "rotation_evidence": rotation,
        "rip_tracks": rip_tracks,
        "reconnect": reconnect,
        "suggested_levers": levers,
        "requires_agent_decision": True,
    }


__all__ = [
    "SCHEMA",
    "DEFAULT_MIN_COVERAGE",
    "DEFAULT_MIN_NORMAL_SPAN_DEG",
    "detect_footprint_wraps",
]
