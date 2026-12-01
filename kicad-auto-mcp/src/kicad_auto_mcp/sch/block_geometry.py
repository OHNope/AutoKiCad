from __future__ import annotations

from pathlib import Path
from typing import Any

from .pins import list_sheet_pin_locations
from .presentation import _symbol_boxes
from .reroute import EPS
from .schematic import read_sheet_graph
from ..core.sexpr_lite import child as _first, tag as _tag


Point = tuple[float, float]
Segment = tuple[Point, Point]
Box = tuple[float, float, float, float]


def _point(value: list[float]) -> Point:
    return round(float(value[0]), 4), round(float(value[1]), 4)


def _on(point: Point, segment: Segment) -> bool:
    (x, y), ((x1, y1), (x2, y2)) = point, segment
    cross = (x - x1) * (y2 - y1) - (y - y1) * (x2 - x1)
    return abs(cross) <= EPS and min(x1, x2) - EPS <= x <= max(x1, x2) + EPS and min(y1, y2) - EPS <= y <= max(y1, y2) + EPS


def _segments_connected(first: Segment, second: Segment, junctions: set[Point]) -> bool:
    # Endpoint-on-segment represents an electrical T/endpoint connection. A pure crossing is not
    # treated as connected because KiCad requires an explicit junction there.
    return (any(_on(point, other) for point, other in
                ((first[0], second), (first[1], second), (second[0], first), (second[1], first))) or
            any(_on(point, first) and _on(point, second) for point in junctions))


def _expand(box: Box, amount: float) -> Box:
    return box[0] - amount, box[1] - amount, box[2] + amount, box[3] + amount


def _union(boxes: list[Box]) -> Box:
    if not boxes:
        raise ValueError("cannot compute an empty block envelope")
    return min(box[0] for box in boxes), min(box[1] for box in boxes), max(box[2] for box in boxes), max(box[3] for box in boxes)


def _point_box(point: list[float], radius: float = 0.635) -> Box:
    x, y = float(point[0]), float(point[1])
    return x - radius, y - radius, x + radius, y + radius


def _wire_components(segments: list[Segment], junctions: set[Point]) -> list[set[int]]:
    unseen = set(range(len(segments)))
    result: list[set[int]] = []
    while unseen:
        seed = min(unseen)
        component = {seed}
        unseen.remove(seed)
        pending = [seed]
        while pending:
            current = pending.pop()
            joined = sorted(index for index in unseen
                            if _segments_connected(segments[current], segments[index], junctions))
            for index in joined:
                unseen.remove(index)
                component.add(index)
                pending.append(index)
        result.append(component)
    return result


def native_groups(root: list[Any], name: str) -> list[dict[str, Any]]:
    """The native KiCad groups called ``name``, each with its UUID and member UUID set."""
    groups = []
    for item in root[1:]:
        if isinstance(item, list) and item and _tag(item[0]) == "group" and len(item) > 1 and str(item[1]) == name:
            group_members = _first(item, "members")
            group_uuid = _first(item, "uuid")
            groups.append({
                "uuid": str(group_uuid[1]) if group_uuid and len(group_uuid) > 1 else None,
                "members": {str(value) for value in group_members[1:]} if group_members else set(),
            })
    return groups


def _require_uuid(item: dict[str, Any], label: str) -> str:
    if not item.get("uuid"):
        raise ValueError(f"{label} is missing a UUID and cannot enter a frozen rigid-block plan")
    return str(item["uuid"])


def terminals_share_wire(path: Path, terminals: set[tuple[str, str]]) -> bool:
    """Return true only when one explicit wire component touches every exact terminal."""
    if len(terminals) < 2:
        return False
    graph = read_sheet_graph(path)
    pins = list_sheet_pin_locations(path)
    wanted_points = []
    for reference, pin_id in terminals:
        matches = [pin for pin in pins if pin["reference"] == reference and
                   (pin["number"] == pin_id or pin["name"] == pin_id)]
        if len(matches) != 1:
            return False
        wanted_points.append(_point(matches[0]["position"]))
    segments = [(_point(item["start"]), _point(item["end"])) for item in graph["wires"]]
    junctions = {_point(item["position"]) for item in graph.get("junctions", []) if item.get("position")}
    return any(all(any(_on(point, segments[index]) for index in component) for point in wanted_points)
               for component in _wire_components(segments, junctions))


def resolve_rigid_block_scope(path: Path, members: list[str], *, block_id: str,
                              padding: float = 2.54) -> dict[str, Any]:
    """Resolve the UUID-bound, locally movable closure of one semantic block.

    A wire component is owned only when it has no non-power pin outside ``members``.
    A global label is an interface *at the local pin/stub*, never a reason to absorb a
    distant block with the same name.  A wire component that also reaches another symbol's
    non-power pin is unowned and is one of two things:

    * a **shared rail** when it carries the power symbol of exactly one rail: imported sheets
      commonly hang several blocks' decoupling parts on one wire under one power symbol.  It is
      listed in ``shared_rail_wires`` and its member pins are ``rail`` boundary ports.  The rail
      net is global, so a rigid move splits it (``shared_rail_split``) without
      changing the netlist;
    * otherwise a ``direct_cross_block_wire`` conflict: moving such a scope is unsafe until
      presentation has converted the connection to explicit boundaries.
    """
    graph = read_sheet_graph(path)
    pins = list_sheet_pin_locations(path)
    explicit_members = set(members)
    symbols_by_ref = {item["reference"]: item for item in graph["symbols"]}
    missing = sorted(explicit_members - symbols_by_ref.keys())
    if missing:
        raise ValueError(f"unknown block members: {missing}")
    if len(explicit_members) != len(members):
        raise ValueError("block members must be unique")

    segments: list[Segment] = [(_point(item["start"]), _point(item["end"])) for item in graph["wires"]]
    junction_points = {_point(item["position"]) for item in graph.get("junctions", []) if item.get("position")}
    pin_points = [(pin["reference"], _point(pin["position"])) for pin in pins]
    selected_wire_indices: set[int] = set()
    movable_refs = set(explicit_members)
    boundary_components: list[set[int]] = []
    owned_components: list[set[int]] = []
    # (component, rail net name, power symbol references on it)
    shared_rails: list[tuple[set[int], str, list[str]]] = []

    for component in _wire_components(segments, junction_points):
        touches_member = any(reference in explicit_members and any(_on(point, segments[index]) for index in component)
                             for reference, point in pin_points)
        if not touches_member:
            continue
        external_refs = sorted({reference for reference, point in pin_points
                                if reference not in explicit_members and
                                any(_on(point, segments[index]) for index in component)})
        power = [reference for reference in external_refs
                 if symbols_by_ref.get(reference, {}).get("is_power_symbol")]
        if len(power) < len(external_refs):
            # KiCad names a power symbol's net by its Value; PWR_FLAG names none.
            rails = sorted({str(symbols_by_ref[reference].get("value") or "") for reference in power
                            if symbols_by_ref[reference].get("lib_id") != "power:PWR_FLAG"})
            if len(rails) == 1 and rails[0]:
                shared_rails.append((component, rails[0], power))
            else:
                boundary_components.append(component)
            continue
        movable_refs.update(external_refs)
        selected_wire_indices.update(component)
        owned_components.append(component)
    shared_segments = [segments[index] for component, _, _ in shared_rails for index in component]

    def on_shared_rail(point: Point) -> bool:
        return any(_on(point, segment) for segment in shared_segments)

    # Standard power symbols and PWR_FLAG instances are commonly placed directly on a pin with
    # no intervening wire.  They therefore never appear in a wire component, but they are still
    # part of the local electrical closure and must move with the served member.  Leaving one
    # behind turns an otherwise rigid presentation move into a real topology change.  One on a
    # shared rail stays with the rail: the split gives the member pin its own copy.
    member_pin_points = {_point(pin["position"]) for pin in pins
                         if pin["reference"] in explicit_members}
    movable_refs.update(
        reference for reference, point in pin_points
        if reference not in explicit_members and point in member_pin_points
        and symbols_by_ref.get(reference, {}).get("is_power_symbol") and not on_shared_rail(point)
    )

    selected_segments = [segments[index] for index in sorted(selected_wire_indices)]
    movable_pin_points = {_point(pin["position"]) for pin in pins if pin["reference"] in movable_refs}

    def attached(position: list[float] | None) -> bool:
        if not position:
            return False
        point = _point(position)
        if on_shared_rail(point):
            return False
        return point in movable_pin_points or any(_on(point, segment) for segment in selected_segments)

    selected_labels = [item for item in graph["labels"] if attached(item.get("position"))]
    selected_junctions = [item for item in graph.get("junctions", []) if attached(item.get("position"))]
    selected_no_connects = [item for item in graph["no_connects"] if attached(item.get("position"))]

    symbol_centers = [symbols_by_ref[reference]["position"] for reference in explicit_members
                      if symbols_by_ref[reference].get("position")]
    selected_rectangles: list[dict[str, Any]] = []
    if symbol_centers:
        candidates = []
        for rectangle in graph["rectangles"]:
            left, right = sorted((rectangle["start"][0], rectangle["end"][0]))
            top, bottom = sorted((rectangle["start"][1], rectangle["end"][1]))
            contains_members = all(left <= point[0] <= right and top <= point[1] <= bottom for point in symbol_centers)
            contains_outside = any(reference not in movable_refs and symbol.get("position") and
                                   left <= symbol["position"][0] <= right and top <= symbol["position"][1] <= bottom
                                   for reference, symbol in symbols_by_ref.items())
            if contains_members and not contains_outside:
                candidates.append(((right - left) * (bottom - top), rectangle))
        if candidates:
            selected_rectangles = [min(candidates, key=lambda item: item[0])[1]]

    scope_boxes: list[Box] = [item["box"] for item in _symbol_boxes(path)
                             if item["reference"] in movable_refs]
    scope_boxes.extend((min(segment[0][0], segment[1][0]), min(segment[0][1], segment[1][1]),
                        max(segment[0][0], segment[1][0]), max(segment[0][1], segment[1][1]))
                       for segment in selected_segments)
    scope_boxes.extend(_point_box(item["position"])
                       for item in selected_labels + selected_junctions + selected_no_connects)
    content_envelope = _expand(_union(scope_boxes or [_point_box(point) for point in symbol_centers]),
                               float(padding))
    if selected_rectangles:
        rectangle = selected_rectangles[0]
        text_bounds = (min(rectangle["start"][0], rectangle["end"][0]),
                       min(rectangle["start"][1], rectangle["end"][1]),
                       max(rectangle["start"][0], rectangle["end"][0]),
                       max(rectangle["start"][1], rectangle["end"][1]))
    else:
        text_bounds = content_envelope
    selected_texts = [item for item in graph["texts"] if item.get("position") and
                      text_bounds[0] <= item["position"][0] <= text_bounds[2] and
                      text_bounds[1] <= item["position"][1] <= text_bounds[3]]

    selectors = {
        "symbols": sorted(movable_refs),
        "wires": [_require_uuid(graph["wires"][index], "wire") for index in sorted(selected_wire_indices)],
        "labels": [_require_uuid(item, "label") for item in selected_labels],
        "junctions": [_require_uuid(item, "junction") for item in selected_junctions],
        "no_connects": [_require_uuid(item, "no-connect") for item in selected_no_connects],
        "texts": [_require_uuid(item, "text") for item in selected_texts],
        "rectangles": [_require_uuid(item, "rectangle") for item in selected_rectangles],
    }

    # Text geometry is deliberately excluded: estimating rendered glyph bounds is not reliable
    # enough to drive review, frame sizing, or collision avoidance.  Text objects remain in the
    # frozen scope and still move with it.
    boxes: list[Box] = list(scope_boxes)
    boxes.extend((min(item["start"][0], item["end"][0]), min(item["start"][1], item["end"][1]),
                  max(item["start"][0], item["end"][0]), max(item["start"][1], item["end"][1]))
                 for item in selected_rectangles)
    envelope = _expand(_union(boxes or [_point_box(point) for point in symbol_centers]), float(padding))
    def describe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"uuid": _require_uuid(item, str(item.get("kind", "object"))),
                 "mcp_ref": item.get("mcp_ref"), "reference": item.get("reference")}
                for item in items]

    movable_symbols = describe([symbols_by_ref[reference] for reference in sorted(movable_refs)])
    owned = {
        "owned_wires": describe([graph["wires"][index] for index in sorted(selected_wire_indices)]),
        "owned_labels": describe(selected_labels), "owned_junctions": describe(selected_junctions),
        "owned_no_connects": describe(selected_no_connects), "owned_texts": describe(selected_texts),
        "owned_rectangles": describe(selected_rectangles),
    }
    # Labels on a member pin/stub are interface declarations when global/hierarchical,
    # including when their matching peer is geometrically remote.  A local label is one too when
    # the same name continues on a label this scope does not own: the net leaves the block.
    owned_labels = {id(item) for item in selected_labels}
    external_label_texts = {str(item["text"]) for item in graph["labels"]
                            if id(item) not in owned_labels}
    boundary_ports: list[dict[str, Any]] = []
    boundary_nets: dict[tuple[str, str], dict[str, Any]] = {}
    member_pins = [pin for pin in pins if pin["reference"] in explicit_members]
    shared_rail_wires: list[dict[str, Any]] = []
    for component, rail, power in shared_rails:
        rail_pins = [pin for pin in member_pins
                     if any(_on(_point(pin["position"]), segments[index]) for index in component)]
        shared_rail_wires.append({
            "net_name": rail,
            "wire_uuids": sorted(_require_uuid(graph["wires"][index], "shared rail wire")
                                 for index in component),
            "power_symbol_uuids": sorted(_require_uuid(symbols_by_ref[reference], "power symbol")
                                         for reference in power),
            "member_pins": [{"reference": pin["reference"], "pin": str(pin["number"])}
                            for pin in rail_pins]})
        for pin in rail_pins:
            point = _point(pin["position"])
            boundary_ports.append({
                "reference": pin["reference"], "pin": str(pin["number"]), "position": list(point),
                "role": "rail", "label_uuids": [], "net_names": [rail],
                "boundary_wire_uuids": sorted(_require_uuid(graph["wires"][index], "shared rail wire")
                                              for index in component if _on(point, segments[index]))})
    for pin in member_pins:
        point = _point(pin["position"])
        if on_shared_rail(point):
            continue
        # Only labels on this pin's own wire component name its net.
        pin_segments = [segments[index] for component in owned_components
                        if any(_on(point, segments[index]) for index in component)
                        for index in component]
        touching_owned = [item for item in selected_labels if _point(item["position"]) == point or
                          any(_on(_point(item["position"]), segment) for segment in pin_segments)]
        touching_boundary = any(any(_on(point, segments[index]) for index in component)
                                for component in boundary_components)
        interface_labels = [item for item in touching_owned
                            if item.get("label_type") in {"global_label", "hierarchical_label"}
                            or str(item["text"]) in external_label_texts]
        if not touching_boundary and not interface_labels:
            continue
        labels = interface_labels or touching_owned
        names = sorted({str(item["text"]) for item in labels})
        port = {"reference": pin["reference"], "pin": str(pin["number"]),
                "position": list(point), "role": "boundary",
                "label_uuids": sorted(_require_uuid(item, "boundary label") for item in labels),
                "net_names": names,
                "boundary_wire_uuids": sorted(_require_uuid(graph["wires"][index], "boundary wire")
                                                for component in boundary_components for index in component
                                                if _on(point, segments[index]))}
        boundary_ports.append(port)
        for item in labels:
            key = (str(item["text"]), str(item.get("label_type", "label")))
            entry = boundary_nets.setdefault(key, {"name": key[0], "label_type": key[1],
                                                    "label_uuids": [], "ports": []})
            label_uuid = _require_uuid(item, "boundary label")
            if label_uuid not in entry["label_uuids"]:
                entry["label_uuids"].append(label_uuid)
            port_ref = {"reference": pin["reference"], "pin": str(pin["number"])}
            if port_ref not in entry["ports"]:
                entry["ports"].append(port_ref)
    conflicts = [{"code": "direct_cross_block_wire", "block_id": block_id,
                  "wire_uuids": sorted(_require_uuid(graph["wires"][index], "boundary wire")
                                       for component in boundary_components for index in component)}] if boundary_components else []
    return {"schema_version": "rigid_block_scope.v2", "block_id": block_id,
            "members": sorted(explicit_members), "movable_references": sorted(movable_refs),
            "movable_symbols": movable_symbols, **owned,
            "selectors": selectors, "envelope": list(envelope), "content_envelope": list(content_envelope),
            "boundary_ports": boundary_ports, "boundary_nets": list(boundary_nets.values()),
            "shared_rail_wires": shared_rail_wires, "conflicts": conflicts,
            "provenance": {"resolver": "kicad-auto-mcp.resolve_rigid_block_scope",
                           "schematic_sha256": graph["file_sha256"]},
            "counts": {kind: len(values) for kind, values in selectors.items()}}
