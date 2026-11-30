"""Dangling copper by KiCad's ``track_dangling`` / ``via_dangling`` rules, pruned to a fixpoint.

KiCad (``CONNECTIVITY_DATA::TestTrackEndpointDangling``) calls a track dangling when one of its
ends touches no other same-net copper: another track's body or end, a via, a pad or a zone fill,
each within half the track width.  One item touching both ends counts for the nearer end only,
nearer by KiCad's ``getMinDist``: to the other track's nearest *end point*, or to a via's or pad's
centre, never to its body.  So a short stub hanging off one via is still dangling, a sliver lying
along another track's body counts toward the end nearer that track's end point, and a track lying
inside one pad is exempt.
A via is dangling when everything it touches lies on a single copper layer, so a via whose only
remaining connection is an inner plane is dangling too.

``plan_dangling_prune`` repeats that test after every removal, so a stub chain is pruned back to
the pad, via or branch it hangs from.  A track that is dangling only beyond a T (another track
ending on its body, a via or pad on its body, or zone fill under it) is trimmed back to the last
such attachment instead of removed, so the T survives.  Arc tracks are removed when nothing
attaches to them and otherwise reported untrimmed.
"""

from __future__ import annotations

import math
from typing import Any

from ..core.geometry import closest_point_on_segment, point_in_polygon, point_segment_distance
from .pcb_zones import pour_zones

_EPS = 1e-6
#: Shortest track a trim may leave; anything shorter is removed.
_MIN_TRIM_MM = 1e-4
#: Sampling step along a track body when testing it against zone fill.
_FILL_SAMPLE_MM = 0.05

Point = tuple[float, float]


def _xy(point: Any) -> Point:
    if isinstance(point, dict):
        return float(point.get("x_mm", 0.0)), float(point.get("y_mm", 0.0))
    return float(point[0]), float(point[1])


def _expand_layers(layers: list[Any], copper: list[str], *, span: bool) -> set[str]:
    names = [str(layer) for layer in layers or []]
    if any(name in {"*.Cu", "F&B.Cu"} for name in names):
        return set(copper)
    if span and len(names) == 2 and all(name in copper for name in names):
        first, second = sorted(copper.index(name) for name in names)
        return set(copper[first:second + 1])
    return {name for name in names if name in copper}


class _Pad:
    def __init__(self, pad: dict[str, Any], copper: list[str]) -> None:
        self.center = _xy(pad.get("position") or {})
        size = pad.get("size") or {}
        self.sx = float(size.get("x_mm") or 0.0)
        self.sy = float(size.get("y_mm") or 0.0)
        angle = math.radians(float(pad.get("rotation_deg") or 0.0))
        self.cos, self.sin = math.cos(angle), math.sin(angle)
        self.shape = str(pad.get("shape") or "rect")
        self.layers = _expand_layers(pad.get("layers") or [], copper, span=False)

    def distance(self, point: Point) -> float:
        """Distance from ``point`` to the pad copper (0 inside)."""
        dx, dy = point[0] - self.center[0], point[1] - self.center[1]
        # KiCad pad angles are counter-clockwise on a y-down board.
        x, y = dx * self.cos - dy * self.sin, dx * self.sin + dy * self.cos
        hx, hy = self.sx / 2.0, self.sy / 2.0
        if self.shape == "circle":
            return max(0.0, math.hypot(x, y) - max(hx, hy))
        if self.shape == "oval":
            radius = min(hx, hy)
            ax, ay = (hx - radius, 0.0) if hx >= hy else (0.0, hy - radius)
            return max(0.0, point_segment_distance((x, y), (-ax, -ay), (ax, ay)) - radius)
        ox, oy = max(abs(x) - hx, 0.0), max(abs(y) - hy, 0.0)
        return math.hypot(ox, oy)


class _Fill:
    """A net's zone copper on one layer: filled polygons, or the outline of an unfilled zone."""

    def __init__(self, points: list[Point]) -> None:
        self.points = points
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        self.box = (min(xs), min(ys), max(xs), max(ys))

    def distance(self, point: Point, reach: float) -> float:
        x0, y0, x1, y1 = self.box
        if point[0] < x0 - reach or point[0] > x1 + reach or \
                point[1] < y0 - reach or point[1] > y1 + reach:
            return math.inf
        if point_in_polygon(point, self.points, include_boundary=True):
            return 0.0
        best = math.inf
        count = len(self.points)
        for index in range(count):
            best = min(best, point_segment_distance(point, self.points[index],
                                                    self.points[(index + 1) % count]))
        return best


def _net_fills(graph: dict[str, Any], code: int, copper: list[str]) -> dict[str, list[_Fill]]:
    fills: dict[str, list[_Fill]] = {}
    for zone in pour_zones(graph):
        if int(zone.get("net") or 0) != code:
            continue
        layers = _expand_layers(zone.get("layers") or [zone.get("layer")], copper, span=False)
        filled = [item for item in zone.get("filled_polygons") or []
                  if len(item.get("outline") or []) >= 3]
        if filled:
            for item in filled:
                layer = str(item.get("layer") or "")
                for name in ([layer] if layer in layers else sorted(layers)):
                    fills.setdefault(name, []).append(
                        _Fill([_xy(point) for point in item["outline"]]))
        elif len(zone.get("outline") or []) >= 3:
            outline = [_xy(point) for point in zone["outline"]]
            for name in layers:
                fills.setdefault(name, []).append(_Fill(outline))
    return fills


class _Copper:
    """One track, arc or via of the net with its current (possibly trimmed) geometry."""

    def __init__(self, index: int, item: dict[str, Any]) -> None:
        self.index = index
        self.op = item["op"]
        self.object = item["object"]
        self.points: list[Point] = list(item["points"])
        self.layers: set[str] = set(item["layers"])
        self.radius = float(item["radius"])
        self.alive = True
        self.trimmed = False

    @property
    def is_via(self) -> bool:
        return self.op == "remove_via"

    @property
    def layer(self) -> str:
        return next(iter(self.layers)) if self.layers else ""

    def segments(self) -> list[tuple[Point, Point]]:
        return list(zip(self.points, self.points[1:]))

    def body_distance(self, point: Point) -> float:
        if self.is_via:
            return math.hypot(point[0] - self.points[0][0], point[1] - self.points[0][1])
        return min(point_segment_distance(point, a, b) for a, b in self.segments())


def _projection(point: Point, start: Point, end: Point) -> float:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length2 = dx * dx + dy * dy
    if length2 <= 1e-18:
        return 0.0
    return max(0.0, min(1.0, ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length2))


def _crossing(a: Point, b: Point, c: Point, d: Point) -> float | None:
    """Parameter along ``a-b`` where it properly crosses ``c-d``."""
    rx, ry = b[0] - a[0], b[1] - a[1]
    sx, sy = d[0] - c[0], d[1] - c[1]
    denom = rx * sy - ry * sx
    if abs(denom) <= 1e-12:
        return None
    t = ((c[0] - a[0]) * sy - (c[1] - a[1]) * sx) / denom
    u = ((c[0] - a[0]) * ry - (c[1] - a[1]) * rx) / denom
    return t if 0.0 <= t <= 1.0 and 0.0 <= u <= 1.0 else None


class _Net:
    def __init__(self, graph: dict[str, Any], code: int, items: list[dict[str, Any]],
                 copper: list[str]) -> None:
        self.copper = copper
        self.pads = [_Pad(pad, copper) for pad in graph.get("objects", {}).get("pads", []) or []
                     if int(pad.get("net") or 0) == code]
        self.fills = _net_fills(graph, code, copper)
        self.items = [_Copper(index, item) for index, item in enumerate(items)]

    def _alive(self, skip: _Copper) -> list[_Copper]:
        return [item for item in self.items if item.alive and item is not skip]

    def fill_distance(self, point: Point, layer: str, reach: float) -> float:
        return min((fill.distance(point, reach) for fill in self.fills.get(layer, [])),
                   default=math.inf)

    # --- KiCad's dangling tests ---------------------------------------------------------

    def track_dangling(self, track: _Copper) -> bool:
        start, end = track.points[0], track.points[-1]
        hw, layer = track.radius, track.layer
        start_count = end_count = 0

        def tally(start_distance: float, end_distance: float,
                  anchors: list[Point] | None = None) -> None:
            # ``anchors``: the points KiCad measures "nearer" to when one item hits both ends.
            nonlocal start_count, end_count
            hit_start, hit_end = start_distance <= _EPS, end_distance <= _EPS
            if hit_start and hit_end:
                if anchors:
                    start_distance = min(math.dist(start, point) for point in anchors)
                    end_distance = min(math.dist(end, point) for point in anchors)
                if start_distance < end_distance:
                    start_count += 1
                else:
                    end_count += 1
            elif hit_start:
                start_count += 1
            elif hit_end:
                end_count += 1

        for other in self._alive(track):
            if layer not in other.layers:
                continue
            tally(other.body_distance(start) - other.radius - hw,
                  other.body_distance(end) - other.radius - hw,
                  [other.points[0]] if other.is_via else [other.points[0], other.points[-1]])
        for pad in self.pads:
            if layer not in pad.layers:
                continue
            start_distance, end_distance = pad.distance(start) - hw, pad.distance(end) - hw
            if start_distance <= _EPS and end_distance <= _EPS:
                return False  # a track inside one pad is never dangling
            tally(start_distance, end_distance, [pad.center])
        tally(self.fill_distance(start, layer, hw) - hw, self.fill_distance(end, layer, hw) - hw)
        return start_count == 0 or end_count == 0

    def via_dangling(self, via: _Copper) -> bool:
        center, radius = via.points[0], via.radius
        layers: set[str] = set()
        for other in self._alive(via):
            shared = other.layers & via.layers
            if shared and other.body_distance(center) <= radius + other.radius + _EPS:
                layers |= shared
        for pad in self.pads:
            shared = pad.layers & via.layers
            if shared and pad.distance(center) <= radius + _EPS:
                layers |= shared
        for layer in via.layers:
            if self.fill_distance(center, layer, radius) <= radius + _EPS:
                layers.add(layer)
        return len(layers) < 2

    # --- trimming -----------------------------------------------------------------------

    def attachments(self, track: _Copper) -> list[float]:
        """Parameters along a straight track where other copper attaches to its body."""
        start, end = track.points[0], track.points[-1]
        hw, layer = track.radius, track.layer
        params: list[float] = []
        for other in self._alive(track):
            if layer not in other.layers:
                continue
            if other.is_via:
                center = other.points[0]
                if point_segment_distance(center, start, end) <= hw + other.radius + _EPS:
                    params.append(_projection(center, start, end))
                continue
            for point in (other.points[0], other.points[-1]):
                if point_segment_distance(point, start, end) <= hw + other.radius + _EPS:
                    params.append(_projection(point, start, end))
            for a, b in other.segments():
                crossing = _crossing(start, end, a, b)
                if crossing is not None:
                    params.append(crossing)
                for point in (start, end):
                    # The other track's body under one of this track's own ends.
                    if point_segment_distance(point, a, b) <= hw + other.radius + _EPS:
                        params.append(_projection(point, start, end))
        for pad in self.pads:
            if layer not in pad.layers:
                continue
            closest = closest_point_on_segment(pad.center, start, end)
            if pad.distance(closest) <= hw + _EPS:
                params.append(_projection(closest, start, end))
        if self.fills.get(layer):
            length = math.hypot(end[0] - start[0], end[1] - start[1])
            steps = max(1, min(400, int(math.ceil(length / _FILL_SAMPLE_MM))))
            for step in range(steps + 1):
                t = step / steps
                point = (start[0] + (end[0] - start[0]) * t, start[1] + (end[1] - start[1]) * t)
                if self.fill_distance(point, layer, hw) <= hw + _EPS:
                    params.append(t)
        return params

    def prune_track(self, track: _Copper) -> str:
        """``removed``, ``trimmed`` or ``kept`` (an arc, or a T it alone carries) for one
        dangling track."""
        start, end = track.points[0], track.points[-1]
        hw, layer = track.radius, track.layer

        def end_hit(point: Point) -> bool:
            if any(layer in other.layers and
                   other.body_distance(point) <= other.radius + hw + _EPS
                   for other in self._alive(track)):
                return True
            if any(layer in pad.layers and pad.distance(point) <= hw + _EPS for pad in self.pads):
                return True
            return self.fill_distance(point, layer, hw) <= hw + _EPS

        if track.op == "remove_arc_track":
            attached = any(layer in other.layers and
                           min(other.body_distance(point) for point in track.points)
                           <= other.radius + hw + _EPS for other in self._alive(track)) or \
                any(end_hit(point) for point in track.points)
            if attached:
                return "kept"
            track.alive = False
            return "removed"
        params = self.attachments(track)
        start_hit, end_hit_ = end_hit(start), end_hit(end)
        if start_hit and end_hit_:
            # KiCad still calls it dangling because one item serves both ends.  Removing it is
            # safe unless something else ends on its body where that item does not reach: then
            # it carries that T.  (A stub shorter than its width has every attachment within the
            # serving item's reach, so the router's sliver stubs go.)
            at = lambda t: (start[0] + (end[0] - start[0]) * t, start[1] + (end[1] - start[1]) * t)
            servers = [other for other in self._alive(track) if layer in other.layers and all(
                other.body_distance(point) <= other.radius + hw + _EPS for point in (start, end))]
            carried = [t for t in params if _EPS < t < 1.0 - _EPS and not any(
                other.body_distance(at(t)) <= other.radius + hw + _EPS for other in servers)]
            if carried:
                return "kept"
            track.alive = False
            return "removed"
        low = 0.0 if start_hit else min(params, default=None)
        high = 1.0 if end_hit_ else max(params, default=None)
        if low is None or high is None:
            track.alive = False
            return "removed"
        length = math.hypot(end[0] - start[0], end[1] - start[1])
        if (high - low) * length < _MIN_TRIM_MM:
            track.alive = False
            return "removed"
        at = lambda t: (start[0] + (end[0] - start[0]) * t, start[1] + (end[1] - start[1]) * t)
        track.points = [at(low), at(high)]
        track.trimmed = True
        return "trimmed"


def plan_dangling_prune(graph: dict[str, Any], code: int, items: list[dict[str, Any]],
                        copper: list[str], *, keep: set[int] | None = None,
                        ) -> dict[str, Any]:
    """Prune ``items`` (``{op, object, points, layers, radius}``) to KiCad's dangling fixpoint.

    ``keep`` indexes (locked copper the caller may not touch) are never removed or trimmed.
    Returns ``removed`` (indexes), ``trimmed`` (index -> ``[start, end]``) and ``kept``: dangling
    copper left in place because it is an arc, or a track that alone carries a T.
    """
    keep = keep or set()
    net = _Net(graph, code, items, copper)
    kept: set[int] = set()
    for _ in range(len(net.items) + 1):
        changed = False
        for via in [item for item in net.items if item.alive and item.is_via]:
            if via.index not in keep and net.via_dangling(via):
                via.alive = False
                changed = True
        for track in [item for item in net.items if item.alive and not item.is_via]:
            if track.index in keep or not net.track_dangling(track):
                continue
            if net.prune_track(track) == "kept":
                kept.add(track.index)
            else:
                kept.discard(track.index)
                changed = True
        if not changed:
            break
    return {
        "removed": sorted(item.index for item in net.items if not item.alive),
        "trimmed": {item.index: [list(item.points[0]), list(item.points[-1])]
                    for item in net.items if item.alive and item.trimmed},
        "kept": sorted(index for index in kept if net.items[index].alive),
    }
