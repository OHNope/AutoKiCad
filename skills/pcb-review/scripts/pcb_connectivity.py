#!/usr/bin/env python3
"""Deterministic track/via connectivity checks over pcb_review_graph.v1.

Copper objects are compared as real shapes carrying their conductor width, because KiCad joins
copper that physically overlaps: a track whose centreline stops short of a pad centre is still
connected when the copper itself overlaps. A centreline-only test reports such nets as broken.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import DisjointSet  # noqa: E402

SCHEMA = "pcb_connectivity.v1"
GRAPH_SCHEMA = "pcb_review_graph.v1"
COPPER_LAYERS = ("F.Cu", "B.Cu")
TOUCH_TOLERANCE_MM = 1e-6
# Pad shapes whose copper outline is approximated by their bounding rectangle.
APPROXIMATED_PAD_SHAPES = {"roundrect", "trapezoid", "custom"}


def _point(x: float, y: float) -> dict[str, float]:
    return {"x_mm": x, "y_mm": y}


def _rotate(point: dict[str, float], origin: dict[str, float], degrees: float) -> dict[str, float]:
    """Rotate by a KiCad angle: counter-clockwise as drawn, so clockwise in y-down file space."""
    radians = math.radians(-degrees)
    dx, dy = point["x_mm"] - origin["x_mm"], point["y_mm"] - origin["y_mm"]
    return _point(origin["x_mm"] + dx * math.cos(radians) - dy * math.sin(radians),
                  origin["y_mm"] + dx * math.sin(radians) + dy * math.cos(radians))


def _distance_point_point(first: dict[str, float], second: dict[str, float]) -> float:
    return math.hypot(first["x_mm"] - second["x_mm"], first["y_mm"] - second["y_mm"])


def _distance_point_segment(point: dict[str, float], start: dict[str, float],
                            end: dict[str, float]) -> float:
    dx, dy = end["x_mm"] - start["x_mm"], end["y_mm"] - start["y_mm"]
    length_squared = dx * dx + dy * dy
    if length_squared <= 0.0:
        return _distance_point_point(point, start)
    ratio = ((point["x_mm"] - start["x_mm"]) * dx + (point["y_mm"] - start["y_mm"]) * dy) / length_squared
    ratio = max(0.0, min(1.0, ratio))
    return _distance_point_point(point, _point(start["x_mm"] + ratio * dx,
                                               start["y_mm"] + ratio * dy))


def _segments_cross(first: tuple[dict[str, float], dict[str, float]],
                    second: tuple[dict[str, float], dict[str, float]]) -> bool:
    def orientation(a: dict[str, float], b: dict[str, float], c: dict[str, float]) -> float:
        return ((b["x_mm"] - a["x_mm"]) * (c["y_mm"] - a["y_mm"])
                - (b["y_mm"] - a["y_mm"]) * (c["x_mm"] - a["x_mm"]))

    a, b = first
    c, d = second
    return orientation(a, b, c) * orientation(a, b, d) < 0.0 \
        and orientation(c, d, a) * orientation(c, d, b) < 0.0


def _distance_segment_segment(first: tuple[dict[str, float], dict[str, float]],
                              second: tuple[dict[str, float], dict[str, float]]) -> float:
    if _segments_cross(first, second):
        return 0.0
    return min(_distance_point_segment(first[0], *second), _distance_point_segment(first[1], *second),
               _distance_point_segment(second[0], *first), _distance_point_segment(second[1], *first))


def _point_inside_polygon(point: dict[str, float], polygon: list[dict[str, float]]) -> bool:
    inside = False
    count = len(polygon)
    for index in range(count):
        current, following = polygon[index], polygon[(index + 1) % count]
        if (current["y_mm"] > point["y_mm"]) != (following["y_mm"] > point["y_mm"]):
            span = following["y_mm"] - current["y_mm"]
            crossing = current["x_mm"] + (point["y_mm"] - current["y_mm"]) / span * (
                following["x_mm"] - current["x_mm"])
            if point["x_mm"] < crossing:
                inside = not inside
    return inside


def _polygon_edges(polygon: list[dict[str, float]]) -> list[tuple[dict[str, float], dict[str, float]]]:
    return [(polygon[index], polygon[(index + 1) % len(polygon)]) for index in range(len(polygon))]


def _distance_segment_polygon(segment: tuple[dict[str, float], dict[str, float]],
                              polygon: list[dict[str, float]]) -> float:
    if _point_inside_polygon(segment[0], polygon) or _point_inside_polygon(segment[1], polygon):
        return 0.0
    return min(_distance_segment_segment(segment, edge) for edge in _polygon_edges(polygon))


def _distance_polygon_polygon(first: list[dict[str, float]],
                              second: list[dict[str, float]]) -> float:
    if any(_point_inside_polygon(point, second) for point in first) \
            or any(_point_inside_polygon(point, first) for point in second):
        return 0.0
    return min(_distance_segment_segment(left, right)
               for left in _polygon_edges(first) for right in _polygon_edges(second))


def _shape_distance(first: dict[str, Any], second: dict[str, Any]) -> float:
    """Gap between two copper outlines: centre-geometry distance minus both conductor radii."""
    if first["kind"] == "capsule" and second["kind"] == "capsule":
        core = _distance_segment_segment(first["segment"], second["segment"])
    elif first["kind"] == "capsule":
        core = _distance_segment_polygon(first["segment"], second["polygon"])
    elif second["kind"] == "capsule":
        core = _distance_segment_polygon(second["segment"], first["polygon"])
    else:
        core = _distance_polygon_polygon(first["polygon"], second["polygon"])
    return core - first["radius"] - second["radius"]


def _shape_bbox(shape: dict[str, Any]) -> tuple[float, float, float, float]:
    points = list(shape["segment"]) if shape["kind"] == "capsule" else shape["polygon"]
    radius = shape["radius"]
    return (min(item["x_mm"] for item in points) - radius,
            min(item["y_mm"] for item in points) - radius,
            max(item["x_mm"] for item in points) + radius,
            max(item["y_mm"] for item in points) + radius)


def _bboxes_apart(first: tuple[float, float, float, float],
                  second: tuple[float, float, float, float]) -> bool:
    return (first[2] + TOUCH_TOLERANCE_MM < second[0] or second[2] + TOUCH_TOLERANCE_MM < first[0]
            or first[3] + TOUCH_TOLERANCE_MM < second[1] or second[3] + TOUCH_TOLERANCE_MM < first[1])


def _capsule(start: dict[str, float], end: dict[str, float], radius: float) -> dict[str, Any]:
    return {"kind": "capsule", "segment": (start, end), "radius": max(radius, 0.0)}


def _polygon_shape(points: list[dict[str, float]]) -> dict[str, Any]:
    return {"kind": "polygon", "polygon": points, "radius": 0.0}


def _copper_stack(pads: list[dict[str, Any]], tracks: list[dict[str, Any]],
                  vias: list[dict[str, Any]]) -> tuple[str, ...]:
    """The board's copper layers in stack order, from every layer its copper names.

    pcb_review_graph.v1 carries no layer table, so inner layers are known from the tracks, vias
    and pads that use them; an inner layer nothing uses cannot change connectivity.
    """
    names = set(COPPER_LAYERS)
    names.update(str(t.get("layer")) for t in tracks if str(t.get("layer", "")).endswith(".Cu"))
    for item in [*vias, *pads]:
        names.update(layer for layer in item.get("layers", [])
                     if str(layer).endswith(".Cu") and layer != "*.Cu")

    def inner_index(name: str) -> int:
        digits = name[2:-3]
        return int(digits) if digits.isdigit() else 0

    inner = sorted((name for name in names if name.startswith("In")), key=inner_index)
    return ("F.Cu", *inner, "B.Cu")


def _pad_layers(pad: dict[str, Any], stack: tuple[str, ...] = COPPER_LAYERS) -> set[str]:
    layers = set(pad.get("layers", []))
    if "*.Cu" in layers or pad.get("pad_type") == "thru_hole":
        return set(stack)
    return layers & set(stack)


def _via_layers(via: dict[str, Any], stack: tuple[str, ...]) -> set[str]:
    """A via joins every copper layer between its two end layers: a through via (F.Cu-B.Cu)
    reaches the inner layers too, a blind or buried via only its own span."""
    ends = [stack.index(layer) for layer in via.get("layers", []) if layer in stack]
    if len(ends) < 2:
        return set(stack)
    return set(stack[min(ends):max(ends) + 1])


def _pad_shape(pad: dict[str, Any]) -> dict[str, Any]:
    """Approximate one pad's copper outline in board coordinates."""
    center = pad["position"]
    size = pad.get("size") or {"x_mm": 0.0, "y_mm": 0.0}
    width, height = size["x_mm"], size["y_mm"]
    rotation = float(pad.get("rotation_deg", 0.0) or 0.0)
    shape = str(pad.get("shape", ""))
    if shape == "circle" or (shape == "oval" and math.isclose(width, height, abs_tol=1e-9)):
        return _capsule(center, center, max(width, height) / 2)
    if shape == "oval":
        radius = min(width, height) / 2
        span = abs(width - height) / 2
        offset = _point(span, 0.0) if width > height else _point(0.0, span)
        start = _rotate(_point(center["x_mm"] - offset["x_mm"], center["y_mm"] - offset["y_mm"]),
                        center, rotation)
        end = _rotate(_point(center["x_mm"] + offset["x_mm"], center["y_mm"] + offset["y_mm"]),
                      center, rotation)
        return _capsule(start, end, radius)
    corners = [_point(center["x_mm"] + dx * width / 2, center["y_mm"] + dy * height / 2)
               for dx, dy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    return _polygon_shape([_rotate(corner, center, rotation) for corner in corners])


def _net_nodes(pads: list[dict[str, Any]], tracks: list[dict[str, Any]],
               vias: list[dict[str, Any]],
               stack: tuple[str, ...] = COPPER_LAYERS) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for pad in pads:
        nodes.append({"kind": "pad", "value": pad, "layers": _pad_layers(pad, stack),
                      "shape": _pad_shape(pad)})
    for track in tracks:
        nodes.append({"kind": "track", "value": track, "layers": {track["layer"]},
                      "shape": _capsule(track["start"], track["end"],
                                        float(track.get("width_mm", 0.0)) / 2)})
    for via in vias:
        nodes.append({"kind": "via", "value": via, "layers": _via_layers(via, stack),
                      "shape": _capsule(via["position"], via["position"],
                                        float(via.get("size_mm", 0.0)) / 2)})
    for node in nodes:
        node["bbox"] = _shape_bbox(node["shape"])
    return nodes


def analyze(graph: dict[str, Any]) -> dict[str, Any]:
    if graph.get("schema_version") != GRAPH_SCHEMA:
        raise ValueError(f"connectivity analyzer requires {GRAPH_SCHEMA}")
    objects = graph.get("objects", {})
    pads = [item for item in objects.get("pads", [])
            if item.get("net_code", -1) > 0 and item.get("pad_type") != "np_thru_hole"]
    tracks = [item for item in objects.get("tracks", []) if item.get("net", -1) > 0]
    vias = [item for item in objects.get("vias", []) if item.get("net", -1) > 0]
    arcs = [item for item in objects.get("arcs", []) if item.get("net", -1) > 0]
    zones = [item for item in objects.get("zones", []) if item.get("net", -1) > 0]
    stack = _copper_stack(pads, tracks, vias)
    net_names = {item["code"]: item.get("name", "") for item in objects.get("nets", [])}
    net_codes = sorted({item["net_code"] for item in pads})
    results: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    approximated: set[str] = set()

    for net in net_codes:
        net_pads = [item for item in pads if item["net_code"] == net]
        net_tracks = [item for item in tracks if item["net"] == net]
        net_vias = [item for item in vias if item["net"] == net]
        reasons = []
        if any(item["net"] == net for item in arcs):
            reasons.append("arc_copper")
        if any(item["net"] == net for item in zones):
            reasons.append("zone_copper")
        if reasons:
            unsupported.append({"net_code": net, "net_name": net_names.get(net, ""),
                                "reasons": reasons})
            results.append({"net_code": net, "net_name": net_names.get(net, ""), "status": "unknown",
                            "pad_count": len(net_pads), "island_count": None, "islands": [],
                            "unsupported_reasons": reasons})
            continue

        approximated.update(item.get("shape", "") for item in net_pads
                            if item.get("shape") in APPROXIMATED_PAD_SHAPES)
        nodes = _net_nodes(net_pads, net_tracks, net_vias, stack)
        joined = DisjointSet(range(len(nodes)))
        find, union = joined.find, joined.union
        for left in range(len(nodes)):
            for right in range(left + 1, len(nodes)):
                first, second = nodes[left], nodes[right]
                if find(left) == find(right) or not (first["layers"] & second["layers"]):
                    continue
                if _bboxes_apart(first["bbox"], second["bbox"]):
                    continue
                if _shape_distance(first["shape"], second["shape"]) <= TOUCH_TOLERANCE_MM:
                    union(left, right)

        pad_groups: dict[int, list[str]] = {}
        for index, node in enumerate(nodes):
            if node["kind"] == "pad":
                pad_groups.setdefault(find(index), []).append(node["value"]["object_id"])
        islands = sorted((sorted(items) for items in pad_groups.values()), key=lambda item: item[0])
        status = "pass" if len(islands) <= 1 else "fail"
        results.append({"net_code": net, "net_name": net_names.get(net, ""), "status": status,
                        "pad_count": len(net_pads), "island_count": len(islands), "islands": islands,
                        "track_count": len(net_tracks), "via_count": len(net_vias),
                        "unsupported_reasons": []})

    failed = [item for item in results if item["status"] == "fail"]
    unknown = [item for item in results if item["status"] == "unknown"]
    # A known disconnection outranks an unreadable net: rolling up to "unknown" would hide a
    # blocking result behind a net this analyzer simply cannot evaluate.
    status = "fail" if failed else "unknown" if unknown else "pass"
    limitations = ["Filled-zone and arc copper connectivity is fail-closed as unknown.",
                   "Pad copper is modelled as a rectangle, circle or stadium; mask and paste "
                   "layers are ignored."]
    if approximated:
        limitations.append("Bounding rectangles approximate these pad shapes: "
                           + ", ".join(sorted(approximated)) + ".")
    return {
        "schema_version": SCHEMA, "status": status,
        "summary": {"net_count": len(results),
                    "pass": sum(item["status"] == "pass" for item in results),
                    "fail": len(failed), "unknown": len(unknown)},
        "nets": results, "disconnected_nets": failed, "unsupported": unsupported,
        "limitations": limitations,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("graph")
    parser.add_argument("--output")
    args = parser.parse_args()
    result = analyze(json.loads(Path(args.graph).read_text(encoding="utf-8")))
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
