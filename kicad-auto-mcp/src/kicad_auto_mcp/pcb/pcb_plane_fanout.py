"""Plane fan-out: tie each unserved SMD pad of a plane net to its pour with a short via.

A power or ground net that owns a pour on a plane layer is not connected pad-to-pad; each
pad drops through a nearby via.  The negotiated router only knows pad-to-pad trees, so on a
plane net it either wove long outer-layer tracks between pads or failed where two pads of the
same net sit on one SOT-23 with a foreign pin between them.  This planner is read-only: it
returns ``add_track`` + ``add_via`` operations that the workspace patch applies (plus a
``fill_zones``), and reports every pad it could not serve with the reason.  The stubs and vias
are emitted locked: they are the plane connection, so a later re-route of the same net (which
replaces all unlocked copper of that net) keeps them.

It runs right after placement (pairs -> plane fan-out -> power tracks -> signals), so it must
work on a nearly bare board and keep vias out of the way of later signal escapes:

* Own-net copper has clearance 0: a via may sit at its own pad's edge (dogbone), just outside
  the via-in-pad invariant's box, and may be shared.  Foreign copper keeps full clearance from
  copper and Board Setup ``min_hole_clearance`` from every hole (``drilled_keepout_mm``), in
  both directions; arcs are checked as fine chords and keepouts on their full layer set.
* Candidate sites come from 0.05 mm rings around the pad (not rays); each site is reached by
  a straight stub on a 0/45/90-degree ray or a two-segment 45-degree dogleg, checked against
  foreign copper on the pad layer (and, outside its own pad, against the high-speed keepout).
  There is no any-angle fallback: a site no octilinear stub reaches is not a site.  Stubs
  start at the pad centre snapped to the 0.1 um grid the ring sites use, so a straight-vs-
  dogleg decision is exact and rounding never tilts a short 45-degree leg.
* Same-net pads within ``cluster_mm`` may share one via or be joined pad-to-pad; a
  decoupling-cap pad never shares, joins or reuses a via -- each cap gets its own.
* Pads are assigned most-constrained first; later pads may reuse a via already planned.
* With a ``seal_check`` (the router's enclosure check over the planned groups, in commit order),
  a via and stub that would seal another net's pad is banned for those pads and the assignment
  reruns (``_SEAL_ROUNDS``); a group that still seals is dropped and its pads report
  ``seals_pad``.  A SOT-23-6 middle pin whose outer side a routed pair already holds keeps the
  gap between its pin rows.
* A 2-pin capacitor with its other pad on a power net scores sites by loop area: the via goes
  on the side facing the partner-net via (or the IC pin, or the partner pad).
* Stub width defaults to ``min(pad minor dimension, 0.5 mm)``; a stub whose length beyond
  the pad edge exceeds ``degraded_stub_mm`` is reported ``degraded``, not ``planned``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .pcb_board import read_pcb_graph
from .pcb_design_rules import drilled_keepout_mm, local_clearance_regions
from .pcb_layer_roles import board_layer_roles, PLANE_ROLES
from .pcb_net_selection import resolve_net_references
from .pcb_pad_aliases import (
    PadAliasError, build_pcb_pad_alias_registry, pad_alias_for_object_id, resolve_pad_ref,
)
from ..core.geometry import (DisjointSet, pad_world_half_extents, point_in_polygon,
                             point_polygon_distance, point_segment_distance,
                             polygon_boundary_distance, segment_box_distance, segment_distance)
from .pcb_stitching_vias import (
    _ARC_SAGITTA_MM, _all_keepouts, _arc_segments, _board_outline, _point_xy, _rect_distance,
    keepout_layer_set,
)
from ..core.net_names import is_rail_net_name

Point = tuple[float, float]
_EPS = 1e-6
_TOUCH_MM = 0.01           # gap beyond the via-in-pad invariant's (pad AABB + via radius) box
_GRID_MM = 0.05            # ring pitch and sample pitch along each ring
_SLACK_MM = 0.8            # keep alternates whose lower-bound cost is within this of the best
_MAX_FOUND = 60
_MAX_OPTIONS = 12
_OPTION_SPREAD_MM = 0.3
_LOOP_WEIGHT = 0.5         # < 1 so a via never drifts outward along the loop direction
_OUTWARD_WEIGHT = 0.3      # multi-pin footprints: prefer leaving away from the body
_BEND_PENALTY = 0.03        # a dogleg loses a tie to a straight stub
_ESCAPE_PENALTY = 0.2      # per foreign pad left without one track channel beside the via
_ESCAPE_TRACK_MM = 0.2
_DEGRADED_PENALTY = 2.0
_VIA_COST_MM = 0.6         # a saved via is worth this much extra stub
_PARTNER_VIA_REACH_MM = 3.0
_IC_PIN_REACH_MM = 15.0
_CAP_REF = re.compile(r"^C\d", re.IGNORECASE)
_SEAL_ROUNDS = 3



def _in_pad(point: Point, pad: dict[str, Any], margin: float = _TOUCH_MM) -> bool:
    hw, hh = pad_world_half_extents(pad)
    cx, cy = _point_xy(pad["position"])
    return abs(point[0] - cx) <= hw + margin and abs(point[1] - cy) <= hh + margin


def _served_pads(graph: dict[str, Any], code: int, plane_layers: set[str],
                 copper: list[str]) -> set[str]:
    """Pads already tied to a plane through same-net copper that actually exists.

    Tracks, arcs, vias and persisted zone fill are unioned where they touch; a pad is served
    when its copper component holds a via reaching a plane layer (or a through via) or a fill
    polygon on a plane layer.  Nothing else counts: a same-footprint same-net pad (a bridge
    group) is an owed connection, not copper, so its via does not serve its siblings.
    """
    objects = graph.get("objects", {})
    all_copper = frozenset(copper)
    pads = [p for p in objects.get("pads", []) or [] if p.get("net") == code]
    tracks = [t for t in objects.get("tracks", []) or [] if t.get("net") == code]
    arcs = [a for a in objects.get("arcs", []) or [] if a.get("net") == code]
    vias = [v for v in objects.get("vias", []) or [] if v.get("net") == code]
    # Union-find over pads, tracks, arcs, vias and fill joined at coincident endpoints or in a pad.
    groups: DisjointSet[str] = DisjointSet()
    find, union = groups.find, groups.union

    nodes: list[tuple[str, list[Point]]] = []
    for track in tracks + arcs:
        nodes.append((track["object_id"], [_point_xy(track["start"]), _point_xy(track["end"])]))
    for via in vias:
        nodes.append((via["object_id"], [_point_xy(via["position"])]))
    for key, points in nodes:
        for pad in pads:
            if any(_in_pad(point, pad) for point in points):
                union(key, pad["object_id"])
        for other, other_points in nodes:
            if other != key and any(math.hypot(a[0] - b[0], a[1] - b[1]) <= _TOUCH_MM
                                    for a in points for b in other_points):
                union(key, other)
    for via in vias:
        radius = float(via.get("size_mm", 0.0)) / 2.0
        vx, vy = _point_xy(via["position"])
        for track in tracks:
            a, b = _point_xy(track["start"]), _point_xy(track["end"])
            if point_segment_distance((vx, vy), (a[0], a[1]), (b[0], b[1])) <= radius:
                union(via["object_id"], track["object_id"])
    planed = {find(v["object_id"]) for v in vias
              if set(v.get("layers") or []) & plane_layers or v.get("via_type") == "through"}
    pad_models = {pad["object_id"]: _pad_model(pad, all_copper) for pad in pads}
    for zone in objects.get("zones", []) or []:
        if zone.get("net") != code:
            continue
        for index, filled in enumerate(zone.get("filled_polygons") or []):
            layer = str(filled.get("layer") or zone.get("layer") or "")
            outline = [_point_xy(p) for p in filled.get("outline") or []]
            if layer not in all_copper or len(outline) < 3:
                continue
            key = f"{zone.get('object_id')}#fill{index}"
            find(key)  # register the fill even when nothing touches it
            xs, ys = [p[0] for p in outline], [p[1] for p in outline]
            box = (min(xs), min(ys), max(xs), max(ys))
            for pad in pads:
                model = pad_models[pad["object_id"]]
                if layer not in model.layers or model.x + model.hw < box[0] or \
                        model.x - model.hw > box[2] or model.y + model.hh < box[1] or \
                        model.y - model.hh > box[3]:
                    continue
                # Solid: the fill covers the pad centre; thermal: a spoke vertex lands on the pad.
                if point_in_polygon((model.x, model.y), outline, include_boundary=False) or any(
                        abs(x - model.x) <= model.hw + _TOUCH_MM and
                        abs(y - model.y) <= model.hh + _TOUCH_MM for x, y in outline):
                    union(key, pad["object_id"])
            for via in vias:
                if layer not in _via_span(via, copper):
                    continue
                vx, vy = _point_xy(via["position"])
                if point_polygon_distance((vx, vy), outline) <= float(via.get("size_mm", 0.0)) / 2.0:
                    union(key, via["object_id"])
            for track in tracks + arcs:
                if str(track.get("layer")) == layer and any(
                        point_in_polygon(_point_xy(track[end]), outline, include_boundary=False) for end in ("start", "end")):
                    union(key, track["object_id"])
            if layer in plane_layers:
                planed.add(key)
    planed = {find(key) for key in planed}
    return {pad["object_id"] for pad in pads if find(pad["object_id"]) in planed}


# --- geometry -------------------------------------------------------------------------------


def _clip(a: Point, b: Point, cx: float, cy: float, hw: float, hh: float
          ) -> tuple[float, float] | None:
    """Liang-Barsky: the parameter interval of segment ab inside the AABB, or None."""
    t0, t1 = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    for p, q in ((-dx, a[0] - (cx - hw)), (dx, (cx + hw) - a[0]),
                 (-dy, a[1] - (cy - hh)), (dy, (cy + hh) - a[1])):
        if abs(p) < 1e-15:
            if q < 0:
                return None
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
    return (t0, t1) if t0 <= t1 else None





def _path_length(path: list[Point]) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(path, path[1:]))


def _inside_length(path: list[Point], pad: "_Pad") -> float:
    total = 0.0
    for a, b in zip(path, path[1:]):
        span = _clip(a, b, pad.x, pad.y, pad.hw, pad.hh)
        if span is not None:
            total += (span[1] - span[0]) * math.hypot(b[0] - a[0], b[1] - a[1])
    return total


def _octilinear_paths(c: Point, s: Point) -> list[list[Point]]:
    """Straight if already 0/45/90 degrees, else both 45-degree doglegs; never any-angle.

    The bend is exact to the nanometre (KiCad's storage unit), so both legs stay octilinear
    for any ``c`` and ``s``; callers pass grid-snapped points, which makes the straight test
    exact as well.
    """
    dx, dy = s[0] - c[0], s[1] - c[1]
    ax, ay = abs(dx), abs(dy)
    if ax < _EPS or ay < _EPS or abs(ax - ay) < _EPS:
        return [[c, s]]
    m = min(ax, ay)
    sx, sy = math.copysign(1.0, dx), math.copysign(1.0, dy)
    diag_first = (round(c[0] + sx * m, 6), round(c[1] + sy * m, 6))
    ortho_first = (round(s[0] - sx * m, 6), round(s[1] - sy * m, 6))
    return [[c, diag_first, s], [c, ortho_first, s]]


# --- board model ----------------------------------------------------------------------------


@dataclass
class _Pad:
    alias: str
    object_id: str
    footprint_id: str | None
    net: int
    x: float
    y: float
    hw: float
    hh: float
    layers: frozenset[str]
    drill_r: float
    minor: float

    @property
    def origin(self) -> Point:
        """Stub start: the pad centre on the 0.1 um grid the ring sites are built on."""
        return (round(self.x, 4), round(self.y, 4))


@dataclass
class _Via:
    x: float
    y: float
    r: float
    drill_r: float
    net: int
    span: frozenset[str]
    to_plane: bool = True
    planned: bool = False
    exclusive: bool = False     # a decoupling cap's own via: never shared or reused


@dataclass
class _Seg:
    a: Point
    b: Point
    half: float
    net: int
    layer: str


def _pad_model(pad: dict[str, Any], copper: frozenset[str]) -> _Pad:
    raw = [str(layer) for layer in pad.get("layers") or []]
    layers = copper if any(layer in {"*", "*.Cu"} for layer in raw) else \
        frozenset(layer for layer in raw if layer in copper) | \
        (frozenset({"F.Cu", "B.Cu"}) & copper if "F&B.Cu" in raw else frozenset())
    hw, hh = pad_world_half_extents(pad)
    drill = pad.get("drill")
    drill_r = max(float(drill.get("x_mm", 0.0)), float(drill.get("y_mm", 0.0))) / 2.0 \
        if isinstance(drill, dict) else 0.0
    size = pad.get("size") or {}
    x, y = _point_xy(pad["position"])
    return _Pad(f"{pad.get('reference')}.{pad.get('number')}", str(pad.get("object_id")),
                pad.get("footprint_id"), int(pad.get("net") or 0), x, y, hw, hh, layers, drill_r,
                min(float(size.get("x_mm", 0.0)), float(size.get("y_mm", 0.0))))


def _via_span(via: dict[str, Any], copper: list[str]) -> frozenset[str]:
    if via.get("via_type", "through") == "through":
        return frozenset(copper)
    ends = [copper.index(layer) for layer in via.get("layers") or [] if layer in copper]
    if len(ends) < 2:
        return frozenset(copper)
    return frozenset(copper[min(ends):max(ends) + 1])


def _seg_hits(world: "_World", a: Point, b: Point, half: float,
              layers: frozenset[str]) -> frozenset[int]:
    return world.hits(min(a[0], b[0]) - half, min(a[1], b[1]) - half,
                      max(a[0], b[0]) + half, max(a[1], b[1]) + half, layers)


class _World:
    """Every obstacle on the board plus the rules; ``view`` narrows it to a window."""

    def __init__(self, graph: dict[str, Any], code: int, copper: list[str], poured: set[str],
                 *, via_size_mm: float, via_drill_mm: float, clearance_mm: float,
                 min_hole_to_hole_mm: float, min_hole_clearance_mm: float,
                 edge_clearance_mm: float,
                 hs_codes: set[int], hs_mm: float,
                 local_regions: list[dict[str, Any]] | None = None):
        objects = graph.get("objects", {})
        # Courtyard-scoped clearance rules (``add_local_clearance_rule``), as bounding boxes:
        # KiCad applies one when both items intersect the footprint's courtyard.
        self.regions: list[tuple[float, float, float, float, frozenset[str] | None, float]] = []
        for region in local_regions or []:
            points = [_point_xy(p) for polygon in region.get("polygons") or [] for p in polygon]
            if not points:
                continue
            layers = region.get("layers")
            self.regions.append((min(x for x, _ in points), min(y for _, y in points),
                                 max(x for x, _ in points), max(y for _, y in points),
                                 frozenset(layers) if layers else None,
                                 float(region["clearance_mm"])))
        all_copper = frozenset(copper)
        self.code = code
        self.R = via_size_mm / 2.0
        self.dr = via_drill_mm / 2.0
        self.clr = clearance_mm
        self.h2h = min_hole_to_hole_mm
        self.hc = min_hole_clearance_mm
        self.edge = edge_clearance_mm
        self.hs_codes = hs_codes
        self.hs_mm = hs_mm
        self.outline = _board_outline(graph)
        self.pads = [_pad_model(p, all_copper) for p in objects.get("pads", []) or []]
        self.segs: list[_Seg] = []
        for track in objects.get("tracks", []) or []:
            self.segs.append(_Seg(_point_xy(track["start"]), _point_xy(track["end"]),
                                  float(track.get("width_mm", 0.0)) / 2.0,
                                  int(track.get("net") or 0), str(track.get("layer"))))
        for arc in objects.get("arcs", []) or []:
            half = float(arc.get("width_mm", 0.0)) / 2.0 + _ARC_SAGITTA_MM
            for a, b in _arc_segments(arc):
                self.segs.append(_Seg(a, b, half, int(arc.get("net") or 0), str(arc.get("layer"))))
        self.vias: list[_Via] = []
        for via in objects.get("vias", []) or []:
            x, y = _point_xy(via["position"])
            span = _via_span(via, copper)
            self.vias.append(_Via(x, y, float(via.get("size_mm", 0.0)) / 2.0,
                                  float(via.get("drill_mm", 0.0)) / 2.0, int(via.get("net") or 0),
                                  span, bool(span & poured)))
        self.keepouts: list[tuple[list[Point], set[str], dict[str, Any]]] = []
        for keepout in _all_keepouts(graph):
            outline = [_point_xy(p) for p in keepout.get("outline") or []]
            if len(outline) >= 3:
                self.keepouts.append((outline, keepout_layer_set(keepout, all_copper) & all_copper,
                                      keepout.get("forbid") or {}))
        self.poured = poured
        self.cache: dict[tuple[float, float], str | None] = {}

    def view(self, x0: float, y0: float, x1: float, y1: float) -> "_View":
        m = self.R + max([self.clr, self.hc, self.hs_mm, *(r[5] for r in self.regions)]) + 0.05
        x0, y0, x1, y1 = x0 - m, y0 - m, x1 + m, y1 + m
        pads = [p for p in self.pads
                if p.x + p.hw >= x0 and p.x - p.hw <= x1 and p.y + p.hh >= y0 and p.y - p.hh <= y1]
        segs = [s for s in self.segs
                if max(s.a[0], s.b[0]) + s.half >= x0 and min(s.a[0], s.b[0]) - s.half <= x1
                and max(s.a[1], s.b[1]) + s.half >= y0 and min(s.a[1], s.b[1]) - s.half <= y1]
        vias = [v for v in self.vias
                if v.x + v.r >= x0 and v.x - v.r <= x1 and v.y + v.r >= y0 and v.y - v.r <= y1]
        return _View(self, pads, segs, vias)

    def hits(self, x0: float, y0: float, x1: float, y1: float,
             layers: frozenset[str] | None) -> frozenset[int]:
        """The local clearance regions a box on ``layers`` (None: every layer) intersects."""
        if not self.regions:
            return frozenset()
        return frozenset(i for i, (rx0, ry0, rx1, ry1, rl, _) in enumerate(self.regions)
                         if x1 >= rx0 and x0 <= rx1 and y1 >= ry0 and y0 <= ry1
                         and (rl is None or layers is None or rl & layers))

    def pair_clr(self, a: frozenset[int], b: frozenset[int]) -> float:
        """Clearance between two items: a local rule both intersect, else the board clearance."""
        common = a & b
        if not common:
            return self.clr
        return min(self.regions[i][5] for i in common)


class _View:
    def __init__(self, world: _World, pads: list[_Pad], segs: list[_Seg], vias: list[_Via]):
        self.w = world
        self.pads, self.segs, self.vias = pads, segs, vias

    def via_block(self, x: float, y: float) -> str | None:
        w = self.w
        key = (round(x, 4), round(y, 4))
        if key in w.cache:
            return w.cache[key]
        reason = self._via_block(x, y)
        w.cache[key] = reason
        return reason

    def _via_block(self, x: float, y: float) -> str | None:
        w = self.w
        R, dr, h2h, hc, code = w.R, w.dr, w.h2h, w.hc, w.code
        if w.outline is not None and (not point_in_polygon((x, y), w.outline, include_boundary=False) or polygon_boundary_distance(
                (x, y), w.outline) < w.edge + R - _EPS):
            return "board_edge"
        here = w.hits(x - R, y - R, x + R, y + R, None)

        def reach(other: frozenset[int]) -> float:
            """How far this via's centre keeps another net's copper edge."""
            return drilled_keepout_mm(R, dr, w.pair_clr(here, other), hc)

        for p in self.pads:
            if p.net == code:
                # Clearance 0 to own copper, but never inside the via-in-pad invariant's box.
                if abs(x - p.x) <= p.hw + R + _TOUCH_MM and abs(y - p.y) <= p.hh + R + _TOUCH_MM:
                    return "own_pad"
            else:
                if _rect_distance(x, y, p.x, p.y, p.hw, p.hh) < reach(
                        w.hits(p.x - p.hw, p.y - p.hh, p.x + p.hw, p.y + p.hh, p.layers)) - _EPS:
                    return "pad"
                if p.drill_r > 0 and math.hypot(x - p.x, y - p.y) < R + p.drill_r + hc - _EPS:
                    return "hole"
            if p.drill_r > 0 and math.hypot(x - p.x, y - p.y) < dr + p.drill_r + h2h - _EPS:
                return "hole"
        for s in self.segs:
            if s.net != code and point_segment_distance((x, y), (s.a[0], s.a[1]), (s.b[0], s.b[1])) < s.half + reach(
                    _seg_hits(w, s.a, s.b, s.half, frozenset({s.layer}))) - _EPS:
                return "track"
        for v in self.vias:
            d = math.hypot(x - v.x, y - v.y)
            if v.net == code:
                if d < dr + v.drill_r + h2h - _EPS:
                    return "own_via"
                continue
            clr = w.pair_clr(here, w.hits(v.x - v.r, v.y - v.r, v.x + v.r, v.y + v.r, v.span))
            # Each via's copper against the other's ring and drill, and drill to drill.
            if d < max(v.r + drilled_keepout_mm(R, dr, clr, hc),
                       R + drilled_keepout_mm(v.r, v.drill_r, clr, hc),
                       dr + v.drill_r + h2h) - _EPS:
                return "via"
        for outline, layers, forbid in w.keepouts:
            if (forbid.get("vias") and layers) or (forbid.get("copperpour") and layers & w.poured):
                if point_polygon_distance((x, y), outline) < R + w.clr - _EPS:
                    return "keepout"
        if w.hs_codes:
            for p in self.pads:
                if p.net in w.hs_codes and _rect_distance(x, y, p.x, p.y, p.hw, p.hh) < R + w.hs_mm - _EPS:
                    return "high_speed_keepout"
            for s in self.segs:
                if s.net in w.hs_codes and point_segment_distance((x, y), (s.a[0], s.a[1]), (s.b[0], s.b[1])) < R + s.half + w.hs_mm - _EPS:
                    return "high_speed_keepout"
            for v in self.vias:
                if v.net in w.hs_codes and math.hypot(x - v.x, y - v.y) < R + v.r + w.hs_mm - _EPS:
                    return "high_speed_keepout"
        return None

    def stub_block(self, path: list[Point], layer: str, half: float,
                   own: tuple["_Pad", ...] = ()) -> str | None:
        w = self.w
        code = w.code
        on = frozenset({layer})
        for a, b in zip(path, path[1:]):
            if w.hs_codes and self._stub_hs(a, b, layer, half, own):
                return "stub_high_speed_keepout"
            here = _seg_hits(w, a, b, half, on)
            for p in self.pads:
                if p.net != code and layer in p.layers and \
                        segment_box_distance(a, b, (p.x - p.hw, p.y - p.hh, p.x + p.hw, p.y + p.hh)) < half + w.pair_clr(
                            here, w.hits(p.x - p.hw, p.y - p.hh, p.x + p.hw, p.y + p.hh, on)) - _EPS:
                    return "stub_pad"
                if p.net != code and p.drill_r > 0 and point_segment_distance(
                        (p.x, p.y), (a[0], a[1]), (b[0], b[1])) < half + p.drill_r + w.hc - _EPS:
                    return "stub_hole"
            for s in self.segs:
                if s.net != code and s.layer == layer and \
                        segment_distance(a, b, s.a, s.b) < half + s.half + w.pair_clr(
                            here, _seg_hits(w, s.a, s.b, s.half, on)) - _EPS:
                    return "stub_track"
            for v in self.vias:
                if v.net != code and layer in v.span and \
                        point_segment_distance((v.x, v.y), (a[0], a[1]), (b[0], b[1])) < half + drilled_keepout_mm(
                            v.r, v.drill_r, w.pair_clr(here, w.hits(v.x - v.r, v.y - v.r, v.x + v.r, v.y + v.r, on)),
                            w.hc) - _EPS:
                    return "stub_via"
            for outline, layers, forbid in w.keepouts:
                if forbid.get("tracks") and layer in layers:
                    steps = max(1, int(math.hypot(b[0] - a[0], b[1] - a[1]) / _GRID_MM))
                    if any(point_polygon_distance((a[0] + (b[0] - a[0]) * i / steps,
                                                 a[1] + (b[1] - a[1]) * i / steps), outline) < half
                           for i in range(steps + 1)):
                        return "stub_keepout"
        for bend in path[1:-1]:
            if w.outline is not None and (not point_in_polygon(bend, w.outline, include_boundary=False) or polygon_boundary_distance(
                    bend, w.outline) < w.edge + half - _EPS):
                return "stub_board_edge"
        return None

    def _stub_hs(self, a: Point, b: Point, layer: str, half: float, own: tuple["_Pad", ...]) -> bool:
        """Stub copper outside its own pad(s) within ``hs_mm`` of a high-speed net's copper."""
        w = self.w
        steps = max(1, math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) / (_GRID_MM / 2.0)))
        for i in range(steps + 1):
            x, y = a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps
            if any(abs(x - p.x) <= p.hw and abs(y - p.y) <= p.hh for p in own):
                continue  # the pad copper is already there
            for p in self.pads:
                if p.net in w.hs_codes and layer in p.layers and \
                        _rect_distance(x, y, p.x, p.y, p.hw, p.hh) < half + w.hs_mm - _EPS:
                    return True
            for s in self.segs:
                if s.net in w.hs_codes and s.layer == layer and point_segment_distance((x, y), (s.a[0], s.a[1]), (s.b[0], s.b[1])) < half + s.half + w.hs_mm - _EPS:
                    return True
            for v in self.vias:
                if v.net in w.hs_codes and layer in v.span and \
                        math.hypot(x - v.x, y - v.y) < half + v.r + w.hs_mm - _EPS:
                    return True
        return False

    def escape_cost(self, x: float, y: float) -> float:
        """Penalty for a via that leaves a foreign signal pad without one track channel."""
        w = self.w
        channel = 2.0 * w.clr + _ESCAPE_TRACK_MM
        crowded = sum(1 for p in self.pads if p.net not in (0, w.code)
                      and _rect_distance(x, y, p.x, p.y, p.hw, p.hh) - w.R < channel)
        return _ESCAPE_PENALTY * crowded


# --- per-pad search -------------------------------------------------------------------------


@dataclass
class _Stub:
    path: list[Point]
    beyond: float           # track length outside the pad (pad edge -> via centre)

    @property
    def bends(self) -> int:
        return len(self.path) - 2


@dataclass
class _Option:
    site: Point
    stub: _Stub
    pad_cost: float
    site_cost: float
    reuse: str | None = None    # "existing" | "planned" when no new via is needed

    @property
    def total(self) -> float:
        return self.pad_cost + (0.0 if self.reuse else self.site_cost + _VIA_COST_MM)


@dataclass
class _Target:
    pad: _Pad
    layer: str
    width: float
    loop: tuple[str, Point] | None
    outward: float | None
    view: _View | None = None
    options: list[_Option] = field(default_factory=list)
    reasons: dict[str, int] = field(default_factory=dict)

    @property
    def half(self) -> float:
        return self.width / 2.0


class _Planner:
    def __init__(self, world: _World, max_reach_mm: float, degraded_stub_mm: float):
        self.world = world
        self.reach = max_reach_mm
        self.degraded = degraded_stub_mm

    def pad_cost(self, t: _Target, site: Point, beyond: float, bends: int = 0) -> float:
        cost = beyond + _BEND_PENALTY * bends
        if t.loop is not None:
            cost += _LOOP_WEIGHT * math.hypot(site[0] - t.loop[1][0], site[1] - t.loop[1][1])
        if t.outward is not None:
            theta = math.atan2(site[1] - t.pad.y, site[0] - t.pad.x)
            cost += _OUTWARD_WEIGHT * abs(math.remainder(theta - t.outward, math.tau))
        if beyond > self.degraded:
            cost += _DEGRADED_PENALTY
        return cost

    def make_view(self, t: _Target) -> None:
        span = self.world.R + _TOUCH_MM + self.reach + 0.1
        p = t.pad
        t.view = self.world.view(p.x - p.hw - span, p.y - p.hh - span,
                                 p.x + p.hw + span, p.y + p.hh + span)

    def stub(self, t: _Target, site: Point, reasons: dict[str, int] | None = None) -> _Stub | None:
        assert t.view is not None
        limit = self.reach + self.world.R + _TOUCH_MM + 1e-6
        options = []
        for path in _octilinear_paths(t.pad.origin, site):
            beyond = _path_length(path) - _inside_length(path, t.pad)
            if beyond <= limit:
                options.append((beyond + _BEND_PENALTY * (len(path) - 2), beyond, path))
        if not options:
            if reasons is not None:
                reasons["out_of_reach"] = reasons.get("out_of_reach", 0) + 1
            return None
        last = None
        for _, beyond, path in sorted(options, key=lambda row: row[0]):
            last = t.view.stub_block(path, t.layer, t.half, (t.pad,))
            if last is None:
                return _Stub(path, beyond)
        if reasons is not None and last:
            reasons[last] = reasons.get(last, 0) + 1
        return None

    def _rings(self, p: _Pad) -> set[Point]:
        points: set[Point] = set()
        x, y = p.origin
        d = self.world.R + _TOUCH_MM + 0.005
        while d <= self.world.R + _TOUCH_MM + self.reach + 1e-9:
            ax, ay = round(p.hw + d, 4), round(p.hh + d, 4)
            n, m = int(ax / _GRID_MM), int(ay / _GRID_MM)
            for i in range(-n, n + 1):
                points.update({(x + i * _GRID_MM, y - ay), (x + i * _GRID_MM, y + ay)})
            for j in range(-m, m + 1):
                points.update({(x - ax, y + j * _GRID_MM), (x + ax, y + j * _GRID_MM)})
            t = min(ax, ay)
            for sx in (-1.0, 1.0):
                for sy in (-1.0, 1.0):
                    points.update({(x + sx * ax, y + sy * ay), (x + sx * t, y + sy * t)})
            d += _GRID_MM
        return {(round(x, 4), round(y, 4)) for x, y in points}

    def search(self, t: _Target) -> None:
        """Legal sites around one pad, cheapest first, spread apart; plus reusable own vias."""
        self.make_view(t)
        assert t.view is not None
        p = t.pad
        scored = sorted((self.pad_cost(t, site, _rect_distance(site[0], site[1], p.x, p.y, p.hw, p.hh)),
                         site) for site in self._rings(p))
        found: list[_Option] = []
        reasons: dict[str, int] = {}
        best = math.inf
        for lower, site in scored:
            if found and (lower > best + _SLACK_MM or len(found) >= _MAX_FOUND):
                break
            blocked = t.view.via_block(*site)
            if blocked:
                reasons[blocked] = reasons.get(blocked, 0) + 1
                continue
            stub = self.stub(t, site, reasons)
            if stub is None:
                continue
            option = _Option(site, stub, self.pad_cost(t, site, stub.beyond, stub.bends),
                             t.view.escape_cost(*site))
            found.append(option)
            best = min(best, option.total)
        options: list[_Option] = []
        for option in sorted(found, key=lambda o: o.total):
            if all(math.hypot(option.site[0] - o.site[0], option.site[1] - o.site[1]) >= _OPTION_SPREAD_MM
                   for o in options):
                options.append(option)
            if len(options) >= _MAX_OPTIONS:
                break
        if t.loop is None:  # a decoupling cap never reuses a via; it gets its own
            options.extend(self.reuse_options(t, [v for v in t.view.vias if v.net == self.world.code
                                                  and v.to_plane and not v.exclusive]))
        t.options = sorted(options, key=lambda o: o.total)
        t.reasons = reasons

    def reuse_options(self, t: _Target, vias: list[_Via]) -> list[_Option]:
        out = []
        for via in vias:
            stub = self.stub(t, (via.x, via.y))
            if stub is not None:
                out.append(_Option((via.x, via.y), stub,
                                   self.pad_cost(t, (via.x, via.y), stub.beyond, stub.bends),
                                   0.0, "planned" if via.planned else "existing"))
        return out


# --- clustering and assignment --------------------------------------------------------------


@dataclass
class _Demand:
    """One via shared by ``pads`` (stubbed to it); ``joins`` ride along pad-to-pad."""
    pads: list[_Target]
    options: list[tuple[float, Point, dict[str, _Stub], str | None]]
    joins: dict[str, tuple[_Target, _Stub]] = field(default_factory=dict)


def _join(planner: _Planner, a: _Target, b: _Target, cluster_mm: float) -> _Stub | None:
    """Direct pad-to-pad stub between two same-net pads, if clear and short."""
    half = min(a.half, b.half)
    for path in _octilinear_paths(a.pad.origin, b.pad.origin):
        beyond = _path_length(path) - _inside_length(path, a.pad) - _inside_length(path, b.pad)
        if beyond > cluster_mm:
            continue
        assert a.view is not None
        if a.view.stub_block(path, a.layer, half, (a.pad, b.pad)) is None:
            return _Stub(path, max(beyond, 0.0))
    return None


def _clusters(targets: list[_Target], cluster_mm: float) -> list[list[_Target]]:
    parent = list(range(len(targets)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(targets):
        for j in range(i + 1, len(targets)):
            b = targets[j]
            if a.layer != b.layer or a.loop is not None or b.loop is not None:
                continue  # decoupling pads never share or join
            gx = max(0.0, abs(a.pad.x - b.pad.x) - a.pad.hw - b.pad.hw)
            gy = max(0.0, abs(a.pad.y - b.pad.y) - a.pad.hh - b.pad.hh)
            if math.hypot(gx, gy) <= cluster_mm:
                parent[find(i)] = find(j)
    groups: dict[int, list[_Target]] = {}
    for i, target in enumerate(targets):
        groups.setdefault(find(i), []).append(target)
    return list(groups.values())


def _single(t: _Target) -> _Demand:
    return _Demand([t], [(o.total, o.site, {t.pad.alias: o.stub}, o.reuse) for o in t.options])


def _plan_cluster(planner: _Planner, members: list[_Target], cluster_mm: float) -> list[_Demand]:
    """Pick individual vias, one shared hub via, or an anchor via with pad-to-pad joins."""
    own = {t.pad.alias: (t.options[0].total if t.options else math.inf) for t in members}
    best_cost = sum(own.values())
    best: list[_Demand] = [_single(t) for t in members]
    joins = {(a.pad.alias, b.pad.alias): stub for a in members for b in members
             if a is not b and (stub := _join(planner, a, b, cluster_mm)) is not None}

    def degraded_join(stub: _Stub, anchor: _Target) -> float:
        anchor_beyond = anchor.options[0].stub.beyond if anchor.options else 0.0
        return stub.beyond + (_DEGRADED_PENALTY if stub.beyond + anchor_beyond > planner.degraded else 0.0)

    # Anchor plans: one pad keeps its own options; the others join it directly.
    for anchor in members:
        if not anchor.options:
            continue
        joined = {q.pad.alias: (q, joins[(q.pad.alias, anchor.pad.alias)]) for q in members
                  if q is not anchor and (q.pad.alias, anchor.pad.alias) in joins}
        if not joined:
            continue
        rest = [q for q in members if q is not anchor and q.pad.alias not in joined]
        cost = own[anchor.pad.alias] + sum(degraded_join(s, anchor) for _, s in joined.values()) + \
            sum(own[q.pad.alias] for q in rest)
        if cost < best_cost - 1e-9:
            demand = _single(anchor)
            demand.joins = joined
            best_cost, best = cost, [demand] + [_single(q) for q in rest]
    # Hub plans: one new (or reused) via reached by several pads' own stubs.
    sites = {o.site: o for t in members for o in t.options}
    hubs: list[tuple[float, Point, dict[str, _Stub], str | None, frozenset[str]]] = []
    for site, origin in sites.items():
        stubs: dict[str, _Stub] = {}
        costs = 0.0
        for t in members:
            stub = planner.stub(t, site)
            if stub is not None:
                stubs[t.pad.alias] = stub
                costs += planner.pad_cost(t, site, stub.beyond, stub.bends)
        if len(stubs) < 2:
            continue
        via_cost = 0.0 if origin.reuse else origin.site_cost + _VIA_COST_MM
        hubs.append((costs + via_cost, site, stubs, origin.reuse, frozenset(stubs)))
    for cost, site, stubs, reuse, connected in hubs:
        rest = [q for q in members if q.pad.alias not in connected]
        joined: dict[str, tuple[_Target, _Stub]] = {}
        extra = 0.0
        for q in rest:
            links = [(s.beyond, anchor, s) for anchor in members if anchor.pad.alias in connected
                     and (s := joins.get((q.pad.alias, anchor.pad.alias))) is not None]
            if links:
                _, anchor, s = min(links, key=lambda row: row[0])
                joined[q.pad.alias] = (q, s)
                extra += degraded_join(s, anchor)
            else:
                extra += own[q.pad.alias]
        total = cost + extra
        if total < best_cost - 1e-9:
            options = [(c, s, st, r) for c, s, st, r, conn in sorted(hubs, key=lambda h: h[0])
                       if conn == connected][:_MAX_OPTIONS]
            demand = _Demand([t for t in members if t.pad.alias in connected], options, joined)
            best_cost = total
            best = [demand] + [_single(q) for q in rest if q.pad.alias not in joined]
    return best


def plan_plane_fanout(board: Path, net_name: str, *, via_size_mm: float, via_drill_mm: float,
                      clearance_mm: float, min_hole_to_hole_mm: float,
                      min_hole_clearance_mm: float, edge_clearance_mm: float,
                      track_width_mm: float | None = None, max_reach_mm: float = 2.0,
                      pad_aliases: list[str] | None = None, cluster_mm: float = 1.5,
                      degraded_stub_mm: float = 1.0,
                      high_speed_keepout_nets: list[str] | None = None,
                      high_speed_keepout_mm: float | None = None,
                      high_speed_keepout_exempt_nets: list[str] | None = None,
                      seal_check: Callable[[list[list[dict[str, Any]]]], list[dict[str, Any]]] | None = None,
                      ) -> dict[str, Any]:
    """Plan a via (shared where it pays) and stub for each unserved SMD pad of ``net_name``.

    ``track_width_mm`` overrides the per-pad stub width ``min(pad minor, 0.5)``.  With
    ``high_speed_keepout_nets`` (names, codes or globs, resolved like the routers') a planned via keeps ``high_speed_keepout_mm`` (default 3x the
    widest track of those nets) from their copper, edge to edge -- unless ``net_name`` is in
    ``high_speed_keepout_exempt_nets`` (default ``["GND"]``): the reference net's vias are the
    pairs' return path, so the keepout does not apply to them.  Pads are keyed by object id and
    reported by their unique alias (``J1.obj1`` when a pad number repeats); ``pad_aliases``
    resolves through the same aliases and fails closed on an unknown or ambiguous one.
    Read-only.
    """
    graph = read_pcb_graph(board)
    objects = graph.get("objects", {})
    net_codes = {n.get("name"): int(n["code"]) for n in objects.get("nets", [])}
    codes = {int(n["code"]) for n in objects.get("nets", []) if n.get("name") == net_name}
    if len(codes) != 1:
        raise ValueError(f"net {net_name!r} is not a unique board net")
    code = codes.pop()
    roles = board_layer_roles(graph)
    plane_layers = {layer for layer, role in roles.items() if role in PLANE_ROLES}
    zones = objects.get("zones", []) or []
    if not plane_layers:
        # A board with no plane layer (a 2-layer board) carries its plane as pours on its signal
        # layers: a pad the same-side pour already reaches is served, any other gets a via down
        # to the other side's pour.
        plane_layers = {str(layer) for zone in zones if zone.get("net") == code
                        for layer in (zone.get("layers") or [zone.get("layer")]) if layer}
    poured = {layer for zone in zones if zone.get("net") == code
              for layer in (zone.get("layers") or [zone.get("layer")]) if layer in plane_layers}
    if not poured:
        return {"success": False, "status": "unsupported", "reason": "net_has_no_plane_zone",
                "net_name": net_name, "plane_layers": sorted(plane_layers)}
    copper = list((graph.get("board") or {}).get("copper_layers") or ["F.Cu", "B.Cu"])

    if high_speed_keepout_exempt_nets is None:
        pad_nets = {pad.get("net_name") for pad in objects.get("pads", []) or []}
        high_speed_keepout_exempt_nets = [n for n in ["GND"] if n in pad_nets]
    exempt_codes = {c for found in (resolve_net_references(graph, high_speed_keepout_exempt_nets)
                                    .values() if high_speed_keepout_exempt_nets else [])
                    for c in found}
    # Same resolver as the routers: names, net:<code>, codes and globs (/CSI_*); an unmatched
    # reference fails closed instead of silently dropping the keepout.
    hs_codes = {c for found in (resolve_net_references(graph, high_speed_keepout_nets).values()
                                if high_speed_keepout_nets else []) for c in found} - {code}
    code_names = {c: n for n, c in net_codes.items()}
    hs_names = sorted(code_names.get(c, str(c)) for c in hs_codes)
    hs_report = None
    hs_mm = 0.0
    if hs_names and code in exempt_codes:
        hs_report = {"nets": hs_names,
                     "applied": False, "reason": "fanout_net_is_exempt",
                     "exempt_nets": sorted(n for n, c in net_codes.items() if c in exempt_codes)}
        hs_codes = set()
    elif hs_names:
        widths = [float(t.get("width_mm", 0.0)) for t in (objects.get("tracks", []) or [])
                  + (objects.get("arcs", []) or []) if t.get("net") in hs_codes]
        hs_mm = float(high_speed_keepout_mm) if high_speed_keepout_mm is not None else \
            3.0 * (max(widths) if widths else 0.2)
        hs_report = {"nets": hs_names,
                     "distance_mm": round(hs_mm, 4),
                     "distance_source": "explicit" if high_speed_keepout_mm is not None
                     else "3x_widest_track", "applied": True}
    world = _World(graph, code, copper, poured, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm,
                   clearance_mm=clearance_mm, min_hole_to_hole_mm=min_hole_to_hole_mm,
                   min_hole_clearance_mm=min_hole_clearance_mm,
                   edge_clearance_mm=edge_clearance_mm, hs_codes=hs_codes, hs_mm=hs_mm,
                   local_regions=local_clearance_regions(board, graph))
    # Unique aliases: a repeated pad number (J1's pin 9 and its GND mount tab) is J1.obj<i>.
    registry = build_pcb_pad_alias_registry(graph)
    seen_alias: set[str] = set()
    for model in world.pads:
        alias = pad_alias_for_object_id(registry, model.object_id) or model.alias
        model.alias = model.object_id if alias in seen_alias else alias
        seen_alias.add(model.alias)
    planner = _Planner(world, max_reach_mm, degraded_stub_mm)
    served = _served_pads(graph, code, plane_layers, copper)
    wanted = {_resolve_wanted(graph, registry, alias) for alias in pad_aliases or []}
    zoned_nets = {int(z.get("net") or 0) for z in zones}
    names = {c: n for n, c in net_codes.items()}
    by_footprint: dict[str | None, list[_Pad]] = {}
    for model in world.pads:
        by_footprint.setdefault(model.footprint_id, []).append(model)
    footprints = {f["object_id"]: _point_xy(f["position"]) for f in objects.get("footprints", []) or []}

    def loop_target(model: _Pad) -> tuple[str, Point] | None:
        siblings = by_footprint.get(model.footprint_id) or []
        if len(siblings) != 2 or not _CAP_REF.match(model.alias):
            return None
        partner = next(p for p in siblings if p is not model)
        if partner.net in (0, code):
            return None
        name = names.get(partner.net, "")
        if partner.net not in zoned_nets and not is_rail_net_name(name):
            return None
        near = [(math.hypot(v.x - partner.x, v.y - partner.y), (v.x, v.y)) for v in world.vias
                if v.net == partner.net]
        near = [row for row in near if row[0] <= _PARTNER_VIA_REACH_MM]
        if near:
            return "partner_via", min(near)[1]
        pins = [(math.hypot(p.x - partner.x, p.y - partner.y), (p.x, p.y)) for p in world.pads
                if p.net == partner.net and len(by_footprint.get(p.footprint_id) or []) > 2]
        pins = [row for row in pins if row[0] <= _IC_PIN_REACH_MM]
        if pins:
            return "ic_pin", min(pins)[1]
        return "partner_pad", (partner.x, partner.y)

    rows: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    targets: list[_Target] = []
    for pad, model in zip(objects.get("pads", []) or [], world.pads):
        alias = model.alias
        if wanted and model.object_id not in wanted:
            continue
        if pad.get("net") != code:
            if wanted:
                order.append(alias)
                rows[alias] = {"pad": alias, "status": "skipped", "reason": "pad_not_on_net"}
            continue
        order.append(alias)
        layers = [layer for layer in pad.get("layers") or [] if layer in copper]
        if pad.get("pad_type") != "smd" or len(layers) != 1:
            rows[alias] = {"pad": alias, "status": "skipped", "reason": "not_single_layer_smd"}
            continue
        if pad["object_id"] in served:
            rows[alias] = {"pad": alias, "status": "already_served"}
            continue
        siblings = by_footprint.get(model.footprint_id) or []
        outward = None
        if len(siblings) > 2:
            fx, fy = footprints.get(model.footprint_id, (model.x, model.y))
            if (model.x, model.y) != (fx, fy):
                outward = math.atan2(model.y - fy, model.x - fx)
        width = float(track_width_mm) if track_width_mm is not None else min(model.minor, 0.5)
        targets.append(_Target(model, layers[0], round(width, 4), loop_target(model), outward))

    for target in targets:
        planner.search(target)
    demands: list[_Demand] = []
    for members in _clusters(targets, cluster_mm):
        demands.extend(_plan_cluster(planner, members, cluster_mm) if len(members) > 1
                       else [_single(members[0])])
    # Most constrained first: fewest options, then the most expensive best option.
    index = {alias: i for i, alias in enumerate(order)}
    demands.sort(key=lambda d: (len(d.options), -(d.options[0][0] if d.options else 0.0),
                                min(index[t.pad.alias] for t in d.pads)))

    spacing = 2.0 * world.dr + world.h2h
    base_rows, base_vias = dict(rows), list(world.vias)
    alias_of = {model.object_id: model.alias for model in world.pads}
    # (pad alias, via site) pairs the seal check refused, and the pads each one would seal.
    banned: set[tuple[str, Point]] = set()
    avoided: dict[str, set[str]] = {}
    for seal_round in range(_SEAL_ROUNDS + 1):
        rows = dict(base_rows)
        world.vias[:] = base_vias
        world.cache.clear()
        committed: list[_Via] = []
        via_users: dict[Point, list[str]] = {}
        operations: list[dict[str, Any]] = []
        # One group per commit: its operations, pads and via site, for the seal check.
        groups: list[dict[str, Any]] = []

        def commit(pads: list[_Target], site: Point, stubs: dict[str, _Stub], reuse: str | None,
                   joins: dict[str, tuple[_Target, _Stub]]) -> None:
            start = len(operations)
            if reuse is None:
                via = _Via(site[0], site[1], world.R, world.dr, code, frozenset(copper), True, True,
                           any(t.loop is not None for t in pads))
                committed.append(via)
                world.vias.append(via)
                world.cache.clear()
            users = via_users.setdefault(site, [])
            for t in pads:
                stub = stubs[t.pad.alias]
                _emit(operations, stub.path, t.width, t.layer, code)
                users.append(t.pad.alias)
                rows[t.pad.alias] = _row(t, site, stub, stub.beyond, reuse, degraded_stub_mm)
            for alias, (q, stub) in joins.items():
                anchor = min(pads, key=lambda t: math.hypot(t.pad.x - stub.path[-1][0],
                                                            t.pad.y - stub.path[-1][1]))
                _emit(operations, stub.path, min(q.width, anchor.width), q.layer, code)
                users.append(alias)
                beyond = stub.beyond + stubs[anchor.pad.alias].beyond
                row = _row(q, site, stub, beyond, reuse, degraded_stub_mm)
                row["joined_to"] = anchor.pad.alias
                rows[alias] = row
            if reuse is None:  # stubs first, then the via (the receipt's historical order)
                operations.append({"op": "add_via", "arguments": {
                    "at": list(site), "size_mm": via_size_mm, "drill_mm": via_drill_mm,
                    "layers": [copper[0], copper[-1]], "net": code, "via_type": "through",
                    "locked": True}})
            groups.append({"operations": operations[start:], "site": site,
                           "pads": [t.pad.alias for t in pads] + list(joins)})

        for demand in demands:
            choice = None
            for cost, site, stubs, reuse in demand.options:
                if any((t.pad.alias, site) in banned for t in demand.pads):
                    continue
                if reuse or all(math.hypot(site[0] - v.x, site[1] - v.y) >= spacing - 1e-9
                                for v in committed):
                    choice = (cost, site, stubs, reuse)
                    break
            # Sharing a via planned earlier in this run costs no new via.
            decoupling = any(t.loop is not None for t in demand.pads)
            for via in ([] if decoupling else [v for v in committed if not v.exclusive]):
                if any((t.pad.alias, (via.x, via.y)) in banned for t in demand.pads):
                    continue
                stubs = {}
                cost = 0.0
                for t in demand.pads:
                    stub = planner.stub(t, (via.x, via.y))
                    if stub is None:
                        break
                    stubs[t.pad.alias] = stub
                    cost += planner.pad_cost(t, (via.x, via.y), stub.beyond, stub.bends)
                else:
                    if choice is None or cost < choice[0] - 1e-9:
                        choice = (cost, (via.x, via.y), stubs, "planned")
            if choice is not None:
                commit(demand.pads, choice[1], choice[2], choice[3], demand.joins)
                continue
            # Every precomputed option collided with a planned via: search each pad again.
            for t in demand.pads + [q for q, _ in demand.joins.values()]:
                planner.search(t)
                kept = [o for o in t.options if (t.pad.alias, o.site) not in banned]
                if len(kept) < len(t.options):
                    t.reasons["seals_pad"] = len(t.options) - len(kept)
                t.options = kept
                if t.options:
                    o = t.options[0]
                    commit([t], o.site, {t.pad.alias: o.stub}, o.reuse, {})
                else:
                    rows[t.pad.alias] = _unserved(t)
        if seal_check is None or not groups:
            break
        sealing = seal_check([group["operations"] for group in groups])
        if not sealing:
            break
        for found in sealing:
            group = groups[int(found["group"])]
            for alias in group["pads"]:
                banned.add((alias, group["site"]))
                avoided.setdefault(alias, set()).add(alias_of.get(str(found["pad_id"]), str(found["pad_id"])))
        if seal_round == _SEAL_ROUNDS:
            # Still sealing after the reruns: drop those groups (and any sharing their via); their
            # pads stay unserved.
            sites = {groups[int(found["group"])]["site"] for found in sealing}
            dropped = {g for g, group in enumerate(groups) if group["site"] in sites}
            operations = [op for g, group in enumerate(groups) if g not in dropped
                          for op in group["operations"]]
            committed[:] = [v for v in committed if (v.x, v.y) not in sites]
            for g in dropped:
                for alias in groups[g]["pads"]:
                    rows[alias] = {"pad": alias, "status": "unserved", "reason": "seals_pad",
                                   "would_seal": sorted(avoided.get(alias, ()))}
            for site in sites:
                via_users.pop(site, None)

    for alias, sealed in avoided.items():
        if rows.get(alias, {}).get("status") != "unserved":
            rows.setdefault(alias, {"pad": alias})["seal_avoided"] = sorted(sealed)

    for t in targets:
        rows.setdefault(t.pad.alias, _unserved(t))
    for users in via_users.values():
        if len(users) > 1:
            for alias in users:
                rows[alias]["via_shared_with"] = sorted(u for u in users if u != alias)
    report = [rows[alias] for alias in order]
    counts: dict[str, int] = {}
    for row in report:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {"success": True, "status": "planned" if operations else "nothing_to_do",
            "net_name": net_name, "net": code, "plane_layers": sorted(poured),
            "operations": operations, "pads": report, "counts": counts,
            "vias_planned": len(committed),
            "stub_width_policy": "caller" if track_width_mm is not None else "min(pad_minor,0.5mm)",
            "degraded_stub_mm": degraded_stub_mm, "cluster_mm": cluster_mm,
            "high_speed_keepout": hs_report}


def _resolve_wanted(graph: dict[str, Any], registry: dict[str, Any], alias: str) -> str:
    """Resolve one requested pad; an ambiguous ``ref.number`` names its unique aliases."""
    try:
        return resolve_pad_ref(graph, alias)
    except PadAliasError as exc:
        if exc.error_code != "ambiguous_pad":
            raise
        choices = []
        for oid in registry["by_pad_alias"].get(str(alias).strip(), []):
            at = (registry["by_object_id"].get(oid) or {}).get("position") or {}
            choices.append(f"{pad_alias_for_object_id(registry, oid)} @({at.get('x_mm')},{at.get('y_mm')})")
        choices.sort()
        raise PadAliasError("ambiguous_pad", f"{alias} matches {len(choices)} pads; "
                            f"name one by its unique alias: {', '.join(choices)}") from None


def _emit(operations: list[dict[str, Any]], path: list[Point], width: float, layer: str,
          code: int) -> None:
    for a, b in zip(path, path[1:]):
        if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-6:
            operations.append({"op": "add_track", "arguments": {
                "start": list(a), "end": list(b), "width_mm": width, "layer": layer,
                "net": code, "locked": True}})


def _row(t: _Target, site: Point, stub: _Stub, beyond: float, reuse: str | None,
         degraded_stub_mm: float) -> dict[str, Any]:
    row: dict[str, Any] = {
        "pad": t.pad.alias, "status": "degraded" if beyond > degraded_stub_mm + 1e-9 else "planned",
        "via_at": list(site), "stub_mm": round(_path_length(stub.path), 3),
        "stub_beyond_pad_mm": round(beyond, 3), "stub_width_mm": t.width,
        "stub_segments": len(stub.path) - 1}
    if reuse:
        row["via_reused"] = reuse
    if t.loop is not None:
        row["loop_target"] = {"kind": t.loop[0], "at": [round(t.loop[1][0], 4), round(t.loop[1][1], 4)]}
    return row


def _unserved(t: _Target) -> dict[str, Any]:
    reasons = dict(sorted(t.reasons.items(), key=lambda kv: -kv[1]))
    # A stub_* / out_of_reach count means some via site was legal but no stub reached it.
    reached_site = any(k.startswith("stub_") or k == "out_of_reach" for k in reasons)
    reason = "stub_path_blocked" if reached_site else "no_legal_via_site_within_reach"
    return {"pad": t.pad.alias, "status": "unserved", "reason": reason, "blocked_by": reasons}
