"""Shared mechanics for moving a two-terminal part beside the exact pin it serves.

A resolved request (``item``) names the part, its owner pin, the part's near pin (already on the
owner pin's net) and its far pin, whose attachment is rebuilt at the moved pin: a power symbol
re-posed under the same reference, or one label redrawn on a short stub.  Everything here works
on ``schematic_scene.Scene``, so obstacles are KiCad-true geometry and the layer rules are the
scene's.

- ``owner_access``: where a new wire may join the owner pin's island.
- ``search_pose``: the cheapest legal pose and wire for one part.
- ``commit_pose``: operations, scene update and the geometry the write must read back.
- ``JunctionTracker``: junctions wherever three or more connections meet.
- ``verify_candidate``: apply on a scratch copy; nets must not change, every planned direct wire
  must join, no label may end up on a collinear two-wire joint, the written geometry must equal
  the prediction, and (as a gate) no text overlap may be added.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from .connectivity import mergeable_joint_labels, net_partition, schematic_wire_groups
from .edits import apply_operations
from ..core.geometry import point_on_segment
from .pins import list_sheet_pin_locations
from .presentation import new_text_overlaps, text_overlaps
from .schematic import load, point_key, read_sheet_graph
from .schematic_scene import (
    GRID_MM, OUTWARD, SCREEN_ANGLE, Cell, Scene, SceneError, SymbolPoser, cell, compress,
    geometry_readback, label_geometry, mm, posed_power, power_pose_operations, segment_cells,
    symbol_cells, text_cells,
    translate_geometry, unit,
)


STUB_UNITS = 2               # 2.54 mm label stub on a moved series part
TURN_COST = 8                # a group member turned away from the first member's orientation
LANE_COST = 2                # per grid cell the near pin sits off its owner pin's extended line
ROUTE_MARGIN = 6
# (preferred, sideways, opposite) far-pin axis cost.  A decoupling capacitor may lie on its side
# cheaply; a pull-up turned sideways costs about six grid cells of extra wire.
_AXIS_COSTS = {"decoupling": (0, 4, 12)}
_DEFAULT_AXIS_COSTS = (0, 16, 30)


class AttachedPartError(KicadAutoError, ValueError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.details = details or {}
        super().__init__(code, message, **self.details)


def preferred_axis(role: str, outward: tuple[int, int]) -> tuple[int, int]:
    """Series parts continue the pin outward; pull-ups point their rail up; everything else
    points its ground down."""
    return outward if role == "series" else (0, -1) if role == "pullup" else (0, 1)


def axis_cost(role: str, axis: tuple[int, int], outward: tuple[int, int]) -> int:
    preferred = preferred_axis(role, outward)
    best, sideways, opposite = _AXIS_COSTS.get(role, _DEFAULT_AXIS_COSTS)
    if axis == preferred:
        return best
    return opposite if axis == (-preferred[0], -preferred[1]) else sideways


def owner_outward(item: dict[str, Any]) -> tuple[int, int]:
    outward = OUTWARD.get(int(item["owner_pin"]["outward_angle"]) % 360)
    if outward is None:
        raise AttachedPartError("owner_pin_not_cardinal", "owner pin outward angle is not cardinal")
    return outward


def owner_lanes(scene: Scene, item: dict[str, Any]) -> dict[Cell, str]:
    """The owner pin's own label lanes: the stub's outward line under the label text."""
    lanes: dict[Cell, str] = {}
    for label in item["owner_island"]["labels"]:
        lanes.update(scene.lanes.get(point_key(label["position"]), {}))
    return {value: orientation for value, orientation in lanes.items() if value not in scene.hard}


def owner_access(scene: Scene, item: dict[str, Any], removed_wires: set[str]) -> dict[Cell, None]:
    """Cells where a new wire may join the owner pin's island: its tip and its wires, never under
    foreign label text, on another part's pin or on a label anchor off the tip.  A label keeps its
    own wire end: a wire continuing straight on from it would be merged with the stub by the
    KiCad editor, which then leaves the label unconnected."""
    island = item["owner_island"]
    tip = cell(item["owner_pin"]["position"])
    cells = {tip}
    wires = [(cell(wire["start"]), cell(wire["end"])) for wire in island["wires"]
             if str(wire.get("uuid")) not in removed_wires]
    for start, end in wires:
        cells.update(segment_cells(start, end))
    cells |= item.get("drawn_owner_cells", set())     # wires this plan already drew to the pin
    cells = {value for value in cells if scene.wires.get(value) != "x"}   # never tap a crossing
    cells -= {cell(label["position"]) for label in island["labels"]} - {tip}   # a pin keeps a tip label
    # Another part's pin away from the tip is never a joining point; a power symbol on the island
    # is the same net.
    cells -= {cell(pin["position"]) for pin in island["pins"]
              if not str(pin["reference"]).startswith("#")} - {tip}
    foreign_text = scene.fixed_text - set(owner_lanes(scene, item))
    cells -= foreign_text - {tip}
    return {value: None for value in cells}


def pending_lane(scene: Scene, item: dict[str, Any], reserve: int) -> dict[Cell, str]:
    """The outward lane of a pin still waiting for its part: from the tip past its own label."""
    tip = cell(item["owner_pin"]["position"])
    outward = owner_outward(item)
    extent = max([abs(value[0] - tip[0]) + abs(value[1] - tip[1]) for value in owner_lanes(scene, item)] or [0])
    orientation = "h" if outward[1] == 0 else "v"
    return {(tip[0] + outward[0] * step, tip[1] + outward[1] * step): orientation
            for step in range(1, max(6, extent + reserve) + 1)}


def _attachment(scene: Scene, item: dict[str, Any], templates: dict[str, Any], far: Cell,
                axis: tuple[int, int]) -> dict[str, Any]:
    """The far pin's rebuilt attachment at a candidate pose: solid cells and text cells."""
    if item.get("far_label"):
        stub_end = (far[0] + axis[0] * STUB_UNITS, far[1] + axis[1] * STUB_UNITS)
        box = label_geometry(item["far_label"], mm(stub_end), SCREEN_ANGLE[axis])
        return {"kind": "label", "stub_end": stub_end, "box": box,
                "solid": set(segment_cells(far, stub_end)), "text": text_cells(box)}
    geometry = posed_power(templates[item["far_power"]["reference"]], far, SCREEN_ANGLE[axis])
    solid, text = symbol_cells(geometry)
    return {"kind": "power", "geometry": geometry, "direction": SCREEN_ANGLE[axis],
            "solid": solid | {far}, "text": text}


def owner_power_poses(scene: Scene, templates: dict[str, Any], members: list[dict[str, Any]],
                      anchors: list[tuple[Cell, tuple[int, int] | None]], occupied: set[Cell],
                      ignore: tuple[Any, ...] = ()) -> list[dict[str, Any]] | None:
    """Re-pose the owner-tip power symbols on a point of the new wiring, or None when none is clear.

    ``anchors`` are tried in order (the owner tip, points along the new wire, earlier terminals,
    the new terminal); a side is free when the real graphic misses everything in the scene and
    its value text misses everything but bare wires.
    """
    for origin, outward in anchors:
        taken: set[Cell] = set()
        poses: list[dict[str, Any]] = []
        for member in members:
            hint = SCREEN_ANGLE.get(outward) if outward else None
            order = {"rail": [hint, 90, 270, 0, 180], "ground": [270, hint, 90, 0, 180],
                     "flag": [90, 180, 0, 270]}[member["kind"]]
            for direction in dict.fromkeys(value for value in order if value is not None):
                geometry = posed_power(templates[member["reference"]], origin, direction)
                solid, text = symbol_cells(geometry)
                solid -= {origin}
                if (solid & (occupied | taken) or text & (occupied | taken)
                        or scene.part_conflict(solid, ignore) or scene.text_conflict(text, ignore)):
                    continue
                taken |= solid | text
                poses.append({**member, "origin": origin, "direction": direction, "geometry": geometry})
                break
            else:
                break
        if len(poses) == len(members):
            return poses
    return None


def search_pose(scene: Scene, poser: SymbolPoser, templates: dict[str, Any], item: dict[str, Any], *,
                radius_mm: float, removed_wires: set[str], group_axis: tuple[int, int] | None = None,
                ignore_reserved: tuple[Any, ...] = (), owner_power: dict[str, Any] | None = None
                ) -> dict[str, Any] | None:
    """Cheapest legal pose and wire for one part, or None when nothing fits.

    ``ignore_reserved`` names reservations this part may use (its own pin lane); ``owner_power``
    (``members`` and earlier ``terminals``) makes a pose legal only if the lifted owner-tip power
    symbols also find a clear pose on the new wiring.
    """
    symbol = item["symbol"]
    owner = cell(item["owner_pin"]["position"])
    outward = owner_outward(item)
    sources = owner_access(scene, item, removed_wires)
    if not sources:
        return None
    # A label the plan moved onto the owner pin tip lets the new wire run on under its text.
    lanes = ({value: orientation for value, orientation in owner_lanes(scene, item).items() if value != owner}
             if (item.get("label_fold") or {}).get("lanes") else {})
    ignore = ignore_reserved
    radius = max(2, int(round(float(radius_mm) / GRID_MM)))
    origin = (float(symbol["position"][0]), float(symbol["position"][1]))
    near_number, far_number = str(item["near_pin"]["number"]), str(item["far_pin"]["number"])
    candidates: list[tuple[int, tuple[int, int], float, dict[str, Any]]] = []
    for angle in (0.0, 90.0, 180.0, 270.0):
        base = poser.pose(item["part"], origin, angle)
        tips = {str(line["pin"]): line["tip"] for line in base["pin_lines"]}
        if near_number not in tips or far_number not in tips:
            raise AttachedPartError("part_pins_hidden", f"{item['part']} pins are not drawn")
        near_base, far_base = cell(tips[near_number]), cell(tips[far_number])
        axis = unit((far_base[0] - near_base[0], far_base[1] - near_base[1]))
        for dx in range(-radius, radius + 1, 2):
            for dy in range(-radius, radius + 1, 2):
                terminal = (owner[0] + dx, owner[1] + dy)
                if terminal in sources:
                    continue
                shift_cells = (terminal[0] - near_base[0], terminal[1] - near_base[1])
                far = (far_base[0] + shift_cells[0], far_base[1] + shift_cells[1])
                geometry = translate_geometry(base, shift_cells[0] * GRID_MM, shift_cells[1] * GRID_MM)
                solid, fields = symbol_cells(geometry)
                attachment = _attachment(scene, item, templates, far, axis)
                footprint = solid | attachment["solid"]
                if attachment["kind"] == "label":
                    footprint = footprint | attachment["text"]      # a new label cannot be moved later
                if scene.part_conflict(footprint, ignore):
                    continue
                text = fields | (attachment["text"] if attachment["kind"] == "power" else set())
                if scene.text_conflict(text, ignore) or fields & (footprint - solid):
                    continue                  # own text may cover the own outline, nothing else
                reach = min(abs(terminal[0] - value[0]) + abs(terminal[1] - value[1]) for value in sources)
                lane_offset = (abs((terminal[0] - owner[0]) * outward[1])
                               + abs((terminal[1] - owner[1]) * outward[0]))
                lower = reach + axis_cost(item["role"], axis, outward) + LANE_COST * lane_offset
                if group_axis is not None and axis != group_axis:
                    lower += TURN_COST
                candidates.append((lower, (dx, dy), angle, {
                    "terminal": terminal, "far": far, "axis": axis, "geometry": geometry,
                    "position": [round(origin[0] + shift_cells[0] * GRID_MM, 4),
                                 round(origin[1] + shift_cells[1] * GRID_MM, 4)],
                    "footprint": footprint, "text": text, "attachment": attachment, "reach": reach,
                }))
    candidates.sort(key=lambda value: (value[0], value[2], value[1]))
    best: tuple[int, dict[str, Any], list[Cell], float, list[dict[str, Any]]] | None = None
    for lower, _, angle, candidate in candidates:
        if best is not None and lower >= best[0]:
            break
        terminal, axis = candidate["terminal"], candidate["axis"]
        xs = [value[0] for value in sources] + [terminal[0]]
        ys = [value[1] for value in sources] + [terminal[1]]
        bounds = (min(xs) - ROUTE_MARGIN, min(ys) - ROUTE_MARGIN,
                  max(xs) + ROUTE_MARGIN, max(ys) + ROUTE_MARGIN)
        routed = scene.route(dict(sources), {terminal: None}, bounds=bounds,
                             blocked=candidate["footprint"] - {terminal}, lanes=lanes,
                             enter=lambda goal, direction, axis=axis: direction != (-axis[0], -axis[1]),
                             ignore_reserved=ignore)
        if routed is None:
            continue
        path, cost, _ = routed
        total = cost + lower - candidate["reach"]
        if best is not None and total >= best[0]:
            continue
        reposed: list[dict[str, Any]] = []
        if owner_power:
            reposed = owner_power_poses(
                scene, owner_power["templates"], owner_power["members"],
                [(owner, outward), *((value, None) for value in path[1:-1]),
                 *((value, None) for value in owner_power["terminals"]), (terminal, None)],
                candidate["footprint"] | candidate["text"] | set(path), ignore)
            if reposed is None:
                continue
        best = (total, candidate, path, angle, reposed)
    if best is None:
        return None
    total, candidate, path, angle, reposed = best
    return {**candidate, "angle": angle, "path": path, "cost": total, "owner_power": reposed}


def commit_pose(scene: Scene, path: Path, item: dict[str, Any], placement: dict[str, Any],
                plan: dict[str, Any], junctions: "JunctionTracker") -> dict[str, Any]:
    """Append the placement's operations to ``plan`` (``moves``, ``adds``, ``deletes``,
    ``expected``), add it to the scene so later parts avoid it, and return its decision fields."""
    route, axis, far = placement["path"], placement["axis"], placement["far"]
    taps = {pose["origin"] for pose in placement["owner_power"]} & set(route[1:-1])
    segments = compress(route, taps)
    plan["moves"].append({"op": "transform_symbol", "target": {"locator": {"reference": item["part"]}},
                          "arguments": {"position": placement["position"], "angle": placement["angle"]}})
    geometry = placement["geometry"]
    plan["expected"]["symbols"][item["part"]] = {
        "body": geometry["body"], "fields": {entry["name"]: entry["box"] for entry in geometry["fields"]}}
    for start, end in segments:
        plan["adds"].append({"op": "add_wire", "arguments": {"start": mm(start), "end": mm(end)}})
        plan["expected"]["wires"].append([mm(start), mm(end)])
        scene.add_wire(start, end)
    scene.add_symbol(geometry)
    junctions.add_pin(route[-1])
    junctions.add_segments(segments)
    attachment = placement["attachment"]
    if attachment["kind"] == "label":
        stub_end = attachment["stub_end"]
        plan["adds"].append({"op": "add_wire", "arguments": {"start": mm(far), "end": mm(stub_end)}})
        plan["adds"].append({"op": "add_label", "arguments": {
            "text": item["far_label"], "position": mm(stub_end), "angle": SCREEN_ANGLE[axis]}})
        plan["expected"]["wires"].append([mm(far), mm(stub_end)])
        plan["expected"]["labels"].append({"text": item["far_label"], "position": mm(stub_end),
                                           "box": attachment["box"]})
        scene.add_wire(far, stub_end)
        scene.add_label(item["far_label"], tuple(mm(stub_end)), attachment["box"], SCREEN_ANGLE[axis])
        junctions.add_segments([(far, stub_end)])
        far_attachment = {"label": item["far_label"], "position": mm(stub_end)}
    else:
        member = item["far_power"]
        delete, add = power_pose_operations(path, {**member, "origin": far, "direction": attachment["direction"]})
        plan["deletes"].append(delete)
        plan["adds"].append(add)
        _expect_power(plan, member["reference"], attachment["geometry"])
        scene.add_power(attachment["geometry"], f"body:{member['reference']}")
        far_attachment = {"power_symbol": member["reference"], "position": add["arguments"]["position"],
                          "angle": add["arguments"]["angle"]}
    junctions.add_pin(far)
    reposed = []
    for pose in placement["owner_power"]:
        delete, add = power_pose_operations(path, pose)
        plan["deletes"].append(delete)
        plan["adds"].append(add)
        _expect_power(plan, pose["reference"], pose["geometry"])
        scene.add_power(pose["geometry"], f"body:{pose['reference']}")
        junctions.add_pin(pose["origin"])
        reposed.append({"reference": pose["reference"], "position": mm(pose["origin"]),
                        "angle": add["arguments"]["angle"], "direction": pose["direction"],
                        "at": ("owner_pin" if pose["origin"] == route[0] else
                               "wire_tap" if pose["origin"] in taps else "part_near_pin")})
    owner_tip = cell(item["owner_pin"]["position"])
    return {
        "status": "planned", "position": placement["position"], "angle": placement["angle"],
        "near_terminal": mm(placement["terminal"]), "far_attachment": far_attachment,
        "wire_segments": [[mm(a), mm(b)] for a, b in segments],
        "wire_length_mm": round((len(route) - 1) * GRID_MM, 4),
        "joined_owner_at": "owner_pin" if route[0] == owner_tip else "owner_wire",
        "connection_mode": "direct_local_wires",
        **({"reposed_owner_power_symbols": reposed} if reposed else {}),
    }


def _expect_power(plan: dict[str, Any], reference: str, geometry: dict[str, Any]) -> None:
    plan["expected"]["symbols"][reference] = {
        "body": geometry["body"], "fields": {entry["name"]: entry["box"] for entry in geometry["fields"]}}


def new_plan() -> dict[str, Any]:
    return {"deletes": [], "moves": [], "adds": [],
            "expected": {"symbols": {}, "labels": [], "wires": []}}


class JunctionTracker:
    """Connection counts on the final wiring: KiCad wants a junction wherever three or more pins,
    wire ends or T joints meet."""

    def __init__(self, graph: dict[str, Any], pins: list[dict[str, Any]], removed_symbols: set[str],
                 removed_wires: set[str], removed_junctions: set[tuple[float, float]]) -> None:
        self.pins: dict[Cell, int] = {}
        for pin in pins:
            if str(pin["reference"]) not in removed_symbols:
                self.pins[cell(pin["position"])] = self.pins.get(cell(pin["position"]), 0) + 1
        self.wires = [(cell(wire["start"]), cell(wire["end"])) for wire in graph["wires"]
                      if str(wire.get("uuid")) not in removed_wires]
        self.existing = {cell(item["position"]) for item in graph.get("junctions", [])
                         if item.get("position") and point_key(item["position"]) not in removed_junctions}
        self.touched: set[Cell] = set()

    def add_pin(self, value: Cell) -> None:
        self.pins[value] = self.pins.get(value, 0) + 1
        self.touched.add(value)

    def add_segments(self, segments: list[tuple[Cell, Cell]]) -> None:
        self.wires.extend(segments)
        for start, end in segments:
            self.touched |= {start, end}

    def degree(self, point: Cell) -> int:
        count = self.pins.get(point, 0)
        for start, end in self.wires:
            if point in (start, end):
                count += 1
            elif point_on_segment(point, start, end, 1e-6):
                count += 2
        return count

    def operations(self) -> list[dict[str, Any]]:
        return [{"op": "add_junction", "arguments": {"position": mm(point)}}
                for point in sorted(self.touched - self.existing) if self.degree(point) >= 3]


def verify_candidate(path: Path, operations: list[dict[str, Any]], requirements: list[dict[str, Any]],
                     expected: dict[str, Any], text_gate: bool = False) -> dict[str, Any]:
    """Apply on a scratch copy: net membership must not change, every planned direct wire must
    join its pins, no new label may sit on a collinear two-wire joint (the KiCad editor
    disconnects it), and every written object must read back with the predicted geometry.  With
    ``text_gate`` the candidate may also add no text overlap the presentation lint measures."""
    graph_before, pins_before = read_sheet_graph(path), list_sheet_pin_locations(path)
    before = net_partition(graph_before, pins_before)
    joints_before = {point_key(label["position"]) for label in mergeable_joint_labels(graph_before, pins_before)}
    overlaps_before = text_overlaps(path, graph_before) if text_gate else None
    fd, name = tempfile.mkstemp(prefix=f".{path.stem}.attached-", suffix=".kicad_sch", dir=path.parent)
    os.close(fd)
    candidate = Path(name)
    try:
        shutil.copy2(path, candidate)
        if operations:
            apply_operations(candidate, operations, dry_run=False)
        graph, pins, root = read_sheet_graph(candidate), list_sheet_pin_locations(candidate), load(candidate)
        new_overlaps = (new_text_overlaps(overlaps_before, text_overlaps(candidate, graph))
                        if text_gate else [])
    finally:
        candidate.unlink(missing_ok=True)
    after = net_partition(graph, pins)
    groups = schematic_wire_groups(graph, pins)
    by_key = {(str(pin["reference"]), str(pin["number"])): pin for pin in pins}
    direct_failures = []
    for requirement in requirements:
        keys = [(entry["reference"], entry["pin"]) for entry in requirement["pins"]]
        roots = {groups.find(point_key(by_key[key]["position"])) for key in keys if key in by_key}
        if len(roots) != 1 or any(key not in by_key for key in keys):
            direct_failures.append(requirement["id"])
    mismatches = geometry_readback(root, expected)
    joint_labels = [{"text": label["text"], "position": label["position"]}
                    for label in mergeable_joint_labels(graph, pins)
                    if point_key(label["position"]) not in joints_before]
    membership_equal = before["signature"] == after["signature"]
    return {"membership_unchanged": membership_equal, "direct_local_wires_failed": direct_failures,
            "new_collinear_joint_labels": joint_labels, "geometry_readback_mismatches": mismatches,
            **({"new_text_overlaps": new_overlaps} if text_gate else {}),
            "passed": (membership_equal and not direct_failures and not joint_labels and not mismatches
                       and not new_overlaps)}


__all__ = ["AttachedPartError", "JunctionTracker", "SceneError", "axis_cost", "commit_pose",
           "new_plan", "owner_access", "owner_lanes", "owner_power_poses", "pending_lane", "search_pose",
           "verify_candidate"]
