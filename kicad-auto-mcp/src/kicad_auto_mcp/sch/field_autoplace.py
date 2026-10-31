"""Collision-aware placement of visible symbol fields, optionally limited to a reference/block scope.

Each in-scope symbol's visible fields are stacked as one horizontal block beside the symbol's real
extent (library body graphics plus pins).  The sides are tried in a fixed preference: sides no pin
leaves first (above, right, below, left), then the rest.  The first side whose stack overlaps
nothing wins; otherwise the side with the least overlap area against symbol bodies, pins, wires,
labels, sheet texts, frame edges and every field that is not being moved (or was already placed
this pass).
Electrical geometry is never touched.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .pins import pin_locations_from_root
from .schematic import property_value
from ..core.sexpr_lite import child as _first, children as _children, tag as _tag
from .symbol_geometry import (Box, _font_size, _hidden, intersection_size, placed_symbol_geometry,
                              sheet_text_boxes, text_extent)


_SIDE_PREFERENCE = ("above", "right", "below", "left")
_CLEARANCE = 0.508
_LINE_PITCH = 1.2
_WIRE_HALF_WIDTH = 0.2


def scope_references(root: list[Any], references: list[str] | None = None,
                     block_id: str | None = None) -> set[str] | None:
    """Resolve the requested scope to component references; ``None`` means the whole sheet."""
    if references is None and block_id is None:
        return None
    symbols = {str((_first(item, "uuid") or [None, ""])[1]): property_value(item, "Reference")
               for item in _children(root, "symbol")}
    known = {value for value in symbols.values() if value}
    scope: set[str] = set()
    if references is not None:
        missing = sorted(set(references) - known)
        if missing:
            raise ValueError(f"unknown references for field autoplace: {missing}")
        scope |= set(references)
    if block_id is not None:
        groups = [item for item in _children(root, "group") if len(item) > 1 and str(item[1]) == block_id]
        if len(groups) != 1:
            raise ValueError(f"block_id must name exactly one native group: {block_id}")
        members = _first(groups[0], "members") or []
        scope |= {symbols[str(value)] for value in members[1:] if symbols.get(str(value))}
    return scope


def _overlap_area(box: Box, obstacles: list[Box]) -> float:
    total = 0.0
    for other in obstacles:
        width, height = intersection_size(box, other)
        if width > 0 and height > 0:
            total += width * height
    return total


def _pin_sides(symbol: dict[str, Any], pins: list[dict[str, Any]]) -> set[str]:
    body = symbol["body"] or symbol["extent"]
    sides = set()
    for pin in pins:
        x, y = pin["position"]
        if x < body[0] - 1e-6:
            sides.add("left")
        if x > body[2] + 1e-6:
            sides.add("right")
        if y < body[1] - 1e-6:
            sides.add("above")
        if y > body[3] + 1e-6:
            sides.add("below")
    return sides


def _stack(side: str, extent: Box, sizes: list[tuple[float, float, float]]) -> list[tuple[list[float], Box]]:
    """Centre positions and boxes for fields stacked on ``side`` of ``extent``."""
    pitches = [height * _LINE_PITCH for _, height, _ in sizes]
    stack_height = sum(pitches)
    widest = max(length for length, _, _ in sizes)
    center_x, center_y = (extent[0] + extent[2]) / 2, (extent[1] + extent[3]) / 2
    if side == "above":
        top = extent[1] - _CLEARANCE - stack_height
    elif side == "below":
        top = extent[3] + _CLEARANCE
    else:
        top = center_y - stack_height / 2
    placed = []
    for (length, height, _), pitch in zip(sizes, pitches):
        y = top + pitch / 2
        if side == "right":
            x = extent[2] + _CLEARANCE + length / 2
        elif side == "left":
            x = extent[0] - _CLEARANCE - widest + length / 2
        else:
            x = center_x
        placed.append(([round(x, 4), round(y, 4)],
                       (x - length / 2, y - height / 2, x + length / 2, y + height / 2)))
        top += pitch
    return placed


def autoplace_symbol_fields(root: list[Any], scope: set[str] | None = None,
                            pin_locations: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    geometry = {item["reference"]: item for item in placed_symbol_geometry(root)}
    pins = pin_locations if pin_locations is not None else pin_locations_from_root(root, Path("."))
    pins_by_reference: dict[str, list[dict[str, Any]]] = {}
    for pin in pins:
        if not pin.get("hidden"):
            pins_by_reference.setdefault(pin["reference"], []).append(pin)
    moving = {reference for reference, item in geometry.items()
              if not item["is_power_symbol"] and (scope is None or reference in scope)}
    obstacles: list[Box] = []
    for reference, item in geometry.items():
        obstacles.extend(box for box in (item["body"], item["pins_box"]) if box)
        if reference not in moving:
            obstacles.extend(field["box"] for field in item["fields"])
    obstacles.extend(entry["box"] for entry in sheet_text_boxes(root))
    for wire in _children(root, "wire"):
        pts = _first(wire, "pts")
        points = [(float(node[1]), float(node[2])) for node in _children(pts, "xy")] if pts else []
        if len(points) >= 2:
            (x0, y0), (x1, y1) = points[0], points[1]
            obstacles.append((min(x0, x1) - _WIRE_HALF_WIDTH, min(y0, y1) - _WIRE_HALF_WIDTH,
                              max(x0, x1) + _WIRE_HALF_WIDTH, max(y0, y1) + _WIRE_HALF_WIDTH))

    for rectangle in _children(root, "rectangle"):     # frame edges: keep fields off the border
        start, end = _first(rectangle, "start"), _first(rectangle, "end")
        if start and end:
            x0, x1 = sorted((float(start[1]), float(end[1])))
            y0, y1 = sorted((float(start[2]), float(end[2])))
            obstacles.extend([(x0, y0 - _WIRE_HALF_WIDTH, x1, y0 + _WIRE_HALF_WIDTH),
                              (x0, y1 - _WIRE_HALF_WIDTH, x1, y1 + _WIRE_HALF_WIDTH),
                              (x0 - _WIRE_HALF_WIDTH, y0, x0 + _WIRE_HALF_WIDTH, y1),
                              (x1 - _WIRE_HALF_WIDTH, y0, x1 + _WIRE_HALF_WIDTH, y1)])

    changes: list[dict[str, Any]] = []
    for item in _children(root, "symbol"):
        reference = property_value(item, "Reference") or ""
        if reference not in moving:
            continue
        symbol = geometry[reference]
        at = _first(item, "at")
        rotation = float(at[3]) if at is not None and len(at) > 3 else 0.0
        fields = [field for field in _children(item, "property")
                  if len(field) > 2 and str(field[2]) and not _hidden(field) and _first(field, "at")]
        if not fields:
            continue
        order = {"Reference": 0, "Value": 1}
        fields.sort(key=lambda field: order.get(str(field[1]), 2))
        sizes = []
        for field in fields:
            height, width = _font_size(field)
            sizes.append((text_extent(str(field[2]), height, width)[0], height, width))
        occupied = _pin_sides(symbol, pins_by_reference.get(reference, []))
        sides = ([side for side in _SIDE_PREFERENCE if side not in occupied]
                 + [side for side in _SIDE_PREFERENCE if side in occupied])
        best: tuple[float, int, str, list[tuple[list[float], Box]]] | None = None
        for rank, side in enumerate(sides):
            placed = _stack(side, symbol["extent"], sizes)
            score = sum(_overlap_area(box, obstacles) for _, box in placed)
            if best is None or (score, rank) < (best[0], best[1]):
                best = (score, rank, side, placed)
            if score == 0:
                break
        assert best is not None
        _, _, side, placed = best
        # A field angle is relative to the symbol: 90 on a 90/270-rotated symbol reads horizontally.
        angle = 90 if round(rotation) % 180 == 90 else 0
        for field, (position, box) in zip(fields, placed):
            field_at = _first(field, "at")
            field_at[1:] = [position[0], position[1], angle]
            effects = _first(field, "effects")
            if effects is not None:
                effects[:] = [value for value in effects
                              if not (isinstance(value, list) and value and _tag(value[0]) == "justify")]
            obstacles.append(box)
            changes.append({"reference": reference, "field": str(field[1]), "position": position,
                            "side": side, "overlap_mm2": round(best[0], 4)})
    return changes


__all__ = ["autoplace_symbol_fields", "scope_references"]
