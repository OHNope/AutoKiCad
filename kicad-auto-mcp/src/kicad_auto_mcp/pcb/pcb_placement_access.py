"""Copper access around a pad: the obstacles an escape meets, and where a via still fits.

The fan-out precheck (:mod:`pcb_placement_fanout`) decides per pad and direction whether a track
can leave it.  Its own pin field is measured there; everything else a track or via can run into
lives here, as one obstacle list built once per board:

* ``envelope`` -- another footprint's copper-relevant envelope (courtyard and pads, no silk or fab),
  on the side(s) that footprint occupies only, so a B.Cu part never closes an F.Cu escape;
* ``pad`` / ``track`` / ``via`` -- other-net copper on its own layers (a drilled pad and a through
  via on every layer);
* ``keepout`` -- a rule area that forbids tracks (vias are checked separately);
* ``board_edge`` -- every Edge.Cuts segment, which a track must clear by the board's
  copper-to-edge clearance rather than the copper clearance.

Nothing here decides a verdict; it answers "how far ahead is the nearest obstacle", "is this
point a legal via site" and "how many vias/tracks does this channel hold" for the precheck.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Iterable

from ..core.geometry import (pad_world_bbox, point_in_polygon, point_segment_distance,
                             segment_box_distance, segment_distance)
from .pcb_design_rules import drilled_keepout_mm
from .pcb_footprint_envelope import copper_relevant_polygons
from .pcb_placement_geometry import _footprint_sides

Box = tuple[float, float, float, float]
Point = tuple[float, float]

DIRECTIONS = ("left", "right", "up", "down")
PERPENDICULAR = {"left": ("up", "down"), "right": ("up", "down"),
                 "up": ("left", "right"), "down": ("left", "right")}
#: Obstacles further than this from a pad never close its escape, and a via further away is not
#: a fan-out via: reaching it needs a track that already escaped.
ACCESS_REACH_MM = 1.0
#: Via-site search grid.
VIA_SITE_STEP_MM = 0.05
#: Spatial index cell.
_CELL_MM = 2.0
_EPS = 1e-6


@dataclass(frozen=True)
class AccessRules:
    """The project floors the access check runs at.

    ``min_track_width_mm`` is Board Setup's minimum (``None`` when the project states none, in
    which case a pad's own netclass width is its floor); the via is the one routing will drop.
    ``fine_via`` is the profile's pre-approved fine tier ``(diameter, drill)``, tried only where
    the standard via gives no access (``None``: no fine tier configured).
    """
    via_diameter_mm: float
    via_drill_mm: float
    edge_clearance_mm: float
    hole_to_hole_mm: float = 0.0
    hole_clearance_mm: float = 0.0
    min_track_width_mm: float | None = None
    fine_via: tuple[float, float] | None = None
    sources: dict[str, str] = field(default_factory=dict)

    def fine(self) -> "AccessRules | None":
        """These floors with the fine via as the via, or ``None`` without a fine tier."""
        if self.fine_via is None:
            return None
        return replace(self, via_diameter_mm=self.fine_via[0], via_drill_mm=self.fine_via[1],
                       fine_via=None)

    def floor_width(self, width: float) -> float:
        if self.min_track_width_mm is None or self.min_track_width_mm <= 0:
            return width
        return min(width, self.min_track_width_mm)

    def as_dict(self) -> dict[str, Any]:
        return {"via_diameter_mm": self.via_diameter_mm, "via_drill_mm": self.via_drill_mm,
                "edge_clearance_mm": self.edge_clearance_mm,
                "hole_to_hole_mm": self.hole_to_hole_mm,
                "hole_clearance_mm": self.hole_clearance_mm,
                "min_track_width_mm": self.min_track_width_mm,
                "fine_via": ({"diameter_mm": self.fine_via[0], "drill_mm": self.fine_via[1]}
                             if self.fine_via else None),
                "sources": dict(self.sources)}


@dataclass(frozen=True, eq=False)
class Obstacle:
    kind: str                       # envelope | pad | track | via | keepout | board_edge
    owner: str                      # footprint id (envelope, pad) or the object id
    label: str                      # footprint reference, net name or "board edge"
    net: int                        # 0 when the obstacle has no net
    layers: frozenset[str] | None   # None: every copper layer
    segments: tuple[tuple[Point, Point], ...]
    radius: float
    box: Box                        # bounds including ``radius``
    solid: bool                     # a box that only counts when wholly ahead (envelope, pad)

    def on_layer(self, layer: str) -> bool:
        return self.layers is None or layer in self.layers

    def summary(self) -> dict[str, Any]:
        return {"kind": self.kind, "id": self.owner, "label": self.label}


def copper_layers_of(pad: dict[str, Any], copper_layers: list[str]) -> list[str]:
    """The copper layers a pad has copper (and so an escape) on."""
    layers = set(pad.get("layers") or [])
    if pad.get("pad_type") == "thru_hole" or "*.Cu" in layers:
        return list(copper_layers)
    if "F&B.Cu" in layers:
        layers |= {"F.Cu", "B.Cu"}
    return [layer for layer in copper_layers if layer in layers]


def _box_segments(box: Box) -> tuple[tuple[Point, Point], ...]:
    x0, y0, x1, y1 = box
    return (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0)))


def _segments_box(segments: Iterable[tuple[Point, Point]], radius: float) -> Box:
    points = [point for segment in segments for point in segment]
    return (min(x for x, _ in points) - radius, min(y for _, y in points) - radius,
            max(x for x, _ in points) + radius, max(y for _, y in points) + radius)


def _layers(names: Iterable[str], copper_layers: list[str]) -> frozenset[str] | None:
    names = set(names)
    if not names or names & {"*.Cu"}:
        return None
    if "F&B.Cu" in names:
        names |= {"F.Cu", "B.Cu"}
    return frozenset(name for name in names if name in copper_layers)


def envelope_bounds(footprint: dict[str, Any]) -> Box | None:
    """The bbox of a footprint's copper-relevant envelope (silk and fab bodies left out)."""
    points = [(point["x_mm"], point["y_mm"])
              for polygon in copper_relevant_polygons(footprint) for point in polygon]
    if not points:
        bbox = (footprint.get("placement_envelope") or {}).get("bbox") or footprint.get("bbox")
        if not bbox:
            return None
        return (float(bbox["min_x_mm"]), float(bbox["min_y_mm"]),
                float(bbox["max_x_mm"]), float(bbox["max_y_mm"]))
    return (min(x for x, _ in points), min(y for _, y in points),
            max(x for x, _ in points), max(y for _, y in points))


def _board_edge_segments(graph: dict[str, Any]) -> tuple[list[tuple[Point, Point]],
                                                          list[tuple[Point, float]],
                                                          list[Point] | None]:
    """Edge.Cuts as segments, circular cutouts as ``(centre, radius)``, and the outer loop."""
    geometry = graph.get("board", {}).get("outline_geometry") or {}
    loops: list[list[Point]] = []
    outer: list[Point] | None = None
    if geometry.get("outer"):
        outer = [(float(p["x_mm"]), float(p["y_mm"])) for p in geometry["outer"]]
        loops = [outer, *([(float(p["x_mm"]), float(p["y_mm"])) for p in cutout]
                          for cutout in geometry.get("cutouts") or [])]
    segments = [(loop[index], loop[(index + 1) % len(loop)])
                for loop in loops for index in range(len(loop))]
    if not segments:
        for edge in graph.get("objects", {}).get("board_edges", []):
            points = edge.get("points") or [edge.get(key) for key in ("start", "mid", "end")
                                            if edge.get(key)]
            points = [(float(p["x_mm"]), float(p["y_mm"])) for p in points if p]
            segments.extend(zip(points, points[1:]))
    circles = [((float(c["center"]["x_mm"]), float(c["center"]["y_mm"])), float(c["radius_mm"]))
               for c in geometry.get("circular_cutouts") or [] if c.get("center")]
    return segments, circles, outer


def build_obstacles(graph: dict[str, Any], copper_layers: list[str], *,
                    include_routed_copper: bool = True) -> list[Obstacle]:
    """Every obstacle on the board, in board coordinates."""
    obstacles: list[Obstacle] = []
    references = {item["object_id"]: str(item.get("reference", ""))
                  for item in graph["objects"]["footprints"]}
    for footprint in graph["objects"]["footprints"]:
        bounds = envelope_bounds(footprint)
        if bounds is None:
            continue
        obstacles.append(Obstacle(
            "envelope", footprint["object_id"], str(footprint.get("reference", "")), 0,
            frozenset(f"{side}.Cu" for side in _footprint_sides(footprint)),
            _box_segments(bounds), 0.0, bounds, True))
    for pad in graph["objects"]["pads"]:
        layers = copper_layers_of(pad, copper_layers)
        if not layers:
            continue
        box = pad_world_bbox(pad)
        obstacles.append(Obstacle(
            "pad", pad["footprint_id"],
            f"{references.get(pad['footprint_id'], '')}.{pad['number']}",
            int(pad.get("net", 0) or 0),
            None if len(layers) == len(copper_layers) else frozenset(layers),
            _box_segments(box), 0.0, box, True))
    if include_routed_copper:
        for kind in ("tracks", "arcs"):
            for item in graph["objects"].get(kind, []):
                points = [(float(item[key]["x_mm"]), float(item[key]["y_mm"]))
                          for key in ("start", "mid", "end") if item.get(key)]
                segments = tuple(zip(points, points[1:]))
                radius = float(item.get("width_mm") or 0.0) / 2
                obstacles.append(Obstacle(
                    "track", item["object_id"], str(item.get("net_name") or ""),
                    int(item.get("net", 0) or 0), frozenset([str(item.get("layer"))]),
                    segments, radius, _segments_box(segments, radius), False))
        for via in graph["objects"].get("vias", []):
            point = (float(via["position"]["x_mm"]), float(via["position"]["y_mm"]))
            radius = float(via.get("size_mm") or 0.0) / 2
            segments = ((point, point),)
            obstacles.append(Obstacle(
                "via", via["object_id"], str(via.get("net_name") or ""),
                int(via.get("net", 0) or 0), None, segments, radius,
                _segments_box(segments, radius), False))
    keepouts = list(graph["objects"].get("keepouts", []))
    for footprint in graph["objects"]["footprints"]:
        keepouts.extend({**item, "outline": item.get("placed_outline") or []}
                        for item in footprint.get("footprint_keepouts", []))
    for keepout in keepouts:
        outline = [(float(p["x_mm"]), float(p["y_mm"])) for p in keepout.get("outline") or []]
        if len(outline) < 3 or not (keepout.get("forbid") or {}).get("tracks"):
            continue
        segments = tuple(zip(outline, outline[1:] + outline[:1]))
        obstacles.append(Obstacle(
            "keepout", str(keepout.get("object_id")), "keepout", 0,
            _layers(keepout.get("layers") or [keepout.get("layer") or ""], copper_layers),
            segments, 0.0, _segments_box(segments, 0.0), False))
    segments, circles, _ = _board_edge_segments(graph)
    for segment in segments:
        obstacles.append(Obstacle("board_edge", "board_edge", "board edge", 0, None, (segment,),
                                  0.0, _segments_box((segment,), 0.0), False))
    for centre, radius in circles:
        obstacles.append(Obstacle("board_edge", "board_edge", "board cutout", 0, None,
                                  ((centre, centre),), radius,
                                  _segments_box(((centre, centre),), radius), False))
    return obstacles


class ObstacleIndex:
    """Uniform-grid lookup of obstacles by bounding box."""

    def __init__(self, obstacles: list[Obstacle]) -> None:
        self.obstacles = obstacles
        self._cells: dict[tuple[int, int], list[int]] = {}
        for index, obstacle in enumerate(obstacles):
            for cell in self._cover(obstacle.box):
                self._cells.setdefault(cell, []).append(index)

    @staticmethod
    def _cover(box: Box) -> Iterable[tuple[int, int]]:
        for ix in range(math.floor(box[0] / _CELL_MM), math.floor(box[2] / _CELL_MM) + 1):
            for iy in range(math.floor(box[1] / _CELL_MM), math.floor(box[3] / _CELL_MM) + 1):
                yield ix, iy

    def near(self, box: Box, margin: float) -> list[Obstacle]:
        grown = (box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin)
        seen: set[int] = set()
        found: list[Obstacle] = []
        for cell in self._cover(grown):
            for index in self._cells.get(cell, ()):
                if index in seen:
                    continue
                seen.add(index)
                other = self.obstacles[index].box
                if (other[0] <= grown[2] and other[2] >= grown[0] and
                        other[1] <= grown[3] and other[3] >= grown[1]):
                    found.append(self.obstacles[index])
        return found


def _frame(box: Box, direction: str) -> tuple[float, float, float, float]:
    """``box`` as ``(u_min, u_max, v_min, v_max)``: u along ``direction``, v across it.

    ``up`` is +y, as in the pin-field vocabulary of the fan-out precheck.
    """
    x0, y0, x1, y1 = box
    if direction == "right":
        return x0, x1, y0, y1
    if direction == "left":
        return -x1, -x0, y0, y1
    if direction == "up":
        return y0, y1, x0, x1
    return -y1, -y0, x0, x1


def _frame_point(point: Point, direction: str) -> Point:
    x, y = point
    if direction == "right":
        return x, y
    if direction == "left":
        return -x, y
    if direction == "up":
        return y, x
    return -y, x


def gap_ahead(obstacle: Obstacle, box: Box, direction: str) -> float | None:
    """Distance from ``box``'s front edge to ``obstacle`` along ``direction``.

    ``None`` when the obstacle is not in the way: a solid box must lie wholly ahead and overlap the
    box's span (touching counts); a segment obstacle is clipped to the span widened by its radius
    and is ignored when it lies wholly behind the front edge.  Negative when it reaches the front.
    """
    u0, u1, v0, v1 = _frame(box, direction)
    if obstacle.solid:
        ou0, _, ov0, ov1 = _frame(obstacle.box, direction)
        if ou0 < u1 - 1e-9 or ov0 > v1 or ov1 < v0:
            return None
        return ou0 - u1
    radius = obstacle.radius
    low, high = v0 - radius, v1 + radius
    best: float | None = None
    for start, end in obstacle.segments:
        su, sv = _frame_point(start, direction)
        eu, ev = _frame_point(end, direction)
        if abs(ev - sv) < 1e-12:
            if not low <= sv <= high:
                continue
            clipped = (su, eu)
        else:
            first, second = (low - sv) / (ev - sv), (high - sv) / (ev - sv)
            lower, upper = max(0.0, min(first, second)), min(1.0, max(first, second))
            if lower > upper:
                continue
            clipped = (su + (eu - su) * lower, su + (eu - su) * upper)
        if max(clipped) + radius < u1 - 1e-9:
            continue
        gap = min(clipped) - radius - u1
        best = gap if best is None else min(best, gap)
    return best


def strip_box(box: Box, direction: str, length: float) -> Box:
    """The gap of ``length`` in front of ``box``, narrowed by a hair so its sides do not touch."""
    x0, y0, x1, y1 = box
    if direction == "right":
        return (x1 + _EPS, y0, x1 + length - _EPS, y1)
    if direction == "left":
        return (x0 - length + _EPS, y0, x0 - _EPS, y1)
    if direction == "up":
        return (x0, y1 + _EPS, x1, y1 + length - _EPS)
    return (x0, y0 - length + _EPS, x1, y0 - _EPS)


def _distance(obstacle: Obstacle, start: Point, end: Point) -> float:
    """Distance from a segment (or a point, ``start == end``) to the obstacle's copper."""
    if obstacle.solid:
        return segment_box_distance(start, end, obstacle.box)
    return max(0.0, min(segment_distance(start, end, first, second)
                        for first, second in obstacle.segments) - obstacle.radius)


def find_via_site(index: ObstacleIndex, pad: dict[str, Any], escape_layers: list[str],
                  outline: list[Point] | None, rules: AccessRules, track_width: float,
                  clearance: float, via_keepouts: list[list[Point]]) -> dict[str, Any] | None:
    """The nearest legal fan-out via for ``pad`` within :data:`ACCESS_REACH_MM`, or ``None``.

    A via site keeps the via's copper ``clearance`` from other-net copper on every layer (and the
    drill ``hole_to_hole`` from other vias), ``edge_clearance`` from Edge.Cuts, out of every via
    keepout and off the pad itself (no via-in-pad), and is reached from the pad edge by a straight
    ``track_width`` stub that clears other-net copper on one of the pad's layers.  Envelopes do not
    block a via: only copper does, so a ``None`` here is a proof, not a placement preference.
    """
    net = int(pad.get("net", 0) or 0)
    radius = rules.via_diameter_mm / 2
    pad_box = pad_world_bbox(pad)
    reach = ACCESS_REACH_MM + radius
    # Same-net copper (the pad itself included) is never in the way.
    nearby = [item for item in index.near(pad_box, reach + rules.edge_clearance_mm + clearance)
              if item.kind == "board_edge" or
              (item.kind in {"pad", "track", "via"} and (item.net == 0 or item.net != net))]
    edges = [item for item in nearby if item.kind == "board_edge"]
    copper = [item for item in nearby if item.kind != "board_edge"]
    stub_copper = {layer: [item for item in copper if item.on_layer(layer)]
                   for layer in escape_layers}
    cx, cy = (pad_box[0] + pad_box[2]) / 2, (pad_box[1] + pad_box[3]) / 2
    steps = int(math.ceil((max(pad_box[2] - pad_box[0], pad_box[3] - pad_box[1]) / 2 + reach) /
                          VIA_SITE_STEP_MM))
    candidates: list[tuple[float, Point, Point]] = []
    for ix in range(-steps, steps + 1):
        for iy in range(-steps, steps + 1):
            point = (cx + ix * VIA_SITE_STEP_MM, cy + iy * VIA_SITE_STEP_MM)
            anchor = (min(max(point[0], pad_box[0]), pad_box[2]),
                      min(max(point[1], pad_box[1]), pad_box[3]))
            offset = math.hypot(point[0] - anchor[0], point[1] - anchor[1])
            if radius - 1e-9 <= offset <= reach:
                candidates.append((offset, point, anchor))
    candidates.sort(key=lambda item: (item[0], item[1]))
    for offset, point, anchor in candidates:
        if outline is not None and not point_in_polygon(point, outline, include_boundary=False):
            continue
        if any(_distance(item, point, point) < radius + rules.edge_clearance_mm - 1e-9
               for item in edges):
            continue
        if any(point_in_polygon(point, polygon, include_boundary=True) or
               min(point_segment_distance(point, first, second)
                   for first, second in zip(polygon, polygon[1:] + polygon[:1])) < radius
               for polygon in via_keepouts):
            continue
        keepout = drilled_keepout_mm(radius, rules.via_drill_mm / 2, clearance,
                                     rules.hole_clearance_mm)
        if any(_distance(item, point, point) < keepout - 1e-9 for item in copper):
            continue
        if rules.hole_to_hole_mm > 0 and any(
                item.kind == "via" and
                math.dist(point, item.segments[0][0]) <
                rules.via_drill_mm / 2 + item.radius + rules.hole_to_hole_mm - 1e-9
                for item in copper):
            continue
        if not any(all(_distance(item, anchor, point) >= track_width / 2 + clearance - 1e-9
                       for item in stub_copper[layer]) for layer in escape_layers):
            continue
        return {"x_mm": round(point[0], 6), "y_mm": round(point[1], 6),
                "distance_from_pad_mm": round(offset, 6)}
    return None


def via_keepout_polygons(graph: dict[str, Any]) -> list[list[Point]]:
    keepouts = list(graph["objects"].get("keepouts", []))
    for footprint in graph["objects"]["footprints"]:
        keepouts.extend({**item, "outline": item.get("placed_outline") or []}
                        for item in footprint.get("footprint_keepouts", []))
    return [[(float(p["x_mm"]), float(p["y_mm"])) for p in item.get("outline") or []]
            for item in keepouts
            if (item.get("forbid") or {}).get("vias") and len(item.get("outline") or []) >= 3]


def board_outline(graph: dict[str, Any]) -> list[Point] | None:
    return _board_edge_segments(graph)[2]


def via_count(low: float, high: float, pitch: float) -> int:
    """Via centres that fit on ``[low, high]`` at ``pitch``."""
    return 0 if high < low - 1e-9 else int(math.floor((high - low) / pitch + 1e-9)) + 1


__all__ = [
    "ACCESS_REACH_MM", "AccessRules", "DIRECTIONS", "Obstacle", "ObstacleIndex", "PERPENDICULAR",
    "VIA_SITE_STEP_MM", "board_outline", "build_obstacles", "copper_layers_of", "envelope_bounds",
    "find_via_site", "gap_ahead", "strip_box", "via_count", "via_keepout_polygons",
]
