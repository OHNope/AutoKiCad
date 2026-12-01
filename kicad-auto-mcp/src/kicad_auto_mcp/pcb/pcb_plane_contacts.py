"""Electrical contacts between a plane net's stored copper, pads, via spans and filled zones."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from ..core.geometry import DisjointSet, pad_world_half_extents, point_segment_distance, polygon_twice_area
from .pcb_layer_roles import occupied_copper_layers
from .pcb_postfill import FilledPolygonIndex, filled_polygon_contacts
from .pcb_stitching_vias import _arc_segments, _point_xy

Point = tuple[float, float]
TOUCH_MM = 0.01           # gap beyond the via-in-pad invariant's (pad AABB + via radius) box


@dataclass
class FanoutPad:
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

    def touches(self, point: Point) -> bool:
        return abs(point[0] - self.x) <= self.hw + TOUCH_MM and abs(point[1] - self.y) <= self.hh + TOUCH_MM


def fanout_pad(pad: dict[str, Any], copper: frozenset[str]) -> FanoutPad:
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
    return FanoutPad(f"{pad.get('reference')}.{pad.get('number')}", str(pad.get("object_id")),
                pad.get("footprint_id"), int(pad.get("net") or 0), x, y, hw, hh, layers, drill_r,
                min(float(size.get("x_mm", 0.0)), float(size.get("y_mm", 0.0))))


@dataclass
class PlaneContacts:
    objects: set[str]
    landing_regions: list[FilledPolygonIndex]

    def reaches_pour(self, site: Point, radius: float) -> bool:
        return any(index.touches_capsule(site, site, radius) for index in self.landing_regions)


def plane_contacts(graph: dict[str, Any], code: int, plane_layers: set[str],
                   copper: list[str], models: list[FanoutPad]) -> PlaneContacts:
    """Pads and vias tied to a reference pour on electrically touching layers.

    Tracks, arcs, vias and persisted zone fill are unioned where they touch; a pad is served
    when its component touches reference fill, or spans the reference layer before the first
    fill.  Nothing else counts: a same-footprint same-net pad (a bridge
    group) is an owed connection, not copper, so its via does not serve its siblings.
    """
    objects = graph.get("objects", {})
    tracks = [t for t in objects.get("tracks", []) or [] if t.get("net") == code]
    arcs = [a for a in objects.get("arcs", []) or [] if a.get("net") == code]
    vias = [v for v in objects.get("vias", []) or [] if v.get("net") == code]
    # Union-find over pads, tracks, arcs, vias and fill joined at coincident endpoints or in a pad.
    groups: DisjointSet[str] = DisjointSet()
    find, union = groups.find, groups.union

    pad_models = {pad.object_id: pad for pad in models if pad.net == code}
    pads = [pad for pad in objects["pads"] if pad["object_id"] in pad_models]
    spans = {v["object_id"]: occupied_copper_layers(v, copper) for v in vias}
    nodes = [(t["object_id"], {t["layer"]}, [_point_xy(t["start"]), _point_xy(t["end"])])
             for t in tracks + arcs]
    nodes.extend((v["object_id"], spans[v["object_id"]], [_point_xy(v["position"])]) for v in vias)
    for index, (key, layers, points) in enumerate(nodes):
        for pad in pad_models.values():
            if layers & pad.layers and any(pad.touches(point) for point in points):
                union(key, pad.object_id)
        for prior in range(index):
            other, other_layers, other_points = nodes[prior]
            if layers & other_layers and any(math.dist(a, b) <= TOUCH_MM
                                             for a in points for b in other_points):
                union(key, other)
    for via in vias:
        radius = float(via.get("size_mm", 0.0)) / 2.0
        vx, vy = _point_xy(via["position"])
        for track in tracks:
            a, b = _point_xy(track["start"]), _point_xy(track["end"])
            if track["layer"] in spans[via["object_id"]] and point_segment_distance((vx, vy), a, b) <= radius:
                union(via["object_id"], track["object_id"])
    # Use the same filled-polygon contact rules as the zone-fragment evaluator. Arcs
    # follow the board's curved stroke, so their chord cannot create a phantom contact.
    strokes = tracks + [{**arc, "start": {"x_mm": a[0], "y_mm": a[1]},
                         "end": {"x_mm": b[0], "y_mm": b[1]}}
                        for arc in arcs for a, b in _arc_segments(arc)]
    by_kind = {"pads": pads, "vias": vias, "tracks": strokes}
    reference: dict[str, FilledPolygonIndex] = {}
    outlines: list[FilledPolygonIndex] = []
    fills: list[tuple[str, str, FilledPolygonIndex]] = []
    for zone in objects.get("zones", []):
        if zone.get("net") != code:
            continue
        target = not zone.get("teardrop_type") and bool(occupied_copper_layers(zone, copper) & plane_layers)
        if target and zone.get("outline"):
            outlines.append(FilledPolygonIndex([_point_xy(p) for p in zone["outline"]]))
        for index, filled in enumerate(zone.get("filled_polygons") or []):
            layer = filled.get("layer") or zone.get("layer")
            points = [_point_xy(p) for p in filled.get("outline") or []]
            if layer not in copper or len(points) < 3:
                continue
            key = f"{zone['object_id']}#fill{index}"
            polygon = FilledPolygonIndex(points)
            contacts = filled_polygon_contacts(polygon, layer, pads, vias, strokes, copper)
            for kind, positions in contacts.items():
                for position in positions:
                    union(key, by_kind[kind][position]["object_id"])
            for other, other_layer, shape in fills:
                if layer == other_layer and any(shape.touches_capsule(a, b, 0.0) for a, b in polygon.edges):
                    union(key, other)
            fills.append((key, layer, polygon))
            if target and layer in plane_layers:
                reference[key] = polygon

    if reference:
        areas: dict[str, float] = defaultdict(float)
        for key, polygon in reference.items():
            areas[find(key)] += abs(polygon_twice_area(polygon.points))
        body = max(areas, key=areas.get)
        roots = {body}
        landing = [poly for key, poly in reference.items() if find(key) == body]
    else:
        # Before KiCad's first fill, test the nominal zone extent at the annulus.
        landing = outlines
        roots = set()
        for via in vias:
            site = _point_xy(via["position"])
            if spans[via["object_id"]] & plane_layers and any(
                    poly.touches_capsule(site, site, via["size_mm"] / 2) for poly in outlines):
                roots.add(find(via["object_id"]))
    return PlaneContacts({key for key in (*pad_models, *spans) if find(key) in roots}, landing)
