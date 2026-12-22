from __future__ import annotations

import hashlib
import json
import math
import os
import pickle
import tempfile
import threading
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from ..core.sexpr_lite import (Symbol, atom as _atom, child as _child, children as _children, dumps,
                               loads, number as _number, tag as _tag, xy_mm as _xy)
from .pcb_contracts import DOCUMENTATION_LAYERS, SILKSCREEN_LAYERS
from .pcb_copper_text import copper_text_layers
from .pcb_footprint_transform import AFFINE_FOOTPRINT_VERSION, footprint_pose, set_footprint_pose
from ..core.cli import resave_pcb_native
from ..core.zone_fill import teardrop_type
from .pcb_track_overlap import TrackSeg, uncovered_pieces
from ..core.hash_utils import file_sha256, sha256_ref
from ..core.fileio import write_text_atomic
from ..core.geometry import (place_point, point_in_polygon, polygon_edges, polygon_points,
                             polygon_twice_area, segments_intersect)
from .pcb_footprint_envelope import (SILK_LAYERS, disk_polygon, expanded_rectangle,
                                     extend_envelope, stroke_polygon)
from ..core.profiling import count as profile_count, stage as profile_stage


PCB_GRAPH_SCHEMA = "pcb_graph.v1"
ALLOWED_OPERATIONS = {
    "add_track", "update_track_width", "set_copper_locked", "remove_track", "add_via", "remove_via",
    "move_footprint", "rotate_footprint", "place_footprint",
    "set_footprint_locked", "move_footprint_field",
    "add_arc_track", "remove_arc_track", "add_board_outline", "add_board_outline_arc",
    "remove_board_edge", "add_zone", "update_zone", "remove_zone", "fill_zones",
    "add_keepout_area", "add_board_text", "update_board_text", "remove_board_text",
    "set_footprint_attributes", "remove_footprint", "remove_board_graphics",
    "set_footprint_side", "set_pad_zone_connection",
}


def _copper_locked(node: list[Any]) -> bool:
    """KiCad copper lock: ``(locked yes)`` (KiCad 7+) or the older bare ``locked`` atom."""
    child = _child(node, "locked")
    if child is not None:
        return len(child) < 2 or _tag(child[1]) in {"yes", "true"}
    return any(_tag(item) == "locked" for item in node[1:] if not isinstance(item, list))


def node_uuid(node: list[Any]) -> str:
    return str(_atom(node, "uuid") or _atom(node, "tstamp"))


def load_board(path: Path) -> list[Any]:
    return _load_text(path.read_text(encoding="utf-8"))


def _load_text(text: str) -> list[Any]:
    root = loads(text)
    if not isinstance(root, list) or not root or _tag(root[0]) != "kicad_pcb":
        raise ValueError("file does not contain a kicad_pcb root")
    return root


def _decode_board_bytes(data: bytes) -> str:
    """Decode board bytes exactly as ``Path.read_text(encoding="utf-8")`` would.

    ``read_text`` applies universal-newline translation; decoding the bytes already read for
    hashing must match it so a cached and a fresh parse see the same text.
    """
    text = data.decode("utf-8")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def _net_names(root: list[Any]) -> dict[int, str]:
    legacy = {int(_number(item[1])): str(item[2]) for item in _children(root, "net") if len(item) > 2}
    named: set[str] = set()
    for footprint in _children(root, "footprint"):
        for pad in _children(footprint, "pad"):
            net = _child(pad, "net")
            if net and len(net) == 2 and isinstance(net[1], str) and net[1]:
                named.add(net[1])
    for kind in ("segment", "via", "arc", "zone"):
        for item in _children(root, kind):
            if kind == "zone" and _child(item, "keepout") is not None:
                continue
            net = _child(item, "net")
            if net and len(net) == 2 and isinstance(net[1], str) and net[1]:
                named.add(net[1])
            elif kind == "zone":
                name = _atom(item, "net_name")
                if name:
                    named.add(str(name))
    if not legacy:
        return {index: name for index, name in enumerate(sorted(named), start=1)}
    # Preserve explicit legacy codes and add any named-only nets without collisions.
    next_code = 1
    for name in sorted(named - set(legacy.values())):
        while next_code in legacy:
            next_code += 1
        legacy[next_code] = name
    return legacy


def board_copper_layers(root: list[Any]) -> list[str]:
    table = _child(root, "layers") or []
    layers = [str(item[1]) for item in table[1:]
              if isinstance(item, list) and len(item) > 2 and str(item[1]).endswith(".Cu")]
    return layers or ["F.Cu", "B.Cu"]


def _copper_layer_types(root: list[Any]) -> dict[str, str]:
    """KiCad's declared type per copper layer (``signal``/``power``/``mixed``/``jumper``)."""
    table = _child(root, "layers") or []
    return {str(item[1]): str(item[2]) for item in table[1:]
            if isinstance(item, list) and len(item) > 2 and str(item[1]).endswith(".Cu")}


def _zone_layers(node: list[Any], copper_layers: list[str]) -> list[str]:
    """Resolve a zone/keepout to its layer list; KiCad writes (layer ...) or (layers ...)."""
    listed = _child(node, "layers")
    names = [_tag(item) for item in listed[1:]] if listed else [_tag(_atom(node, "layer"))]
    resolved: list[str] = []
    for name in names:
        for layer in (copper_layers if name == "*.Cu" else [name]):
            if layer and layer not in resolved:
                resolved.append(layer)
    return resolved


def _node_net(node: list[Any], names: dict[int, str],
              reverse: dict[str, int]) -> tuple[int, str]:
    """Resolve a node's (net code, net name) against the root's prebuilt net tables.

    Building the table once per root matters: recomputing it per node walks the whole board
    each time (O(N^2) on KiCad 9+ files, which carry no legacy ``(net N name)`` table).
    """
    net_node = _child(node, "net")
    if not net_node or len(net_node) < 2:
        return -1, ""
    raw = net_node[1]
    if isinstance(raw, str):
        return reverse.get(raw, -1), raw
    code = int(_number(raw, -1))
    return code, names.get(code, "")


def _object_id(kind: str, node: list[Any], payload: dict[str, Any]) -> str:
    explicit = node_uuid(node)
    if explicit:
        return f"{kind}:{explicit}"
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]
    return f"{kind}:fp-{digest}"


def _property(node: list[Any], name: str) -> str:
    for item in _children(node, "property"):
        if len(item) > 2 and str(item[1]) == name:
            return str(item[2])
    for item in _children(node, "fp_text"):
        if len(item) > 2 and str(item[1]).lower() == name.lower():
            return str(item[2])
    return ""


def footprint_local_to_board(local: dict[str, float], origin: dict[str, float], rotation_deg: float) -> dict[str, float]:
    """Map footprint-local geometry to board coordinates.

    A KiCad rotation angle is counter-clockwise as drawn, and board files store y downwards,
    so the stored angle turns clockwise in file coordinates. Applying it as a plain positive
    rotation mirrors every rotated footprint's pads and courtyard about its origin.
    """
    x, y = place_point(local["x_mm"], local["y_mm"], (origin["x_mm"], origin["y_mm"]), rotation_deg)
    return {"x_mm": x, "y_mm": y}


def _unplace(board: dict[str, float], origin: dict[str, float], rotation_deg: float) -> dict[str, float]:
    """Map board coordinates back into footprint-local coordinates."""
    radians = math.radians(rotation_deg)
    dx = board["x_mm"] - origin["x_mm"]
    dy = board["y_mm"] - origin["y_mm"]
    return {"x_mm": dx * math.cos(radians) - dy * math.sin(radians),
            "y_mm": dx * math.sin(radians) + dy * math.cos(radians)}


def _zone_outline(node: list[Any]) -> list[dict[str, float]]:
    polygon = _child(node, "polygon")
    points = _child(polygon, "pts") if polygon else None
    return [{"x_mm": _number(item[1]), "y_mm": _number(item[2])}
            for item in (_children(points, "xy") if points else [])
            if len(item) >= 3]


def _filled(shape: list[Any], width: float) -> bool:
    """A primitive is filled when it says so.  Without ``(fill ...)`` (KiCad 5/6 custom pads) a
    polygon is always filled and a circle is filled at width 0, a ring otherwise."""
    fill = _atom(shape, "fill", default=None)
    if fill is None:
        return _tag(shape[0]) == "gr_poly" or width == 0.0
    return str(fill) in {"yes", "solid"}


def _custom_pad_primitives(pad_node: list[Any]) -> list[dict[str, Any]]:
    """A custom pad's ``(primitives ...)`` as copper shapes in the pad's own frame (mm, before the
    pad angle), each one of:

    * ``circle``: a disc of ``radius_mm`` grown by half ``width_mm`` (a filled ``gr_circle``);
    * ``segment``: ``start``-``end`` grown by half ``width_mm`` (``gr_line``, and each edge of an
      unfilled ``gr_rect`` / ``gr_poly``);
    * ``arc``: the arc through ``start``, ``mid``, ``end`` grown by half ``width_mm`` (``gr_arc``,
      and an unfilled ``gr_circle`` as two half-circles);
    * ``polygon``: the filled polygon ``points`` grown by half ``width_mm`` (a filled ``gr_poly``
      or ``gr_rect``).

    A ``gr_curve`` (Bezier) is not carried: the copper it adds reads as absent, never as present.
    """
    primitives = _child(pad_node, "primitives")
    shapes: list[dict[str, Any]] = []

    def point(node: list[Any]) -> dict[str, float]:
        return {"x_mm": _number(node[1]), "y_mm": _number(node[2])}

    def outline(points: list[dict[str, float]], width: float, filled: bool) -> None:
        if filled:
            shapes.append({"kind": "polygon", "points": points, "width_mm": width})
        else:
            shapes.extend({"kind": "segment", "start": first, "end": second, "width_mm": width}
                          for first, second in zip(points, points[1:] + points[:1]))

    for shape in (primitives[1:] if primitives else []):
        if not isinstance(shape, list) or not shape:
            continue
        kind = _tag(shape[0])
        width = _number(_atom(shape, "width")) or 0.0
        if kind == "gr_circle":
            center, end = point(_child(shape, "center")), point(_child(shape, "end"))
            radius = math.hypot(end["x_mm"] - center["x_mm"], end["y_mm"] - center["y_mm"])
            if _filled(shape, width):
                shapes.append({"kind": "circle", "center": center, "radius_mm": radius,
                               "width_mm": width})
            else:
                cx, cy = center["x_mm"], center["y_mm"]
                east, west = {"x_mm": cx + radius, "y_mm": cy}, {"x_mm": cx - radius, "y_mm": cy}
                for mid_y in (cy + radius, cy - radius):
                    shapes.append({"kind": "arc", "start": east, "mid": {"x_mm": cx, "y_mm": mid_y},
                                   "end": west, "width_mm": width})
        elif kind == "gr_line":
            shapes.append({"kind": "segment", "start": point(_child(shape, "start")),
                           "end": point(_child(shape, "end")), "width_mm": width})
        elif kind == "gr_arc":
            shapes.append({"kind": "arc", "start": point(_child(shape, "start")),
                           "mid": point(_child(shape, "mid")), "end": point(_child(shape, "end")),
                           "width_mm": width})
        elif kind == "gr_rect":
            first, second = point(_child(shape, "start")), point(_child(shape, "end"))
            corners = [first, {"x_mm": second["x_mm"], "y_mm": first["y_mm"]}, second,
                       {"x_mm": first["x_mm"], "y_mm": second["y_mm"]}]
            outline(corners, width, _filled(shape, width))
        elif kind == "gr_poly":
            outline([point(item) for item in _children(_child(shape, "pts"), "xy")], width,
                    _filled(shape, width))
    return shapes


def _custom_pad_size(anchor: dict[str, float], primitives: list[dict[str, Any]]) -> dict[str, float]:
    """A custom pad's copper extent, as a box centred on the pad origin.

    ``(size ...)`` of a custom pad is only its anchor; the copper is the anchor plus every
    primitive, which routinely reaches past it (a solder jumper's rounded half-pads are 1.5 mm
    tall on a 0.5 mm anchor). Box consumers model a pad as a centred box, so the box is widened
    to the farthest copper on each axis -- conservative, never smaller.
    """
    half_x, half_y = anchor["x_mm"] / 2, anchor["y_mm"] / 2
    for shape in primitives:
        grow = shape["width_mm"] / 2
        if shape["kind"] == "circle":
            grow += shape["radius_mm"]
            points = [shape["center"]]
        elif shape["kind"] == "polygon":
            points = shape["points"]
        else:
            points = [shape[key] for key in ("start", "mid", "end") if key in shape]
        for item in points:
            half_x = max(half_x, abs(item["x_mm"]) + grow)
            half_y = max(half_y, abs(item["y_mm"]) + grow)
    return {"x_mm": round(2 * half_x, 6), "y_mm": round(2 * half_y, 6)}


def _footprint_keepout(node: list[Any], footprint_id: str, position: dict[str, float],
                       rotation: float, source_path: Path, source_hash: str,
                       affine: bool = False) -> dict[str, Any] | None:
    """Normalize a keepout zone embedded inside one footprint.

    KiCad stores the embedded zone polygon in board coordinates even though the zone follows the
    footprint pose.  Persist both local and current placed coordinates so placement and routing
    can transform the obstacle with the owning footprint while diagnostics remain inspectable.
    """
    keepout_node = _child(node, "keepout")
    outline = _zone_outline(node)
    if keepout_node is None or len(outline) < 3:
        return None
    layers_node = _child(node, "layers")
    layer = str(_atom(node, "layer") or "")
    # KiCad writes a single-layer keepout as (layer "F.Cu"); every consumer reads ``layers``,
    # and an empty list there made the judges treat the keepout as on no layer at all.
    layers = [str(item) for item in layers_node[1:]] if layers_node else ([layer] if layer else [])
    policy = {name: str(_atom(keepout_node, name)) == "not_allowed"
              for name in ("tracks", "vias", "pads", "copperpour", "footprints")}
    local_outline = outline if affine else [_unplace(point, position, rotation) for point in outline]
    placed_outline = ([footprint_local_to_board(point, position, rotation) for point in outline]
                      if affine else outline)
    payload = {"owner_footprint_id": footprint_id, "layers": layers, "layer": layer,
               "outline": local_outline, "forbid": policy}
    return {
        "object_id": _object_id("footprint_keepout", node, payload),
        "kicad_uuid": node_uuid(node), "owner_footprint_id": footprint_id,
        "coordinate_system": "footprint_local", "layers": layers, "layer": layer,
        "outline": local_outline, "placed_outline": placed_outline, "forbid": policy,
        "provenance": {"fact_domain": "footprint_file", "source_kind": "footprint_zone_keepout",
                        "source_path": str(source_path.resolve()), "source_sha256": source_hash},
    }




def _graphic_points(node: list[Any]) -> list[dict[str, float]]:
    points = [point for name in ("start", "mid", "end", "center") if (point := _xy(node, name))]
    pts = _child(node, "pts")
    if pts:
        points.extend({"x_mm": _number(item[1]), "y_mm": _number(item[2])}
                      for item in _children(pts, "xy") if len(item) >= 3)
    return points


def _local_bbox(points: list[dict[str, float]]) -> dict[str, float] | None:
    if not points:
        return None
    return {"min_x_mm": min(point["x_mm"] for point in points),
            "min_y_mm": min(point["y_mm"] for point in points),
            "max_x_mm": max(point["x_mm"] for point in points),
            "max_y_mm": max(point["y_mm"] for point in points)}


def _placed_bbox(local_bbox: dict[str, float], position: dict[str, float], rotation: float) -> dict[str, float]:
    corners = [footprint_local_to_board({"x_mm": x, "y_mm": y}, position, rotation)
               for x in (local_bbox["min_x_mm"], local_bbox["max_x_mm"])
               for y in (local_bbox["min_y_mm"], local_bbox["max_y_mm"])]
    return _local_bbox(corners) or local_bbox


def _rectangle_polygon(bbox: dict[str, float]) -> list[dict[str, float]]:
    return [
        {"x_mm": bbox["min_x_mm"], "y_mm": bbox["min_y_mm"]},
        {"x_mm": bbox["max_x_mm"], "y_mm": bbox["min_y_mm"]},
        {"x_mm": bbox["max_x_mm"], "y_mm": bbox["max_y_mm"]},
        {"x_mm": bbox["min_x_mm"], "y_mm": bbox["max_y_mm"]},
    ]


def _placed_polygons(polygons: list[list[dict[str, float]]], position: dict[str, float],
                     rotation: float) -> list[list[dict[str, float]]]:
    return [[footprint_local_to_board(point, position, rotation) for point in polygon] for polygon in polygons]


def _polygon_twice_area(points: list[dict[str, float]]) -> float:
    return polygon_twice_area(polygon_points(points))


def _multipolygon_reason(polygons: list[list[dict[str, float]]]) -> str | None:
    tuple_polygons = [[(point["x_mm"], point["y_mm"]) for point in polygon] for polygon in polygons]
    for polygon in tuple_polygons:
        edges = list(zip(polygon, polygon[1:] + polygon[:1]))
        for index, (start, end) in enumerate(edges):
            for other_index in range(index + 1, len(edges)):
                if other_index == index + 1 or (index == 0 and other_index == len(edges) - 1):
                    continue
                if segments_intersect(start, end, *edges[other_index]):
                    return "self_intersecting_polygon"
    for index, first in enumerate(tuple_polygons):
        for other_index in range(index + 1, len(tuple_polygons)):
            second = tuple_polygons[other_index]
            if any(segments_intersect(a, b, c, d)
                   for a, b in polygon_edges(first) for c, d in polygon_edges(second)):
                return "intersecting_contours"
            if (point_in_polygon(first[0], second, include_boundary=False) or
                    point_in_polygon(second[0], first, include_boundary=False)):
                return "nested_contours_require_hole_semantics"
    return None


def _normalize_polygon(points: list[dict[str, float]]) -> list[dict[str, float]] | None:
    normalized = [{"x_mm": round(point["x_mm"], 9), "y_mm": round(point["y_mm"], 9)}
                  for point in points]
    if len(normalized) > 1 and normalized[0] == normalized[-1]:
        normalized.pop()
    if len(normalized) < 3 or len({(point["x_mm"], point["y_mm"]) for point in normalized}) < 3:
        return None
    if abs(_polygon_twice_area(normalized)) < 1e-9:
        return None
    return normalized


def _line_polygons(lines: list[list[Any]]) -> tuple[list[list[dict[str, float]]], list[str]]:
    adjacency: dict[tuple[float, float], list[tuple[float, float]]] = {}
    unused: set[tuple[tuple[float, float], tuple[float, float]]] = set()
    for line in lines:
        start, end = _xy(line, "start"), _xy(line, "end")
        if not start or not end:
            return [], ["incomplete_line_segment"]
        first = (round(start["x_mm"], 9), round(start["y_mm"], 9))
        second = (round(end["x_mm"], 9), round(end["y_mm"], 9))
        if first == second:
            return [], ["zero_length_line_segment"]
        edge = tuple(sorted((first, second)))
        if edge in unused:
            return [], ["duplicate_line_segment"]
        unused.add(edge)
        adjacency.setdefault(first, []).append(second)
        adjacency.setdefault(second, []).append(first)
    if any(len(neighbors) != 2 for neighbors in adjacency.values()):
        return [], ["line_geometry_not_closed_or_branching"]

    polygons: list[list[dict[str, float]]] = []
    while unused:
        start = min(point for edge in unused for point in edge)
        current, previous = start, None
        points: list[tuple[float, float]] = []
        while True:
            points.append(current)
            choices = sorted(neighbor for neighbor in adjacency[current]
                             if tuple(sorted((current, neighbor))) in unused and neighbor != previous)
            if not choices:
                return [], ["line_geometry_not_closed"]
            following = choices[0]
            unused.remove(tuple(sorted((current, following))))
            if following == start:
                break
            if following in points:
                return [], ["line_geometry_self_connected"]
            previous, current = current, following
        polygon = _normalize_polygon([{"x_mm": x, "y_mm": y} for x, y in points])
        if polygon is None:
            return [], ["line_geometry_zero_area"]
        polygons.append(polygon)
    return polygons, []


def sample_arc(edge: dict[str, Any], maximum_step_deg: float = 5.0) -> tuple[list[dict[str, float]], float]:
    raw = [edge.get(name) for name in ("start", "mid", "end")]
    if any(item is None for item in raw):
        raise ValueError("arc requires start/mid/end")
    (start, middle, end) = raw
    x1, y1 = start["x_mm"], start["y_mm"]
    x2, y2 = middle["x_mm"], middle["y_mm"]
    x3, y3 = end["x_mm"], end["y_mm"]
    determinant = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(determinant) <= 1e-12:
        raise ValueError("arc points are collinear")
    ux = (((x1 * x1 + y1 * y1) * (y2 - y3) +
           (x2 * x2 + y2 * y2) * (y3 - y1) +
           (x3 * x3 + y3 * y3) * (y1 - y2)) / determinant)
    uy = (((x1 * x1 + y1 * y1) * (x3 - x2) +
           (x2 * x2 + y2 * y2) * (x1 - x3) +
           (x3 * x3 + y3 * y3) * (x2 - x1)) / determinant)
    radius = math.hypot(x1 - ux, y1 - uy)
    angles = [math.atan2(y - uy, x - ux) for x, y in ((x1, y1), (x2, y2), (x3, y3))]

    def positive(value: float) -> float:
        return value % (2 * math.pi)

    ccw_span = positive(angles[2] - angles[0])
    mid_ccw = positive(angles[1] - angles[0])
    span = ccw_span if mid_ccw <= ccw_span + 1e-9 else -(2 * math.pi - ccw_span)
    count = max(2, math.ceil(abs(span) / math.radians(maximum_step_deg)))
    points = [{"x_mm": round(ux + radius * math.cos(angles[0] + span * index / count), 9),
               "y_mm": round(uy + radius * math.sin(angles[0] + span * index / count), 9)}
              for index in range(count + 1)]
    points[0], points[-1] = dict(start), dict(end)
    chord_error = radius * (1 - math.cos(abs(span) / count / 2))
    return points, chord_error


def _board_outline_geometry(board_edges: list[dict[str, Any]]) -> dict[str, Any]:

    line_nodes = []
    polygons: list[list[dict[str, float]]] = []
    circles: list[dict[str, Any]] = []
    sampled_curve = False
    curve_tolerance_mm = 0.0
    for edge in board_edges:
        kind = edge["geometry_kind"]
        if kind == "gr_line":
            line_nodes.append([Symbol("gr_line"),
                               [Symbol("start"), edge["start"]["x_mm"], edge["start"]["y_mm"]],
                               [Symbol("end"), edge["end"]["x_mm"], edge["end"]["y_mm"]]])
        elif kind == "gr_arc":
            try:
                points, tolerance = sample_arc(edge)
            except ValueError:
                return {"status": "unsupported", "reason_codes": ["invalid_edge_cuts_arc"],
                        "outer": None, "cutouts": [], "circular_cutouts": []}
            sampled_curve = True
            curve_tolerance_mm = max(curve_tolerance_mm, tolerance)
            line_nodes.extend([
                Symbol("gr_line"),
                [Symbol("start"), first["x_mm"], first["y_mm"]],
                [Symbol("end"), second["x_mm"], second["y_mm"]],
            ] for first, second in zip(points, points[1:]))
        elif kind == "gr_rect" and edge.get("start") and edge.get("end"):
            start, end = edge["start"], edge["end"]
            polygons.append(_rectangle_polygon({
                "min_x_mm": min(start["x_mm"], end["x_mm"]),
                "min_y_mm": min(start["y_mm"], end["y_mm"]),
                "max_x_mm": max(start["x_mm"], end["x_mm"]),
                "max_y_mm": max(start["y_mm"], end["y_mm"]),
            }))
        elif kind == "gr_poly":
            polygon = _normalize_polygon(edge.get("points", []))
            if polygon is None:
                return {"status": "unsupported", "reason_codes": ["invalid_edge_cuts_polygon"],
                        "outer": None, "cutouts": [], "circular_cutouts": []}
            polygons.append(polygon)
        elif kind == "gr_circle" and edge.get("center") and edge.get("end"):
            center, end = edge["center"], edge["end"]
            circles.append({"center": center, "radius_mm": math.hypot(
                end["x_mm"] - center["x_mm"], end["y_mm"] - center["y_mm"]
            )})
    if line_nodes:
        line_polygons, reasons = _line_polygons(line_nodes)
        if reasons:
            return {"status": "unsupported", "reason_codes": reasons,
                    "outer": None, "cutouts": [], "circular_cutouts": circles}
        polygons.extend(line_polygons)
    if not polygons:
        return {"status": "unsupported", "reason_codes": ["missing_straight_outer_outline"],
                "outer": None, "cutouts": [], "circular_cutouts": circles}

    outer = max(polygons, key=lambda polygon: abs(_polygon_twice_area(polygon)))
    cutouts = []
    for polygon in polygons:
        if polygon is outer:
            continue
        point = (polygon[0]["x_mm"], polygon[0]["y_mm"])
        if not point_in_polygon(point, polygon_points(outer), include_boundary=False):
            return {"status": "unsupported", "reason_codes": ["multiple_board_regions"],
                    "outer": None, "cutouts": [], "circular_cutouts": circles}
        cutouts.append(polygon)
    circular_cutouts = []
    for circle in circles:
        center = circle["center"]
        if not point_in_polygon((center["x_mm"], center["y_mm"]), polygon_points(outer), include_boundary=False):
            return {"status": "unsupported", "reason_codes": ["circle_outside_outer_outline"],
                    "outer": None, "cutouts": [], "circular_cutouts": []}
        circular_cutouts.append(circle)
    return {"status": "sampled" if sampled_curve else "exact", "reason_codes": [],
            "curve_tolerance_mm": round(curve_tolerance_mm, 9), "outer": outer,
            "cutouts": cutouts, "circular_cutouts": circular_cutouts}


def _pad_drill(pad_node: list[Any]) -> dict[str, Any] | None:
    drill = _child(pad_node, "drill")
    if not drill or len(drill) < 2:
        return None
    values = [_number(item, -1.0) for item in drill[1:] if _tag(item) != "oval"]
    values = [item for item in values if item >= 0]
    if not values:
        return None
    x_mm = values[0]
    y_mm = values[1] if len(values) > 1 else x_mm
    return {"shape": "oval" if any(_tag(item) == "oval" for item in drill[1:]) else "circle",
            "x_mm": x_mm, "y_mm": y_mm}


def _graphic_layer_envelope(graphics: list[list[Any]], layers: set[str], role: str,
                            source_path: Path, source_hash: str) -> dict[str, Any]:
    selected = [item for item in graphics if str(_atom(item, "layer")) in layers]
    provenance = {"fact_domain": "footprint_file", "source_kind": "kicad_graphics_layer",
                  "source_path": str(source_path.resolve()), "source_sha256": source_hash,
                  "layers": sorted(layers)}
    if not selected:
        return {"role": role, "status": "absent", "reason_codes": [], "local_bbox": None,
                "geometry": None, "placed_geometry": None, "provenance": provenance}
    unsupported = sorted({_tag(item[0]) for item in selected
                          if _tag(item[0]) not in {"fp_line", "fp_rect", "fp_poly",
                                                  "fp_arc", "fp_circle"}})
    if unsupported:
        return {"role": role, "status": "unsupported",
                "reason_codes": [f"unsupported_graphic:{kind}" for kind in unsupported],
                "local_bbox": _local_bbox([point for item in selected for point in _graphic_points(item)]),
                "geometry": None, "placed_geometry": None, "provenance": provenance}

    polygons: list[list[dict[str, float]]] = []
    lines = [item for item in selected if _tag(item[0]) == "fp_line"]
    curve_tolerance = 0.0
    for item in selected:
        if _tag(item[0]) != "fp_arc":
            continue
        edge = {name: _xy(item, name) for name in ("start", "mid", "end")}
        try:
            sampled, tolerance = sample_arc(edge, maximum_step_deg=2.0)
        except ValueError:
            return {"role": role, "status": "unsupported",
                    "reason_codes": ["invalid_footprint_arc"],
                    "local_bbox": _local_bbox([point for node in selected for point in _graphic_points(node)]),
                    "geometry": None, "placed_geometry": None, "provenance": provenance}
        curve_tolerance = max(curve_tolerance, tolerance)
        lines.extend([[Symbol("fp_line"),
                       [Symbol("start"), first["x_mm"], first["y_mm"]],
                       [Symbol("end"), second["x_mm"], second["y_mm"]]]
                      for first, second in zip(sampled, sampled[1:])])
    if lines:
        line_polygons, reasons = _line_polygons(lines)
        if reasons:
            return {"role": role, "status": "degraded", "reason_codes": reasons,
                    "local_bbox": _local_bbox([point for item in selected for point in _graphic_points(item)]),
                    "geometry": None, "placed_geometry": None, "provenance": provenance}
        polygons.extend(line_polygons)
    for item in selected:
        kind = _tag(item[0])
        if kind == "fp_rect":
            start, end = _xy(item, "start"), _xy(item, "end")
            if not start or not end:
                return {"role": role, "status": "degraded", "reason_codes": ["incomplete_rectangle"],
                        "local_bbox": _local_bbox([point for node in selected for point in _graphic_points(node)]),
                        "geometry": None, "placed_geometry": None, "provenance": provenance}
            polygons.append(_rectangle_polygon({"min_x_mm": min(start["x_mm"], end["x_mm"]),
                                                "min_y_mm": min(start["y_mm"], end["y_mm"]),
                                                "max_x_mm": max(start["x_mm"], end["x_mm"]),
                                                "max_y_mm": max(start["y_mm"], end["y_mm"])}))
        elif kind == "fp_poly":
            polygon = _normalize_polygon(_graphic_points(item))
            if polygon is None:
                return {"role": role, "status": "degraded", "reason_codes": ["invalid_polygon"],
                        "local_bbox": _local_bbox([point for node in selected for point in _graphic_points(node)]),
                        "geometry": None, "placed_geometry": None, "provenance": provenance}
            polygons.append(polygon)
        elif kind == "fp_circle":
            center, end = _xy(item, "center"), _xy(item, "end")
            if not center or not end:
                return {"role": role, "status": "unsupported",
                        "reason_codes": ["incomplete_footprint_circle"],
                        "local_bbox": None, "geometry": None,
                        "placed_geometry": None, "provenance": provenance}
            radius = math.hypot(end["x_mm"] - center["x_mm"], end["y_mm"] - center["y_mm"])
            count = 180
            polygon = [{"x_mm": center["x_mm"] + radius * math.cos(2 * math.pi * index / count),
                        "y_mm": center["y_mm"] + radius * math.sin(2 * math.pi * index / count)}
                       for index in range(count)]
            polygons.append(polygon)
            curve_tolerance = max(curve_tolerance, radius * (1 - math.cos(math.pi / count)))
    points = [point for polygon in polygons for point in polygon]
    complex_reason = _multipolygon_reason(polygons)
    if complex_reason:
        return {"role": role, "status": "unsupported", "reason_codes": [complex_reason],
                "local_bbox": _local_bbox(points), "geometry": None, "placed_geometry": None,
                "provenance": provenance}
    reason_codes = ([f"curve_polygonization_tolerance_mm:{curve_tolerance:.9f}"]
                    if curve_tolerance else [])
    return {"role": role, "status": "degraded" if curve_tolerance else "exact",
            "reason_codes": reason_codes, "local_bbox": _local_bbox(points),
            "geometry": {"kind": "multipolygon", "coordinate_system": "footprint_local",
                         "polygons": polygons},
            "placed_geometry": None, "provenance": provenance}


def _pad_land_pattern_envelope(footprint_pads: list[dict[str, Any]], source_path: Path,
                               source_hash: str) -> dict[str, Any]:
    provenance = {"fact_domain": "footprint_file", "source_kind": "kicad_pads",
                  "source_path": str(source_path.resolve()), "source_sha256": source_hash}
    if not footprint_pads:
        return {"role": "land_pattern", "status": "absent", "reason_codes": [], "local_bbox": None,
                "geometry": None, "placed_geometry": None, "provenance": provenance}
    polygons = []
    degraded_shapes = set()
    for pad in footprint_pads:
        local, size = pad["local_position"], pad["size"]
        local_bbox = {"min_x_mm": -size["x_mm"] / 2, "min_y_mm": -size["y_mm"] / 2,
                      "max_x_mm": size["x_mm"] / 2, "max_y_mm": size["y_mm"] / 2}
        polygons.append([footprint_local_to_board(point, local, pad.get("local_rotation_deg", 0.0))
                         for point in _rectangle_polygon(local_bbox)])
        if pad["shape"] != "rect":
            degraded_shapes.add(pad["shape"] or "unknown")
    points = [point for polygon in polygons for point in polygon]
    return {"role": "land_pattern", "status": "degraded" if degraded_shapes else "exact",
            "reason_codes": [f"pad_shape_bounded_by_rectangle:{shape}" for shape in sorted(degraded_shapes)],
            "local_bbox": _local_bbox(points),
            "geometry": {"kind": "multipolygon", "coordinate_system": "footprint_local",
                         "polygons": polygons},
            "placed_geometry": None, "provenance": provenance}


def _stroke_width(node: list[Any]) -> float:
    stroke = _child(node, "stroke")
    return max(0.0, _number(_atom(stroke, "width") if stroke else _atom(node, "width")))


def _silk_extent_polygons(graphics: list[list[Any]]) -> list[list[dict[str, float]]]:
    """Footprint-local polygons covering every silk graphic, stroke width included.

    Each graphic gets its own polygons, so an L-shaped outline is not inflated to its bounding box.
    Closed shapes (rect, circle, poly) count as solid: the area a silk outline encloses is the part
    it marks.  Text is excluded on purpose -- reference and value fields move on their own.
    """
    polygons: list[list[dict[str, float]]] = []
    for item in graphics:
        if str(_atom(item, "layer")) not in SILK_LAYERS:
            continue
        kind, width = _tag(item[0]), _stroke_width(item)
        points = _graphic_points(item)
        if kind == "fp_line" and _xy(item, "start") and _xy(item, "end"):
            polygons.append(stroke_polygon(_xy(item, "start"), _xy(item, "end"), width))
        elif kind == "fp_arc":
            try:
                sampled, sagitta = sample_arc({name: _xy(item, name)
                                                for name in ("start", "mid", "end")},
                                               maximum_step_deg=10.0)
            except ValueError:
                if points:
                    polygons.append(expanded_rectangle(points, width / 2))
                continue
            polygons.extend(stroke_polygon(first, second, width + 2 * sagitta)
                            for first, second in zip(sampled, sampled[1:]))
        elif kind == "fp_circle" and _xy(item, "center") and _xy(item, "end"):
            center, end = _xy(item, "center"), _xy(item, "end")
            radius = math.hypot(end["x_mm"] - center["x_mm"], end["y_mm"] - center["y_mm"])
            polygons.append(disk_polygon(center, radius + width / 2))
        elif kind == "fp_poly" and (polygon := _normalize_polygon(points)) is not None:
            polygons.append(polygon)
            polygons.extend(stroke_polygon(first, second, width)
                            for first, second in zip(polygon, polygon[1:] + polygon[:1]))
        elif points:
            # fp_rect, a degenerate fp_poly, or a bezier: the control points bound the curve.
            polygons.append(expanded_rectangle(points, width / 2))
    return polygons


def _fab_body_polygons(assembly: dict[str, Any]) -> list[list[dict[str, float]]]:
    """The F.Fab/B.Fab body in footprint coordinates: its polygons, else its bounding box.

    A fab layer that is not one closed outline (a pin-1 tick, an open line) still bounds the body
    the library drew, so its box stands in rather than dropping the body altogether.
    """
    polygons = (assembly.get("geometry") or {}).get("polygons")
    if polygons:
        return list(polygons)
    bbox = assembly.get("local_bbox")
    return [_rectangle_polygon(bbox)] if bbox else []


def _placement_envelope(active: dict[str, Any], source: str, land_pattern: dict[str, Any],
                        footprint_pads: list[dict[str, Any]], graphics: list[list[Any]],
                        position: dict[str, float], rotation: float,
                        assembly: dict[str, Any] | None = None
                        ) -> tuple[dict[str, Any], dict[str, float] | None]:
    """Return ``(placement_envelope, placed bbox)``: the base outline plus what protrudes from it.

    ``source`` stays the base outline's name so courtyard-specific checks keep their meaning;
    ``envelope_source`` names the union actually enforced (``courtyard+pads+fab+silk``).  See
    :mod:`pcb_footprint_envelope` for why the courtyard alone is not the envelope.
    """
    base_geometry = active.get("geometry")
    base_polygons = list(base_geometry["polygons"]) if base_geometry else None
    pad_polygons = (land_pattern.get("geometry") or {}).get("polygons") or []
    pad_members = [(f"pad:{pad['number']}" if pad["number"] else "pad", polygon)
                   for pad, polygon in zip(footprint_pads, pad_polygons)]
    extension = extend_envelope(source, base_polygons, active["local_bbox"], pad_members,
                                _silk_extent_polygons(graphics),
                                _fab_body_polygons(assembly or {}))
    envelope: dict[str, Any] = {
        "source": source, "envelope_source": extension["envelope_source"],
        "status": active["status"], "reason_codes": active["reason_codes"],
        "local_bbox": active["local_bbox"], "geometry": base_geometry,
        "placed_geometry": active.get("placed_geometry"), "provenance": active["provenance"],
        "diagnostics": extension["diagnostics"],
    }
    if base_polygons:
        envelope["polygon_roles"] = [source] * len(base_polygons) + extension["roles"]
    if not extension["roles"]:
        return envelope, active.get("bbox")
    envelope["base_local_bbox"] = active["local_bbox"]
    envelope["local_bbox"] = extension["local_bbox"]
    if not base_polygons:
        # An unreadable base outline is checked as its bounding box, so widen the box.
        return envelope, _placed_bbox(envelope["local_bbox"], position, rotation)
    polygons = base_polygons + extension["polygons"]
    placed = _placed_polygons(polygons, position, rotation)
    envelope["geometry"] = {**base_geometry, "polygons": polygons}
    envelope["placed_geometry"] = {"kind": "multipolygon", "coordinate_system": "board",
                                   "polygons": placed}
    return envelope, _local_bbox([point for polygon in placed for point in polygon])


#: In-process LRU of parsed board graphs keyed by ``(realpath, sha256 of the file bytes)``.
#: Values are pickled so every hit hands the caller a private copy: several callers mutate
#: the graph they are given, and a shared object would let one call corrupt the next.
_GRAPH_CACHE: OrderedDict[tuple[str, str], bytes] = OrderedDict()
_GRAPH_CACHE_SIZE = 8
_GRAPH_CACHE_LOCK = threading.Lock()


def clear_pcb_graph_cache() -> None:
    with _GRAPH_CACHE_LOCK:
        _GRAPH_CACHE.clear()


def read_pcb_graph(path: Path) -> dict[str, Any]:
    """Parse a board into the pcb_graph.v1 dict, reusing a parse of identical bytes.

    The key is the resolved path plus the hash of the bytes actually read, so any write to the
    file (including an atomic replace) is a miss; the returned dict is always the caller's own.
    """
    data = Path(path).read_bytes()
    source_hash = sha256_ref(data)
    key = (str(Path(path).resolve()), source_hash)
    with _GRAPH_CACHE_LOCK:
        cached = _GRAPH_CACHE.get(key)
        if cached is not None:
            _GRAPH_CACHE.move_to_end(key)
    if cached is not None:
        profile_count("graph_cache_hit")
        return pickle.loads(cached)
    with profile_stage("parse"):
        graph = _parse_pcb_graph(Path(path), _load_text(_decode_board_bytes(data)), source_hash)
        encoded = pickle.dumps(graph, protocol=pickle.HIGHEST_PROTOCOL)
    profile_count("graph_parse")
    with _GRAPH_CACHE_LOCK:
        _GRAPH_CACHE[key] = encoded
        _GRAPH_CACHE.move_to_end(key)
        while len(_GRAPH_CACHE) > _GRAPH_CACHE_SIZE:
            _GRAPH_CACHE.popitem(last=False)
    return graph


#: KiCad's ``(zone_connect N)``: ``ZONE_CONNECTION`` without INHERITED.
_PAD_ZONE_CONNECT = {0: "none", 1: "thermal", 2: "solid", 3: "thru_hole_only"}


def _zone_connection_overrides(node: list[Any]) -> dict[str, Any]:
    """A pad's or footprint's own zone connection and thermal relief settings, when it sets any."""
    out: dict[str, Any] = {}
    mode = _PAD_ZONE_CONNECT.get(int(_number(_atom(node, "zone_connect", default=-1), -1)))
    if mode:
        out["zone_connect"] = mode
    for key, tags in (("thermal_bridge_width_mm", ("thermal_bridge_width", "thermal_width")),
                      ("thermal_gap_mm", ("thermal_gap",)),
                      ("thermal_bridge_angle_deg", ("thermal_bridge_angle",))):
        value = next((_number(_atom(node, tag), 0.0) for tag in tags if _child(node, tag)), 0.0)
        if value > 0.0:
            out[key] = value
    return out


def _zone_thermal_settings(node: list[Any]) -> dict[str, Any]:
    """A copper zone's pad connection mode and thermal relief geometry (``None`` = not written)."""
    connect = _child(node, "connect_pads") or []
    token = next((str(item) for item in connect[1:] if not isinstance(item, list)), None)
    mode = next((name for name, value in ZONE_PAD_CONNECTIONS.items() if value == token), "thermal")
    fill = _child(node, "fill") or []
    gap, bridge = _child(fill, "thermal_gap"), _child(fill, "thermal_bridge_width")
    return {"pad_connection": mode,
            "thermal_gap_mm": _number(gap[1]) if gap and len(gap) > 1 else None,
            "thermal_bridge_width_mm": _number(bridge[1]) if bridge and len(bridge) > 1 else None}


def _parse_pcb_graph(path: Path, root: list[Any], source_hash: str) -> dict[str, Any]:
    nets = _net_names(root)
    reverse_nets = {name: code for code, name in nets.items()}
    footprints: list[dict[str, Any]] = []
    pads: list[dict[str, Any]] = []
    tracks: list[dict[str, Any]] = []
    arcs: list[dict[str, Any]] = []
    vias: list[dict[str, Any]] = []
    zones: list[dict[str, Any]] = []
    keepouts: list[dict[str, Any]] = []
    board_edges: list[dict[str, Any]] = []
    for node in _children(root, "footprint"):
        x, y, rotation, affine = footprint_pose(node)
        if int(_atom(root, "version") or 0) >= AFFINE_FOOTPRINT_VERSION and not affine:
            raise ValueError("modern board footprint lacks affine transform")
        position = {"x_mm": x, "y_mm": y}
        reference = _property(node, "Reference") or "?"
        layer = str(_atom(node, "layer"))
        payload = {"reference": reference, "position": position, "rotation_deg": rotation, "layer": layer}
        footprint_id = _object_id("footprint", node, payload)
        footprint_zone_connect = _zone_connection_overrides(node).get("zone_connect")
        footprints.append({
            "object_id": footprint_id, "kicad_uuid": node_uuid(node), "reference": reference,
            "value": _property(node, "Value"), "library_id": str(node[1]) if len(node) > 1 else "",
            "layer": layer, "position": position, "rotation_deg": rotation,
            "locked": _copper_locked(node),
            "bbox": None, "pad_envelope_size": None, "placement_envelope": None,
            "footprint_keepouts": [], "envelopes": None,
        })
        for pad_node in _children(node, "pad"):
            pad_at = _child(pad_node, "at") or [Symbol("at"), 0, 0, 0]
            local = {"x_mm": _number(pad_at[1]), "y_mm": _number(pad_at[2])}
            # A board file stores the pad angle already rotated with its footprint, so the
            # footprint-local angle is the difference. Keeping the file value here would rotate
            # the land pattern twice once placed geometry applies the footprint rotation.
            pad_rotation = _number(pad_at[3]) if len(pad_at) > 3 else 0.0
            local_rotation = pad_rotation - rotation
            size = _xy(pad_node, "size") or {"x_mm": 0.0, "y_mm": 0.0}
            custom = None
            if len(pad_node) > 3 and str(pad_node[3]) == "custom":
                primitives = _custom_pad_primitives(pad_node)
                anchor = str(_atom(_child(pad_node, "options") or [], "anchor") or "circle")
                custom = {"anchor_size": size, "anchor_shape": anchor, "primitives": primitives}
                size = _custom_pad_size(size, primitives)
            pad_number = str(pad_node[1]) if len(pad_node) > 1 else ""
            net, net_name = _node_net(pad_node, nets, reverse_nets)
            layers = [str(item) for item in (_child(pad_node, "layers") or [])[1:]]
            pad_payload = {"footprint": footprint_id, "number": pad_number, "local": local}
            # KiCad copies the schematic pin's electrical type onto the pad; ``power_out``
            # marks a regulator output and is sturdier power-rail evidence than a net name.
            pin_type = _atom(pad_node, "pintype")
            pad_extra = {"pin_type": str(pin_type)} if pin_type else {}
            clearance_node = _child(pad_node, "clearance") or _child(node, "clearance")
            if clearance_node and len(clearance_node) > 1:
                pad_extra["local_clearance_mm"] = _number(clearance_node[1])
            pad_extra.update(_zone_connection_overrides(pad_node))
            if footprint_zone_connect and "zone_connect" not in pad_extra:
                pad_extra["zone_connect"] = footprint_zone_connect
            if custom is not None:
                pad_extra.update(custom)
            # A roundrect pad's corner radius is this ratio of its shorter side; clearance to it
            # is measured to the rounded corner, as KiCad does.
            rratio = _number(_atom(pad_node, "roundrect_rratio"))
            if rratio:
                pad_extra["roundrect_rratio"] = rratio
            # A chamfered corner and a trapezoid's taper are part of the pad's copper; the graph
            # states them so a contact is judged on the real shape.
            chamfer = _number(_atom(pad_node, "chamfer_ratio"))
            corners = _child(pad_node, "chamfer")
            if chamfer and corners is not None:
                pad_extra["chamfer_ratio"] = chamfer
                pad_extra["chamfer_corners"] = [str(item) for item in corners[1:]]
            delta = _child(pad_node, "rect_delta")
            if delta is not None and len(delta) >= 3:
                pad_extra["rect_delta"] = {"x_mm": float(delta[1]), "y_mm": float(delta[2])}
            pads.append({
                **pad_extra,
                "object_id": _object_id("pad", pad_node, pad_payload), "kicad_uuid": node_uuid(pad_node),
                "footprint_id": footprint_id, "reference": reference, "number": pad_number,
                "pad_type": str(pad_node[2]) if len(pad_node) > 2 else "",
                "shape": str(pad_node[3]) if len(pad_node) > 3 else "", "local_position": local,
                "local_rotation_deg": local_rotation, "rotation_deg": pad_rotation,
                "position": footprint_local_to_board(local, position, rotation), "size": size, "layers": layers,
                "net": net, "net_name": net_name, "drill": _pad_drill(pad_node),
            })
        footprint_pads = [pad for pad in pads if pad["footprint_id"] == footprint_id]
        if footprint_pads:
            local_min_x = min(pad["local_position"]["x_mm"] - pad["size"]["x_mm"] / 2 for pad in footprint_pads)
            local_min_y = min(pad["local_position"]["y_mm"] - pad["size"]["y_mm"] / 2 for pad in footprint_pads)
            local_max_x = max(pad["local_position"]["x_mm"] + pad["size"]["x_mm"] / 2 for pad in footprint_pads)
            local_max_y = max(pad["local_position"]["y_mm"] + pad["size"]["y_mm"] / 2 for pad in footprint_pads)
            footprints[-1]["pad_envelope_size"] = {"x_mm": local_max_x - local_min_x,
                                                       "y_mm": local_max_y - local_min_y}
        footprints[-1]["footprint_keepouts"] = [keepout for zone in _children(node, "zone")
                                                   if (keepout := _footprint_keepout(
                                                       zone, footprint_id, position, rotation,
                                                       path, source_hash, affine)) is not None]
        graphics = [item for item in node[1:] if isinstance(item, list) and item and
                    _tag(item[0]) in {"fp_line", "fp_rect", "fp_arc", "fp_poly",
                                      "fp_circle", "fp_curve"}]
        courtyard = _graphic_layer_envelope(graphics, {"F.CrtYd", "B.CrtYd"}, "courtyard",
                                             path, source_hash)
        assembly = _graphic_layer_envelope(graphics, {"F.Fab", "B.Fab"}, "assembly_body",
                                            path, source_hash)
        land_pattern = _pad_land_pattern_envelope(footprint_pads, path, source_hash)
        for envelope in (courtyard, assembly, land_pattern):
            geometry = envelope.get("geometry")
            if geometry:
                placed = _placed_polygons(geometry["polygons"], position, rotation)
                envelope["placed_geometry"] = {"kind": "multipolygon", "coordinate_system": "board",
                                               "polygons": placed}
                envelope["bbox"] = _local_bbox([point for polygon in placed for point in polygon])
            else:
                envelope["bbox"] = (_placed_bbox(envelope["local_bbox"], position, rotation)
                                    if envelope.get("local_bbox") else None)
        footprints[-1]["envelopes"] = {"assembly_body": assembly, "land_pattern": land_pattern,
                                        "courtyard": courtyard, "semantic_keepouts": []}
        # Which side(s) the footprint occupies for placement: KiCad compares F.CrtYd with F.CrtYd
        # and B.CrtYd with B.CrtYd, and only a drilled pad reaches through to the other side.
        footprints[-1]["courtyard_layers"] = sorted(
            {str(_atom(item, "layer")) for item in graphics} & {"F.CrtYd", "B.CrtYd"})
        footprints[-1]["through_hole_polygons"] = [
            polygon for pad, polygon in zip(footprint_pads,
                                            (land_pattern.get("geometry") or {}).get("polygons") or [])
            if pad["pad_type"] in {"thru_hole", "np_thru_hole"}]
        if courtyard["status"] != "absent":
            active, envelope_source = courtyard, "courtyard"
        elif assembly["status"] == "exact":
            active, envelope_source = assembly, "fab"
        else:
            active, envelope_source = land_pattern, "pad_envelope"
        if active.get("local_bbox"):
            footprints[-1]["placement_envelope"], footprints[-1]["bbox"] = _placement_envelope(
                active, envelope_source, land_pattern, footprint_pads, graphics, position, rotation,
                assembly)
    for node in _children(root, "segment"):
        net, net_name = _node_net(node, nets, reverse_nets)
        payload = {"start": _xy(node, "start"), "end": _xy(node, "end"), "layer": str(_atom(node, "layer")), "net": net}
        tracks.append({
            "object_id": _object_id("segment", node, payload), "kicad_uuid": node_uuid(node), **payload,
            "width_mm": _number(_atom(node, "width")), "net_name": net_name,
            **({"locked": True} if _copper_locked(node) else {}),
        })
    for node in _children(root, "arc"):
        net, net_name = _node_net(node, nets, reverse_nets)
        payload = {"start": _xy(node, "start"), "mid": _xy(node, "mid"),
                   "end": _xy(node, "end"), "layer": str(_atom(node, "layer")), "net": net}
        arcs.append({"object_id": _object_id("arc", node, payload),
                     "kicad_uuid": node_uuid(node), **payload,
                     "width_mm": _number(_atom(node, "width")), "net_name": net_name,
                     **({"locked": True} if _copper_locked(node) else {})})
    for node in _children(root, "via"):
        net, net_name = _node_net(node, nets, reverse_nets)
        payload = {"position": _xy(node, "at"), "net": net, "layers": [str(x) for x in (_child(node, "layers") or [])[1:]]}
        atom_tags = {_tag(item) for item in node[1:] if not isinstance(item, list)}
        via_type = "microvia" if "micro" in atom_tags else \
            "blind_buried" if "blind" in atom_tags else "through"
        vias.append({
            "object_id": _object_id("via", node, payload), "kicad_uuid": node_uuid(node), **payload,
            "size_mm": _number(_atom(node, "size")), "drill_mm": _number(_atom(node, "drill")),
            "net_name": net_name, "via_type": via_type,
            **({"locked": True} if _copper_locked(node) else {}),
        })
    copper_layers = board_copper_layers(root)
    for node in _children(root, "zone"):
        keepout_node = _child(node, "keepout")
        polygon = _child(node, "polygon")
        pts = _child(polygon, "pts") if polygon else None
        outline = [{"x_mm": _number(item[1]), "y_mm": _number(item[2])}
                   for item in (_children(pts, "xy") if pts else [])]
        zone_layers = _zone_layers(node, copper_layers)
        primary_layer = _tag(_atom(node, "layer")) or (zone_layers[0] if zone_layers else "")
        if keepout_node is None:
            net, net_name = _node_net(node, nets, reverse_nets)
            filled_polygons = _children(node, "filled_polygon")
            filled_geometry = []
            for filled in filled_polygons:
                filled_pts = _child(filled, "pts")
                filled_geometry.append({
                    "layer": str(_atom(filled, "layer")) or str(_atom(node, "layer")),
                    "island": any(not isinstance(item, list) and _tag(item) == "island"
                                  for item in filled[1:]),
                    "outline": [{"x_mm": _number(item[1]), "y_mm": _number(item[2])}
                                for item in (_children(filled_pts, "xy") if filled_pts else [])],
                })
            payload = {"layers": zone_layers, "layer": primary_layer, "outline": outline, "net": net}
            zones.append({
                "object_id": _object_id("zone", node, payload), "kicad_uuid": node_uuid(node), **payload,
                "net_name": str(_atom(node, "net_name")) or net_name,
                **({"teardrop_type": kind} if (kind := teardrop_type(node)) else {}),
                "clearance_mm": _number(_atom(_child(node, "connect_pads") or [], "clearance")),
                "min_thickness_mm": _number(_atom(node, "min_thickness")),
                **_zone_thermal_settings(node),
                "filled": bool(filled_polygons), "filled_polygon_count": len(filled_polygons),
                "filled_polygons": filled_geometry,
            })
            continue
        policy = {name: str(_atom(keepout_node, name)) == "not_allowed"
                  for name in ("tracks", "vias", "pads", "copperpour", "footprints")}
        payload = {"layers": zone_layers, "layer": primary_layer, "outline": outline, "forbid": policy}
        keepouts.append({"object_id": _object_id("keepout", node, payload), "kicad_uuid": node_uuid(node), **payload})
    for kind in ("gr_line", "gr_arc", "gr_rect", "gr_poly", "gr_circle"):
        for node in _children(root, kind):
            if str(_atom(node, "layer")) != "Edge.Cuts":
                continue
            payload = {"geometry_kind": kind, "start": _xy(node, "start"),
                       "mid": _xy(node, "mid"), "end": _xy(node, "end"),
                       "center": _xy(node, "center"), "points": _graphic_points(node)}
            board_edges.append({"object_id": _object_id("board_edge", node, payload), "kicad_uuid": node_uuid(node), **payload})
    outline_geometry = _board_outline_geometry(board_edges)
    line_points = outline_geometry.get("outer") or []
    board_bbox = None
    if line_points:
        board_bbox = {"min_x_mm": min(point["x_mm"] for point in line_points),
                      "min_y_mm": min(point["y_mm"] for point in line_points),
                      "max_x_mm": max(point["x_mm"] for point in line_points),
                      "max_y_mm": max(point["y_mm"] for point in line_points)}
    objects = {"nets": [{"object_id": f"net:{code}", "code": code, "name": name} for code, name in sorted(nets.items())],
               "footprints": footprints, "pads": pads, "tracks": tracks, "arcs": arcs, "vias": vias,
               "zones": zones, "keepouts": keepouts, "board_edges": board_edges}
    return {
        "schema_version": PCB_GRAPH_SCHEMA,
        "source": {"path": str(path.resolve()), "sha256": source_hash},
        "board": {"format_version": str(_atom(root, "version")),
                  "copper_layers": board_copper_layers(root),
                  "copper_layer_types": _copper_layer_types(root),
                  "copper_text_layers": copper_text_layers(root),
                  "counts": {key: len(value) for key, value in objects.items()},
                  "outline_bbox": board_bbox, "outline_geometry": outline_geometry},
        "objects": objects,
        "limitations": ["Straight closed courtyard polygons and straight Edge.Cuts cutouts are exact; Edge.Cuts arcs are conservatively sampled for routing, while exact curved placement geometry and post-fill island/neck/thermal extraction remain unsupported or degraded."],
    }


def _point(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f"{name} must be [x_mm, y_mm]")
    return [Symbol(name), float(value[0]), float(value[1])]


def _positive(arguments: dict[str, Any], name: str) -> float:
    value = float(arguments[name])
    if value <= 0 or not math.isfinite(value):
        raise ValueError(f"{name} must be finite and positive")
    return value


def _non_negative(arguments: dict[str, Any], name: str) -> float:
    value = float(arguments[name])
    if value < 0 or not math.isfinite(value):
        raise ValueError(f"{name} must be finite and non-negative")
    return value


# KiCad writes the zone's pad-connection *mode* as the optional symbol right after
# ``connect_pads``; thermal is the absence of that symbol.  Verified against KiCad
# 10.0.5 by round-tripping ZONE::SetPadConnection through pcbnew.SaveBoard, not from
# memory -- an invented token would be dropped silently and leave the zone thermal.
ZONE_PAD_CONNECTIONS: dict[str, str | None] = {
    "thermal": None,            # ZONE_CONNECTION_THERMAL
    "solid": "yes",             # ZONE_CONNECTION_FULL
    "none": "no",               # ZONE_CONNECTION_NONE
    "thru_hole_only": "thru_hole_only",  # ZONE_CONNECTION_THT_THERMAL
}


def _connect_pads_node(mode: str, clearance: float) -> list[Any]:
    """Build ``(connect_pads [mode] (clearance x))`` for one zone pad-connection mode."""
    if mode not in ZONE_PAD_CONNECTIONS:
        raise ValueError(
            f"pad_connection must be one of {sorted(ZONE_PAD_CONNECTIONS)}; got {mode!r}")
    token = ZONE_PAD_CONNECTIONS[mode]
    node: list[Any] = [Symbol("connect_pads")]
    if token is not None:
        node.append(Symbol(token))
    node.append([Symbol("clearance"), float(clearance)])
    return node


def _polygon_points(arguments: dict[str, Any], name: str = "outline") -> list[list[float]]:
    raw = arguments.get(name)
    if not isinstance(raw, list):
        raise ValueError(f"{name} must be a list of [x_mm, y_mm] points")
    points: list[list[float]] = []
    for index, value in enumerate(raw):
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError(f"{name}[{index}] must be [x_mm, y_mm]")
        point = [float(value[0]), float(value[1])]
        if not all(math.isfinite(coordinate) for coordinate in point):
            raise ValueError(f"{name}[{index}] must be finite")
        points.append(point)
    if len(points) > 1 and points[0] == points[-1]:
        points.pop()
    if len(points) < 3 or len({tuple(point) for point in points}) < 3:
        raise ValueError(f"{name} requires at least three distinct points")
    if len({tuple(point) for point in points}) != len(points):
        raise ValueError(f"{name} must not repeat vertices")
    if any(points[index] == points[(index + 1) % len(points)] for index in range(len(points))):
        raise ValueError(f"{name} contains a zero-length edge")
    twice_area = sum(points[index][0] * points[(index + 1) % len(points)][1] -
                     points[(index + 1) % len(points)][0] * points[index][1]
                     for index in range(len(points)))
    if abs(twice_area) < 1e-9:
        raise ValueError(f"{name} must enclose a non-zero area")
    edge_count = len(points)
    for first in range(edge_count):
        for second in range(first + 1, edge_count):
            if second in {first, (first + 1) % edge_count} or first == (second + 1) % edge_count:
                continue
            if segments_intersect(points[first], points[(first + 1) % edge_count],
                                  points[second], points[(second + 1) % edge_count], 1e-12):
                raise ValueError(f"{name} must not self-intersect")
    return points


_NET_OPERATIONS = frozenset({"add_track", "add_arc_track", "add_via", "add_zone"})


def _bind_operation_nets(root: list[Any], operations: list[dict[str, Any]]) -> list[int | str | None]:
    """Bind input codes to source names before KiCad can renumber or drop declarations."""
    names = _net_names(root)
    known_names = set(names.values()) - {""}
    bindings: list[int | str | None] = []
    for operation in operations:
        if operation.get("op") not in _NET_OPERATIONS:
            bindings.append(None)
            continue
        arguments = operation.get("arguments") or {}
        code_value, name_value = arguments.get("net"), arguments.get("net_name")
        if code_value is None and name_value is None:
            raise ValueError("a net code or net name is required")
        by_code: int | str | None = None
        if code_value is not None:
            if isinstance(code_value, bool):
                raise ValueError(f"invalid net code: {code_value}")
            try:
                code = int(code_value)
                if float(code_value) != code or code < 0:
                    raise ValueError
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"invalid net code: {code_value}") from exc
            if code == 0:
                by_code = 0
            elif code not in names or not names[code]:
                raise ValueError(f"unknown net code: {code}")
            else:
                by_code = names[code]
        by_name: int | str | None = None
        if name_value is not None:
            name = str(name_value)
            if not name:
                by_name = 0
            elif name not in known_names:
                raise ValueError(f"unknown net name: {name}")
            else:
                by_name = name
        if by_code is not None and by_name is not None and by_code != by_name:
            raise ValueError("net code and net name refer to different nets")
        bindings.append(by_code if by_code is not None else by_name)
    return bindings


def _target_uuid(target: dict[str, Any] | None, kind: str) -> str:
    if not target:
        raise ValueError(f"{kind} removal requires an exact target")
    explicit = str(target.get("kicad_uuid") or "")
    object_id = str(target.get("object_id") or target.get("object_ref_id") or "")
    if not explicit and object_id.startswith(f"{kind}:") and "fp-" not in object_id:
        explicit = object_id.split(":", 1)[1]
    if not explicit:
        raise ValueError(f"{kind} removal requires a KiCad UUID; fingerprint-only deletion is unsafe")
    return explicit


def _footprint_target(root: list[Any], target: dict[str, Any] | None,
                      allow_locked: bool = False) -> tuple[list[Any], str]:
    if not target or not target.get("kicad_uuid"):
        raise ValueError("footprint mutation requires an explicit KiCad UUID; fingerprint-only targeting is unsafe")
    wanted = str(target["kicad_uuid"])
    matches = [node for node in _children(root, "footprint") if node_uuid(node) == wanted]
    if len(matches) != 1:
        raise ValueError(f"target footprint:{wanted} matched {len(matches)} objects")
    node = matches[0]
    if not allow_locked and _copper_locked(node):
        raise ValueError(f"target footprint:{wanted} is locked")
    return node, wanted


def _strip_locked(node: list[Any]) -> None:
    node[1:] = [item for item in node[1:]
                if not (isinstance(item, list) and item and _tag(item[0]) == "locked")
                and not (not isinstance(item, list) and _tag(item) == "locked")]


def footprint_field(node: list[Any], field: str) -> list[Any]:
    """The ``(property "Reference" ...)`` (KiCad 8+) or ``(fp_text reference ...)`` node."""
    for item in _children(node, "property"):
        if len(item) > 2 and str(item[1]) == field:
            return item
    for item in _children(node, "fp_text"):
        if len(item) > 2 and _tag(item[1]).lower() == field.lower():
            return item
    raise ValueError(f"footprint has no {field} field")


def _set_field_hidden(field: list[Any], hidden: bool) -> None:
    field[1:] = [item for item in field[1:]
                 if not (isinstance(item, list) and item and _tag(item[0]) == "hide")
                 and not (not isinstance(item, list) and _tag(item) == "hide")]
    effects = _child(field, "effects")
    if effects is not None:
        effects[1:] = [item for item in effects[1:]
                       if not (not isinstance(item, list) and _tag(item) == "hide")
                       and not (isinstance(item, list) and item and _tag(item[0]) == "hide")]
    if hidden:
        anchor = next((i for i, item in enumerate(field) if isinstance(item, list) and item
                       and _tag(item[0]) == "layer"), len(field) - 1)
        field.insert(anchor + 1, [Symbol("hide"), Symbol("yes")])



def _text_font(owner: list[Any]) -> list[Any]:
    """The ``(effects (font ...))`` node of a text item, created when absent."""
    effects = _child(owner, "effects")
    if effects is None:
        effects = [Symbol("effects")]
        owner.append(effects)
    font = _child(effects, "font")
    if font is None:
        font = [Symbol("font")]
        effects.insert(1, font)
    return font


def _set_text_font(owner: list[Any], height: float | None, thickness: float | None) -> dict[str, float]:
    """Set a text's font height (width keeps its aspect ratio) and stroke; return the result.

    KiCad writes ``(size HEIGHT WIDTH)``; a field without an explicit size uses 1.27 mm.
    """
    font = _text_font(owner)
    size = _child(font, "size")
    old_height = _number(size[1], 1.27) if size and len(size) > 2 else 1.27
    old_width = _number(size[2], old_height) if size and len(size) > 2 else old_height
    if height is not None:
        if not math.isfinite(float(height)) or float(height) <= 0:
            raise ValueError("text_height_mm must be a positive finite number")
        new_height = float(height)
        new_width = old_width * new_height / old_height if old_height > 0 else new_height
        node = [Symbol("size"), round(new_height, 6), round(new_width, 6)]
        if size is None:
            font.insert(1, node)
        else:
            font[font.index(size)] = node
    if thickness is not None:
        if not math.isfinite(float(thickness)) or float(thickness) <= 0:
            raise ValueError("text_thickness_mm must be a positive finite number")
        current = _child(font, "thickness")
        node = [Symbol("thickness"), round(float(thickness), 6)]
        if current is None:
            font.append(node)
        else:
            font[font.index(current)] = node
    size = _child(font, "size")
    stroke = _child(font, "thickness")
    return {"text_height_mm": _number(size[1], 1.27) if size and len(size) > 1 else 1.27,
            "text_thickness_mm": _number(stroke[1], 0.15) if stroke and len(stroke) > 1 else 0.15}


def _board_text_target(root: list[Any], target: dict[str, Any] | None) -> tuple[list[Any], str]:
    wanted = _target_uuid(target, "board_text")
    matches = [node for node in _children(root, "gr_text") if node_uuid(node) == wanted]
    if len(matches) != 1:
        raise ValueError(f"target board_text:{wanted} matched {len(matches)} objects")
    return matches[0], wanted


#: KiCad's writer order for footprint ``attr`` flags after the mounting type.
_FOOTPRINT_ATTR_FLAGS = ("board_only", "exclude_from_pos_files", "exclude_from_bom",
                         "allow_missing_courtyard", "dnp", "allow_soldermask_bridges")
_FOOTPRINT_TYPES = {"smd", "through_hole"}


def _footprint_attr_flags(node: list[Any]) -> tuple[str | None, set[str]]:
    attr = _child(node, "attr")
    tokens = [_tag(item) for item in (attr or [])[1:] if not isinstance(item, list)]
    kind = next((token for token in tokens if token in _FOOTPRINT_TYPES), None)
    return kind, {token for token in tokens if token not in _FOOTPRINT_TYPES}


def _set_footprint_attributes(root: list[Any], target: dict[str, Any] | None,
                              arguments: dict[str, Any]) -> dict[str, Any]:
    node, wanted = _footprint_target(root, target, allow_locked=True)
    kind, flags = _footprint_attr_flags(node)
    changed = {}
    for flag in ("dnp", "exclude_from_bom", "exclude_from_pos_files"):
        if arguments.get(flag) is None:
            continue
        value = bool(arguments[flag])
        flags.discard(flag)
        if value:
            flags.add(flag)
        changed[flag] = value
    ordered = [flag for flag in _FOOTPRINT_ATTR_FLAGS if flag in flags]
    ordered += sorted(flags - set(_FOOTPRINT_ATTR_FLAGS))
    value = [Symbol("attr"), *([Symbol(kind)] if kind else []), *(Symbol(flag) for flag in ordered)]
    current = _child(node, "attr")
    if current is not None:
        node[node.index(current)] = value
    elif len(value) > 1:
        anchor = next((index for index, item in enumerate(node) if isinstance(item, list) and item
                       and _tag(item[0]) in {"property", "fp_text"}), len(node))
        node.insert(anchor, value)
    return {"operation": "set_footprint_attributes", "object_id": f"footprint:{wanted}",
            "kicad_uuid": wanted, "attributes": changed}


_ZONE_CONNECT_TOKENS = {mode: code for code, mode in _PAD_ZONE_CONNECT.items()}


def _set_pad_zone_connection(root: list[Any], target: dict[str, Any] | None,
                             arguments: dict[str, Any]) -> dict[str, Any]:
    """One pad's own zone connection (KiCad's pad ``zone_connect``, ``thermal_bridge_width`` and
    ``thermal_gap``); ``inherit`` drops the override.  The pad net's zone fills are dropped, since
    they no longer match: refill before anything reads copper."""
    node, wanted = _footprint_target(root, target, allow_locked=True)
    number, mode = str(arguments["pad"]), str(arguments["zone_connection"])
    pads = [pad for pad in _children(node, "pad") if len(pad) > 1 and str(pad[1]) == number]
    if not pads:
        raise ValueError(f"footprint:{wanted} has no pad {number}")
    settings = {"thermal_bridge_width": arguments.get("thermal_bridge_width_mm"),
                "thermal_gap": arguments.get("thermal_gap_mm")}
    if mode == "inherit" and any(value is not None for value in settings.values()):
        raise ValueError("set_pad_zone_connection inherit takes no thermal dimensions")
    nets = set()
    for pad in pads:
        drop = {"zone_connect"} | {tag for tag, value in settings.items() if value is not None}
        if mode == "inherit":
            drop |= {"thermal_bridge_width", "thermal_width", "thermal_gap"}
        pad[:] = [item for item in pad if not (isinstance(item, list) and item and
                                               _tag(item[0]) in drop)]
        added = ([[Symbol("zone_connect"), _ZONE_CONNECT_TOKENS[mode]]] if mode != "inherit" else [])
        added += [[Symbol(tag), float(value)] for tag, value in settings.items() if value is not None]
        anchor = next((index for index, item in enumerate(pad) if isinstance(item, list) and item
                       and _tag(item[0]) == "uuid"), len(pad))
        pad[anchor:anchor] = added
        net = _child(pad, "net")
        if net is not None and len(net) > 1:
            nets.add(str(net[-1]))
    refilled = []
    for zone in _children(root, "zone"):
        zone_net = {str(_atom(zone, "net_name") or ""), str(_atom(zone, "net") or "")}
        if zone_net & nets:
            zone[:] = [item for item in zone if not (isinstance(item, list) and item and
                                                     _tag(item[0]) in {"filled_polygon",
                                                                       "fill_segments"})]
            refilled.append(f"zone:{node_uuid(zone)}")
    return {"operation": "set_pad_zone_connection", "object_id": f"footprint:{wanted}",
            "kicad_uuid": wanted, "pad": number, "zone_connection": mode,
            "fill_invalidated": bool(refilled), "zones": refilled}


def _prune_group_members(root: list[Any], removed: set[str]) -> list[str]:
    """Drop removed UUIDs from every ``group``; a group left with no members goes too."""
    emptied = []
    for group in list(_children(root, "group")):
        members = _child(group, "members")
        if members is None:
            continue
        kept = [item for item in members[1:] if str(item) not in removed]
        if len(kept) == len(members) - 1:
            continue
        if kept:
            members[1:] = kept
        else:
            root.remove(group)
            emptied.append(node_uuid(group))
    return emptied


def _remove_footprint(root: list[Any], target: dict[str, Any] | None) -> dict[str, Any]:
    node, wanted = _footprint_target(root, target, allow_locked=True)
    _, flags = _footprint_attr_flags(node)
    reference = str(footprint_field(node, "Reference")[2])
    if "board_only" not in flags:
        raise ValueError(f"remove_footprint removes board-only footprints; {reference} has a "
                         "schematic symbol: delete the symbol and update the PCB from the schematic")
    root.remove(node)
    groups = _prune_group_members(root, {wanted})
    return {"operation": "remove_footprint", "object_id": f"footprint:{wanted}",
            "kicad_uuid": wanted, "reference": reference, "removed_groups": groups}


_BOARD_GRAPHIC_TAGS = {"gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve",
                       "gr_text", "gr_text_box", "dimension", "table", "image"}
_GEOMETRY_TAGS = {"start", "end", "center", "mid", "at", "xy"}


def _board_graphic_points(node: list[Any]) -> list[tuple[float, float]]:
    points = []
    for item in node[1:]:
        if not isinstance(item, list) or not item:
            continue
        if _tag(item[0]) in _GEOMETRY_TAGS and len(item) >= 3:
            try:
                points.append((float(item[1]), float(item[2])))
            except (TypeError, ValueError):
                pass
        points.extend(_board_graphic_points(item))
    return points


def _remove_board_graphics(root: list[Any], arguments: dict[str, Any]) -> dict[str, Any]:
    layers = {str(layer) for layer in arguments.get("layers") or []}
    wanted = {str(uuid) for uuid in arguments.get("kicad_uuids") or []}
    allowed = DOCUMENTATION_LAYERS | (SILKSCREEN_LAYERS if wanted else frozenset())
    if not layers or layers - allowed:
        raise ValueError("remove_board_graphics clears documentation layers only (silkscreen by "
                         "exact kicad_uuids): "
                         f"{sorted(layers - allowed) or 'no layers given'}")
    window = arguments.get("within_mm")
    if window is not None:
        x0, y0, x1, y1 = (float(value) for value in window)
        x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
    removed = []
    for node in list(root[1:]):
        if not (isinstance(node, list) and node and _tag(node[0]) in _BOARD_GRAPHIC_TAGS):
            continue
        layer = _child(node, "layer")
        if layer is None or len(layer) < 2 or str(layer[1]) not in layers:
            continue
        if wanted and node_uuid(node) not in wanted:
            continue
        if window is not None:
            points = _board_graphic_points(node)
            if not points or not all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in points):
                continue
        root.remove(node)
        removed.append({"kind": _tag(node[0]), "layer": str(layer[1]), "kicad_uuid": node_uuid(node)})
    if not removed:
        raise ValueError(f"remove_board_graphics found no graphics on {sorted(layers)}"
                         + (" inside within_mm" if window is not None else ""))
    missing = sorted(wanted - {item["kicad_uuid"] for item in removed})
    if missing:
        raise ValueError(f"remove_board_graphics did not find {missing} on {sorted(layers)}"
                         + (" inside within_mm" if window is not None else ""))
    groups = _prune_group_members(root, {item["kicad_uuid"] for item in removed if item["kicad_uuid"]})
    counts: dict[str, int] = {}
    for item in removed:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    return {"operation": "remove_board_graphics", "layers": sorted(layers),
            "removed_count": len(removed), "removed_by_kind": counts,
            "removed": removed, "removed_groups": groups}


def _add_board_text(root: list[Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """Write one new ``gr_text``; text on a back layer is mirrored, as KiCad writes it."""
    item_uuid = str(uuid.uuid4())
    layer, text = str(arguments["layer"]), str(arguments["text"])
    position = _point(arguments["position"], "at")
    angle = float(arguments.get("rotation_deg") or 0.0) % 360.0
    height = _positive(arguments, "text_height_mm")
    width = _positive(arguments, "text_width_mm") if arguments.get("text_width_mm") is not None else height
    thickness = _positive(arguments, "text_thickness_mm")
    node = [Symbol("gr_text"), text, [*position, angle], [Symbol("layer"), layer], [Symbol("uuid"), item_uuid],
            [Symbol("effects"), [Symbol("font"), [Symbol("size"), height, width],
                                 [Symbol("thickness"), thickness]],
             *([[Symbol("justify"), Symbol("mirror")]] if layer.startswith("B.") else [])]]
    root.append(node)
    return {"operation": "add_board_text", "object_id": f"board_text:{item_uuid}", "kicad_uuid": item_uuid,
            "text": text, "position": [position[1], position[2]], "rotation_deg": angle, "layer": layer,
            "text_height_mm": height, "text_thickness_mm": thickness}


def _apply_board_text(root: list[Any], kind: str, target: dict[str, Any] | None,
                      arguments: dict[str, Any]) -> dict[str, Any]:
    node, wanted = _board_text_target(root, target)
    if kind == "remove_board_text":
        root.remove(node)
        return {"operation": kind, "object_id": f"board_text:{wanted}", "kicad_uuid": wanted}
    if arguments.get("text") is not None:
        text = str(arguments["text"])
        if not text:
            raise ValueError("update_board_text text must not be empty")
        node[1] = text
    at = _child(node, "at")
    if at is None:
        at = [Symbol("at"), 0.0, 0.0]
        node.insert(2, at)
    angle = _number(at[3]) if len(at) > 3 else 0.0
    position = arguments.get("position")
    if position is not None:
        if not isinstance(position, list) or len(position) != 2 or not all(
                math.isfinite(float(value)) for value in position):
            raise ValueError("update_board_text position must be finite [x_mm, y_mm]")
        at[1], at[2] = round(float(position[0]), 6), round(float(position[1]), 6)
    if arguments.get("rotation_deg") is not None:
        angle = float(arguments["rotation_deg"]) % 360.0
    del at[3:]
    at.append(angle)
    if arguments.get("layer") is not None:
        layer = str(arguments["layer"])
        current = _child(node, "layer")
        if current is None:
            node.append([Symbol("layer"), layer])
        else:
            node[node.index(current)] = [Symbol("layer"), layer, *current[2:]]
        # Back-side text reads mirrored from the front; keep ``justify mirror`` with the side.
        effects = _child(node, "effects")
        justify = _child(effects, "justify") if effects else None
        flags = [str(item) for item in (justify or [])[1:]]
        mirrored = layer.startswith("B.")
        if mirrored != ("mirror" in flags):
            flags = [flag for flag in flags if flag != "mirror"] + (["mirror"] if mirrored else [])
            new_justify = [Symbol("justify"), *(Symbol(flag) for flag in flags)]
            if justify is not None:
                effects[effects.index(justify)] = new_justify
            elif flags:
                (effects if effects is not None else _child(node, "effects") or []).append(new_justify)
    font = _set_text_font(node, arguments.get("text_height_mm"), arguments.get("text_thickness_mm"))
    return {"operation": kind, "object_id": f"board_text:{wanted}", "kicad_uuid": wanted,
            "text": str(node[1]), "position": [_number(at[1]), _number(at[2])], "rotation_deg": angle,
            "layer": str(_atom(node, "layer")), **font}


def _apply_footprint_field(root: list[Any], target: dict[str, Any] | None,
                           arguments: dict[str, Any]) -> dict[str, Any]:
    node, wanted = _footprint_target(root, target, allow_locked=True)
    name = str(arguments.get("field") or "Reference")
    if name not in {"Reference", "Value"}:
        raise ValueError("move_footprint_field field must be Reference or Value")
    field = footprint_field(node, name)
    x, y, rotation, _ = footprint_pose(node)
    origin = {"x_mm": x, "y_mm": y}
    field_at = _child(field, "at")
    if field_at is None:
        field_at = [Symbol("at"), 0.0, 0.0]
        field.insert(3 if len(field) > 3 else len(field), field_at)
    angle = _number(field_at[3]) if len(field_at) > 3 else 0.0
    position = arguments.get("position")
    if position is not None:
        if not isinstance(position, list) or len(position) != 2 or not all(
                math.isfinite(float(value)) for value in position):
            raise ValueError("move_footprint_field position must be finite [x_mm, y_mm]")
        local = _unplace({"x_mm": float(position[0]), "y_mm": float(position[1])}, origin, rotation)
        field_at[1], field_at[2] = round(local["x_mm"], 6), round(local["y_mm"], 6)
    if arguments.get("rotation_deg") is not None:
        angle = float(arguments["rotation_deg"]) % 360.0
    del field_at[3:]
    if angle:
        field_at.append(angle)
    if arguments.get("layer") is not None:
        layer = str(arguments["layer"])
        if layer not in {"F.SilkS", "F.Fab", "B.SilkS", "B.Fab"}:
            raise ValueError("move_footprint_field layer must be F.SilkS, F.Fab, B.SilkS or B.Fab")
        current = _child(field, "layer")
        if current is None:
            field.append([Symbol("layer"), layer])
        else:
            field[field.index(current)] = [Symbol("layer"), layer, *current[2:]]
    if arguments.get("visible") is not None:
        _set_field_hidden(field, not bool(arguments["visible"]))
    font: dict[str, float] = {}
    if arguments.get("text_height_mm") is not None or arguments.get("text_thickness_mm") is not None:
        font = _set_text_font(field, arguments.get("text_height_mm"), arguments.get("text_thickness_mm"))
    world = footprint_local_to_board({"x_mm": _number(field_at[1]), "y_mm": _number(field_at[2])}, origin, rotation)
    return {"operation": "move_footprint_field", "object_id": f"footprint:{wanted}",
            "kicad_uuid": wanted, "field": name,
            "position": [round(world["x_mm"], 6), round(world["y_mm"], 6)], "rotation_deg": angle,
            "layer": str(_atom(field, "layer")),
            "visible": not field_hidden(field), **font}


def field_hidden(field: list[Any]) -> bool:
    """KiCad 8+ ``(hide yes)``, or the older bare ``hide`` atom on the field or its effects."""
    child = _child(field, "hide")
    if child is not None:
        return len(child) < 2 or _tag(child[1]) in {"yes", "true"}
    effects = _child(field, "effects") or []
    return any(not isinstance(item, list) and _tag(item) == "hide"
               for item in [*field[1:], *effects[1:]])


def _rotate_footprint_child_angles(node: list[Any], old_rotation: float, new_rotation: float) -> None:
    """Re-stamp the absolute angles KiCad keeps on a footprint's pads and texts.

    A pad's third ``at`` field is the pad's *world* angle, not an angle relative to the owning
    footprint.  Verified against pcbnew itself: a pad written ``(at 3.2 -3.68 45)`` on a footprint
    at rotation 0 comes back as ``(at 3.2 -3.68 315)`` once that footprint is turned to 270, while
    its x/y stay footprint-local.  So a pose change must move the angle and leave the position
    alone -- the exact opposite of what a naive "rotate the pad about the footprint origin" would
    do -- and it must move it by the pose *delta*, not assign the new footprint rotation, or a land
    pattern that carries its own angle from the library silently loses that offset.

    ``fp_text`` stores an absolute angle under the same rule (30 becomes 300 across the same
    rotation).  ``fp_line``, ``fp_poly``, ``fp_rect``, ``fp_circle`` and ``fp_arc`` -- which is
    where courtyard and silkscreen live -- carry no angle field at all and keep footprint-local
    points, so KiCad rewrites nothing on them and neither do we.  Embedded footprint zones are the
    one child stored in *board* coordinates; ``_transform_footprint_zones`` moves those points.
    """
    delta = (float(new_rotation) - float(old_rotation)) % 360.0
    if not delta:
        return
    for child in _children(node, "pad") + _children(node, "fp_text") + _children(node, "property"):
        at = _child(child, "at")
        if at is None or len(at) < 3:
            continue
        angle = ((_number(at[3]) if len(at) > 3 else 0.0) + delta) % 360.0
        if angle:
            if len(at) > 3:
                at[3] = angle
            else:
                at.append(angle)
        elif len(at) == 4:
            # KiCad omits the field entirely at world angle 0 rather than writing an explicit 0.
            del at[3]
        elif len(at) > 4:
            at[3] = 0.0


def _set_footprint_at(node: list[Any], x_mm: float, y_mm: float, rotation_deg: float) -> None:
    _, _, old_rotation, _ = footprint_pose(node)
    _rotate_footprint_child_angles(node, old_rotation, rotation_deg)
    set_footprint_pose(node, x_mm, y_mm, rotation_deg)


def _flip_layer_name(layer: str) -> str:
    """KiCad ``FlipLayer`` for the layers a footprint can name: front and back trade places."""
    if layer.startswith("F."):
        return "B." + layer[2:]
    if layer.startswith("B."):
        return "F." + layer[2:]
    return layer


_FLIP_POINT_TAGS = ("start", "mid", "end", "center")
_FLIP_GRAPHIC_TAGS = ("fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve")


def _flip_unsupported(node: list[Any]) -> list[str]:
    """Footprint content this flip does not mirror; the operation refuses rather than guess."""
    found = []
    for tag in ("zone", "fp_text_box", "dimension"):
        if _children(node, tag):
            found.append(tag)
    for pad in _children(node, "pad"):
        name = str(pad[1]) if len(pad) > 1 else ""
        if _child(pad, "primitives") is not None:
            found.append(f"pad {name!r} custom primitives")
        chamfer = _child(pad, "chamfer")
        if chamfer is not None and len(chamfer) > 1:
            found.append(f"pad {name!r} chamfered corners")
        delta = _child(pad, "rect_delta")
        if delta is not None and any(_number(value) for value in delta[1:]):
            found.append(f"pad {name!r} trapezoid delta")
        layers = _child(pad, "layers") or []
        if any(str(layer).startswith("In") for layer in layers[1:]):
            found.append(f"pad {name!r} inner-layer copper")
    return found


def _negate_y(point: list[Any]) -> None:
    if len(point) >= 3:
        point[2] = -_number(point[2]) + 0.0


def _flip_text(text: list[Any]) -> None:
    """KiCad ``PCB_TEXT::Flip`` top/bottom: mirror y and turn the angle to ``180 - a``; a text on
    a front/back layer also changes side and toggles ``justify mirror``.

    A property without position and layer (``ki_fp_filters``) is data, not a drawn text.
    """
    at = _child(text, "at")
    if at is None and _child(text, "layer") is None:
        return
    if at is not None:
        _negate_y(at)
        angle = (180.0 - (_number(at[3]) if len(at) > 3 else 0.0)) % 360.0
        if len(at) > 3:
            at[3] = angle
        else:
            at.append(angle)
    layer = _child(text, "layer")
    if layer is None or len(layer) < 2 or not str(layer[1]).startswith(("F.", "B.")):
        return  # a text on a side-neutral layer (Dwgs.User) keeps its reading direction
    layer[1] = _flip_layer_name(str(layer[1]))
    effects = _child(text, "effects")
    if effects is None:
        effects = [Symbol("effects")]
        text.append(effects)
    justify = _child(effects, "justify")
    flags = [str(item) for item in (justify or [])[1:]]
    flags = ([flag for flag in flags if flag != "mirror"] if "mirror" in flags else [*flags, "mirror"])
    if justify is not None:
        if flags:
            effects[effects.index(justify)] = [Symbol("justify"), *(Symbol(flag) for flag in flags)]
        else:
            effects.remove(justify)
    elif flags:
        effects.append([Symbol("justify"), *(Symbol(flag) for flag in flags)])


def _flip_footprint_top_bottom(node: list[Any]) -> None:
    """Move a footprint to the other board side in place, exactly as KiCad's
    ``FOOTPRINT::Flip(GetPosition(), FLIP_DIRECTION::TOP_BOTTOM)`` stores it.

    Verified against KiCad 10.0.5: the footprint keeps its
    position and its angle is negated; every footprint-local y is negated (pads, pad offsets,
    graphics, texts); pad angles are world angles and are negated; text angles become
    ``180 - a`` and ``justify mirror`` toggles; every ``F.``/``B.`` layer trades sides.  A
    left/right flip is this plus a 180 degree turn, which the caller expresses as a rotation.
    """
    x, y, rotation, _ = footprint_pose(node)
    layer = _child(node, "layer")
    if layer is not None and len(layer) > 1:
        layer[1] = _flip_layer_name(str(layer[1]))
    for text in _children(node, "property") + _children(node, "fp_text"):
        _flip_text(text)
    for graphic in (item for tag in _FLIP_GRAPHIC_TAGS for item in _children(node, tag)):
        for tag in _FLIP_POINT_TAGS:
            point = _child(graphic, tag)
            if point is not None:
                _negate_y(point)
        pts = _child(graphic, "pts")
        for point in (_children(pts, "xy") if pts else []):
            _negate_y(point)
        graphic_layer = _child(graphic, "layer")
        if graphic_layer is not None and len(graphic_layer) > 1:
            graphic_layer[1] = _flip_layer_name(str(graphic_layer[1]))
    for pad in _children(node, "pad"):
        pad_at = _child(pad, "at")
        if pad_at is not None:
            _negate_y(pad_at)
            angle = (-(_number(pad_at[3]) if len(pad_at) > 3 else 0.0)) % 360.0
            if len(pad_at) > 3:
                if angle:
                    pad_at[3] = angle
                else:
                    del pad_at[3:]
        # KiCad writes the pad offset inside the drill node, for SMD pads too.
        for holder in (pad, _child(pad, "drill") or []):
            offset = _child(holder, "offset")
            if offset is not None:
                _negate_y(offset)
        pad_layers = _child(pad, "layers")
        if pad_layers is not None:
            pad_layers[1:] = [_flip_layer_name(str(item)) for item in pad_layers[1:]]
    set_footprint_pose(node, x, y, -rotation)



def _set_footprint_side(root: list[Any], target: dict[str, Any] | None,
                        arguments: dict[str, Any]) -> dict[str, Any]:
    side = str(arguments.get("side") or "")
    if side not in {"front", "back"}:
        raise ValueError("set_footprint_side side must be 'front' or 'back'")
    node, wanted = _footprint_target(root, target)
    current = str(_atom(node, "layer") or "F.Cu")
    if current not in {"F.Cu", "B.Cu"}:
        raise ValueError(f"footprint:{wanted} is on {current}, not F.Cu or B.Cu")
    flipped = (current == "B.Cu") != (side == "back")
    if flipped:
        unsupported = _flip_unsupported(node)
        if unsupported:
            raise ValueError("set_footprint_side cannot mirror " + ", ".join(unsupported) +
                             f" on footprint:{wanted}; flip it in KiCad instead")
        _flip_footprint_top_bottom(node)
    x_mm, y_mm, rotation_deg, _ = footprint_pose(node)
    position = arguments.get("position")
    if position is not None:
        if not isinstance(position, list) or len(position) != 2:
            raise ValueError("set_footprint_side position must be [x_mm, y_mm]")
        x_mm, y_mm = float(position[0]), float(position[1])
    if arguments.get("rotation_deg") is not None:
        rotation_deg = float(arguments["rotation_deg"])
    if not all(math.isfinite(value) for value in (x_mm, y_mm, rotation_deg)):
        raise ValueError("set_footprint_side pose must be finite")
    _set_footprint_at(node, x_mm, y_mm, rotation_deg)
    return {"operation": "set_footprint_side", "object_id": f"footprint:{wanted}",
            "kicad_uuid": wanted, "side": side, "layer": str(_atom(node, "layer")),
            "flipped": flipped, "position": [x_mm, y_mm], "rotation_deg": rotation_deg % 360.0}


# Operations that change a segment's geometry, width or lock state, and so what it can cover.
_TRACK_COVER_INVALIDATING_OPS = frozenset({"remove_track", "update_track_width", "set_copper_locked"})


class _TrackCoverIndex:
    """Same-net straight copper by ``(layer, net)`` for the ``add_track`` coverage check.

    A segment targeted by any operation of the batch is never a cover: a batch that adds a
    track and later removes (or narrows) the copper that covered it must not lose the track.
    """

    def __init__(self, root: list[Any], operations: list[dict[str, Any]]) -> None:
        self.root = root
        self.pending: set[str] = set()
        for operation in operations:
            target = operation.get("target") if isinstance(operation, dict) else None
            if operation.get("op") in _TRACK_COVER_INVALIDATING_OPS and isinstance(target, dict):
                wanted = str(target.get("kicad_uuid") or
                             str(target.get("object_id") or "").split(":", 1)[-1])
                if wanted:
                    self.pending.add(wanted)
        self.buckets: dict[tuple[str, str], list[TrackSeg]] | None = None

    def invalidate(self) -> None:
        self.buckets = None

    def add(self, node: list[Any]) -> None:
        if self.buckets is None:
            return
        item_uuid = node_uuid(node)
        if item_uuid in self.pending:
            return
        start, end = _child(node, "start"), _child(node, "end")
        if not start or not end or len(start) < 3 or len(end) < 3:
            return
        seg = TrackSeg(object_id=f"segment:{item_uuid}", net=str(_atom(node, "net")),
                       layer=str(_atom(node, "layer")),
                       start=(_number(start[1]), _number(start[2])),
                       end=(_number(end[1]), _number(end[2])),
                       width=_number(_atom(node, "width")), locked=_copper_locked(node))
        self.buckets.setdefault((seg.layer, seg.net), []).append(seg)

    def bucket(self, layer: str, net: str) -> list[TrackSeg]:
        if self.buckets is None:
            self.buckets = {}
            for node in _children(self.root, "segment"):
                self.add(node)
        return self.buckets.get((layer, net), [])


def _apply(root: list[Any], operation: dict[str, Any],
           track_index: _TrackCoverIndex | None = None,
           bound_net: int | str | None = None) -> dict[str, Any]:
    kind = str(operation.get("op") or "")
    if kind not in ALLOWED_OPERATIONS:
        raise ValueError(f"unsupported PCB operation: {kind}")
    if track_index is not None and kind in _TRACK_COVER_INVALIDATING_OPS:
        track_index.invalidate()
    arguments = operation.get("arguments") or {}
    target = operation.get("target")
    if kind in {"move_footprint", "rotate_footprint", "place_footprint"}:
        node, wanted = _footprint_target(root, target)
        x_mm, y_mm, rotation_deg, _ = footprint_pose(node)
        # ``place_footprint`` is the pair in one operation: whichever half it omits keeps the pose
        # already on the board, which is exactly what the single-purpose operations do.
        position = arguments.get("position")
        wants_position = kind == "move_footprint" or (kind == "place_footprint" and position is not None)
        wants_rotation = kind == "rotate_footprint" or (
            kind == "place_footprint" and arguments.get("rotation_deg") is not None)
        if kind == "place_footprint" and not (wants_position or wants_rotation):
            raise ValueError("place_footprint requires position, rotation_deg, or both")
        if wants_position:
            if not isinstance(position, list) or len(position) != 2:
                raise ValueError(f"{kind} position must be [x_mm, y_mm]")
            x_mm, y_mm = float(position[0]), float(position[1])
            if not math.isfinite(x_mm) or not math.isfinite(y_mm):
                raise ValueError(f"{kind} position must be finite")
        if wants_rotation:
            rotation_deg = float(arguments["rotation_deg"])
            if not math.isfinite(rotation_deg):
                raise ValueError(f"{kind} rotation_deg must be finite")
        _set_footprint_at(node, x_mm, y_mm, rotation_deg)
        return {"operation": kind, "object_id": f"footprint:{wanted}", "kicad_uuid": wanted,
                "position": [x_mm, y_mm], "rotation_deg": rotation_deg % 360.0}
    if kind == "add_board_outline":
        points = _polygon_points(arguments)
        width = _positive(arguments, "width_mm") if "width_mm" in arguments else 0.05
        supplied_uuids = arguments.get("uuids")
        if supplied_uuids is not None and (not isinstance(supplied_uuids, list) or len(supplied_uuids) != len(points)):
            raise ValueError("add_board_outline uuids must contain one UUID per edge")
        if supplied_uuids is not None and len({str(value) for value in supplied_uuids}) != len(supplied_uuids):
            raise ValueError("add_board_outline uuids must be unique")
        created = []
        for index, start in enumerate(points):
            item_uuid = str(supplied_uuids[index]) if supplied_uuids else str(uuid.uuid4())
            end = points[(index + 1) % len(points)]
            root.append([
                Symbol("gr_line"), _point(start, "start"), _point(end, "end"),
                [Symbol("stroke"), [Symbol("width"), width], [Symbol("type"), Symbol("default")]],
                [Symbol("layer"), "Edge.Cuts"], [Symbol("uuid"), item_uuid],
            ])
            created.append({"object_id": f"board_edge:{item_uuid}", "kicad_uuid": item_uuid})
        return {"operation": kind, "created": created, "closed": True, "edge_count": len(created)}
    if kind == "add_board_outline_arc":
        start, middle, end = (_point(arguments[name], name) for name in ("start", "mid", "end"))
        width = _positive(arguments, "width_mm") if "width_mm" in arguments else 0.05
        item_uuid = str(arguments.get("uuid") or uuid.uuid4())
        root.append([Symbol("gr_arc"), start, middle, end,
                     [Symbol("stroke"), [Symbol("width"), width],
                      [Symbol("type"), Symbol("default")]],
                     [Symbol("layer"), "Edge.Cuts"], [Symbol("uuid"), item_uuid]])
        return {"operation": kind, "object_id": f"board_edge:{item_uuid}",
                "kicad_uuid": item_uuid, "geometry_kind": "gr_arc"}
    if kind == "add_zone":
        layer = str(arguments.get("layer", "B.Cu"))
        if layer not in board_copper_layers(root):
            raise ValueError(f"unsupported zone layer: {layer}")
        points = _polygon_points(arguments)
        clearance = _non_negative(arguments, "clearance_mm") if "clearance_mm" in arguments else 0.25
        min_thickness = _positive(arguments, "min_thickness_mm") if "min_thickness_mm" in arguments else 0.25
        thermal_gap = _non_negative(arguments, "thermal_gap_mm") if "thermal_gap_mm" in arguments else 0.3
        thermal_bridge = (_positive(arguments, "thermal_bridge_width_mm")
                          if "thermal_bridge_width_mm" in arguments else 0.3)
        net_value = bound_net
        if net_value is None:
            raise ValueError("zone net was not bound")
        net_name = net_value if isinstance(net_value, str) else ""
        item_uuid = str(arguments.get("uuid") or uuid.uuid4())
        pad_connection = str(arguments.get("pad_connection", "thermal"))
        root.append([
            Symbol("zone"), [Symbol("net"), net_value], [Symbol("net_name"), net_name],
            [Symbol("layer"), layer], [Symbol("uuid"), item_uuid], [Symbol("hatch"), Symbol("edge"), 0.5],
            _connect_pads_node(pad_connection, clearance),
            [Symbol("min_thickness"), min_thickness],
            [Symbol("fill"), Symbol("yes"), [Symbol("thermal_gap"), thermal_gap],
             [Symbol("thermal_bridge_width"), thermal_bridge]],
            [Symbol("polygon"), [Symbol("pts"), *[_point(point, "xy") for point in points]]],
        ])
        return {"operation": kind, "object_id": f"zone:{item_uuid}", "kicad_uuid": item_uuid,
                "net_name": net_name, "layer": layer, "pad_connection": pad_connection}
    if kind == "add_keepout_area":
        copper = board_copper_layers(root)
        layers = [str(layer) for layer in arguments.get("layers") or []]
        if not layers or any(layer not in copper for layer in layers):
            raise ValueError(f"keepout area layers must be copper layers of the board ({', '.join(copper)})")
        forbid = arguments.get("forbid") or {}
        rules = {name: bool(forbid.get(name, False))
                 for name in ("tracks", "vias", "pads", "copperpour", "footprints")}
        if not any(rules.values()):
            raise ValueError("a keepout area must forbid at least one of tracks, vias, pads, "
                             "copperpour, footprints")
        points = _polygon_points(arguments)
        item_uuid = str(arguments.get("uuid") or uuid.uuid4())
        # A rule area carries no net; KiCad writes it the way it writes a footprint's own
        # keepout, with one (layers ...) list naming every copper layer it restricts.
        root.append([
            Symbol("zone"), [Symbol("layers"), *layers], [Symbol("uuid"), item_uuid],
            *([[Symbol("name"), str(arguments["name"])]] if arguments.get("name") else []),
            [Symbol("hatch"), Symbol("full"), 0.5],
            [Symbol("connect_pads"), [Symbol("clearance"), 0]],
            [Symbol("min_thickness"), 0.25],
            [Symbol("keepout"), *[[Symbol(name), Symbol("not_allowed" if banned else "allowed")]
                                  for name, banned in rules.items()]],
            [Symbol("placement"), [Symbol("enabled"), Symbol("no")], [Symbol("sheetname"), ""]],
            [Symbol("fill"), [Symbol("thermal_gap"), 0.5], [Symbol("thermal_bridge_width"), 0.5]],
            [Symbol("polygon"), [Symbol("pts"), *[_point(point, "xy") for point in points]]],
        ])
        return {"operation": kind, "object_id": f"zone:{item_uuid}", "kicad_uuid": item_uuid,
                "layers": layers, "forbid": rules}
    if kind == "update_zone":
        wanted = _target_uuid(target, "zone")
        matches = [node for node in _children(root, "zone")
                   if _child(node, "keepout") is None and node_uuid(node) == wanted]
        if len(matches) != 1:
            raise ValueError(f"target zone:{wanted} matched {len(matches)} objects")
        node = matches[0]
        layer = str(arguments.get("layer") or _atom(node, "layer"))
        if layer not in board_copper_layers(root):
            raise ValueError(f"unsupported zone layer: {layer}")
        replacements: dict[str, list[Any]] = {"layer": [Symbol("layer"), layer]}
        if "outline" in arguments:
            points = _polygon_points(arguments)
            replacements["polygon"] = [Symbol("polygon"), [Symbol("pts"),
                *[_point(point, "xy") for point in points]]]
        for tag, value in replacements.items():
            current = _child(node, tag)
            if current is None:
                node.append(value)
            else:
                node[node.index(current)] = value
        if "min_thickness_mm" in arguments:
            current = _child(node, "min_thickness")
            value = [Symbol("min_thickness"), _positive(arguments, "min_thickness_mm")]
            node.append(value) if current is None else node.__setitem__(node.index(current), value)
        pad_connection = arguments.get("pad_connection")
        if pad_connection is not None:
            current = _child(node, "connect_pads")
            # Preserve whatever pad clearance the zone already carries; the mode is the
            # only thing this argument owns, and re-deriving the clearance from a default
            # would silently retune a zone the caller only asked to switch to solid.
            clearance = _atom(current, "clearance", 1, None) if current is not None else None
            if clearance is None:
                clearance = (_non_negative(arguments, "clearance_mm")
                             if "clearance_mm" in arguments else 0.25)
            value = _connect_pads_node(str(pad_connection), float(clearance))
            node.append(value) if current is None else node.__setitem__(node.index(current), value)
        thermal_updates = {key: arguments[key]
                           for key in ("thermal_gap_mm", "thermal_bridge_width_mm")
                           if arguments.get(key) is not None}
        if thermal_updates:
            fill = _child(node, "fill")
            if fill is None:
                fill = [Symbol("fill"), Symbol("yes")]
                node.append(fill)
            for key, tag, reader in (("thermal_gap_mm", "thermal_gap", _non_negative),
                                     ("thermal_bridge_width_mm", "thermal_bridge_width", _positive)):
                if key not in thermal_updates:
                    continue
                replacement = [Symbol(tag), reader(thermal_updates, key)]
                existing = _child(fill, tag)
                if existing is None:
                    fill.append(replacement)
                else:
                    fill[fill.index(existing)] = replacement
        node[:] = [item for item in node if not (isinstance(item, list) and item and
                                                 _tag(item[0]) in {"filled_polygon", "fill_segments"})]
        result = {"operation": kind, "object_id": f"zone:{wanted}", "kicad_uuid": wanted,
                  "layer": layer, "fill_invalidated": True}
        if pad_connection is not None:
            result["pad_connection"] = str(pad_connection)
        return result
    if kind == "set_footprint_locked":
        node, wanted = _footprint_target(root, target, allow_locked=True)
        _strip_locked(node)
        locked = bool(arguments.get("locked", True))
        if locked:
            # KiCad 8+ writes the footprint lock as ``(locked yes)`` right after the layer.
            anchor = next((i for i, item in enumerate(node) if isinstance(item, list) and item
                           and _tag(item[0]) == "layer"), 1)
            node.insert(anchor + 1, [Symbol("locked"), Symbol("yes")])
        return {"operation": kind, "object_id": f"footprint:{wanted}", "kicad_uuid": wanted,
                "locked": locked}
    if kind == "move_footprint_field":
        return _apply_footprint_field(root, target, arguments)
    if kind == "add_board_text":
        return _add_board_text(root, arguments)
    if kind in {"update_board_text", "remove_board_text"}:
        return _apply_board_text(root, kind, target, arguments)
    if kind == "set_footprint_attributes":
        return _set_footprint_attributes(root, target, arguments)
    if kind == "set_footprint_side":
        return _set_footprint_side(root, target, arguments)
    if kind == "set_pad_zone_connection":
        return _set_pad_zone_connection(root, target, arguments)
    if kind == "remove_footprint":
        return _remove_footprint(root, target)
    if kind == "remove_board_graphics":
        return _remove_board_graphics(root, arguments)
    if kind == "fill_zones":
        return {"operation": kind, "provider": "kicad-ipc", "deferred_until_write": True}
    if kind == "add_track":
        layer = str(arguments["layer"])
        if layer not in board_copper_layers(root):
            raise ValueError(f"unsupported track layer: {layer}")
        start, end = _point(arguments["start"], "start"), _point(arguments["end"], "end")
        width = _positive(arguments, "width_mm")
        net_value = bound_net
        if net_value is None:
            raise ValueError("track net was not bound")
        locked = bool(arguments.get("locked"))
        # Same-net collinear copper at least this wide already carries (part of) the span: adding
        # it again double-counts length, so commit only what is not yet copper.
        pieces = [((start[1], start[2]), (end[1], end[2]))]
        coverage: dict[str, Any] | None = None
        if track_index is not None:
            coverage = uncovered_pieces(
                TrackSeg(object_id="", net=str(net_value), layer=layer, start=pieces[0][0],
                         end=pieces[0][1], width=width, locked=locked),
                track_index.bucket(layer, str(net_value)))
            if coverage["action"] == "skip":
                return {"operation": kind, "object_id": None, "kicad_uuid": None, "outcome": "covered",
                        "reason": "covered_by_same_net_collinear_copper",
                        "covered_by": coverage["covered_by"]}
            pieces = coverage["pieces"]
        item_uuid = str(arguments.get("uuid") or uuid.uuid4())
        created: list[str] = []
        for index, (piece_start, piece_end) in enumerate(pieces):
            piece_uuid = item_uuid if index == 0 else str(uuid.uuid4())
            node = [Symbol("segment"), _point(list(piece_start), "start"), _point(list(piece_end), "end"),
                    [Symbol("width"), width],
                    *([[Symbol("locked"), Symbol("yes")]] if locked else []),
                    [Symbol("layer"), layer],
                    [Symbol("net"), net_value], [Symbol("uuid"), piece_uuid]]
            root.append(node)
            if track_index is not None:
                track_index.add(node)
            created.append(piece_uuid)
        result: dict[str, Any] = {"operation": kind, "object_id": f"segment:{item_uuid}",
                                  "kicad_uuid": item_uuid}
        if coverage is not None and coverage["action"] == "trim":
            result["trimmed"] = {"requested_start": [start[1], start[2]],
                                 "requested_end": [end[1], end[2]],
                                 "covered_by": coverage["covered_by"],
                                 "pieces": [[list(a), list(b)] for a, b in pieces]}
            if len(created) > 1:
                result["additional_object_ids"] = [f"segment:{value}" for value in created[1:]]
        if coverage is not None and coverage["overlaps_narrower"]:
            result["overlaps_narrower_copper"] = coverage["overlaps_narrower"]
        return result
    if kind == "set_copper_locked":
        kinds = ("segment", "arc", "via")
        wanted = str(target.get("kicad_uuid") or str(target.get("object_id") or "").split(":", 1)[-1])
        matches = [item for name in kinds for item in _children(root, name) if node_uuid(item) == wanted]
        if len(matches) != 1:
            raise ValueError(f"lock target {wanted} matched {len(matches)} copper objects")
        node = matches[0]
        node[1:] = [item for item in node[1:]
                    if not (isinstance(item, list) and item and _tag(item[0]) == "locked")
                    and not (not isinstance(item, list) and _tag(item) == "locked")]
        locked = bool(arguments.get("locked", True))
        if locked:
            anchor = next((i for i, item in enumerate(node) if isinstance(item, list) and item
                           and _tag(item[0]) in {"width", "size"}), len(node) - 1)
            node.insert(anchor + 1, [Symbol("locked"), Symbol("yes")])
        return {"operation": kind, "object_id": f"{_tag(node[0])}:{wanted}", "kicad_uuid": wanted,
                "locked": locked}
    if kind == "update_track_width":
        wanted = _target_uuid(target, "segment")
        matches = [item for item in _children(root, "segment") if node_uuid(item) == wanted]
        if len(matches) != 1:
            raise ValueError(f"target segment:{wanted} matched {len(matches)} objects")
        node = matches[0]
        width = [Symbol("width"), _positive(arguments, "width_mm")]
        current = _child(node, "width")
        if current is None:
            node.append(width)
        else:
            node[node.index(current)] = width
        return {"operation": kind, "object_id": f"segment:{wanted}", "kicad_uuid": wanted,
                "width_mm": float(arguments["width_mm"])}
    if kind == "add_arc_track":
        layer = str(arguments["layer"])
        if layer not in board_copper_layers(root):
            raise ValueError(f"unsupported track layer: {layer}")
        item_uuid = str(arguments.get("uuid") or uuid.uuid4())
        root.append([Symbol("arc"), _point(arguments["start"], "start"),
                     _point(arguments["mid"], "mid"), _point(arguments["end"], "end"),
                     [Symbol("width"), _positive(arguments, "width_mm")],
                     *([[Symbol("locked"), Symbol("yes")]] if arguments.get("locked") else []),
                     [Symbol("layer"), layer], [Symbol("net"), bound_net],
                     [Symbol("uuid"), item_uuid]])
        return {"operation": kind, "object_id": f"arc:{item_uuid}", "kicad_uuid": item_uuid}
    if kind == "add_via":
        layers = [str(x) for x in arguments.get("layers", ["F.Cu", "B.Cu"])]
        copper_layers = board_copper_layers(root)
        if len(layers) != 2 or any(layer not in copper_layers for layer in layers):
            raise ValueError("via layers must name two copper layers present on the board")
        via_type = str(arguments.get("via_type", "through"))
        if via_type == "through" and layers != [copper_layers[0], copper_layers[-1]]:
            raise ValueError("through via must span the outer copper layers")
        size, drill = _positive(arguments, "size_mm"), _positive(arguments, "drill_mm")
        if drill >= size:
            raise ValueError("via drill_mm must be smaller than size_mm")
        item_uuid = str(arguments.get("uuid") or uuid.uuid4())
        node = [Symbol("via"), *([] if via_type == "through" else [Symbol("micro") if via_type == "microvia" else Symbol("blind")]),
                _point(arguments["at"], "at"), [Symbol("size"), size], [Symbol("drill"), drill],
                *([[Symbol("locked"), Symbol("yes")]] if arguments.get("locked") else []),
                [Symbol("layers"), *layers], [Symbol("net"), bound_net], [Symbol("uuid"), item_uuid]]
        root.append(node)
        return {"operation": kind, "object_id": f"via:{item_uuid}", "kicad_uuid": item_uuid,
                "via_type": via_type, "layers": layers}
    node_kind = {"remove_track": "segment", "remove_arc_track": "arc", "remove_via": "via", "remove_board_edge": None,
                 "remove_zone": "zone"}[kind]
    ref_kind = {"remove_track": "segment", "remove_arc_track": "arc", "remove_via": "via", "remove_board_edge": "board_edge",
                "remove_zone": "zone"}[kind]
    wanted = _target_uuid(target, ref_kind)
    if kind == "remove_board_edge":
        matches = [node for graphic in ("gr_line", "gr_arc", "gr_rect", "gr_poly")
                   for node in _children(root, graphic)
                   if str(_atom(node, "layer")) == "Edge.Cuts" and node_uuid(node) == wanted]
    else:
        matches = [node for node in _children(root, str(node_kind)) if node_uuid(node) == wanted]
    if len(matches) != 1:
        raise ValueError(f"target {ref_kind}:{wanted} matched {len(matches)} objects")
    root.remove(matches[0])
    return {"operation": kind, "object_id": f"{ref_kind}:{wanted}", "kicad_uuid": wanted}


def _board_for_write(path: Path, root: list[Any] | None = None) -> list[Any]:
    """Normalize legacy board serialization in KiCad on an isolated copy."""
    root = root if root is not None else load_board(path)
    if int(_atom(root, "version") or 0) < AFFINE_FOOTPRINT_VERSION:
        root = _load_text(resave_pcb_native(path).decode("utf-8"))
        if int(_atom(root, "version") or 0) < AFFINE_FOOTPRINT_VERSION:
            raise ValueError("KiCad did not normalize the board to affine footprint format")
    return root


def strip_board_copper(path: Path, *, strip_copper: bool,
                       strip_outline: bool) -> dict[str, Any]:
    """Remove every copper object and optionally the Edge.Cuts outline in place.

    The bulk counterpart to the UUID-keyed ``remove_track``/``remove_via``/``remove_zone``
    operations: a routing-template build needs to turn a placed, routed board into a
    placed-but-unrouted one, and enumerating 1000+ exact object ids through the patch API
    is not a realistic workflow.  ``strip_copper`` removes all ``segment``/``arc``/``via``
    nodes and every copper-pour ``zone`` (the netlist and footprint pads stay -- the board
    keeps its nets, it just has no copper); a ``zone`` carrying a ``keepout`` child is a rule
    area, not copper, and stays.  ``strip_outline`` removes every Edge.Cuts ``gr_line``/
    ``gr_arc``/``gr_rect``/``gr_poly``.  Footprints, rule areas, text, and non-Edge graphic
    primitives are never touched.  Writes atomically and returns a receipt with per-kind
    removal counts; ``kept_rule_areas`` counts the board-level rule areas left in place.
    """
    root = _board_for_write(path)
    removed: dict[str, int] = {}
    if strip_copper:
        for kind in ("segment", "arc", "via"):
            nodes = _children(root, kind)
            removed[kind] = len(nodes)
            for node in nodes:
                root.remove(node)
        zones = _children(root, "zone")
        pours = [node for node in zones if _child(node, "keepout") is None]
        removed["zone"] = len(pours)
        removed["kept_rule_areas"] = len(zones) - len(pours)
        for node in pours:
            root.remove(node)
    if strip_outline:
        edges = 0
        for graphic in ("gr_line", "gr_arc", "gr_rect", "gr_poly"):
            for node in list(_children(root, graphic)):
                if str(_atom(node, "layer")) == "Edge.Cuts":
                    root.remove(node)
                    edges += 1
        removed["board_edge"] = edges
    write_text_atomic(path, dumps(root) + "\n")
    return {"strip_copper": strip_copper, "strip_outline": strip_outline,
            "removed": removed, "sha256": file_sha256(path)}


def apply_board_operations(
        path: Path, operations: list[dict[str, Any]],
        before_operation: Callable[[int, dict[str, Any], list[str]], None] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Apply ``operations`` in order to the board at ``path`` in memory; the file is not touched.

    Returns the per-operation results and the serialized post-operation board.
    ``before_operation(index, operation, copper_layers)`` runs just before each operation is
    applied, and raising from it refuses that operation.  This is the edit alone: writing the
    candidate, verifying it and rolling it back belong to ``pcb_workspace_tx``.
    """
    source_root = load_board(path)
    net_bindings = _bind_operation_nets(source_root, operations)
    root = _board_for_write(path, source_root)
    copper_layers = board_copper_layers(root)
    track_index = _TrackCoverIndex(root, operations)
    results = []
    for index, operation in enumerate(operations):
        if before_operation:
            before_operation(index, operation, copper_layers)
        results.append(_apply(root, operation, track_index, net_bindings[index]))
    return results, dumps(root) + "\n"


@contextmanager
def materialized_board(source: Path, serialized: str) -> Iterator[Path]:
    """Put ``serialized`` in a throwaway sibling file so it can be read like any other board.

    A sibling rather than a system temp directory: everything that reads a board reads it by path,
    and keeping it next to the original keeps any relative resolution identical.  The dot prefix
    and the ``finally`` unlink match ``write_text_atomic``, so a workspace listing never sees it.
    """
    fd, name = tempfile.mkstemp(prefix=f".{source.name}.pcb-projection-", suffix=".kicad_pcb",
                                dir=source.parent)
    projected = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        yield projected
    finally:
        projected.unlink(missing_ok=True)


@contextmanager
def projected_pcb_board(path: Path, operations: list[dict[str, Any]]) -> Iterator[tuple[Path, list[dict[str, Any]]]]:
    """Yield the post-operation board as a readable path, leaving ``path`` byte-for-byte untouched.

    Every question worth asking about a proposed patch -- does the placement gate still pass, how
    far apart are the pads now, where does a rotated land pattern actually land -- is a question
    about the board *after* the operations.  Asking it of the file on disk answers it about the
    board before, which is how a dry run comes to report a verdict for a placement it never
    evaluated.  Projecting first costs one serialize and one parse and removes the whole class.
    """
    if not operations:
        raise ValueError("operations must not be empty")
    source = path.expanduser().resolve()
    results, serialized = apply_board_operations(source, operations)
    with materialized_board(source, serialized) as projected:
        yield projected, results
