"""Planar geometry kernel shared by the board, placement, routing-evidence and schematic code.

Every module that needs a point/segment/polygon predicate imports it from here.  Copies used to
drift apart -- different collinearity tolerances, polygon boundaries that counted as inside in one
module and outside in the next, pads rotated twice or not at all -- and each drift was a latent
disagreement between a gate and the router it checks.  The rules that matter are stated once:

* ``point_in_polygon`` has no default boundary rule; every caller says whether the boundary is in.
* A pad's world outline is its ``size`` rectangle turned by the pad's own ``rotation_deg`` (the
  absolute angle the board file stores).  The footprint rotation is already in that angle; it is
  never added again, and ``local_rotation_deg`` is never a world angle.
* KiCad angles are counter-clockwise as drawn, and board files store y downwards, so an angle
  turns clockwise in file coordinates (``place_point``).
* An arc track is the circular arc through its ``start``, ``mid`` and ``end``, never the chords
  between them (``Arc``); copper contact is judged on true distances to it.

Coordinates are millimetres as ``(x, y)`` tuples; graph dictionaries convert with ``xy`` /
``polygon_points``.
"""

from __future__ import annotations

import math
from typing import Any, Generic, Hashable, Iterable, Iterator, NamedTuple, TypeVar


Point = tuple[float, float]
Polygon = list[Point]
Box = tuple[float, float, float, float]
EPSILON = 1e-9


# --- conversions -----------------------------------------------------------------------------

def xy(value: dict[str, Any]) -> Point:
    return float(value["x_mm"]), float(value["y_mm"])


def position_xy(item: dict[str, Any]) -> Point:
    """A graph item's ``position``; a missing position or coordinate reads as 0.0."""
    position = item.get("position") or {}
    return float(position.get("x_mm", 0.0)), float(position.get("y_mm", 0.0))


def polygon_points(raw: Iterable[dict[str, Any]]) -> Polygon:
    return [xy(point) for point in raw]


def polygon_edges(polygon: Polygon) -> Iterator[tuple[Point, Point]]:
    return zip(polygon, polygon[1:] + polygon[:1])


# --- placement transform ---------------------------------------------------------------------

def place_point(x: float, y: float, origin: Point, rotation_deg: float) -> Point:
    """Map footprint-local ``(x, y)`` to board coordinates for a footprint at ``origin``.

    The stored angle turns clockwise in file coordinates; applying it as a plain positive rotation
    would mirror every rotated footprint about its origin.
    """
    radians = math.radians(-rotation_deg)
    cos, sin = math.cos(radians), math.sin(radians)
    return origin[0] + x * cos - y * sin, origin[1] + x * sin + y * cos


# --- points and segments ---------------------------------------------------------------------

def cross(origin: Point, first: Point, second: Point) -> float:
    """Z component of ``(first - origin) x (second - origin)``."""
    return ((first[0] - origin[0]) * (second[1] - origin[1]) -
            (first[1] - origin[1]) * (second[0] - origin[0]))


def point_on_segment(point: Point, start: Point, end: Point, tolerance: float = EPSILON) -> bool:
    return (abs(cross(start, end, point)) <= tolerance and
            min(start[0], end[0]) - tolerance <= point[0] <= max(start[0], end[0]) + tolerance and
            min(start[1], end[1]) - tolerance <= point[1] <= max(start[1], end[1]) + tolerance)


def segments_intersect(a: Point, b: Point, c: Point, d: Point, tolerance: float = EPSILON) -> bool:
    """True when two closed segments share any point (crossing, T-junction or shared endpoint)."""
    if cross(a, b, c) * cross(a, b, d) < 0 and cross(c, d, a) * cross(c, d, b) < 0:
        return True
    return (point_on_segment(c, a, b, tolerance) or point_on_segment(d, a, b, tolerance) or
            point_on_segment(a, c, d, tolerance) or point_on_segment(b, c, d, tolerance))


def segments_cross(a: Point, b: Point, c: Point, d: Point, tolerance: float = EPSILON) -> bool:
    """True only for a proper crossing at interior points of both segments; touching is not."""
    def opposite(first: float, second: float) -> bool:
        return (first > tolerance and second < -tolerance) or (first < -tolerance and second > tolerance)
    return opposite(cross(c, d, a), cross(c, d, b)) and opposite(cross(a, b, c), cross(a, b, d))


def closest_point_on_segment(point: Point, start: Point, end: Point) -> Point:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length_squared = dx * dx + dy * dy
    if length_squared <= 1e-18:
        return start
    factor = max(0.0, min(1.0, ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) /
                          length_squared))
    return start[0] + factor * dx, start[1] + factor * dy


def point_segment_distance(point: Point, start: Point, end: Point) -> float:
    closest = closest_point_on_segment(point, start, end)
    return math.hypot(point[0] - closest[0], point[1] - closest[1])


def segment_distance(a: Point, b: Point, c: Point, d: Point, tolerance: float = EPSILON) -> float:
    """Distance between two closed segments; zero when they touch or cross."""
    if segments_intersect(a, b, c, d, tolerance):
        return 0.0
    return min(point_segment_distance(a, c, d), point_segment_distance(b, c, d),
               point_segment_distance(c, a, b), point_segment_distance(d, a, b))


# --- arcs --------------------------------------------------------------------------------------

class Arc(NamedTuple):
    """The points of the circle ``center``/``radius`` at angles ``start .. start + sweep``
    (radians, counter-clockwise in the math sense of the file frame, ``sweep >= 0``)."""

    center: Point
    radius: float
    start: float
    sweep: float


def _ccw_angle(start: float, end: float) -> float:
    return (end - start) % math.tau


def arc_through(start: Point, mid: Point, end: Point) -> Arc | None:
    """The arc from ``start`` through ``mid`` to ``end``, as KiCad stores it; None when the three
    points are collinear (the straight piece ``start -> end``)."""
    d = 2.0 * cross(start, mid, end)
    if abs(d) <= 1e-12:
        return None

    def square(point: Point) -> float:
        return point[0] ** 2 + point[1] ** 2

    center = ((square(start) * (mid[1] - end[1]) + square(mid) * (end[1] - start[1])
               + square(end) * (start[1] - mid[1])) / d,
              (square(start) * (end[0] - mid[0]) + square(mid) * (start[0] - end[0])
               + square(end) * (mid[0] - start[0])) / d)

    def angle(point: Point) -> float:
        return math.atan2(point[1] - center[1], point[0] - center[0])

    first, middle, last = angle(start), angle(mid), angle(end)
    sweep = _ccw_angle(first, last)
    if _ccw_angle(first, middle) > sweep:
        first, sweep = last, math.tau - sweep
    return Arc(center, math.dist(start, center), first, sweep)


def _arc_point(arc: Arc, angle: float) -> Point:
    return arc.center[0] + arc.radius * math.cos(angle), arc.center[1] + arc.radius * math.sin(angle)


def arc_ends(arc: Arc) -> tuple[Point, Point]:
    return _arc_point(arc, arc.start), _arc_point(arc, arc.start + arc.sweep)


def _arc_spans(arc: Arc, angle: float) -> bool:
    return _ccw_angle(arc.start, angle) <= arc.sweep + 1e-12


def _arc_radial_point(arc: Arc, direction: Point) -> Point | None:
    """The arc's point in ``direction`` from its centre, if the sweep reaches it."""
    angle = math.atan2(direction[1], direction[0])
    return _arc_point(arc, angle) if _arc_spans(arc, angle) else None


def arc_bbox(arc: Arc) -> Box:
    """The arc's exact bounding box: its ends and every axis extreme inside the sweep."""
    points = [*arc_ends(arc), *(point for direction in ((1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0))
                                if (point := _arc_radial_point(arc, direction)) is not None)]
    return (min(x for x, _ in points), min(y for _, y in points),
            max(x for x, _ in points), max(y for _, y in points))


def point_arc_distance(point: Point, arc: Arc) -> float:
    offset = (point[0] - arc.center[0], point[1] - arc.center[1])
    from_center = math.hypot(*offset)
    if from_center <= 1e-12:
        return arc.radius
    if _arc_spans(arc, math.atan2(offset[1], offset[0])):
        return abs(from_center - arc.radius)
    return min(math.dist(point, end) for end in arc_ends(arc))


def segment_arc_distance(start: Point, end: Point, arc: Arc) -> float:
    """Distance between a closed segment and an arc; zero when they touch or cross."""
    d = (end[0] - start[0], end[1] - start[1])
    length = math.hypot(*d)
    if length <= 1e-12:
        return point_arc_distance(start, arc)
    f = (start[0] - arc.center[0], start[1] - arc.center[1])
    qa, qb = d[0] ** 2 + d[1] ** 2, 2.0 * (f[0] * d[0] + f[1] * d[1])
    discriminant = qb * qb - 4.0 * qa * (f[0] ** 2 + f[1] ** 2 - arc.radius ** 2)
    if discriminant >= 0.0:
        root = math.sqrt(discriminant)
        for t in ((-qb - root) / (2.0 * qa), (-qb + root) / (2.0 * qa)):
            if 0.0 <= t <= 1.0 and _arc_spans(arc, math.atan2(f[1] + t * d[1], f[0] + t * d[0])):
                return 0.0
    # Otherwise the nearest pair has an end of one of them, or is the arc point whose tangent
    # runs parallel to the segment.
    candidates = [point_arc_distance(start, arc), point_arc_distance(end, arc),
                  *(point_segment_distance(point, start, end) for point in arc_ends(arc))]
    for sign in (1.0, -1.0):
        point = _arc_radial_point(arc, (-sign * d[1], sign * d[0]))
        if point is not None:
            candidates.append(point_segment_distance(point, start, end))
    return min(candidates)


def arc_distance(first: Arc, second: Arc) -> float:
    """Distance between two arcs; zero when they touch or cross."""
    between = (second.center[0] - first.center[0], second.center[1] - first.center[1])
    d = math.hypot(*between)
    if 1e-12 < d and abs(first.radius - second.radius) <= d <= first.radius + second.radius:
        along = (first.radius ** 2 - second.radius ** 2 + d * d) / (2.0 * d)
        height = math.sqrt(max(first.radius ** 2 - along ** 2, 0.0))
        u = (between[0] / d, between[1] / d)
        for sign in (1.0, -1.0):
            crossing = (first.center[0] + along * u[0] - sign * height * u[1],
                        first.center[1] + along * u[1] + sign * height * u[0])
            if all(_arc_spans(arc, math.atan2(crossing[1] - arc.center[1], crossing[0] - arc.center[0]))
                   for arc in (first, second)):
                return 0.0
    # Otherwise the nearest pair has an end of one of them, or lies on the line of centres.
    candidates = [*(point_arc_distance(point, second) for point in arc_ends(first)),
                  *(point_arc_distance(point, first) for point in arc_ends(second))]
    if d > 1e-12:
        u = (between[0] / d, between[1] / d)
        for mine in (1.0, -1.0):
            for theirs in (1.0, -1.0):
                a = _arc_radial_point(first, (mine * u[0], mine * u[1]))
                b = _arc_radial_point(second, (theirs * u[0], theirs * u[1]))
                if a is not None and b is not None:
                    candidates.append(math.dist(a, b))
    return min(candidates)


#: A conductor's centreline: a straight piece (a point for a via) or an arc.
Path = tuple[Point, Point] | Arc


def copper_path(item: dict[str, Any]) -> Path:
    """A graph track's or arc track's centreline."""
    start, end = xy(item["start"]), xy(item["end"])
    if isinstance(item.get("mid"), dict):
        arc = arc_through(start, xy(item["mid"]), end)
        if arc is not None:
            return arc
    return start, end


def path_distance(first: Path, second: Path) -> float:
    """Centreline-to-centreline distance; zero when they touch or cross."""
    if isinstance(first, Arc) and isinstance(second, Arc):
        return arc_distance(first, second)
    if isinstance(first, Arc):
        return segment_arc_distance(*second, first)  # type: ignore[misc]
    if isinstance(second, Arc):
        return segment_arc_distance(*first, second)
    return segment_distance(*first, *second)


def path_points(path: Path) -> list[Point]:
    """Points whose bounding box is the path's exact bounding box."""
    if isinstance(path, Arc):
        x0, y0, x1, y1 = arc_bbox(path)
        return [(x0, y0), (x1, y1)]
    return list(path)


# --- polygons ---------------------------------------------------------------------------------

def point_in_polygon(point: Point, polygon: Polygon, *, include_boundary: bool,
                     tolerance: float = EPSILON) -> bool:
    """Even-odd containment.  The boundary rule is the caller's decision, never a default."""
    if len(polygon) < 3:
        return False
    if any(point_on_segment(point, start, end, tolerance) for start, end in polygon_edges(polygon)):
        return include_boundary
    x, y = point
    inside = False
    for first, second in polygon_edges(polygon):
        if (first[1] > y) != (second[1] > y):
            crossing = (second[0] - first[0]) * (y - first[1]) / (second[1] - first[1]) + first[0]
            if x < crossing:
                inside = not inside
    return inside


def polygon_boundary_distance(point: Point, polygon: Polygon) -> float:
    """Distance to the outline itself, whether the point is inside or not."""
    return min((point_segment_distance(point, start, end) for start, end in polygon_edges(polygon)),
               default=math.inf)


def point_polygon_distance(point: Point, polygon: Polygon) -> float:
    """Distance to the region: zero on or inside the polygon."""
    if point_in_polygon(point, polygon, include_boundary=True):
        return 0.0
    return polygon_boundary_distance(point, polygon)


def polygon_twice_area(polygon: Polygon) -> float:
    """Signed shoelace sum; positive for counter-clockwise vertices in a y-up frame."""
    return sum(first[0] * second[1] - second[0] * first[1] for first, second in polygon_edges(polygon))


def clip_to_convex(subject: Polygon, clip: Polygon) -> Polygon:
    """Sutherland-Hodgman: ``subject`` (any simple polygon) clipped by a convex ``clip``."""
    orientation = 1.0 if polygon_twice_area(clip) >= 0 else -1.0
    output = subject
    for start, end in polygon_edges(clip):
        source, output = output, []
        if not source:
            break

        def inside(point: Point) -> bool:
            return orientation * cross(start, end, point) >= 0

        def crossing(first: Point, second: Point) -> Point:
            lead, trail = cross(start, end, first), cross(start, end, second)
            factor = lead / (lead - trail)
            return (first[0] + factor * (second[0] - first[0]),
                    first[1] + factor * (second[1] - first[1]))

        for index, current in enumerate(source):
            previous = source[index - 1]
            if inside(current):
                if not inside(previous):
                    output.append(crossing(previous, current))
                output.append(current)
            elif inside(previous):
                output.append(crossing(previous, current))
    return output


# --- boxes -------------------------------------------------------------------------------------

def polygons_bbox(polygons: Iterable[Polygon], margin: float = 0.0) -> Box:
    points = [point for polygon in polygons for point in polygon]
    return (min(x for x, _ in points) - margin, min(y for _, y in points) - margin,
            max(x for x, _ in points) + margin, max(y for _, y in points) + margin)


def box_contains(box: Box, point: Point, tolerance: float = 0.0) -> bool:
    return (box[0] - tolerance <= point[0] <= box[2] + tolerance and
            box[1] - tolerance <= point[1] <= box[3] + tolerance)


def box_overlap_area(first: Box, second: Box) -> float:
    width = min(first[2], second[2]) - max(first[0], second[0])
    height = min(first[3], second[3]) - max(first[1], second[1])
    return max(0.0, width) * max(0.0, height)


def box_edges(box: Box) -> tuple[tuple[Point, Point], ...]:
    x0, y0, x1, y1 = box
    return (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0)))


def segment_box_distance(start: Point, end: Point, box: Box) -> float:
    """Distance from a closed segment to a closed box region: zero when it touches or enters."""
    if box_contains(box, start) or box_contains(box, end):
        return 0.0
    return min(segment_distance(start, end, first, second) for first, second in box_edges(box))


def grid_shell_offsets(radius_mm: float, grid_mm: float, maximum: int) -> list[Point]:
    """Grid offsets in growing square shells, nearest first, at most ``maximum`` of them."""
    radius = max(1, math.floor(radius_mm / grid_mm))
    values: list[Point] = []
    for shell in range(1, radius + 1):
        ring = {(dx, dy) for dx in range(-shell, shell + 1) for dy in range(-shell, shell + 1)
                if max(abs(dx), abs(dy)) == shell}
        values.extend((dx * grid_mm, dy * grid_mm)
                      for dx, dy in sorted(ring, key=lambda item: (item[0] ** 2 + item[1] ** 2,
                                                                   item[1], item[0])))
        if len(values) >= maximum:
            break
    return values[:maximum]


# --- pads ----------------------------------------------------------------------------------------

def pad_world_half_extents(pad: dict[str, Any]) -> tuple[float, float]:
    """World axis-aligned half-extents of a pad's copper rectangle.

    ``size`` is measured in the pad's own frame and ``rotation_deg`` is the pad's absolute angle,
    which already includes the footprint rotation.  Exact for 0/90/180/270 degrees and a
    conservative bound otherwise -- the same rule the routing sidecar uses for pad geometry.
    """
    size = pad.get("size") or {}
    half_x = float(size.get("x_mm", 0.0) or 0.0) / 2.0
    half_y = float(size.get("y_mm", 0.0) or 0.0) / 2.0
    theta = math.radians(float(pad.get("rotation_deg", 0.0) or 0.0))
    cos, sin = abs(math.cos(theta)), abs(math.sin(theta))
    return half_x * cos + half_y * sin, half_x * sin + half_y * cos


def pad_world_bbox(pad: dict[str, Any], margin: float = 0.0) -> Box:
    x, y = xy(pad["position"])
    half_x, half_y = pad_world_half_extents(pad)
    return x - half_x - margin, y - half_y - margin, x + half_x + margin, y + half_y + margin


class PadOutline(NamedTuple):
    """A ``2 half_x x 2 half_y`` rectangle centred on ``center``, turned by the pad angle and grown
    on every side by ``radius`` (the rounded corners): a circle is a point grown by its radius,
    an oval a segment grown by half its width, a rect has no radius."""

    center: Point
    half_x: float
    half_y: float
    rotation_deg: float
    radius: float


class PadStroke(NamedTuple):
    """Copper within ``radius`` of an arc ``path``: a custom pad's arc primitive."""

    path: Arc
    radius: float


class PadPolygon(NamedTuple):
    """A filled polygon grown by ``radius`` on every side: a custom pad's polygon primitive."""

    points: tuple[Point, ...]
    radius: float


PadCopper = PadOutline | PadStroke | PadPolygon


def _segment_outline(start: Point, end: Point, radius: float) -> PadOutline:
    """The segment ``start``-``end`` grown by ``radius``, as a turned outline."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    center = ((start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0)
    return PadOutline(center, math.hypot(dx, dy) / 2.0, 0.0, math.degrees(math.atan2(-dy, dx)),
                      radius)


def _custom_primitive(shape: dict[str, Any], place: Any) -> PadCopper:
    """One graph primitive of a custom pad (pad frame) as world copper; ``place`` maps a pad-frame
    point to the board."""
    radius = float(shape["width_mm"]) / 2.0
    kind = shape["kind"]
    if kind == "circle":
        center = place(shape["center"])
        return PadOutline(center, 0.0, 0.0, 0.0, radius + float(shape["radius_mm"]))
    if kind == "segment":
        return _segment_outline(place(shape["start"]), place(shape["end"]), radius)
    if kind == "polygon":
        return PadPolygon(tuple(place(item) for item in shape["points"]), radius)
    start, mid, end = (place(shape[key]) for key in ("start", "mid", "end"))
    arc = arc_through(start, mid, end)
    return _segment_outline(start, end, radius) if arc is None else PadStroke(arc, radius)


def pad_copper_outlines(pad: dict[str, Any]) -> list[PadCopper]:
    """A pad's copper as outlines the board graph states exactly, or as outlines inside the copper
    where the graph does not carry the whole shape, so a contact judged on them is never one the
    real copper lacks.

    ``circle``, ``oval``, ``rect`` and ``roundrect`` (corner radius ``roundrect_rratio`` of the
    shorter side) are exact.  A chamfered pad (``chamfer_ratio`` of the shorter side) reads as
    rounded with the radius whose arc stays inside the chamfer cut (``c / (2 - sqrt 2)``).  A
    ``custom`` pad is its anchor (``anchor_shape`` ``rect`` or ``circle`` of ``anchor_size``) plus
    every graph primitive, turned by the pad angle; a ``trapezoid`` is its two medians shortened
    by its ``rect_delta`` taper, which the trapezoid contains.  A non-plated hole has no copper.
    """
    if pad.get("pad_type") == "np_thru_hole":
        return []
    center, angle = xy(pad["position"]), float(pad.get("rotation_deg", 0.0) or 0.0)

    def half(key: str) -> tuple[float, float]:
        size = pad.get(key) or {}
        return float(size.get("x_mm", 0.0) or 0.0) / 2.0, float(size.get("y_mm", 0.0) or 0.0) / 2.0

    def rounded(half_x: float, half_y: float, radius: float) -> PadOutline:
        radius = max(0.0, min(radius, half_x, half_y))
        return PadOutline(center, half_x - radius, half_y - radius, angle, radius)

    half_x, half_y = half("size")
    shape = pad.get("shape")
    chamfer = float(pad.get("chamfer_ratio", 0.0) or 0.0) * 2.0 * min(half_x, half_y) \
        if pad.get("chamfer_corners") else 0.0
    inside_chamfer = chamfer / (2.0 - math.sqrt(2.0))
    if shape in ("circle", "oval"):
        return [rounded(half_x, half_y, min(half_x, half_y))]
    if shape == "roundrect":
        ratio = float(pad.get("roundrect_rratio", 0.0) or 0.0)
        return [rounded(half_x, half_y, max(2.0 * min(half_x, half_y) * ratio, inside_chamfer))]
    if shape == "custom":
        anchor_x, anchor_y = half("anchor_size")
        anchor = (rounded(anchor_x, anchor_x, anchor_x) if pad["anchor_shape"] == "circle"
                  else rounded(anchor_x, anchor_y, 0.0))
        theta = math.radians(angle)
        cos, sin = math.cos(theta), math.sin(theta)

        def place(local: dict[str, Any]) -> Point:
            x, y = xy(local)
            return center[0] + x * cos + y * sin, center[1] - x * sin + y * cos

        return [anchor, *(_custom_primitive(item, place) for item in pad["primitives"])]
    if shape == "trapezoid":
        delta_x, delta_y = (abs(float((pad.get("rect_delta") or {}).get(key, 0.0) or 0.0)) / 2.0
                            for key in ("x_mm", "y_mm"))
        return [rounded(max(0.0, half_x - delta_y), 0.0, 0.0),
                rounded(0.0, max(0.0, half_y - delta_x), 0.0)]
    return [rounded(half_x, half_y, inside_chamfer)]


def pad_contains_point(pad: dict[str, Any], point: Point, tolerance: float = 0.0) -> bool:
    """Whether ``point`` lies on the pad's copper (its exact outlines), within ``tolerance``."""
    return any(pad_outline_distance(outline, (point, point)) <= tolerance
               for outline in pad_copper_outlines(pad))


def pad_outline_point(outline: PadCopper) -> Point:
    """One point on the outline's copper."""
    if isinstance(outline, PadOutline):
        return outline.center
    if isinstance(outline, PadStroke):
        return arc_ends(outline.path)[0]
    return outline.points[0]


def pad_outline_distance(outline: PadCopper, path: Path) -> float:
    """Distance from a pad's copper outline to ``path``; zero when the path touches or enters it."""
    if isinstance(outline, PadStroke):
        return max(0.0, path_distance(outline.path, path) - outline.radius)
    if isinstance(outline, PadPolygon):
        polygon = list(outline.points)
        ends = arc_ends(path) if isinstance(path, Arc) else path
        if any(point_in_polygon(end, polygon, include_boundary=True) for end in ends):
            return 0.0
        edge = min(path_distance(side, path) for side in polygon_edges(polygon))
        return max(0.0, edge - outline.radius)
    theta = math.radians(outline.rotation_deg)
    cos, sin = math.cos(theta), math.sin(theta)

    def local(point: Point) -> Point:
        dx, dy = point[0] - outline.center[0], point[1] - outline.center[1]
        return dx * cos - dy * sin, dx * sin + dy * cos

    core = (-outline.half_x, -outline.half_y, outline.half_x, outline.half_y)
    if isinstance(path, Arc):
        turned = Arc(local(path.center), path.radius, path.start + theta, path.sweep)
        if any(box_contains(core, end, 1e-12) for end in arc_ends(turned)):
            distance = 0.0
        else:
            distance = min(segment_arc_distance(start, end, turned) for start, end in box_edges(core))
    else:
        distance = segment_box_distance(local(path[0]), local(path[1]), core)
    return max(0.0, distance - outline.radius)


# --- disjoint sets -------------------------------------------------------------------------------

Key = TypeVar("Key", bound=Hashable)


class DisjointSet(Generic[Key]):
    """Union-find over hashable keys with path halving; unknown keys are singletons."""

    def __init__(self, items: Iterable[Key] = ()) -> None:
        self._parent: dict[Key, Key] = {item: item for item in items}

    def find(self, item: Key) -> Key:
        parent = self._parent
        parent.setdefault(item, item)
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(self, first: Key, second: Key) -> bool:
        """Merge two sets; return whether they were separate."""
        first_root, second_root = self.find(first), self.find(second)
        if first_root == second_root:
            return False
        self._parent[second_root] = first_root
        return True

    def connected(self, first: Key, second: Key) -> bool:
        return self.find(first) == self.find(second)

    def groups(self) -> list[list[Key]]:
        """Every set, members in insertion order, sets ordered by their first member."""
        grouped: dict[Key, list[Key]] = {}
        for item in list(self._parent):
            grouped.setdefault(self.find(item), []).append(item)
        return list(grouped.values())
