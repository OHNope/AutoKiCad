"""Pin anchors and anchored power symbols shared by the schematic write tools.

An ``anchor`` names a symbol pin or a wire (``mcp_ref`` or locator); ``label_anchor_pin`` and
``label_anchor_wire`` resolve it against one ``SchematicReadCache`` snapshot so a batch plans
against a single graph.  A standard power symbol or PWR_FLAG placed on a pin or a wire endpoint
goes through ``anchored_power_symbol_operations``, which applies the shared attachment rules of
``schematic_power_attachment``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .library import symbol_info
from .pins import _world, list_sheet_pin_locations
from .schematic import read_sheet_graph
from .schematic_power_attachment import PowerAttachmentScene, plan_pin_power_attachment


def label_anchor_locator(path: Path, anchor: dict[str, Any]) -> dict[str, Any]:
    anchor_path = anchor.get("schematic_path")
    if anchor_path and Path(str(anchor_path)).expanduser().resolve() != path:
        raise ValueError("anchor belongs to a different schematic")
    locator = anchor.get("locator", anchor)
    if not isinstance(locator, dict):
        raise ValueError("anchor locator must be an object")
    return locator


class SchematicReadCache:
    """One immutable graph/pin snapshot for a batch planning request."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._graph: dict[str, Any] | None = None
        self._pins: list[dict[str, Any]] | None = None

    def graph(self) -> dict[str, Any]:
        if self._graph is None:
            self._graph = read_sheet_graph(self.path)
        return self._graph

    def pins(self, reference: str | None = None) -> list[dict[str, Any]]:
        if self._pins is None:
            self._pins = list_sheet_pin_locations(self.path)
        if reference is None:
            return self._pins
        return [pin for pin in self._pins if pin["reference"] == reference]


def label_anchor_pin(path: Path, anchor: dict[str, Any],
                     read_cache: SchematicReadCache | None = None) -> dict[str, Any]:
    locator = label_anchor_locator(path, anchor)
    reference = str(locator.get("reference") or "")
    pin_number = str(locator.get("pin_number") or locator.get("pin") or "")
    anchor_uuid = str(anchor.get("uuid") or "")
    matches = [
        pin for pin in (read_cache.pins(reference or None) if read_cache else
                        list_sheet_pin_locations(path, reference or None))
        if ((anchor_uuid and str(pin.get("uuid") or "") == anchor_uuid) or
            (not anchor_uuid and pin["reference"] == reference and pin["number"] == pin_number))
    ]
    if len(matches) != 1:
        raise ValueError("pin anchor is missing or ambiguous")
    return matches[0]


def label_anchor_wire(path: Path, anchor: dict[str, Any],
                      read_cache: SchematicReadCache | None = None) -> tuple[dict[str, Any], bool]:
    """Resolve a wire anchor; the bool reports a rebind from a stale or partial locator."""
    locator = label_anchor_locator(path, anchor)
    anchor_uuid = str(anchor.get("uuid") or "")
    wires = (read_cache.graph() if read_cache else read_sheet_graph(path))["wires"]
    matches = [wire for wire in wires if anchor_uuid and str(wire.get("uuid") or "") == anchor_uuid]
    if len(matches) != 1:
        # A compact model selector may omit the native UUID.  The immutable
        # normalized endpoints are a safe fallback only when exactly one segment
        # matches; ambiguity remains fail-closed.
        matches = [wire for wire in wires if wire["mcp_ref"]["locator"] == locator]
        if len(matches) != 1:
            raise ValueError("wire anchor is missing or ambiguous")
        return matches[0], True
    return matches[0], bool(locator and locator != matches[0]["mcp_ref"]["locator"])


def wire_end_angle(start: list[float], end: list[float]) -> int:
    """Screen angle (90 = up) of the direction from ``start`` towards ``end``."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    if dx and dy:
        raise ValueError("wire anchor segment must be orthogonal")
    if not dx and not dy:
        raise ValueError("wire anchor segment must have nonzero length")
    if dx > 0:
        return 0
    if dx < 0:
        return 180
    return 270 if dy > 0 else 90


def wire_endpoint_terminal(path: Path, anchor: dict[str, Any], endpoint: str | None,
                           read_cache: SchematicReadCache | None = None) -> dict[str, Any]:
    """A wire endpoint as a pin-like terminal whose outward direction continues the wire."""
    endpoint = endpoint or anchor.get("endpoint")
    if endpoint not in {"start", "end"}:
        raise ValueError("wire anchor requires endpoint=start or endpoint=end")
    wire, _ = label_anchor_wire(path, anchor, read_cache)
    position = [float(value) for value in wire[endpoint]]
    other = [float(value) for value in wire["end" if endpoint == "start" else "start"]]
    return {"position": position, "outward_angle": wire_end_angle(other, position),
            "mcp_ref": wire["mcp_ref"], "endpoint": endpoint}


def next_power_reference(existing: set[str], requested: str | None = None, prefix: str = "#PWR") -> str:
    if requested is not None:
        if requested in existing:
            raise ValueError(f"duplicate reference: {requested}")
        return requested
    index = 1
    while f"{prefix}{index:03d}" in existing:
        index += 1
    return f"{prefix}{index:03d}"


def intrinsic_power_angle(lib_id: str, project_path: Path | None = None) -> float:
    # The project's own library tables count too: an imported design's power symbols live there.
    intrinsic = symbol_info(lib_id, project_path).get("pins", [])
    if len(intrinsic) != 1:
        raise ValueError(f"standard power symbol must expose exactly one pin: {lib_id}")
    return float(intrinsic[0].get("angle", 0))


def power_pin_offset(lib_id: str, angle: float,
                     project_path: Path | None = None) -> tuple[float, float]:
    """Schematic offset of a power symbol's single pin from its origin at ``angle``."""
    intrinsic = symbol_info(lib_id, project_path).get("pins", [])
    if len(intrinsic) != 1:
        raise ValueError(f"standard power symbol must expose exactly one pin: {lib_id}")
    x, y = _world(float(intrinsic[0].get("x", 0)), float(intrinsic[0].get("y", 0)),
                  (0.0, 0.0), angle, None)
    return float(x), float(y)


def power_attachment_scene(read_cache: SchematicReadCache) -> PowerAttachmentScene:
    return PowerAttachmentScene(
        read_cache.graph(), read_cache.pins(),
        lambda lib_id: intrinsic_power_angle(lib_id, read_cache.path),
        lambda lib_id, angle: power_pin_offset(lib_id, angle, read_cache.path),
    )


def _single_pin_power_symbol(lib_id: str, path: Path) -> bool:
    try:
        info = symbol_info(lib_id, path)
    except ValueError:
        return False
    return len(info.get("pins", [])) == 1


def rail_power_lib_id(path: Path, rail: str,
                      read_cache: SchematicReadCache | None = None,
                      lib_id: str | None = None) -> str:
    """The library symbol that draws ``rail``.

    KiCad names a power symbol's net by its Value, so a project rail without its own library
    symbol (``+3V3_EXT``) is drawn with an existing single-pin power graphic (``power:+3V3``)
    whose Value is the rail.  An explicit ``lib_id`` chooses that graphic.  Otherwise the symbol
    is ``power:<rail>`` unless the schematic already draws that Value with another symbol.

    Imported designs (OrCAD, Allegro, Altium) carry their own power symbols, such as
    ``orcad_import:PWR_DOVDD_1V8_VCC`` for a ``DOVDD_1V8`` rail that KiCad's ``power`` library
    does not have.  Reusing the one already on the sheet keeps the rail's net name and symbol.
    """
    graph = (read_cache or SchematicReadCache(path)).graph()
    if lib_id:
        lib_id = str(lib_id).strip()
        on_sheet = any(item.get("is_power_symbol") and item.get("lib_id") == lib_id
                       for item in graph["symbols"])
        if (lib_id == "power:PWR_FLAG" or not (lib_id.startswith("power:") or on_sheet)
                or not _single_pin_power_symbol(lib_id, path)):
            raise ValueError("lib_id must name a single-pin power: library symbol (or a power "
                             f"symbol already on the sheet) other than PWR_FLAG: {lib_id}")
        return lib_id
    used = sorted({str(item["lib_id"]) for item in graph["symbols"]
                   if item.get("is_power_symbol") and item.get("lib_id")
                   and str(item.get("value") or "").strip() == rail})
    standard = f"power:{rail}"
    if standard in used or (not used and _single_pin_power_symbol(standard, path)):
        return standard
    if used:
        return used[0]
    # Suggest the library rail the project rail is named after (+3V3_EXT -> power:+3V3).
    parts = rail.split("_")
    base = next((f"power:{'_'.join(parts[:count])}" for count in range(len(parts) - 1, 0, -1)
                 if _single_pin_power_symbol(f"power:{'_'.join(parts[:count])}", path)), "power:VCC")
    raise ValueError(
        f"no power:{rail} library symbol; draw the project rail with an existing power graphic "
        f"by passing lib_id (for example lib_id={base!r}, Value={rail!r} names the net)"
    )


def anchored_power_symbol_operations(
        path: Path, rail: str, reference: str, anchor: dict[str, Any] | None,
        position: list[float] | None, read_cache: SchematicReadCache | None = None,
        scene: PowerAttachmentScene | None = None, endpoint: str | None = None,
        lib_id: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | None]:
    """Return (operations, new symbol arguments, pin attachment placement or None).

    A pin anchor goes through the shared attachment rules, which may also re-pose a power
    symbol or PWR_FLAG already on that pin so the two never overlap.  A wire anchor with
    ``endpoint`` places the symbol on that wire end, facing the way the wire runs.
    """
    lib_id = (rail_power_lib_id(path, rail, read_cache, lib_id) if rail != "PWR_FLAG"
              else "power:PWR_FLAG")
    if anchor is None:
        if not isinstance(position, list) or len(position) != 2:
            raise ValueError("power symbol requires a pin anchor or a [x, y] position")
        args = {"lib_id": lib_id, "reference": reference, "position": position,
                "value": rail, "unit": 1, "angle": 0.0, "properties": {}}
        return [{"op": "add_symbol", "arguments": args}], args, None
    if position is not None:
        raise ValueError("power symbol accepts either anchor or position, not both")
    read_cache = read_cache or SchematicReadCache(path)
    if anchor.get("kind") == "wire":
        pin = wire_endpoint_terminal(path, anchor, endpoint, read_cache)
    elif anchor.get("kind") == "pin":
        if endpoint is not None:
            raise ValueError("endpoint applies only to a wire anchor")
        pin = label_anchor_pin(path, anchor, read_cache)
    else:
        raise ValueError("power symbol anchor must be a pin or wire mcp_ref")
    plan = plan_pin_power_attachment(
        scene or power_attachment_scene(read_cache), pin,
        [{"lib_id": lib_id, "reference": reference, "value": rail}],
    )
    args = next(operation["arguments"] for operation in plan["operations"]
                if operation["op"] == "add_symbol" and operation["arguments"]["reference"] == reference)
    return plan["operations"], args, plan["placement"]
