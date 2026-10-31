"""Drawing extents of schematic objects, calibrated against ``kicad-cli sch export svg``.

Symbol bodies come from the embedded library graphics (rectangles, polylines, circles, arcs,
beziers) of the placed unit and body style, transformed by the placed rotation/mirror; pin lines
are kept separately so a caller can choose body-only or body-plus-pins.  Both match KiCad's
plotted strokes exactly.  Text extents (visible fields, pin names, labels, sheet texts) use a
stroke-font bound: a glyph advance of ``CHAR_WIDTH_RATIO`` times the font width, which contains
KiCad's plotted glyphs, and one font height per line.  Labels follow their written justification
and KiCad's measured offsets.  ``tests/test_geometry_calibration.py`` keeps these honest.
Extents serve placement, readability findings and frame fitting, never electrical evidence.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .pins import _world, pin_definitions, symbol_definition
from .schematic import property_value
from ..core.sexpr_lite import child as _first, children as _children, tag as _tag


Box = tuple[float, float, float, float]

CHAR_WIDTH_RATIO = 0.95   # ~1.21 mm per glyph at 1.27 mm: contains even W and M as plotted
DEFAULT_TEXT_SIZE = 1.27
DEFAULT_PIN_NAME_OFFSET = 0.508
_GRAPHIC_TAGS = {"rectangle", "polyline", "circle", "arc", "bezier", "text_box"}
_UNIT_PATTERN = re.compile(r"_(\d+)_(\d+)$")
_MARKUP = re.compile(r"[~_^]\{([^}]*)\}")


def union(boxes: list[Box]) -> Box | None:
    boxes = [box for box in boxes if box is not None]
    if not boxes:
        return None
    return (min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes))


def intersection_size(first: Box, second: Box) -> tuple[float, float]:
    """Overlap width and height; either is <= 0 when the boxes are disjoint or only touch."""
    return (min(first[2], second[2]) - max(first[0], second[0]),
            min(first[3], second[3]) - max(first[1], second[1]))


def _round_box(box: Box) -> Box:
    return tuple(round(value, 4) for value in box)  # type: ignore[return-value]


def _xy(node: list[Any] | None) -> tuple[float, float] | None:
    if node is None or len(node) < 3:
        return None
    return float(node[1]), float(node[2])


def _hidden(node: list[Any]) -> bool:
    """KiCad 6-8 write ``hide`` inside ``effects``; KiCad 9+ write ``(hide yes)`` on the node."""
    def flag(item: Any) -> bool:
        if isinstance(item, list):
            return bool(item) and _tag(item[0]) == "hide" and (len(item) < 2 or _tag(item[1]) != "no")
        return _tag(item) == "hide"
    effects = _first(node, "effects")
    return any(flag(item) for item in node[1:]) or bool(
        effects and any(flag(item) for item in effects[1:]))


def _font_size(node: list[Any] | None) -> tuple[float, float]:
    effects = _first(node, "effects") if node else None
    font = _first(effects, "font") if effects else None
    size = _first(font, "size") if font else None
    if size and len(size) >= 3:
        return float(size[1]), float(size[2])
    return DEFAULT_TEXT_SIZE, DEFAULT_TEXT_SIZE


def _justify(node: list[Any]) -> set[str]:
    effects = _first(node, "effects")
    justify = _first(effects, "justify") if effects else None
    return {_tag(value) for value in (justify or [])[1:]}


def text_extent(text: str, height: float, width: float) -> tuple[float, float]:
    lines = _MARKUP.sub(r"\1", str(text)).split("\n") or [""]
    length = max(len(line) for line in lines) * width * CHAR_WIDTH_RATIO
    return length, height * (1 + 0.6 * (len(lines) - 1))


def _local_text_box(length: float, height: float, justify: set[str]) -> Box:
    """Offsets of an unrotated text around its anchor (screen y down)."""
    x0 = 0.0 if "left" in justify else -length if "right" in justify else -length / 2
    y0 = 0.0 if "top" in justify else -height if "bottom" in justify else -height / 2
    return x0, y0, x0 + length, y0 + height


def _rotate_screen(x: float, y: float, angle: float) -> tuple[float, float]:
    """KiCad text rotation: positive angles turn counter-clockwise as drawn (y down)."""
    radians = math.radians(angle)
    return (x * math.cos(radians) + y * math.sin(radians),
            -x * math.sin(radians) + y * math.cos(radians))


def _symbol_screen_map(rotation: float, mirror: str | None):
    """The placed symbol transform applied to a screen-space offset vector."""
    def apply(x: float, y: float) -> tuple[float, float]:
        # ``_world`` maps library (y up) offsets; feed it the y-flipped screen vector.
        world = _world(x, -y, (0.0, 0.0), rotation, mirror)
        return world[0], world[1]
    return apply


def text_box(position: tuple[float, float] | list[float], text: str, height: float, width: float,
             angle: float = 0.0, justify: set[str] | None = None, transform=None) -> Box | None:
    if not str(text):
        return None
    length, line_height = text_extent(text, height, width)
    local = _local_text_box(length, line_height, justify or set())
    corners = [_rotate_screen(x, y, angle) for x in (local[0], local[2]) for y in (local[1], local[3])]
    if transform is not None:
        corners = [transform(x, y) for x, y in corners]
    return _round_box((float(position[0]) + min(x for x, _ in corners),
                       float(position[1]) + min(y for _, y in corners),
                       float(position[0]) + max(x for x, _ in corners),
                       float(position[1]) + max(y for _, y in corners)))


def _graphic_points(node: list[Any]) -> list[tuple[float, float]]:
    tag = _tag(node[0])
    if tag in {"rectangle", "text_box"}:
        start, end = _xy(_first(node, "start")), _xy(_first(node, "end"))
        if tag == "text_box" and start and not end:
            size = _first(node, "size")
            end = (start[0] + float(size[1]), start[1] - float(size[2])) if size else None
        return [point for point in (start, end) if point]
    if tag in {"polyline", "bezier"}:
        pts = _first(node, "pts")
        return [point for point in (_xy(item) for item in _children(pts, "xy")) if point] if pts else []
    if tag == "circle":
        center, radius = _xy(_first(node, "center")), _first(node, "radius")
        if not center or not radius:
            return []
        r = float(radius[1])
        return [(center[0] - r, center[1] - r), (center[0] + r, center[1] + r)]
    if tag == "arc":
        start, mid, end = (_xy(_first(node, key)) for key in ("start", "mid", "end"))
        points = [point for point in (start, mid, end) if point]
        if len(points) == 3:
            points.extend(_arc_samples(*points))
        return points
    return []


def _arc_samples(start: tuple[float, float], mid: tuple[float, float],
                 end: tuple[float, float], count: int = 16) -> list[tuple[float, float]]:
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    determinant = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(determinant) < 1e-12:
        return []
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay)
          + (cx * cx + cy * cy) * (ay - by)) / determinant
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx)
          + (cx * cx + cy * cy) * (bx - ax)) / determinant
    radius = math.hypot(ax - ux, ay - uy)
    angle = lambda point: math.atan2(point[1] - uy, point[0] - ux)
    a0, am, a1 = angle(start), angle(mid), angle(end)
    sweep = (a1 - a0) % (2 * math.pi)
    if (am - a0) % (2 * math.pi) > sweep:   # the arc runs the other way round
        sweep -= 2 * math.pi
    return [(ux + radius * math.cos(a0 + sweep * index / count),
             uy + radius * math.sin(a0 + sweep * index / count)) for index in range(1, count)]


def _unit_graphics(definition: list[Any], unit: int, body_style: int) -> list[list[Any]]:
    graphics: list[list[Any]] = []
    for item in definition[2:]:
        if not isinstance(item, list) or not item:
            continue
        tag = _tag(item[0])
        if tag in _GRAPHIC_TAGS:
            graphics.append(item)
        elif tag == "symbol" and len(item) > 1:
            match = _UNIT_PATTERN.search(str(item[1]))
            if match and int(match.group(1)) in {0, unit} and int(match.group(2)) in {0, body_style}:
                graphics.extend(child for child in item[2:]
                                if isinstance(child, list) and child and _tag(child[0]) in _GRAPHIC_TAGS)
    return graphics


def _pin_name_policy(definition: list[Any]) -> tuple[float, bool]:
    node = _first(definition, "pin_names")
    if node is None:
        return DEFAULT_PIN_NAME_OFFSET, False
    offset = _first(node, "offset")
    return (float(offset[1]) if offset and len(offset) > 1 else DEFAULT_PIN_NAME_OFFSET,
            _hidden(node))


def _pin_nodes(definition: list[Any], unit: int, body_style: int) -> dict[tuple[str, float, float], list[Any]]:
    """Raw pin nodes by (number, x, y) so pin-name font sizes can be read."""
    nodes: dict[tuple[str, float, float], list[Any]] = {}
    for item in definition[2:]:
        if not (isinstance(item, list) and item and _tag(item[0]) == "symbol" and len(item) > 1):
            continue
        match = _UNIT_PATTERN.search(str(item[1]))
        if not match or int(match.group(1)) not in {0, unit} or int(match.group(2)) not in {0, body_style}:
            continue
        for pin in _children(item, "pin"):
            at, number = _first(pin, "at"), _first(pin, "number")
            if at and number:
                nodes[(str(number[1]), float(at[1]), float(at[2]))] = pin
    return nodes


def placed_symbol_geometry(root: list[Any]) -> list[dict[str, Any]]:
    """Body, pin-line, visible-field and pin-name extents of every placed symbol on the sheet."""
    result: list[dict[str, Any]] = []
    for symbol in root[1:]:
        if not isinstance(symbol, list) or not symbol or _tag(symbol[0]) != "symbol":
            continue
        reference = property_value(symbol, "Reference")
        lib_id, at = _first(symbol, "lib_id"), _first(symbol, "at")
        if not reference or not lib_id or not at:
            continue
        lib_name = _first(symbol, "lib_name")
        definition = symbol_definition(root, str((lib_name or lib_id)[1]))
        origin = (float(at[1]), float(at[2]))
        rotation = float(at[3]) if len(at) > 3 else 0.0
        mirror_node = _first(symbol, "mirror")
        mirror = str(mirror_node[1]) if mirror_node and len(mirror_node) > 1 else None
        unit_node = _first(symbol, "unit")
        unit = int(unit_node[1]) if unit_node and len(unit_node) > 1 else 1
        style_node = _first(symbol, "body_style") or _first(symbol, "convert")
        body_style = int(style_node[1]) if style_node and len(style_node) > 1 else 1
        uuid_node = _first(symbol, "uuid")
        transform = _symbol_screen_map(rotation, mirror)

        def world(x: float, y: float) -> tuple[float, float]:
            return _world(x, y, origin, rotation, mirror)

        body: Box | None = None
        pins_box: Box | None = None
        pin_names: list[dict[str, Any]] = []
        pin_lines: list[dict[str, Any]] = []
        if definition is not None:
            points = [world(x, y) for graphic in _unit_graphics(definition, unit, body_style)
                      for x, y in _graphic_points(graphic)]
            if points:
                body = _round_box((min(x for x, _ in points), min(y for _, y in points),
                                   max(x for x, _ in points), max(y for _, y in points)))
            name_offset, names_hidden = _pin_name_policy(definition)
            raw_pins = _pin_nodes(definition, unit, body_style)
            pin_boxes: list[Box] = []
            for pin in pin_definitions(definition):
                if pin["unit"] not in {0, unit} or pin["hidden"]:
                    continue
                direction = (math.cos(math.radians(pin["angle"])), math.sin(math.radians(pin["angle"])))
                tip = (pin["x"], pin["y"])
                inner = (tip[0] + direction[0] * pin["length"], tip[1] + direction[1] * pin["length"])
                a, b = world(*tip), world(*inner)
                pin_lines.append({"pin": pin["number"], "tip": (round(a[0], 4), round(a[1], 4)),
                                  "inner": (round(b[0], 4), round(b[1], 4))})
                pin_boxes.append((min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])))
                name = str(pin["name"])
                if names_hidden or not name or name == "~" or name_offset <= 0:
                    continue
                raw = raw_pins.get((pin["number"], pin["x"], pin["y"]))
                height, width = _font_size(_first(raw, "name")) if raw else (DEFAULT_TEXT_SIZE,) * 2
                length = text_extent(name, height, width)[0]
                start = name_offset
                corners = []
                for along in (start, start + length):
                    for across in (-height / 2, height / 2):
                        corners.append(world(inner[0] + direction[0] * along - direction[1] * across,
                                             inner[1] + direction[1] * along + direction[0] * across))
                pin_names.append({"pin": pin["number"], "text": name, "box": _round_box((
                    min(x for x, _ in corners), min(y for _, y in corners),
                    max(x for x, _ in corners), max(y for _, y in corners)))})
            pins_box = union(pin_boxes)
            if pins_box is not None:
                pins_box = _round_box(pins_box)
        fields: list[dict[str, Any]] = []
        for field in _children(symbol, "property"):
            if len(field) < 3 or _hidden(field):
                continue
            field_at = _first(field, "at")
            value = str(field[2])
            if not field_at or not value:
                continue
            height, width = _font_size(field)
            box = text_box((float(field_at[1]), float(field_at[2])), value, height, width,
                           float(field_at[3]) if len(field_at) > 3 else 0.0, _justify(field), transform)
            if box is not None:
                fields.append({"name": str(field[1]), "text": value, "box": box})
        result.append({
            "reference": reference, "lib_id": str(lib_id[1]),
            "uuid": str(uuid_node[1]) if uuid_node and len(uuid_node) > 1 else None,
            "is_power_symbol": reference.startswith("#") or str(lib_id[1]).startswith("power:"),
            "position": list(origin), "body": body, "pins_box": pins_box,
            "extent": union([box for box in (body, pins_box) if box]) or (origin + origin),
            "fields": fields, "pin_names": pin_names, "pin_lines": pin_lines,
        })
    return result


# Measured on kicad-cli renders (1.27 mm font): local-label text starts 0.4 mm past its anchor and
# sits 0.51 mm off the wire; a global flag's outline runs 4.04 mm longer than its text and spans
# one font height either side; a hierarchical label's text starts 1.86 mm past its anchor.
_LABEL_WIRE_GAP_MM = 0.51
_LABEL_TEXT_START_MM = 0.4
_GLOBAL_OUTLINE_EXTRA_MM = 4.04
_HIERARCHICAL_TEXT_START_MM = 1.86


def label_box(node: list[Any]) -> Box | None:
    """Text (and flag outline) extent of a local, global or hierarchical label.

    KiCad draws label text readable: a label at 180/270 degrees draws as 0/90 with the written
    justification.  ``left`` runs the text away from the anchor along +x of that reading frame,
    ``right`` towards it, none centres it.  Local-label text sits beside the wire (``bottom``);
    flags are centred on it.
    """
    at = _first(node, "at")
    if not at or len(node) < 2:
        return None
    height, width = _font_size(node)
    length = text_extent(str(node[1]), height, width)[0]
    angle = round(float(at[3]) if len(at) > 3 else 0.0) % 180
    justify = _justify(node)
    if _tag(node[0]) == "label":
        run = _LABEL_TEXT_START_MM + length
        across = (-(_LABEL_WIRE_GAP_MM + height), -_LABEL_WIRE_GAP_MM)
    elif _tag(node[0]) == "global_label":
        run = length + _GLOBAL_OUTLINE_EXTRA_MM
        across = (-height, height)
    else:
        run = _HIERARCHICAL_TEXT_START_MM + length
        across = (-height / 2, height / 2)
    along = ((0.0, run) if "left" in justify else (-run, 0.0) if "right" in justify
             else (-run / 2, run / 2))
    corners = [_rotate_screen(x, y, angle) for x in along for y in across]
    x, y = float(at[1]), float(at[2])
    return _round_box((x + min(cx for cx, _ in corners), y + min(cy for _, cy in corners),
                       x + max(cx for cx, _ in corners), y + max(cy for _, cy in corners)))


def sheet_text_boxes(root: list[Any]) -> list[dict[str, Any]]:
    """Visible text extents of labels and free texts at sheet level."""
    result: list[dict[str, Any]] = []
    for node in root[1:]:
        if not isinstance(node, list) or not node:
            continue
        tag = _tag(node[0])
        uuid_node = _first(node, "uuid")
        uuid_value = str(uuid_node[1]) if uuid_node and len(uuid_node) > 1 else None
        if tag in {"label", "global_label", "hierarchical_label"}:
            box = label_box(node)
            kind = "label"
        elif tag == "text" and len(node) > 1 and not _hidden(node):
            at = _first(node, "at")
            if not at:
                continue
            height, width = _font_size(node)
            box = text_box((float(at[1]), float(at[2])), str(node[1]), height, width,
                           float(at[3]) if len(at) > 3 else 0.0, _justify(node))
            kind = "text"
        else:
            continue
        if box is not None:
            result.append({"kind": kind, "label_type": tag, "text": str(node[1]),
                           "uuid": uuid_value, "box": box})
    return result


__all__ = ["Box", "CHAR_WIDTH_RATIO", "intersection_size", "label_box", "placed_symbol_geometry",
           "sheet_text_boxes", "text_box", "text_extent", "union"]
