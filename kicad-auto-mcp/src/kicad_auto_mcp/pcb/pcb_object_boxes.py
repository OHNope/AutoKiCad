"""Bounding boxes of board objects, for region filters."""

from __future__ import annotations

from typing import Any

from ..core.geometry import copper_path, pad_world_bbox, path_points

Box = tuple[float, float, float, float]


def object_bbox(kind: str, item: dict[str, Any]) -> Box | None:
    """A conservative board-space bounding box of one graph object."""
    if kind == "pads":
        if item.get("position") and item.get("size"):
            return pad_world_bbox(item)
    if kind == "footprints":
        bbox = item.get("bbox")
        if isinstance(bbox, dict):
            keys = ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm")
            if all(isinstance(bbox.get(key), (int, float)) for key in keys):
                return tuple(float(bbox[key]) for key in keys)  # type: ignore[return-value]
        point = item.get("position") or {}
        if point:
            x, y = float(point["x_mm"]), float(point["y_mm"])
            return (x, y, x, y)
    if kind in {"tracks", "arcs"}:
        if isinstance(item.get("start"), dict) and isinstance(item.get("end"), dict):
            radius = float(item.get("width_mm") or 0) / 2
            points = path_points(copper_path(item))
            xs, ys = [point[0] for point in points], [point[1] for point in points]
            return (min(xs) - radius, min(ys) - radius, max(xs) + radius, max(ys) + radius)
    if kind == "vias":
        point, radius = item.get("position") or {}, float(item.get("size_mm") or 0) / 2
        if point:
            x, y = float(point["x_mm"]), float(point["y_mm"])
            return (x - radius, y - radius, x + radius, y + radius)
    outline = item.get("outline")
    if isinstance(outline, list) and outline:
        points = [point for point in outline if isinstance(point, dict) and "x_mm" in point and "y_mm" in point]
        if points:
            xs, ys = [float(point["x_mm"]) for point in points], [float(point["y_mm"]) for point in points]
            return (min(xs), min(ys), max(xs), max(ys))
    return None


def boxes_intersect(left: Box | None, right: Box) -> bool:
    if left is None:
        return False
    return not (left[2] < right[0] or left[0] > right[2] or left[3] < right[1] or left[1] > right[3])
