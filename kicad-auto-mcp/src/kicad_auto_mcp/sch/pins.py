from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any


from .schematic import load, object_ref, property_value
from .sheet_instances import read_hierarchy
from ..core.sexpr_lite import child as _first, children as _children, tag as _tag


def pin_definitions(symbol_def: list[Any]) -> list[dict[str, Any]]:
    pins: list[dict[str, Any]] = []
    unit_pattern = re.compile(r"_(\d+)_(\d+)$")

    def visit(node: Any, unit: int = 0) -> None:
        if not isinstance(node, list) or not node:
            return
        if _tag(node[0]) == "symbol" and len(node) > 1:
            match = unit_pattern.search(str(node[1]))
            if match:
                unit = int(match.group(1))
        if _tag(node[0]) == "pin":
            at = _first(node, "at") or [None, 0, 0, 0]
            length = _first(node, "length") or [None, 0]
            name = _first(node, "name") or [None, ""]
            number = _first(node, "number") or [None, ""]
            pins.append({
                "number": str(number[1]), "name": str(name[1]),
                "type": str(node[1]) if len(node) > 1 else "passive",
                "hidden": _first(node, "hide") is not None,
                "x": float(at[1]), "y": float(at[2]),
                "angle": float(at[3]) if len(at) > 3 else 0.0,
                "length": float(length[1]), "unit": unit,
            })
        for child in node:
            if isinstance(child, list):
                visit(child, unit)

    visit(symbol_def)
    best: dict[tuple[str, int], dict[str, Any]] = {}
    for pin in pins:
        key = (pin["number"], pin["unit"])
        if key not in best or pin["length"] > best[key]["length"]:
            best[key] = pin
    return list(best.values())


def symbol_definition(root: list[Any], lib_id: str) -> list[Any] | None:
    library = _first(root, "lib_symbols")
    if not library:
        return None
    bare = lib_id.split(":")[-1]
    fallback = None
    for item in library[1:]:
        if not isinstance(item, list) or not item or _tag(item[0]) != "symbol" or len(item) < 2:
            continue
        name = str(item[1])
        if name == lib_id:
            return item
        candidate = name.split(":")[-1]
        if candidate == bare or candidate.startswith(bare + "_"):
            fallback = fallback or item
    return fallback


def _world(local_x: float, local_y: float, origin: tuple[float, float], rotation: float, mirror: str | None) -> tuple[float, float]:
    # KiCad library coordinates are Y-up; schematic coordinates are Y-down.
    x, y = local_x, -local_y
    # Eeschema rotates in screen coordinates (Y-down), opposite math-CCW.
    angle = math.radians(-rotation)
    x, y = x * math.cos(angle) - y * math.sin(angle), x * math.sin(angle) + y * math.cos(angle)
    if mirror == "x":
        y = -y
    elif mirror == "y":
        x = -x
    return round(origin[0] + x, 4), round(origin[1] + y, 4)


def pinless_symbol_references(root: list[Any]) -> set[str]:
    """Placed symbols whose embedded library definition has no pins at all.

    These are mechanical parts (``Mechanical:MountingHole``, ``Mechanical:Fiducial``, logos):
    they take part in no net, so no functional block can own them.  A symbol whose definition is
    missing is not reported; it is not known to be pinless.
    """
    result: set[str] = set()
    for symbol in root[1:]:
        if not isinstance(symbol, list) or not symbol or _tag(symbol[0]) != "symbol":
            continue
        reference = property_value(symbol, "Reference")
        lib = _first(symbol, "lib_id")
        if not reference or not lib or len(lib) < 2:
            continue
        definition = symbol_definition(root, str(lib[1]))
        if definition is not None and not pin_definitions(definition):
            result.add(reference)
    return result


def list_pin_locations(path: Path, reference: str | None = None) -> list[dict[str, Any]]:
    return [pin for sheet in read_hierarchy(path).sheets
            for pin in pin_locations_from_root(sheet.root, sheet.file, reference, sheet_path=sheet.path)]


def list_sheet_pin_locations(path: Path, reference: str | None = None) -> list[dict[str, Any]]:
    return pin_locations_from_root(load(path), path, reference)


def pin_locations_from_root(root: list[Any], path: Path, reference: str | None = None,
                            *, sheet_path: str = "/") -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for symbol in root[1:]:
        if not isinstance(symbol, list) or not symbol or _tag(symbol[0]) != "symbol":
            continue
        ref = property_value(symbol, "Reference")
        if not ref or (reference and ref != reference):
            continue
        lib = _first(symbol, "lib_id")
        at = _first(symbol, "at")
        if not lib or not at:
            continue
        unit_node = _first(symbol, "unit")
        unit = int(unit_node[1]) if unit_node and len(unit_node) > 1 else 1
        mirror_node = _first(symbol, "mirror")
        mirror = str(mirror_node[1]) if mirror_node and len(mirror_node) > 1 else None
        definition = symbol_definition(root, str(lib[1]))
        if not definition:
            continue
        rotation = float(at[3]) if len(at) > 3 else 0.0
        placed_pin_uuids = {
            str(node[1]): str(uuid_node[1])
            for node in _children(symbol, "pin")
            if len(node) > 1 and (uuid_node := _first(node, "uuid")) and len(uuid_node) > 1
        }
        for pin in pin_definitions(definition):
            if pin["unit"] not in {0, unit}:
                continue
            location = _world(pin["x"], pin["y"], (float(at[1]), float(at[2])), rotation, mirror)
            bodyward = _world(
                pin["x"] + math.cos(math.radians(pin["angle"])),
                pin["y"] + math.sin(math.radians(pin["angle"])),
                (float(at[1]), float(at[2])), rotation, mirror,
            )
            outward = round(math.degrees(math.atan2(-(location[1] - bodyward[1]), location[0] - bodyward[0])) / 90) * 90 % 360
            pin_uuid = placed_pin_uuids.get(pin["number"])
            locator = {"reference": ref, "pin_number": pin["number"], "unit": unit}
            result.append({
                "reference": ref, "number": pin["number"], "name": pin["name"],
                "type": pin["type"], "hidden": pin["hidden"], "position": list(location), "outward_angle": outward,
                "unit": unit, "lib_id": str(lib[1]), "uuid": pin_uuid, "sheet_path": sheet_path,
                "mcp_ref": object_ref(path, "pin", locator, pin_uuid, sheet_path=sheet_path),
            })
    return result
