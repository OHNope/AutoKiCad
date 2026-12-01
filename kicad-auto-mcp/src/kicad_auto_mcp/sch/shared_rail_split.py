"""Splitting a shared rail wire so a rigid block can leave it without changing the netlist.

Imported sheets often hang several blocks' decoupling parts on one wire under one power symbol.
``block_geometry.resolve_rigid_block_scope`` reports such a wire as ``shared_rail_wires``; the
writers that move blocks rigidly (``reflow_schematic_blocks``, ``move_schematic_block``) run these
operations first, in the same transaction.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from .block_geometry import Point, _on, _point, _union, native_groups
from .pins import pin_definitions, pin_locations_from_root, symbol_definition
from .schematic import load, read_sheet_graph
from .schematic_pin_anchors import next_power_reference
from .schematic_power_attachment import GRAPHIC_HALF_WIDTH


#: Length of the stub that carries a member pin's own copy of a split shared rail's power symbol.
SHARED_RAIL_STUB_MM = 2.54
_STUB_VECTORS = {0: (1.0, 0.0), 90: (0.0, -1.0), 180: (-1.0, 0.0), 270: (0.0, 1.0)}


def shared_rail_split_operations(path: Path, scopes: list[dict[str, Any]]) -> dict[str, Any]:
    """Operations that take the rigid ``scopes`` off the shared rails they sit on, before a move.

    A shared rail (``rigid_block_scope.v2`` ``shared_rail_wires``) is a wire under one rail's power
    symbol that several blocks' pins hang on.  Each member pin on it gets a short outward stub
    ending in its own copy of that power symbol, and the rail wire is pruned back from the pin to
    the first point that still serves something staying put (another pin, a label, a no-connect or
    a branch); a junction left with fewer than three connections goes too.  A rail power symbol
    left touching nothing is deleted, since every pin it served now carries a copy.  The rail is a
    global net named by the power symbol's Value, so the netlist is unchanged.

    Returns ``operations`` (to run before the translations), ``added`` (per block ID, the new
    ``symbols`` references and ``wires`` UUIDs to translate with it, and ``boxes`` covering the
    new graphics) and a ``splits`` report.
    """
    root = load(path)
    graph = read_sheet_graph(path)
    pins = pin_locations_from_root(root, path)
    symbols_by_uuid = {str(item["uuid"]): item for item in graph["symbols"] if item.get("uuid")}
    wires_by_uuid = {str(item["uuid"]): item for item in graph["wires"] if item.get("uuid")}
    rails: dict[tuple[str, ...], dict[str, Any]] = {}
    for scope in scopes:
        for rail in scope.get("shared_rail_wires", []):
            entry = rails.setdefault(tuple(rail["wire_uuids"]), {**rail, "leaving": {}})
            entry["leaving"].update({(item["reference"], item["pin"]): scope["block_id"]
                                     for item in rail["member_pins"]})
    existing_refs = {str(item["reference"]) for item in graph["symbols"]}
    removals: list[dict[str, Any]] = []
    additions: list[dict[str, Any]] = []
    deletions: list[dict[str, Any]] = []
    added: dict[str, dict[str, list[Any]]] = {}
    splits: list[dict[str, Any]] = []
    for wire_uuids, rail in sorted(rails.items()):
        missing = [value for value in wire_uuids if value not in wires_by_uuid]
        leaving = rail["leaving"]
        leaving_pins = sorted((pin for pin in pins if (pin["reference"], str(pin["number"])) in leaving),
                              key=lambda pin: (pin["reference"], str(pin["number"])))
        if missing or len(leaving_pins) != len(leaving):
            raise ValueError(f"stale shared rail {rail['net_name']}: wires {missing} or member pins are gone")
        staying_pin_points = [_point(pin["position"]) for pin in pins
                              if (pin["reference"], str(pin["number"])) not in leaving]
        anchors = set(staying_pin_points) | {_point(item["position"]) for kind in ("labels", "no_connects")
                                             for item in graph[kind] if item.get("position")}
        junction_points = {_point(item["position"]) for item in graph.get("junctions", [])
                           if item.get("position")}
        remaining = {value: (_point(wires_by_uuid[value]["start"]), _point(wires_by_uuid[value]["end"]))
                     for value in wire_uuids}
        frontier = [_point(pin["position"]) for pin in leaving_pins]
        touched: set[Point] = set(frontier)
        pruned: list[str] = []
        shortened: dict[str, tuple[Point, Point]] = {}
        replacements = 0
        while frontier:
            point = frontier.pop()
            if point in anchors:
                continue
            ends = [value for value, segment in remaining.items() if point in segment]
            through = [value for value, segment in remaining.items()
                       if point not in segment and _on(point, segment)]
            if through or len(ends) != 1:
                continue
            start, end = remaining.pop(ends[0])
            if ends[0] in shortened:
                del shortened[ends[0]]
            else:
                pruned.append(ends[0])
            far = end if start == point else start
            # A branch, label or pin part-way along the wire keeps the rest of it.
            inner = [key for key in anchors | junction_points
                     | {end_point for segment in remaining.values() for end_point in segment}
                     if key not in (start, end) and _on(key, (start, end))]
            if inner:
                keep = min(inner, key=lambda key: abs(key[0] - point[0]) + abs(key[1] - point[1]))
                replacements += 1
                remaining[f"shortened:{replacements}"] = shortened[f"shortened:{replacements}"] = (keep, far)
                far = keep
            touched.add(far)
            frontier.append(far)

        def connections(point: Point) -> int:
            return (sum(point in segment for segment in remaining.values())
                    + 2 * sum(point not in segment and _on(point, segment) for segment in remaining.values())
                    + staying_pin_points.count(point))

        removals.extend({"op": "delete_wire", "target": {"locator": {
            "start": wires_by_uuid[value]["start"], "end": wires_by_uuid[value]["end"]}}}
            for value in sorted(pruned))
        removals.extend({"op": "add_wire", "arguments": {"start": list(start), "end": list(end)}}
                        for start, end in shortened.values())
        removals.extend({"op": "delete_junction", "target": {"locator": {"position": item["position"]}}}
                        for item in graph.get("junctions", []) if item.get("position")
                        and _point(item["position"]) in touched and connections(_point(item["position"])) < 3)

        power = [symbols_by_uuid[value] for value in rail["power_symbol_uuids"]]
        rail_symbols = sorted((item for item in power if item.get("lib_id") != "power:PWR_FLAG"),
                              key=lambda item: str(item["reference"]))
        source = rail_symbols[0]
        intrinsic = round(pin_definitions(symbol_definition(root, str(source["lib_id"])))[0]["angle"]) % 360
        copies: list[str] = []
        for pin in leaving_pins:
            outward = round(float(pin["outward_angle"])) % 360
            vx, vy = _STUB_VECTORS[outward]
            tip = _point(pin["position"])
            end = [round(tip[0] + vx * SHARED_RAIL_STUB_MM, 4), round(tip[1] + vy * SHARED_RAIL_STUB_MM, 4)]
            # A rail graphic faces outward; a ground graphic faces down unless down is the body.
            direction = 270 if intrinsic == 270 and outward != 90 else outward
            reference = next_power_reference(existing_refs)
            existing_refs.add(reference)
            wire_uuid, symbol_uuid = str(uuid.uuid4()), str(uuid.uuid4())
            additions.append({"op": "add_wire", "arguments": {"start": list(tip), "end": end,
                                                              "uuid": wire_uuid}})
            additions.append({"op": "copy_power_symbol", "arguments": {
                "source": str(source["reference"]), "reference": reference, "uuid": symbol_uuid,
                "angle": float((direction - intrinsic) % 360), "pin_position": end}})
            block = added.setdefault(leaving[(pin["reference"], str(pin["number"]))],
                                     {"symbols": [], "wires": [], "uuids": [], "boxes": []})
            block["symbols"].append(reference)
            block["wires"].append(wire_uuid)
            block["uuids"].extend((wire_uuid, symbol_uuid))
            gx, gy = _STUB_VECTORS[direction]
            graphic_end = (end[0] + gx * SHARED_RAIL_STUB_MM, end[1] + gy * SHARED_RAIL_STUB_MM)
            block["boxes"].append(_union([(tip[0], tip[1], tip[0], tip[1]),
                                          (graphic_end[0] - GRAPHIC_HALF_WIDTH, graphic_end[1] - GRAPHIC_HALF_WIDTH,
                                           graphic_end[0] + GRAPHIC_HALF_WIDTH, graphic_end[1] + GRAPHIC_HALF_WIDTH)]))
            copies.append(reference)

        def touches_nothing(symbol: dict[str, Any]) -> bool:
            own = [_point(pin["position"]) for pin in pins if pin["reference"] == symbol["reference"]]
            others = [_point(pin["position"]) for pin in pins if pin["reference"] != symbol["reference"]
                      and (pin["reference"], str(pin["number"])) not in leaving]
            return not any(_on(point, segment) for point in own for segment in remaining.values()) \
                and not any(point in others for point in own)

        isolated = [item for item in rail_symbols if touches_nothing(item)]
        splits.append({"net_name": rail["net_name"], "source_power_symbol": source["reference"],
                       "member_pins": [f"{pin['reference']}.{pin['number']}" for pin in leaving_pins],
                       "added_power_symbols": copies, "pruned_wire_uuids": sorted(pruned),
                       "deleted_power_symbols": [item["reference"] for item in isolated]})
        deletions.extend({"op": "delete_symbol", "target": {"locator": {"reference": item["reference"]}}}
                         for item in isolated)
    for block_id, block in added.items():
        groups = native_groups(root, block_id)
        if len(groups) == 1 and groups[0]["uuid"]:
            additions.append({"op": "replace_group_members", "target": {"uuid": groups[0]["uuid"]},
                              "arguments": {"expected_members": sorted(groups[0]["members"]),
                                            "members": sorted(groups[0]["members"]) + block["uuids"]}})
    return {"operations": removals + additions + deletions, "added": added, "splits": splits}
