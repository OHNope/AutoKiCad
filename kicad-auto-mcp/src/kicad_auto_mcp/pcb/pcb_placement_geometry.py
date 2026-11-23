"""Placement geometry: footprint envelopes placed at a pose, exact envelope separation and
collision, board-outline containment, footprint keepouts and which footprints may move."""

from __future__ import annotations

import math
from typing import Any, Iterator
from ..core.geometry import (box_overlap_area, closest_point_on_segment, place_point,
                             point_in_polygon, point_on_segment, polygons_bbox, segment_distance,
                             segments_cross, segments_intersect)


PREBOARD_LAYOUT_WINDOW_PADDING_MM = 10.0


def _snap(value: float, grid: float) -> float:
    return round(value / grid) * grid


def _local_to_board(x: float, y: float, pose: dict[str, float]) -> tuple[float, float]:
    """Place footprint-local geometry at a pose, matching KiCad's own convention.

    A KiCad angle is counter-clockwise as drawn while board files store y downwards, so it turns
    clockwise in file coordinates. Using a positive rotation here would legalize a mirrored copy
    of every rotated footprint and then write a pose KiCad renders somewhere else.
    """
    return place_point(x, y, (pose["x_mm"], pose["y_mm"]), pose["rotation_deg"])


def _base_envelope_polygons(pose: dict[str, float], footprint: dict[str, Any]
                            ) -> list[list[tuple[float, float]]]:
    """Return the file-derived placement envelope before semantic role overrides."""
    envelope = footprint.get("placement_envelope") or {}
    geometry = envelope.get("geometry") or {}
    raw_polygons = geometry.get("polygons") or []
    if not raw_polygons:
        bbox = envelope.get("local_bbox")
        if not bbox:
            bbox = {"min_x_mm": -0.5, "min_y_mm": -0.5, "max_x_mm": 0.5, "max_y_mm": 0.5}
        raw_polygons = [[{"x_mm": bbox["min_x_mm"], "y_mm": bbox["min_y_mm"]},
                         {"x_mm": bbox["max_x_mm"], "y_mm": bbox["min_y_mm"]},
                         {"x_mm": bbox["max_x_mm"], "y_mm": bbox["max_y_mm"]},
                         {"x_mm": bbox["min_x_mm"], "y_mm": bbox["max_y_mm"]}]]
    return [[_local_to_board(point["x_mm"], point["y_mm"], pose) for point in polygon]
            for polygon in raw_polygons]


def _rect(pose: dict[str, float], footprint: dict[str, Any], clearance: float) -> tuple[float, float, float, float]:
    return polygons_bbox(_envelope_polygons(pose, footprint), clearance)


def _envelope_polygons(pose: dict[str, float], footprint: dict[str, Any]) -> list[list[tuple[float, float]]]:
    anchor = footprint.get("layout_anchor") or {}
    if anchor.get("kind") == "antenna_edge_anchor":
        # A module footprint may have an antenna courtyard that extends far beyond the physical
        # package.  Once the semantic anchor is bound, that region is a separate keepout; body
        # collisions and side relations must use the physical body only.
        body = _constraint_polygons(anchor.get("body_envelope"), pose)
        if not body:
            body = _role_polygons(pose, footprint, "assembly_body")
        if body:
            return body
    return _base_envelope_polygons(pose, footprint)


def _envelope_members(pose: dict[str, float], footprint: dict[str, Any]
                      ) -> list[tuple[str, list[tuple[float, float]]]]:
    """``_envelope_polygons`` paired with each member's role (``courtyard``, ``pad:25``, ``silk``).

    A bound antenna anchor replaces the envelope with the physical body, and an unreadable outline
    falls back to its bounding box; both are reported under one role for every member.
    """
    polygons = _envelope_polygons(pose, footprint)
    envelope = footprint.get("placement_envelope") or {}
    roles = envelope.get("polygon_roles") or []
    if (footprint.get("layout_anchor") or {}).get("kind") == "antenna_edge_anchor":
        roles = ["body"] * len(polygons)
    elif len(roles) != len(polygons):
        roles = [str(envelope.get("source") or "envelope")] * len(polygons)
    return list(zip(roles, polygons))


def _role_polygons(pose: dict[str, float], footprint: dict[str, Any], role: str
                   ) -> list[list[tuple[float, float]]]:
    envelope = (footprint.get("envelopes") or {}).get(role) or {}
    geometry = envelope.get("geometry") or {}
    raw = geometry.get("polygons") or []
    if not raw:
        return []
    return [[_local_to_board(point["x_mm"], point["y_mm"], pose) for point in polygon]
            for polygon in raw]


def _constraint_polygons(raw: Any, pose: dict[str, float]) -> list[list[tuple[float, float]]]:
    geometry = raw.get("geometry", raw) if isinstance(raw, dict) else {}
    polygons = geometry.get("polygons") if isinstance(geometry, dict) else None
    if not polygons:
        return []
    return [[_local_to_board(float(point["x_mm"]), float(point["y_mm"]), pose)
             for point in polygon] for polygon in polygons]


def _preboard_layout_bbox(graph: dict[str, Any],
                          padding_mm: float = PREBOARD_LAYOUT_WINDOW_PADDING_MM
                          ) -> dict[str, float]:
    """Derive a virtual placement window without manufacturing Edge.Cuts geometry.

    The window is only a broad search/normalization domain for the global pre-board placer.  It
    deliberately never reaches the containment checks: those remain disabled until an
    authoritative board outline exists.  Existing footprint envelopes are the primary source;
    pads and existing copper/keepout points keep the window stable if an envelope is degraded.
    """
    points: list[tuple[float, float]] = []

    def add_point(x: Any, y: Any) -> None:
        if isinstance(x, (int, float)) and isinstance(y, (int, float)):
            if math.isfinite(float(x)) and math.isfinite(float(y)):
                points.append((float(x), float(y)))

    for footprint in graph.get("objects", {}).get("footprints", []):
        bbox = footprint.get("bbox") or {}
        if all(key in bbox for key in ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm")):
            add_point(bbox["min_x_mm"], bbox["min_y_mm"])
            add_point(bbox["max_x_mm"], bbox["max_y_mm"])
        else:
            position = footprint.get("position") or {}
            add_point(position.get("x_mm"), position.get("y_mm"))
    for pad in graph.get("objects", {}).get("pads", []):
        position = pad.get("position") or {}
        add_point(position.get("x_mm"), position.get("y_mm"))
    for kind in ("tracks", "arcs", "vias"):
        for item in graph.get("objects", {}).get(kind, []):
            for key in ("start", "mid", "end", "position", "at"):
                point = item.get(key) or {}
                add_point(point.get("x_mm"), point.get("y_mm"))
    for keepout in graph.get("objects", {}).get("keepouts", []):
        for point in keepout.get("outline", []):
            add_point(point.get("x_mm"), point.get("y_mm"))
    for footprint in graph.get("objects", {}).get("footprints", []):
        for keepout in footprint.get("footprint_keepouts", []):
            for point in keepout.get("placed_outline", []):
                add_point(point.get("x_mm"), point.get("y_mm"))
    if not points:
        raise ValueError("pre-board layout requires at least one positioned board object")
    return {
        "min_x_mm": min(x for x, _ in points) - padding_mm,
        "min_y_mm": min(y for _, y in points) - padding_mm,
        "max_x_mm": max(x for x, _ in points) + padding_mm,
        "max_y_mm": max(y for _, y in points) + padding_mm,
    }


def polygon_sets_separation(first: list[list[tuple[float, float]]],
                            second: list[list[tuple[float, float]]],
                            ) -> tuple[float, tuple[float, float], tuple[float, float], int, int]:
    """Exact boundary separation between two polygon sets, with the pair of points that realise it.

    Returns ``(separation_mm, point_on_first, point_on_second, first_index, second_index)``.  The
    separation is signed: positive is a real gap, negative means the outlines already interpenetrate
    and the magnitude is still the distance between the nearest outlines, not a minimum translation
    distance.  The indices name *which* member polygon is responsible, which for a non-convex
    envelope -- a module whose courtyard is a body plus a separate antenna bar -- is the only part
    of the answer that tells an agent what to move.

    Exactness matters here because a bounding box is not an envelope.  Two parts nested in each
    other's bbox notches can be a comfortable 0.25mm apart while the bbox arithmetic reports
    thirteen millimetres of interpenetration; acting on that number moves the wrong part by an
    order of magnitude too much.
    """
    best = (math.inf, (0.0, 0.0), (0.0, 0.0), 0, 0)
    crossing = False
    second_boxes = [polygons_bbox([right]) for right in second]
    for left_index, left in enumerate(first):
        left_edges = list(zip(left, left[1:] + left[:1]))
        left_box = polygons_bbox([left])
        for right_index, right in enumerate(second):
            # Disjoint member boxes cannot cross, and cannot beat a gap already found.
            lower = _box_gap(left_box, second_boxes[right_index])
            if lower > 0 and lower >= best[0]:
                continue
            right_edges = list(zip(right, right[1:] + right[:1]))
            # The minimum distance between two disjoint polygons is always realised by a vertex of
            # one against an edge of the other, so both directions have to be swept.
            for point in left:
                for start, end in right_edges:
                    other = closest_point_on_segment(point, start, end)
                    gap = math.hypot(point[0] - other[0], point[1] - other[1])
                    if gap < best[0]:
                        best = (gap, point, other, left_index, right_index)
            for point in right:
                for start, end in left_edges:
                    other = closest_point_on_segment(point, start, end)
                    gap = math.hypot(point[0] - other[0], point[1] - other[1])
                    if gap < best[0]:
                        best = (gap, other, point, left_index, right_index)
            crossing = crossing or any(segments_intersect(a, b, c, d)
                                       for a, b in left_edges for c, d in right_edges)
    gap, on_first, on_second, left_index, right_index = best
    if not math.isfinite(gap):
        raise ValueError("polygon separation requires two non-empty polygon sets")
    # Crossing outlines have a true boundary distance of zero; the vertex sweep only finds the
    # nearest vertex-edge pair, which is not it.  Containment without crossing keeps the swept
    # distance and only takes the sign, because there the nearest outlines really are that far.
    if crossing:
        return (0.0, on_first, on_second, left_index, right_index)
    inside = _envelopes_collide(first, second, 0.0)
    return (round(-gap if inside else gap, 6), on_first, on_second, left_index, right_index)


def _box_gap(first: tuple[float, float, float, float],
             second: tuple[float, float, float, float]) -> float:
    """Euclidean gap between two boxes; zero when they touch or overlap."""
    dx = max(0.0, first[0] - second[2], second[0] - first[2])
    dy = max(0.0, first[1] - second[3], second[1] - first[3])
    return math.hypot(dx, dy)


def _polygon_collision(first: list[tuple[float, float]], second: list[tuple[float, float]],
                       clearance: float = 0.0) -> bool:
    first_edges = list(zip(first, first[1:] + first[:1]))
    second_edges = list(zip(second, second[1:] + second[:1]))
    if any(segments_cross(a, b, c, d)
           for a, b in first_edges for c, d in second_edges):
        return True
    if any(point_in_polygon(point, second, include_boundary=False) for point in first):
        return True
    if any(point_in_polygon(point, first, include_boundary=False) for point in second):
        return True
    if first == second:
        return True
    if clearance <= 0:
        return False
    return min(segment_distance(a, b, c, d) for a, b in first_edges for c, d in second_edges) < clearance - 1e-9


def _envelopes_collide(first: list[list[tuple[float, float]]],
                       second: list[list[tuple[float, float]]], clearance: float = 0.0) -> bool:
    # Bboxes are intentionally only a broad-phase rejection, first for the whole set and then per
    # member: an envelope extended by protruding pads and silk strokes has many small members.
    if box_overlap_area(polygons_bbox(first, clearance / 2), polygons_bbox(second, clearance / 2)) <= 0:
        return False
    second_boxes = [polygons_bbox([right], clearance / 2) for right in second]
    for left in first:
        left_box = polygons_bbox([left], clearance / 2)
        if any(box_overlap_area(left_box, right_box) > 0 and
               _polygon_collision(left, right, clearance)
               for right, right_box in zip(second, second_boxes)):
            return True
    return False


def _envelope_inside_board(polygons: list[list[tuple[float, float]]], board: dict[str, float],
                           outline: list[tuple[float, float]], clearance: float) -> bool:
    bbox = polygons_bbox(polygons, clearance)
    if not (bbox[0] >= board["min_x_mm"] and bbox[1] >= board["min_y_mm"] and
            bbox[2] <= board["max_x_mm"] and bbox[3] <= board["max_y_mm"]):
        return False
    rectangle_corners = {(board["min_x_mm"], board["min_y_mm"]),
                         (board["max_x_mm"], board["min_y_mm"]),
                         (board["max_x_mm"], board["max_y_mm"]),
                         (board["min_x_mm"], board["max_y_mm"])}
    if len(outline) == 4 and set(outline) == rectangle_corners:
        return True
    all_board_edges = [(start, end, polygons_bbox([[start, end]]))
                       for start, end in zip(outline, outline[1:] + outline[:1])]
    for polygon in polygons:
        # Only outline edges within ``clearance`` of the member's box can cross it or come too
        # close.  With none, the member is wholly inside or wholly outside, and one vertex says
        # which -- an envelope extended by pads and silk strokes has many members far from the edge.
        reach = polygons_bbox([polygon], clearance + 1e-9)
        board_edges = [(start, end) for start, end, box in all_board_edges
                       if box[0] <= reach[2] and box[2] >= reach[0] and
                       box[1] <= reach[3] and box[3] >= reach[1]]
        if not board_edges:
            if not point_in_polygon(polygon[0], outline, include_boundary=True):
                return False
            continue
        if not all(point_in_polygon(point, outline, include_boundary=True) for point in polygon):
            return False
        for start, end in zip(polygon, polygon[1:] + polygon[:1]):
            midpoint = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
            if not point_in_polygon(midpoint, outline, include_boundary=True):
                return False
            if any(segments_cross(start, end, first, second)
                   for first, second in board_edges):
                return False
        polygon_edges = list(zip(polygon, polygon[1:] + polygon[:1]))
        if clearance > 0 and min(segment_distance(start, end, first, second)
                                 for start, end in polygon_edges
                                 for first, second in board_edges) < clearance - 1e-9:
            return False
    return True


def _line_outline_polygon(graph: dict[str, Any]) -> list[tuple[float, float]]:
    geometry = graph.get("board", {}).get("outline_geometry") or {}
    if (geometry.get("status") in {"exact", "sampled"} and geometry.get("outer") and
            not geometry.get("cutouts") and not geometry.get("circular_cutouts")):
        return [(float(point["x_mm"]), float(point["y_mm"]))
                for point in geometry["outer"]]
    edges = graph["objects"]["board_edges"]
    if len(edges) < 3 or any(edge["geometry_kind"] != "gr_line" for edge in edges):
        raise ValueError("layout requires one closed straight-segment board outline")
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    adjacency: dict[tuple[float, float], list[tuple[float, float]]] = {}
    for edge in edges:
        if not edge.get("start") or not edge.get("end"):
            raise ValueError("layout board outline contains an incomplete line segment")
        start = (round(edge["start"]["x_mm"], 9), round(edge["start"]["y_mm"], 9))
        end = (round(edge["end"]["x_mm"], 9), round(edge["end"]["y_mm"], 9))
        if start == end:
            raise ValueError("layout board outline contains a zero-length line segment")
        segments.append((start, end))
        adjacency.setdefault(start, []).append(end)
        adjacency.setdefault(end, []).append(start)
    if any(len(neighbors) != 2 for neighbors in adjacency.values()):
        raise ValueError("layout requires one closed non-branching board outline")

    first = min(adjacency)
    outline = [first]
    previous: tuple[float, float] | None = None
    current = first
    while True:
        choices = sorted(point for point in adjacency[current] if point != previous)
        if not choices:
            raise ValueError("layout board outline is open")
        following = choices[0]
        if following == first:
            break
        if following in outline or len(outline) >= len(adjacency):
            raise ValueError("layout board outline is ambiguous or self-connected")
        outline.append(following)
        previous, current = current, following
    if len(outline) != len(adjacency) or len(segments) != len(outline):
        raise ValueError("layout supports one outer board loop; cutouts and multiple loops are unsupported")
    polygon_edges = list(zip(outline, outline[1:] + outline[:1]))
    for index, (start, end) in enumerate(polygon_edges):
        for other_index in range(index + 1, len(polygon_edges)):
            if other_index in {index + 1, len(polygon_edges) - 1 if index == 0 else -1}:
                continue
            first_other, second_other = polygon_edges[other_index]
            if segments_intersect(start, end, first_other, second_other):
                raise ValueError("layout board outline must not self-intersect")
    return outline


def _optional_line_outline_polygon(graph: dict[str, Any]) -> list[tuple[float, float]] | None:
    """Return a usable outline, or ``None`` for the explicit pre-board phase.

    Full board-aware placement continues to use ``_line_outline_polygon`` and therefore remains
    fail-closed for malformed or unsupported Edge.Cuts.  Only a board with no Edge.Cuts objects at
    all is treated as outline-less; local displacement can then validate relative geometry without
    inventing mechanical containment.
    """
    geometry = graph.get("board", {}).get("outline_geometry") or {}
    if geometry.get("status") in {"exact", "sampled"} and geometry.get("outer"):
        return _line_outline_polygon(graph)
    if not graph.get("objects", {}).get("board_edges"):
        return None
    return _line_outline_polygon(graph)


def _footprint_sides(footprint: dict[str, Any]) -> frozenset[str]:
    """The board sides (``F``/``B``) a footprint's envelope occupies.

    KiCad compares F.CrtYd with F.CrtYd and B.CrtYd with B.CrtYd, so the sides are the courtyard
    layers the footprint draws (both, for a library that draws both); without a courtyard, the
    side it is mounted on.
    """
    sides = {layer[0] for layer in footprint.get("courtyard_layers") or ()}
    return frozenset(sides or {"B" if footprint.get("layer") == "B.Cu" else "F"})


def _hole_polygons(pose: dict[str, float], footprint: dict[str, Any]
                   ) -> list[list[tuple[float, float]]]:
    """The footprint's drilled pads placed at ``pose``: the only part that reaches the other side."""
    return [[_local_to_board(point["x_mm"], point["y_mm"], pose) for point in polygon]
            for polygon in footprint.get("through_hole_polygons") or []]


def _conflict_polygon_pairs(first: dict[str, Any], first_pose: dict[str, float],
                            first_polygons: list[list[tuple[float, float]]],
                            second: dict[str, Any], second_pose: dict[str, float],
                            second_polygons: list[list[tuple[float, float]]],
                            ) -> list[tuple[list[list[tuple[float, float]]],
                                            list[list[tuple[float, float]]]]]:
    """The polygon sets two footprints must keep apart.

    On a shared side that is the two envelopes.  On opposite sides only a drilled pad reaches
    through the board, so each footprint's through-hole pads are tested against the other's
    envelope (KiCad's ``pth_inside_courtyard`` / ``npth_inside_courtyard``) and an SMD part may
    sit directly above an SMD part on the other side.
    """
    if _footprint_sides(first) & _footprint_sides(second):
        return [(first_polygons, second_polygons)]
    pairs = []
    if holes := _hole_polygons(first_pose, first):
        pairs.append((holes, second_polygons))
    if holes := _hole_polygons(second_pose, second):
        pairs.append((first_polygons, holes))
    return pairs


def _footprints_collide(first: dict[str, Any], first_pose: dict[str, float],
                        first_polygons: list[list[tuple[float, float]]],
                        second: dict[str, Any], second_pose: dict[str, float],
                        second_polygons: list[list[tuple[float, float]]],
                        clearance: float = 0.0) -> bool:
    """Side-aware envelope collision; see :func:`_conflict_polygon_pairs`."""
    return any(_envelopes_collide(left, right, clearance)
               for left, right in _conflict_polygon_pairs(first, first_pose, first_polygons,
                                                          second, second_pose, second_polygons))


def _keepout_applies(keepout: dict[str, Any], footprint: dict[str, Any]) -> bool:
    """A footprint keepout binds the footprints on the sides its copper layers name."""
    if not keepout.get("forbid", {}).get("footprints"):
        return False
    layers = set(keepout.get("layers") or ([keepout["layer"]] if keepout.get("layer") else []))
    if not layers or layers & {"*.Cu", "F&B.Cu"}:
        return True
    return any(f"{side}.Cu" in layers for side in _footprint_sides(footprint))


def _board_keepout_collision(keepouts: list[dict[str, Any]], footprint: dict[str, Any],
                             polygons: list[list[tuple[float, float]]], clearance: float) -> bool:
    """Whether a placed envelope enters a board keepout that forbids its side's footprints."""
    return any(len(keepout.get("outline") or []) >= 3 and _keepout_applies(keepout, footprint) and
               _envelopes_collide(polygons, [[(point["x_mm"], point["y_mm"])
                                              for point in keepout["outline"]]], clearance)
               for keepout in keepouts)


def _footprint_keepout_polygon(keepout: dict[str, Any], pose: dict[str, float]
                               ) -> list[tuple[float, float]]:
    outline = keepout.get("outline") or []
    if len(outline) < 3:
        return []
    return [_local_to_board(float(point["x_mm"]), float(point["y_mm"]), pose)
            for point in outline]


def _embedded_keepout_collision(footprints: dict[str, dict[str, Any]],
                                poses: dict[str, dict[str, float]], object_id: str,
                                candidate_polygons: list[list[tuple[float, float]]],
                                clearance: float,
                                other_ids: set[str] | None = None) -> bool:
    """Check footprint-embedded keepouts against a candidate and already placed objects."""
    candidate = footprints[object_id]
    ids = set(other_ids) if other_ids is not None else set(poses)
    ids.discard(object_id)
    for owner_id in ids:
        owner = footprints[owner_id]
        for keepout in owner.get("footprint_keepouts", []):
            polygon = _footprint_keepout_polygon(keepout, poses[owner_id])
            if (polygon and _keepout_applies(keepout, candidate) and
                    _envelopes_collide(candidate_polygons, [polygon], clearance)):
                return True
    for keepout in candidate.get("footprint_keepouts", []):
        keepout_polygon = _footprint_keepout_polygon(keepout, poses[object_id])
        if not keepout_polygon:
            continue
        for other_id in ids:
            if (_keepout_applies(keepout, footprints[other_id]) and
                    _envelopes_collide([keepout_polygon],
                                       _envelope_polygons(poses[other_id], footprints[other_id]),
                                       clearance)):
                return True
    return False


def _fixed(footprint: dict[str, Any]) -> bool:
    anchor = footprint.get("layout_anchor") or {}
    return bool(footprint["locked"] or (anchor and not anchor.get("free_axis")))


def _axis_movable(footprint: dict[str, Any], axis: str) -> bool:
    if footprint["locked"]:
        return False
    anchor = footprint.get("layout_anchor") or {}
    return not anchor or anchor.get("free_axis") == axis


def _rotation_candidates(footprint: dict[str, Any], pose: dict[str, float]) -> tuple[float, ...]:
    """Enumerate deterministic rotation poses, honoring an explicit input domain."""
    if footprint.get("locked") or footprint.get("layout_anchor"):
        return (float(pose["rotation_deg"]) % 360.0,)
    allowed = footprint.get("allowed_rotation_codes")
    if isinstance(allowed, list) and allowed:
        normalized: list[float] = []
        for value in allowed:
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
                rotation = float(value) % 360.0
                if rotation not in normalized:
                    normalized.append(rotation)
        if normalized:
            return tuple(normalized)
    base = float(pose["rotation_deg"]) % 360.0
    return tuple((base + angle) % 360.0 for angle in (0.0, 90.0, 180.0, 270.0))


def _resolve_footprint(footprints: dict[str, dict[str, Any]], by_reference: dict[str, list[str]],
                       object_id: Any = None, reference: Any = None, label: str = "constraint") -> str:
    resolved = str(object_id or "")
    if resolved:
        if resolved not in footprints:
            raise ValueError(f"{label} object_id does not identify a footprint")
        return resolved
    matches = by_reference.get(str(reference or ""), [])
    if len(matches) != 1:
        raise ValueError(f"{label} reference must resolve to exactly one footprint")
    return matches[0]


def _candidate_offsets(max_radius: int) -> Iterator[tuple[int, int]]:
    yield 0, 0
    for radius in range(1, max_radius + 1):
        for dx in range(-radius, radius + 1):
            yield dx, -radius
            yield dx, radius
        for dy in range(-radius + 1, radius):
            yield -radius, dy
            yield radius, dy


def _axis_offsets(max_radius: int, axis: str) -> Iterator[tuple[int, int]]:
    """Offsets along one axis, nearest first, in the same order of distance as the rings."""
    yield 0, 0
    for radius in range(1, max_radius + 1):
        for step in (-radius, radius):
            yield (step, 0) if axis == "x" else (0, step)


def _placement_inside_board(footprint: dict[str, Any], pose: dict[str, float], board: dict[str, float] | None,
                            board_outline: list[tuple[float, float]] | None, clearance: float) -> bool:
    if board is None:
        return (footprint.get("layout_anchor") or {}).get("kind") != "antenna_edge_anchor"
    if board_outline is None:
        # In pre-board mode this is only the bounded search window, never authoritative mechanical
        # containment.  Keeping candidate envelopes inside it prevents force/legalization drift
        # from exporting an otherwise valid relative layout outside the imported object cluster.
        if (footprint.get("layout_anchor") or {}).get("kind") == "antenna_edge_anchor":
            return False
        bbox = polygons_bbox(_envelope_polygons(pose, footprint), clearance)
        return (bbox[0] >= board["min_x_mm"] and bbox[1] >= board["min_y_mm"] and
                bbox[2] <= board["max_x_mm"] and bbox[3] <= board["max_y_mm"])
    anchor = footprint.get("layout_anchor") or {}
    if anchor.get("kind") != "antenna_edge_anchor":
        return _envelope_inside_board(_envelope_polygons(pose, footprint), board, board_outline, clearance)
    land = _role_polygons(pose, footprint, "land_pattern")
    body = (_constraint_polygons(anchor.get("body_envelope"), pose) or
            _role_polygons(pose, footprint, "assembly_body"))
    if not land or not body:
        return False
    if not (_envelope_inside_board(land, board, board_outline, clearance) and
            _envelope_inside_board(body, board, board_outline, 0.0)):
        return False
    antenna_region = _constraint_polygons(anchor.get("antenna_region"), pose)
    board_edges = list(zip(board_outline, board_outline[1:] + board_outline[:1]))
    if antenna_region and any(point_in_polygon(point, board_outline, include_boundary=False) and
                              not any(point_on_segment(point, start, end) for start, end in board_edges)
                              for polygon in antenna_region for point in polygon):
        return False
    side = anchor["side"]
    feature = anchor["anchor_feature"]
    offset = float(feature["offset_mm"])
    local = (offset, 0.0) if feature["axis"] == "x" else (0.0, offset)
    point = _local_to_board(local[0], local[1], pose)
    expected = board["min_y_mm"] if side == "top" else board["max_y_mm"] if side == "bottom" else \
        board["min_x_mm"] if side == "left" else board["max_x_mm"]
    return abs((point[1] if side in {"top", "bottom"} else point[0]) - expected) <= 1e-6
