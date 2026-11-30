from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..core.hash_utils import file_sha256
from .pcb_board import read_pcb_graph
from ..core.geometry import (DisjointSet, Point, pad_contains_point, pad_copper_outlines,
                             pad_outline_distance, pad_outline_point, pad_world_bbox,
                             point_in_polygon,
                             point_polygon_distance, point_segment_distance, polygon_points,
                             polygon_twice_area, segment_distance)
from .pcb_layer_roles import board_stackup, occupied_copper_layers
from .pcb_reference_plane import (ReferenceCopper, is_signal_net, own_antipads,
                                  reference_samples)
from .pcb_pad_aliases import (build_pcb_object_alias_registry, build_pcb_pad_alias_registry,
                              pad_alias_for_object_id)
from .pcb_zones import pour_zones


def _area(polygon: list[Point]) -> float:
    return abs(polygon_twice_area(polygon)) / 2


def _centroid(polygon: list[Point]) -> Point:
    """Area-weighted centroid of a closed ring (the first vertex is not repeated).

    A degenerate polygon (all vertices collinear, or too few) falls back to the
    arithmetic mean of its vertices so the field is always a point inside the
    polygon's own bounds -- callers use it to aim a stitching via, so returning
    ``None`` here would just push the fallback logic into every consumer.
    """
    if len(polygon) < 3:
        xs = [point[0] for point in polygon]
        ys = [point[1] for point in polygon]
        return (sum(xs) / len(xs), sum(ys) / len(ys)) if polygon else (0.0, 0.0)
    area2 = 0.0
    cx = 0.0
    cy = 0.0
    for first, second in zip(polygon, polygon[1:] + polygon[:1]):
        cross = first[0] * second[1] - second[0] * first[1]
        area2 += cross
        cx += (first[0] + second[0]) * cross
        cy += (first[1] + second[1]) * cross
    if abs(area2) < 1e-12:
        xs = [point[0] for point in polygon]
        ys = [point[1] for point in polygon]
        return (sum(xs) / len(xs), sum(ys) / len(ys))
    factor = 1.0 / (3.0 * area2)
    return (cx * factor, cy * factor)


def _bounds(polygon: list[Point]) -> dict[str, float]:
    xs = [point[0] for point in polygon]
    ys = [point[1] for point in polygon]
    return {"min_x_mm": min(xs), "min_y_mm": min(ys),
            "max_x_mm": max(xs), "max_y_mm": max(ys)}


#: Bounding the inline outline keeps the receipt cheap while still letting a
#: caller see the pocket's shape well enough to aim a via; the full vertex list
#: stays in the board file and the graph.
MAX_OUTLINE_POINTS = 32


def _downsample_outline(points: list[Point],
                        max_points: int = MAX_OUTLINE_POINTS) -> list[Point]:
    """Evenly stride a closed ring down to ``max_points`` vertices.

    The first vertex is always kept; the ring is not re-closed (``points`` never
    repeats its first point).  Polygons at or under the cap are returned verbatim.
    """
    if len(points) <= max_points:
        return points
    step = len(points) / max_points
    return [points[int(index * step)] for index in range(max_points)]


#: Contact tolerance for "copper touches the pour": thermal spokes and via flashes
#: meet the item at its boundary, so an exact test would miss them on rounding alone.
CONTACT_TOLERANCE_MM = 0.005


class FilledPolygonIndex:
    """One filled polygon with a y-band edge index for cheap contact queries.

    KiCad stores a filled polygon fractured into one ring (holes are keyholed in), so
    the plain even-odd test and edge distances are exact for it.  Contact means the
    item's copper reaches the polygon's copper: a pad rectangle, a via disc or a track
    capsule within :data:`CONTACT_TOLERANCE_MM` of the ring or inside it.
    """

    BAND_MM = 0.5

    def __init__(self, points: list[Point]) -> None:
        self.points = points
        self.bounds = _bounds(points) if points else {
            "min_x_mm": 0.0, "min_y_mm": 0.0, "max_x_mm": 0.0, "max_y_mm": 0.0}
        self.edges = list(zip(points, points[1:] + points[:1]))
        self._bands: dict[int, list[int]] = {}
        for index, (first, second) in enumerate(self.edges):
            low, high = sorted((first[1], second[1]))
            for band in range(self._band(low), self._band(high) + 1):
                self._bands.setdefault(band, []).append(index)

    def _band(self, y: float) -> int:
        return math.floor(y / self.BAND_MM)

    def _edges_near(self, min_x: float, min_y: float, max_x: float, max_y: float):
        seen: set[int] = set()
        for band in range(self._band(min_y), self._band(max_y) + 1):
            for index in self._bands.get(band, ()):
                if index in seen:
                    continue
                seen.add(index)
                first, second = self.edges[index]
                if max(first[0], second[0]) < min_x or min(first[0], second[0]) > max_x:
                    continue
                if max(first[1], second[1]) < min_y or min(first[1], second[1]) > max_y:
                    continue
                yield first, second

    def _outside_bounds(self, min_x: float, min_y: float, max_x: float, max_y: float) -> bool:
        bounds = self.bounds
        return (max_x < bounds["min_x_mm"] or min_x > bounds["max_x_mm"]
                or max_y < bounds["min_y_mm"] or min_y > bounds["max_y_mm"])

    def contains(self, point: Point) -> bool:
        x, y = point
        if self._outside_bounds(x, y, x, y):
            return False
        inside = False
        for index in self._bands.get(self._band(y), ()):
            first, second = self.edges[index]
            if (first[1] > y) != (second[1] > y):
                crossing = ((second[0] - first[0]) * (y - first[1]) /
                            (second[1] - first[1]) + first[0])
                if x < crossing:
                    inside = not inside
        return inside

    def touches_capsule(self, start: Point, end: Point, radius: float) -> bool:
        """True when the segment swept by ``radius`` reaches the polygon's copper."""
        reach = radius + CONTACT_TOLERANCE_MM
        min_x, max_x = min(start[0], end[0]) - reach, max(start[0], end[0]) + reach
        min_y, max_y = min(start[1], end[1]) - reach, max(start[1], end[1]) + reach
        if self._outside_bounds(min_x, min_y, max_x, max_y):
            return False
        if self.contains(start) or self.contains(end):
            return True
        return any(segment_distance(start, end, first, second) <= reach
                   for first, second in self._edges_near(min_x, min_y, max_x, max_y))

    def touches_pad(self, pad: dict[str, Any]) -> bool:
        """True when the pad's copper (its exact outlines) reaches the polygon's copper."""
        min_x, min_y, max_x, max_y = pad_world_bbox(pad, CONTACT_TOLERANCE_MM)
        if self._outside_bounds(min_x, min_y, max_x, max_y):
            return False
        outlines = pad_copper_outlines(pad)
        if any(self.contains(pad_outline_point(outline)) for outline in outlines):
            return True
        return any(pad_outline_distance(outline, (first, second)) <= CONTACT_TOLERANCE_MM
                   for outline in outlines
                   for first, second in self._edges_near(min_x, min_y, max_x, max_y))



def filled_polygon_contacts(index: FilledPolygonIndex, layer: str,
                            pads: list[dict[str, Any]], vias: list[dict[str, Any]],
                            tracks: list[dict[str, Any]], copper: list[str]
                            ) -> dict[str, list[int]]:
    """Indices of same-net pads, vias and tracks whose copper touches one filled polygon.

    The caller passes items of the polygon's own net.  A pad counts on any copper layer
    it spans, a via on any layer of its span (through vias span every copper layer),
    and a track only on its own layer.
    """
    contacts: dict[str, list[int]] = {"pads": [], "vias": [], "tracks": []}
    for position, pad in enumerate(pads):
        if pad.get("pad_type") == "np_thru_hole":
            continue
        if layer in occupied_copper_layers(pad, copper) and index.touches_pad(pad):
            contacts["pads"].append(position)
    for position, via in enumerate(vias):
        if layer not in occupied_copper_layers(via, copper):
            continue
        centre = (float(via["position"]["x_mm"]), float(via["position"]["y_mm"]))
        radius = float(via.get("size_mm", 0.0) or 0.0) / 2
        if index.touches_capsule(centre, centre, radius):
            contacts["vias"].append(position)
    for position, track in enumerate(tracks):
        if str(track.get("layer", "")) != layer:
            continue
        start = (float(track["start"]["x_mm"]), float(track["start"]["y_mm"]))
        end = (float(track["end"]["x_mm"]), float(track["end"]["y_mm"]))
        if index.touches_capsule(start, end, float(track.get("width_mm", 0.0) or 0.0) / 2):
            contacts["tracks"].append(position)
    return contacts



#: Bound on the pads named per fragment; a fragment carrying more is reported with a count.
_FRAGMENT_PAD_LIMIT = 8


def _xy(point: Any) -> Point:
    return (float(point["x_mm"]), float(point["y_mm"]))


def locate_zone_fragments(graph: dict[str, Any], zone_uuid: str) -> dict[str, Any]:
    """Which filled polygons of one zone are cut off from the rest of its net's copper.

    The locator behind KiCad's zone-fragment open, which cites the zone twice at its anchor
    and so names no island.  Same-net pads, vias, tracks and every same-net fill are unioned
    where their copper touches (fills by :func:`filled_polygon_contacts`, tracks at endpoints,
    vias by their pad/disc); the component holding most of the zone's fill area is the body
    of the pour and every other component holding one of its fills is a fragment, reported
    with its fills, the pads it carries and its via count.  ``located: false`` means this
    model sees the zone's fill as one piece (or has no fill to read) where KiCad did not.
    The zone is named by its board alias (``zone:GND:F.Cu:1``).
    """
    objects = graph.get("objects") or {}
    copper = [str(name) for name in (graph.get("board") or {}).get("copper_layers") or ["F.Cu", "B.Cu"]]
    zone = next((z for z in objects.get("zones") or []
                 if isinstance(z, dict) and str(z.get("kicad_uuid")) == str(zone_uuid)), None)
    if zone is None:
        return {"located": False, "reason": "zone_not_on_board"}
    net = int(zone.get("net") or 0)
    alias = build_pcb_object_alias_registry(graph)["by_object_id"].get(str(zone.get("object_id")))
    result: dict[str, Any] = {"zone": alias, "net_name": zone.get("net_name")}
    pads = [p for p in objects.get("pads") or [] if int(p.get("net") or 0) == net]
    vias = [v for v in objects.get("vias") or [] if int(v.get("net") or 0) == net]
    tracks = [t for t in (objects.get("tracks") or []) + (objects.get("arcs") or [])
              if int(t.get("net") or 0) == net]
    fills: list[tuple[str, str, list[Point], FilledPolygonIndex]] = []
    for other in objects.get("zones") or []:
        if not isinstance(other, dict) or int(other.get("net") or 0) != net:
            continue
        for index, filled in enumerate(other.get("filled_polygons") or []):
            outline = [_xy(point) for point in filled.get("outline") or []]
            if len(outline) >= 3:
                fills.append((f"{other.get('kicad_uuid') or other['object_id']}#{index}",
                              str(filled.get("layer") or other.get("layer") or ""),
                              outline, FilledPolygonIndex(outline)))
    own = [fill for fill in fills if fill[0].rsplit("#", 1)[0] == str(zone_uuid)]
    if not own:
        return {**result, "located": False, "reason": "zone_has_no_fill"}

    groups: DisjointSet[str] = DisjointSet()
    for key, layer, _outline, index in fills:
        groups.find(key)
        contacts = filled_polygon_contacts(index, layer, pads, vias, tracks, copper)
        for kind, positions in contacts.items():
            for position in positions:
                groups.union(key, f"{kind}:{position}")
    for (key, layer, outline, _), (other, other_layer, _, index) in (
            (a, b) for i, a in enumerate(fills) for b in fills[i + 1:]):
        if layer == other_layer and any(index.touches_capsule(point, point, 0.0)
                                        for point in outline):
            groups.union(key, other)
    ends = [(position, layer, end, float(track.get("width_mm") or 0.0) / 2)
            for position, track in enumerate(tracks)
            for layer in [str(track.get("layer") or "")]
            for end in (_xy(track["start"]), _xy(track["end"]))]
    for position, layer, end, half in ends:
        for pad_position, pad in enumerate(pads):
            if layer in occupied_copper_layers(pad, copper) and \
                    pad_contains_point(pad, end, CONTACT_TOLERANCE_MM):
                groups.union(f"tracks:{position}", f"pads:{pad_position}")
        for via_position, via in enumerate(vias):
            reach = float(via.get("size_mm") or 0.0) / 2 + CONTACT_TOLERANCE_MM
            if layer in occupied_copper_layers(via, copper) and \
                    math.dist(end, _xy(via["position"])) <= reach:
                groups.union(f"tracks:{position}", f"vias:{via_position}")
        for other, track in enumerate(tracks):
            if other != position and str(track.get("layer") or "") == layer and point_segment_distance(
                    end, _xy(track["start"]), _xy(track["end"])) <= \
                    float(track.get("width_mm") or 0.0) / 2 + CONTACT_TOLERANCE_MM:
                groups.union(f"tracks:{position}", f"tracks:{other}")
    for via_position, via in enumerate(vias):
        centre = _xy(via["position"])
        for pad_position, pad in enumerate(pads):
            if occupied_copper_layers(via, copper) & occupied_copper_layers(pad, copper) and \
                    pad_contains_point(pad, centre):
                groups.union(f"vias:{via_position}", f"pads:{pad_position}")

    by_root: dict[str, list[tuple[str, str, list[Point], FilledPolygonIndex]]] = {}
    for fill in own:
        by_root.setdefault(groups.find(fill[0]), []).append(fill)
    if len(by_root) < 2:
        return {**result, "located": False, "reason": "zone_fill_is_one_cluster"}
    body = max(by_root, key=lambda root: sum(_area(fill[2]) for fill in by_root[root]))
    registry = build_pcb_pad_alias_registry(graph)
    fragments = []
    for root, members in by_root.items():
        if root == body:
            continue
        aliases = sorted(
            pad_alias_for_object_id(registry, str(pad.get("object_id")))
            or f"{pad.get('reference')}.{pad.get('number')}"
            for position, pad in enumerate(pads) if groups.find(f"pads:{position}") == root)
        fragment: dict[str, Any] = {
            "fills": [{"layer": layer, "area_mm2": round(_area(outline), 3),
                       "bounds_mm": [round(value, 3) for value in _bounds(outline).values()]}
                      for _key, layer, outline, _index in members],
            "pads": aliases[:_FRAGMENT_PAD_LIMIT],
            "via_count": sum(1 for position in range(len(vias))
                             if groups.find(f"vias:{position}") == root),
        }
        if len(aliases) > _FRAGMENT_PAD_LIMIT:
            fragment["pad_count"] = len(aliases)
        fragments.append(fragment)
    fragments.sort(key=lambda item: -sum(fill["area_mm2"] for fill in item["fills"]))
    return {**result, "located": True, "fragments": fragments}


#: KiCad flattens fill arcs into chords within ARC_HIGH_DEF (0.005 mm) of the true curve, so
#: copper filled at exactly ``min_thickness`` can measure up to this much thinner.
NECK_TOLERANCE_MM = 0.005
#: Spacing of the boundary sample points the thickness rays start from.
NECK_SAMPLE_STEP_MM = 0.1
_NECK_CELL_MM = 0.25
#: How squarely a ray must meet the far wall to measure a passage.  Polygonised clearance arcs
#: put the true shortest line up to half a chord's turn (about 13 degrees) off any one ray.
NECK_FACING_DEG = 20.0
_NECK_FAN_STEP_RAD = math.radians(5.0)
#: Fill outlines carry nanometre rounding: vertices this close are one vertex, and edges this
#: close running opposite ways are the two walks of one fracture bridge.
_NECK_MERGE_MM = 1e-4


def _neck_cell(value: float) -> int:
    return math.floor(value / _NECK_CELL_MM)


def _edge_cells(edges: list[tuple[Point, Point]]) -> dict[tuple[int, int], list[int]]:
    cells: dict[tuple[int, int], list[int]] = {}
    for index, (first, second) in enumerate(edges):
        for cell_x in range(_neck_cell(min(first[0], second[0])), _neck_cell(max(first[0], second[0])) + 1):
            for cell_y in range(_neck_cell(min(first[1], second[1])), _neck_cell(max(first[1], second[1])) + 1):
                cells.setdefault((cell_x, cell_y), []).append(index)
    return cells


def _copper_boundary(polygon: list[Point]) -> list[tuple[Point, Point]]:
    """The ring's edges without rounding back-steps or KiCad's zero-width fracture bridges.

    KiCad saves a filled polygon as one keyholed ring: every hole joins the outline through a
    bridge the ring walks once in each direction, the two walks a few nanometres apart.  A
    bridge has copper on both sides, so it is not boundary -- measured as boundary it cuts every
    cross-section that crosses it in two.
    """
    ring: list[Point] = []
    for point in polygon:
        if not ring or math.dist(point, ring[-1]) > _NECK_MERGE_MM:
            ring.append(point)
    while len(ring) > 1 and math.dist(ring[0], ring[-1]) <= _NECK_MERGE_MM:
        ring.pop()
    edges = list(zip(ring, ring[1:] + ring[:1]))
    cells = _edge_cells(edges)
    boundary = []
    for index, (first, second) in enumerate(edges):
        length = math.dist(first, second)
        middle = ((first[0] + second[0]) / 2, (first[1] + second[1]) / 2)
        bridge = False
        for cell_x in range(_neck_cell(middle[0] - _NECK_MERGE_MM), _neck_cell(middle[0] + _NECK_MERGE_MM) + 1):
            for cell_y in range(_neck_cell(middle[1] - _NECK_MERGE_MM), _neck_cell(middle[1] + _NECK_MERGE_MM) + 1):
                for other in cells.get((cell_x, cell_y), ()):
                    start, end = edges[other]
                    other_length = math.dist(start, end)
                    if other == index or not length or not other_length:
                        continue
                    alignment = (((second[0] - first[0]) * (end[0] - start[0])
                                  + (second[1] - first[1]) * (end[1] - start[1]))
                                 / (length * other_length))
                    if alignment < -0.999 and segment_distance(middle, middle, start, end) <= _NECK_MERGE_MM:
                        bridge = True
                        break
                if bridge:
                    break
            if bridge:
                break
        if not bridge:
            boundary.append((first, second))
    return boundary


def _ray_hit(origin: Point, direction: Point, first: Point, second: Point,
             side: float) -> tuple[float, float] | None:
    """Where the ray leaves the copper through this edge: ``(distance, facing)``, else ``None``.

    ``facing`` is the cosine between the ray and the edge's outward normal -- 1 when the ray
    meets the wall head-on.  An edge the ray would cross into copper is not a hit: only a ray
    started off the copper (a rounding spur) meets one.
    """
    edge_x, edge_y = second[0] - first[0], second[1] - first[1]
    denominator = direction[0] * edge_y - direction[1] * edge_x
    if denominator * side <= 1e-12:
        return None
    offset_x, offset_y = first[0] - origin[0], first[1] - origin[1]
    distance = (offset_x * edge_y - offset_y * edge_x) / denominator
    along = (offset_x * direction[1] - offset_y * direction[0]) / denominator
    if distance <= 1e-9 or not -1e-9 <= along <= 1 + 1e-9:
        return None
    return distance, denominator * side / math.hypot(edge_x, edge_y)


def _first_boundary_hit(origin: Point, direction: Point, edges: list[tuple[Point, Point]],
                        cells: dict[tuple[int, int], list[int]], own: set[int],
                        limit: float, side: float) -> tuple[float, float] | None:
    """``(distance, facing)`` of the first boundary the ray leaves through, ``None`` beyond ``limit``.

    The ray is walked one cell at a time; a hit no farther than the walked length is final,
    because every edge the ray meets before that point sits in a cell already visited.  A ray
    through a vertex keeps the better-facing of its two edges.
    """
    best: tuple[float, float] | None = None
    seen = set(own)
    travelled = 0.0
    while travelled < limit:
        reached = min(limit, travelled + _NECK_CELL_MM)
        start = (origin[0] + direction[0] * travelled, origin[1] + direction[1] * travelled)
        end = (origin[0] + direction[0] * reached, origin[1] + direction[1] * reached)
        for cell_x in range(_neck_cell(min(start[0], end[0])), _neck_cell(max(start[0], end[0])) + 1):
            for cell_y in range(_neck_cell(min(start[1], end[1])), _neck_cell(max(start[1], end[1])) + 1):
                for index in cells.get((cell_x, cell_y), ()):
                    if index in seen:
                        continue
                    seen.add(index)
                    hit = _ray_hit(origin, direction, *edges[index], side)
                    if hit is None:
                        continue
                    if best is None or hit[0] < best[0] - 1e-7:
                        best = hit
                    elif hit[0] <= best[0] + 1e-7 and hit[1] > best[1]:
                        best = (min(best[0], hit[0]), hit[1])
        if best is not None and best[0] <= reached:
            return best
        travelled = reached
    return None


def _thickness_rays(edges: list[tuple[Point, Point]], side: float):
    """``(origin, unit direction, own edge indices)`` for every thickness ray.

    Rays leave every :data:`NECK_SAMPLE_STEP_MM` along each edge on its inward normal, and fan
    out from every reflex vertex (a hole corner) between its two edge normals, so a sharp hole
    corner facing a wall is measured along the true shortest line.
    """
    normals = []
    for index, (first, second) in enumerate(edges):
        delta_x, delta_y = second[0] - first[0], second[1] - first[1]
        length = math.hypot(delta_x, delta_y)
        normal = (-delta_y / length * side, delta_x / length * side)
        normals.append(normal)
        count = max(1, math.ceil(length / NECK_SAMPLE_STEP_MM))
        for sample in range(count):
            fraction = (sample + 0.5) / count
            yield (first[0] + delta_x * fraction, first[1] + delta_y * fraction), normal, {index}
    # Pair each edge with the one leaving its end point.  Removing a bridge splits the ring at
    # the hole vertex it was attached to, so list order alone would skip exactly that corner.
    starts: dict[tuple[int, int], list[int]] = {}
    for index, (first, _second) in enumerate(edges):
        starts.setdefault((math.floor(first[0] / _NECK_MERGE_MM),
                           math.floor(first[1] / _NECK_MERGE_MM)), []).append(index)
    for previous, before in enumerate(edges):
        key_x = math.floor(before[1][0] / _NECK_MERGE_MM)
        key_y = math.floor(before[1][1] / _NECK_MERGE_MM)
        following = [index for cell_x in (key_x - 1, key_x, key_x + 1)
                     for cell_y in (key_y - 1, key_y, key_y + 1)
                     for index in starts.get((cell_x, cell_y), ())
                     if index != previous and math.dist(edges[index][0], before[1]) <= _NECK_MERGE_MM]
        if len(following) != 1:
            continue  # several holes meet here: no single corner to fan
        index = following[0]
        first, second = edges[index]
        incoming = (before[1][0] - before[0][0], before[1][1] - before[0][1])
        outgoing = (second[0] - first[0], second[1] - first[1])
        turn = math.atan2(incoming[0] * outgoing[1] - incoming[1] * outgoing[0],
                          incoming[0] * outgoing[0] + incoming[1] * outgoing[1])
        if turn * side >= 0:
            continue  # convex for the copper: its normals converge, nothing to fan
        start_angle = math.atan2(normals[previous][1], normals[previous][0])
        steps = math.ceil(abs(turn) / _NECK_FAN_STEP_RAD)
        for step in range(1, steps):
            angle = start_angle + turn * step / steps
            yield first, (math.cos(angle), math.sin(angle)), {previous, index}


def _estimated_neck(polygon: list[Point]) -> tuple[float, Point] | None:
    """Narrowest copper passage of one filled polygon, and its midpoint.

    A passage is narrowest where the two walls face each other across the copper: the
    shortest line between them leaves one wall and meets the other head-on.  Rays run from the
    copper boundary into the copper (:func:`_thickness_rays`); a ray counts when the wall it
    leaves through faces it within :data:`NECK_FACING_DEG`, and the shortest such ray is the
    estimate.  A strip of width w measures w, two holes a gap g apart measure g, and so does a
    sharp hole corner g from a wall.  That last pinch can sit below the zone's
    ``min_thickness``: KiCad enforces it as an opening width, and a disc rolls past a corner
    pinch from both sides.  A wedge tip -- the cusp where two clearance circles meet -- is a
    dead end, not a passage: its rays meet the far wall obliquely and do not count, nor do
    rays from nanometre rounding spurs.  Axis scanlines were no substitute: a chord grazing a
    tip is arbitrarily short, and one crossing a fracture bridge is cut in two.
    """
    edges = _copper_boundary(polygon)
    if len(edges) < 3:
        return None
    # A keyholed ring keeps its copper on one side throughout: the left for a positive area.
    side = 1.0 if polygon_twice_area(polygon) > 0 else -1.0
    cells = _edge_cells(edges)
    bounds = _bounds(polygon)
    reach = math.hypot(bounds["max_x_mm"] - bounds["min_x_mm"], bounds["max_y_mm"] - bounds["min_y_mm"])
    facing_floor = math.cos(math.radians(NECK_FACING_DEG))
    best: tuple[float, Point] | None = None
    for origin, direction, own in _thickness_rays(edges, side):
        # Only a ray shorter than the current best can change the answer.
        hit = _first_boundary_hit(origin, direction, edges, cells, own,
                                  reach if best is None else best[0], side)
        if hit is None or hit[1] < facing_floor:
            continue
        if best is None or hit[0] < best[0]:
            best = (hit[0], (origin[0] + direction[0] * hit[0] / 2,
                             origin[1] + direction[1] * hit[0] / 2))
    return best


def analyze_postfill(board: Path, reference_net_name: str = "GND",
                     signal_net_names: list[str] | None = None,
                     minimum_neck_mm: float = 0.2,
                     maximum_return_distance_mm: float = 1.0,
                     sample_step_mm: float = 0.5) -> dict[str, Any]:
    """Analyze persisted filled polygons without treating provider success as copper proof."""
    if minimum_neck_mm <= 0 or maximum_return_distance_mm < 0 or sample_step_mm <= 0:
        raise ValueError("post-fill analysis distances must be positive/non-negative")
    # Bind the report to the copper it measured, so a review can tell it is stale.
    board_hash = file_sha256(board)
    graph = read_pcb_graph(board)
    zones = [zone for zone in pour_zones(graph)
             if zone.get("net_name", "").casefold() == reference_net_name.casefold()]
    polygons = [{"zone_id": zone["object_id"], "layer": filled["layer"],
                 "explicit_island": bool(filled.get("island")),
                 "points": polygon_points(filled.get("outline", []))}
                for zone in zones for filled in zone.get("filled_polygons", [])
                if len(filled.get("outline", [])) >= 3]
    if not polygons:
        return {"success": False, "status": "unsupported", "reason": "filled_polygon_geometry_missing",
                "reference_net": reference_net_name, "board_hash": board_hash}
    reference = reference_net_name.casefold()
    reference_name = str(zones[0]["net_name"])
    pads = [pad for pad in graph["objects"]["pads"]
            if pad.get("net_name", "").casefold() == reference]
    net_vias = [via for via in graph["objects"].get("vias", [])
                if via.get("net_name", "").casefold() == reference]
    net_tracks = [track for track in graph["objects"].get("tracks", [])
                  if track.get("net_name", "").casefold() == reference]
    copper = [str(layer) for layer in (graph.get("board", {}).get("copper_layers") or [])]
    polygon_results = []
    for item in polygons:
        served_pads = [pad["object_id"] for pad in pads
                       if item["layer"] in pad.get("layers", []) or "*.Cu" in pad.get("layers", [])
                       if point_in_polygon((pad["position"]["x_mm"], pad["position"]["y_mm"]), item["points"], include_boundary=True)]
        # An island is a filled polygon with no electrical contact to the rest of its net:
        # no same-net pad copper overlapping it, no via flashing into it and no track
        # touching it.  A pad *centre* inside the pour is not the test -- a via-stitched
        # inner plane serves no pad centre at all and is the opposite of an island.
        contacts = filled_polygon_contacts(FilledPolygonIndex(item["points"]), item["layer"],
                                           pads, net_vias, net_tracks, copper)
        contact_count = sum(len(values) for values in contacts.values())
        neck = _estimated_neck(item["points"])
        centroid_x, centroid_y = _centroid(item["points"])
        polygon_results.append({
            "zone_id": item["zone_id"], "layer": item["layer"],
            "area_mm2": round(_area(item["points"]), 6),
            # The geometry a stitching-via placement needs without a raw-file parse:
            # the pour pocket's centre (area-weighted), its world-space bounds, and a
            # downsampled outline.  The full vertex list stays in the board file and
            # the graph; these three fields are the cheap answer to "where is the
            # pocket and which way is it facing".
            "centroid_mm": {"x_mm": round(centroid_x, 6), "y_mm": round(centroid_y, 6)},
            "bounds_mm": {key: round(value, 6)
                          for key, value in _bounds(item["points"]).items()},
            "outline": [{"x_mm": round(x, 6), "y_mm": round(y, 6)}
                        for x, y in _downsample_outline(item["points"])],
            "served_pad_ids": served_pads, "served_pad_count": len(served_pads),
            "contact_counts": {key: len(values) for key, values in contacts.items()},
            "island": item["explicit_island"] or contact_count == 0,
            "estimated_minimum_neck_mm": round(neck[0], 6) if neck is not None else None,
            "minimum_neck_at_mm": ({"x_mm": round(neck[1][0], 6), "y_mm": round(neck[1][1], 6)}
                                   if neck is not None else None),
            "neck_below_requirement": (neck is not None
                                       and neck[0] < minimum_neck_mm - NECK_TOLERANCE_MM),
        })
    # Return coverage is judged on the adjacent copper layer only (arcs included), against this
    # reference net's fill there; a sample inside the signal's own antipad is not a gap.
    copper = ReferenceCopper(graph, board_stackup(board))
    holes = own_antipads(graph, copper)
    requested = {name.casefold() for name in (signal_net_names or [])}
    signal_items = [item for kind in ("tracks", "arcs") for item in graph["objects"].get(kind, [])
                    if is_signal_net(str(item.get("net_name") or ""), copper)
                    and (signal_net_names is None
                         or str(item.get("net_name", "")).casefold() in requested)]
    return_paths = []
    for track in signal_items:
        rows, _ = reference_samples(copper, track, sample_step_mm,
                                    holes.get(str(track.get("net_name") or ""), []),
                                    only_net=reference_name)
        counted = [(point, reference) for point, reference, excluded in rows if not excluded]
        distances = [0.0 if reference is not None else min(
            (point_polygon_distance(point, points) for layer in copper.adjacent(track["layer"])
             for name, points, _ in copper.fills.get(layer, []) if name == reference_name),
            default=math.inf) for point, reference in counted]
        uncovered = sum(distance > maximum_return_distance_mm for distance in distances)
        return_paths.append({
            "track_id": track["object_id"], "net_name": track.get("net_name"),
            "layer": track["layer"], "reference_layers": copper.adjacent(track["layer"]),
            "sample_count": len(rows), "excluded_own_antipad_samples": len(rows) - len(counted),
            "uncovered_sample_count": uncovered,
            "maximum_reference_distance_mm": (round(max(distances), 6)
                                                if distances and math.isfinite(max(distances)) else None),
            "return_path_continuous": uncovered == 0,
        })
    islands = [item for item in polygon_results if item["island"]]
    necks = [item for item in polygon_results if item["neck_below_requirement"]]
    return_gaps = [item for item in return_paths if not item["return_path_continuous"]]
    return {
        "success": True, "schema_version": "pcb_postfill_analysis.v2",
        "board_hash": board_hash,
        "status": "pass" if not islands and not necks and not return_gaps else "fail",
        "reference_net": reference_net_name,
        "filled_polygon_count": len(polygons), "polygons": polygon_results,
        # ``served_pad_count`` is a *geometric* count: how many reference-net pad centres fall
        # inside a filled polygon.  It is not a connectivity ratio, and reading it as one
        # understates coverage badly -- a pad joined by a thermal spoke whose centre sits outside
        # the pour polygon is fully connected and still not "served".  The name is load-bearing
        # for existing readers, so the accurate name ships beside it rather than replacing it.
        "connectivity": {"reference_pad_count": len(pads),
                         "served_pad_count": len({pad for item in polygon_results
                                                  for pad in item["served_pad_ids"]}),
                         "pad_centre_in_filled_polygon_count": len(
                             {pad for item in polygon_results
                              for pad in item["served_pad_ids"]}),
                         "is_connectivity_measure": False,
                         "connectivity_evidence_tool": "check_pcb_target_pad_connectivity",
                         "coverage": "filled_polygon_point_membership"},
        "island_rule": "no_same_net_pad_via_or_track_contact",
        "thermal": {"coverage": "pad_to_filled_polygon_membership",
                    "spoke_geometry": "not_extracted"},
        "return_paths": return_paths,
        "findings": {"island_count": len(islands), "neck_count": len(necks),
                     "return_path_gap_count": len(return_gaps)},
        "evidence_quality": {"filled_geometry": "authoritative_file_geometry",
                             "neck": "boundary_normal_thickness",
                             "return_path": "sampled_adjacent_layer_reference_distance"},
    }
