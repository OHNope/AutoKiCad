"""Opt-in chip-centric logical-schematic experiment.

This is deliberately outside the generation state machine.  It is a small,
fail-closed experiment for imported or copied schematics: classify topology
around anchors, normalize readable text, and render only graph-proven parallel
branches.  It never partitions a wired global net or guesses a multi-terminal
tree.
"""

from __future__ import annotations

import math
import os
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from ..sch.blocks import local_label_cleanup
from ..core.cli import generate_netlist
from ..sch.edits import apply_operations
from ..sch.schematic_pin_anchors import intrinsic_power_angle
from ..sch.schematic_power_attachment import (
    PowerAttachmentError, PowerAttachmentScene, plan_pin_power_attachment,
)
from ..sch.pins import list_pin_locations
from ..sch.schematic import load, point_key, property_value, read_graph
from ..core.sexpr_lite import child as _first, children as _children, tag as _tag
from ..app.sch_workflow import authorize_if_governed
from ..app.context import new_context
from ..core.errors import error_code_of
from ..runtime.server_core import WriteResult, mcp, resolve_schematic_path
from .schematic_write_verification import _verified_write
from ..runtime.write_plans import record_dry_run_plan, replay_write_plan
from ..sch.connectivity import schematic_wire_groups
from ..sch.schematic_scene import (Cell, Removal, Scene, SymbolPoser, cell, segment_cells,
                                   symbol_cells)
from ..core.net_names import is_rail_net_name


GRID_MM = 1.27


def _snap(value: float) -> float:
    return round(round(float(value) / GRID_MM) * GRID_MM, 4)


def _net_name(value: Any) -> str:
    return str(value or "").lstrip("/")



def _label_semantic(name: str) -> str:
    """Return the explicit semantic class used by layout and label APIs."""
    return "power" if is_rail_net_name(name) else "signal"


def _rotate_screen_vector(vector: tuple[float, float], degrees: float) -> tuple[float, float]:
    """Rotate using Eeschema's Y-down convention."""
    angle = math.radians(-degrees)
    x, y = vector
    return (round(x * math.cos(angle) - y * math.sin(angle), 4),
            round(x * math.sin(angle) + y * math.cos(angle), 4))


def _cardinal_vector(angle: float) -> tuple[float, float]:
    return {
        0: (1.0, 0.0), 90: (0.0, -1.0), 180: (-1.0, 0.0), 270: (0.0, 1.0),
    }[int(angle) % 360]


def _target_rotation(pin: dict[str, Any], anchor_outward_angle: float,
                     current_symbol_angle: float) -> float:
    """Turn an arbitrary two-terminal branch toward the anchor routing direction."""
    desired = (int(anchor_outward_angle) + 180) % 360
    current_outward = int(pin["outward_angle"]) % 360
    # ``pin.outward_angle`` is already in the world frame.  The correction is
    # relative to the symbol's current pose, then applied to that pose.
    return float((current_symbol_angle + desired - current_outward) % 360)


def _relocate_two_terminal_branch_operation(
    branch_symbol: dict[str, Any], branch_pin: dict[str, Any], anchor_pin: dict[str, Any],
    clearance_mm: float,
) -> dict[str, Any]:
    """Place an arbitrary two-terminal branch just outside one anchor pin.

    The connection terminals become collinear, so the final direct connection is
    one orthogonal segment.  Any opposite terminal label stub is detached and
    reconstructed separately so it remains orthogonal after relocation.
    """
    current_angle = float(branch_symbol.get("angle", 0.0))
    target_angle = _target_rotation(
        branch_pin, float(anchor_pin["outward_angle"]), current_angle,
    )
    center = branch_symbol["position"]
    old_offset = (float(branch_pin["position"][0]) - float(center[0]),
                  float(branch_pin["position"][1]) - float(center[1]))
    new_offset = _rotate_screen_vector(old_offset, target_angle - current_angle)
    direction = _cardinal_vector(float(anchor_pin["outward_angle"]))
    terminal = [
        _snap(float(anchor_pin["position"][0]) + direction[0] * clearance_mm),
        _snap(float(anchor_pin["position"][1]) + direction[1] * clearance_mm),
    ]
    position = [_snap(terminal[0] - new_offset[0]), _snap(terminal[1] - new_offset[1])]
    return {
        "op": "transform_symbol", "target": branch_symbol["mcp_ref"],
        "arguments": {"position": position, "angle": target_angle},
    }


def _relocation_blocker(
    relocation: dict[str, Any], branch_symbol: dict[str, Any], anchor_pin: dict[str, Any],
    graph: dict[str, Any], root: list[Any],
) -> str | None:
    """Name the first foreign object the relocated branch would touch or overprint.

    The direct wire runs from the anchor pin to the branch terminal.  Checked on the shared
    obstacle scene, without the branch itself and the label stubs the move rebuilds (the
    anchor's stubs and the branch's own): the wire may cross a bare wire at a right angle only and
    must miss pins, labels, bodies and junctions; the branch's pins may land on nothing; its body
    may cover nothing.
    """
    branch_ref = str(branch_symbol["reference"])
    anchor = point_key(anchor_pin["position"])
    pins = list_pin_locations(Path(graph["schematic_path"]), branch_ref)
    own_points = {anchor} | {point_key(pin["position"]) for pin in pins}
    removed = Removal(symbols={branch_ref})
    stub_ends: set[tuple[float, float]] = set()
    for wire in graph.get("wires", []):
        ends = {point_key(wire["start"]), point_key(wire["end"])}
        if ends & own_points:
            removed.wires.add(str(wire.get("uuid")))
            stub_ends |= ends
    removed.labels = {str(label.get("uuid")) for label in graph.get("labels", [])
                      if label.get("position") and point_key(label["position"]) in stub_ends | own_points}
    scene = Scene.from_schematic(root, graph, removed)
    geometry = SymbolPoser(root).pose(branch_ref, relocation["arguments"]["position"],
                                      relocation["arguments"]["angle"])
    tips = [cell(line["tip"]) for line in geometry["pin_lines"]]
    start = cell(anchor)
    terminal = min(tips, key=lambda value: abs(value[0] - start[0]) + abs(value[1] - start[1]))
    path = segment_cells(start, terminal)
    horizontal = start[1] == terminal[1]

    def name(value: Cell) -> str:
        owner = scene.owners.get(value, "wire")
        kind, _, rest = owner.partition(":")
        return f"foreign_{kind}:{rest}" if rest else f"foreign_{kind}"

    for value in path[1:-1]:
        if value in scene.solid or value in scene.fixed_text:
            return name(value)
        orientation = scene.wires.get(value)
        if orientation is not None and (orientation == "x" or (orientation == "h") == horizontal):
            return "foreign_wire"
    for value in tips:
        if value in scene.solid or value in scene.wires:
            return name(value)
    solid, _ = symbol_cells(geometry)
    hit = scene.part_conflict(solid - set(path))
    if hit:
        kind, _, rest = hit.partition(":")
        return f"foreign_{kind}:{rest}" if rest else f"foreign_{kind}"
    return None


def _ground_orientation_operations(
    graph: dict[str, Any], pins: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Re-pose each pin-attached GND with the shared power-attachment rules.

    Each decision carries its own operations so a caller can drop a whole group (the GND,
    a PWR_FLAG sharing its pin, and any stub wire) when another pass already moves it.
    """
    by_reference = {str(item["reference"]): item for item in graph["symbols"]}
    non_power_pins = [pin for pin in pins if not by_reference.get(pin["reference"], {}).get("is_power_symbol")]
    scene = PowerAttachmentScene(graph, pins, intrinsic_power_angle)
    decisions: list[dict[str, Any]] = []
    for symbol in graph["symbols"]:
        if str(symbol.get("lib_id") or "") != "power:GND":
            continue
        attached = [pin for pin in non_power_pins
                    if point_key(pin["position"]) == point_key(symbol["position"])]
        if len(attached) != 1:
            decisions.append({"reference": symbol["reference"], "status": "preserved",
                              "reason": "no_unique_non_power_pin", "operations": []})
            continue
        pin = attached[0]
        try:
            plan = plan_pin_power_attachment(scene, pin, [])
        except PowerAttachmentError as exc:
            decisions.append({"reference": symbol["reference"], "owner": pin["reference"],
                              "pin": pin["number"], "status": "preserved", "reason": exc.code,
                              "operations": []})
            continue
        placement = plan["placement"]
        actions = {item["action"] for item in placement["symbols"]}
        decisions.append({
            "reference": symbol["reference"], "owner": pin["reference"], "pin": pin["number"],
            "group": [item["reference"] for item in placement["symbols"]],
            "attachment": placement,
            "status": ("moved" if "moved" in actions else "rotated" if "rotated" in actions
                       else "already_correct"),
            "operations": plan["operations"],
        })
    return [operation for item in decisions for operation in item["operations"]], decisions


def _delete_key(operation: dict[str, Any]) -> tuple[str, str]:
    """Deduplicate legacy locator deletes composed by two local-net passes."""
    return (str(operation.get("op")), repr(operation.get("target", {})))


def _branch_boundary_label_stubs(
    graph: dict[str, Any], pins: list[dict[str, Any]], direct_nets: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Detach and later rebuild non-direct label stubs on relocated branches.

    ``transform_symbol`` correctly moves the pin end of a wire.  A label at the
    far end is intentionally not dragged, because that is normally a remote
    boundary.  Before moving a local branch we therefore detach that short
    label stub and reconstruct it from the transformed pin.  This avoids
    diagonal wires while preserving the boundary net's name and membership.
    """
    direct_by_branch = {
        item["branch_terminal"]["reference"]: item["net"] for item in direct_nets
    }
    pin_by_reference: dict[str, list[dict[str, Any]]] = {}
    for pin in pins:
        pin_by_reference.setdefault(str(pin["reference"]), []).append(pin)
    labels_by_position = {point_key(item["position"]): item for item in graph["labels"]}
    deletions: list[dict[str, Any]] = []
    rebuilds: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for reference, direct_name in direct_by_branch.items():
        for pin in pin_by_reference.get(reference, []):
            position = point_key(pin["position"])
            # A label may sit directly on the non-direct terminal instead of
            # at the far end of a wire stub.  It must move with the branch as
            # well; otherwise a transformed resistor loses its rail boundary
            # even though the direct owner-side connection is valid.
            attached = labels_by_position.get(position)
            if attached is not None:
                # A label on the branch pin is a boundary marker, even when it
                # has the same name as the newly selected direct owner.  Move
                # it with the branch first; the later dedup pass may remove it
                # only after physical connectivity is proven.
                label_delete = {"op": "delete_label", "target": {"locator": {
                    "text": attached["text"], "position": attached["position"],
                }}}
                key = _delete_key(label_delete)
                if key not in seen:
                    deletions.append(label_delete)
                    seen.add(key)
                rebuilds.append({"reference": reference, "pin": str(pin["number"]),
                                 "text": attached["text"], "label_type": attached["label_type"],
                                 "length": 2 * GRID_MM})
            for wire in graph["wires"]:
                start, end = point_key(wire["start"]), point_key(wire["end"])
                if position not in {start, end}:
                    continue
                remote = end if start == position else start
                label = labels_by_position.get(remote)
                if label is None:
                    continue
                wire_delete = {"op": "delete_wire", "target": {"locator": {
                    "start": wire["start"], "end": wire["end"],
                }}}
                label_delete = {"op": "delete_label", "target": {"locator": {
                    "text": label["text"], "position": label["position"],
                }}}
                for operation in (wire_delete, label_delete):
                    key = _delete_key(operation)
                    if key not in seen:
                        deletions.append(operation)
                        seen.add(key)
                length = abs(remote[0] - position[0]) + abs(remote[1] - position[1])
                rebuilds.append({"reference": reference, "pin": str(pin["number"]),
                                 "text": label["text"], "label_type": label["label_type"],
                                 "length": length})
    return deletions, rebuilds


def compile_horizontal_text_normalization_plan(schematic_path: Path) -> dict[str, Any]:
    """Return exact edits that make editable sheet text horizontal.

    This intentionally excludes pin names and numbers: they are library artwork,
    not placed text.  Rewriting them generically would modify symbol semantics
    and would still not cover a library's custom graphics.
    """
    root, graph = load(schematic_path), read_graph(schematic_path)
    symbols = {item["reference"]: item for item in graph["symbols"]}
    operations: list[dict[str, Any]] = []
    counts = Counter()
    for item in root[1:]:
        if not isinstance(item, list) or not item:
            continue
        tag = _tag(item[0])
        if tag == "symbol":
            reference = property_value(item, "Reference")
            symbol = symbols.get(reference)
            if symbol is None:
                continue
            # In the .kicad_sch format a property angle is relative to its
            # symbol.  The inverse symbol angle is therefore visually
            # horizontal on the sheet, including after a 90/270-degree turn.
            readable_angle = (-float(symbol.get("angle", 0.0))) % 360
            for field in _children(item, "property"):
                at = _first(field, "at")
                if not at or len(at) < 4 or float(at[3]) % 360 == readable_angle:
                    continue
                operations.append({
                    "op": "set_field_position", "target": symbol["mcp_ref"],
                    "arguments": {"field": str(field[1]),
                                  "position": [float(at[1]), float(at[2])], "angle": readable_angle},
                })
                counts["fields"] += 1
        elif tag in {"label", "global_label", "hierarchical_label"}:
            at = _first(item, "at")
            if not at or len(at) < 4 or float(at[3]) % 360 == 0:
                continue
            operations.append({
                "op": "set_label_orientation",
                "target": {"locator": {"text": str(item[1]), "label_type": tag,
                                        "position": [float(at[1]), float(at[2])]}},
                "arguments": {"angle": 0},
            })
            counts["labels"] += 1
        elif tag == "text":
            at = _first(item, "at")
            if not at or len(at) < 4 or float(at[3]) % 360 == 0:
                continue
            operations.append({
                "op": "set_text_orientation",
                "target": {"locator": {"text": str(item[1]),
                                        "position": [float(at[1]), float(at[2])]}},
                "arguments": {"angle": 0},
            })
            counts["texts"] += 1
    return {
        "schema_version": "experimental_horizontal_text_normalization.v1",
        "operations": operations,
        "counts": dict(counts),
        "limitations": ["native_symbol_pin_names_and_numbers_are_not_editable_sheet_text"],
    }


def compile_schematic_net_label_deduplication_plan(schematic_path: Path) -> dict[str, Any]:
    """Remove redundant equal labels only when one physical component already joins them.

    Equal labels on disconnected islands are intentionally retained: they are
    the boundary mechanism that joins those islands.  Once a direct wire joins
    the islands, the same-name labels collapse to one label and the net remains
    named.  The result also exposes explicit power-label semantics for custom
    rails, which KiCad's ordinary local-label object does not encode itself.
    """
    graph = read_graph(schematic_path)
    pins = list_pin_locations(schematic_path)
    find = schematic_wire_groups(graph, pins).find
    labels_by_group: dict[tuple[str, tuple[float, float]], list[dict[str, Any]]] = {}
    wire_endpoints = {point_key(point) for wire in graph["wires"] for point in (wire["start"], wire["end"])}
    pin_points = {point_key(pin["position"]) for pin in pins}
    for label in graph["labels"]:
        text = _net_name(label["text"])
        key = (text, find(point_key(label["position"])))
        labels_by_group.setdefault(key, []).append(label)
    operations: list[dict[str, Any]] = []
    semantic_counts: Counter[str] = Counter()
    semantic_nets: dict[str, dict[str, Any]] = {}
    incident_wires: dict[tuple[float, float], list[dict[str, Any]]] = {}
    for wire in graph["wires"]:
        incident_wires.setdefault(point_key(wire["start"]), []).append(wire)
        incident_wires.setdefault(point_key(wire["end"]), []).append(wire)
    for (text, _root), labels in sorted(labels_by_group.items()):
        semantic = _label_semantic(text)
        semantic_counts[semantic] += len(labels)
        semantic_nets.setdefault(text, {"semantic": semantic, "label_count": 0})["label_count"] += len(labels)
        if len(labels) < 2:
            continue
        def rank(label: dict[str, Any]) -> tuple[int, int, str]:
            position = point_key(label["position"])
            return (2 if position in pin_points else 1 if position in wire_endpoints else 0,
                    -len(str(label["text"])), repr(position))
        keep = max(labels, key=rank)
        for label in labels:
            if label is keep:
                continue
            operations.append({"op": "delete_label", "target": {"locator": {
                "text": label["text"], "position": label["position"],
                "label_type": label.get("label_type", "label"),
            }}})
            # Remove a dead one-segment label stub along with its duplicate
            # label.  Shared junctions and pin endpoints are intentionally
            # preserved; only a unique non-pin stub is safe to drop.
            label_point = point_key(label["position"])
            attached = incident_wires.get(label_point, [])
            if label_point not in pin_points and len(attached) == 1:
                wire = attached[0]
                operations.append({"op": "delete_wire", "target": {"locator": {
                    "start": wire["start"], "end": wire["end"],
                }}})
    # Reflow can leave a short, unlabeled tail when a component is pulled away
    # from its former label endpoint.  It is not a net boundary and only adds
    # an ERC warning, so remove unique dangling tails conservatively.
    scheduled_wires = {
        (tuple(operation["target"]["locator"].get("start", [])),
         tuple(operation["target"]["locator"].get("end", [])))
        for operation in operations if operation.get("op") == "delete_wire"
    }
    endpoint_degree: Counter[tuple[float, float]] = Counter()
    for wire in graph["wires"]:
        endpoint_degree[point_key(wire["start"])] += 1
        endpoint_degree[point_key(wire["end"])] += 1
    label_points = {point_key(label["position"]) for label in graph["labels"]}
    for wire in graph["wires"]:
        endpoints = (point_key(wire["start"]), point_key(wire["end"]))
        dangling = any(point not in pin_points and point not in label_points and endpoint_degree[point] == 1
                       for point in endpoints)
        wire_key = (tuple(wire["start"]), tuple(wire["end"]))
        reverse_key = (tuple(wire["end"]), tuple(wire["start"]))
        if dangling and wire_key not in scheduled_wires and reverse_key not in scheduled_wires:
            operations.append({"op": "delete_wire", "target": {"locator": {
                "start": wire["start"], "end": wire["end"],
            }}})
    return {
        "schema_version": "schematic_net_label_deduplication.v1",
        "operations": operations,
        "counts": {"labels_removed": sum(1 for operation in operations if operation.get("op") == "delete_label"),
                   "stubs_removed": sum(1 for operation in operations if operation.get("op") == "delete_wire"),
                   **dict(semantic_counts)},
        "power_label_semantics": semantic_nets,
        "policy": "deduplicate equal labels only within one physically connected component; retain disconnected boundary labels",
    }


def compile_owner_decoupling_reflow_plan(
    schematic_path: Path, ownership: list[dict[str, Any]], *, references: list[str] | None = None,
) -> dict[str, Any]:
    """Orient IC-owned bypass capacitors outward from their exact owner pin.

    Ownership is semantic input from the connectivity contract, never inferred
    from capacitor value or reference.  The rail pin stays co-located with the
    owner pin and the GND pin stays directly attached to a GND symbol.
    """
    graph = read_graph(schematic_path)
    symbols = {str(item["reference"]): item for item in graph["symbols"]}
    pins = list_pin_locations(schematic_path)
    pins_by_terminal = {(str(pin["reference"]), str(pin["number"])): pin for pin in pins}
    selected = set(references or [str(item.get("reference")) for item in ownership])
    operations: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    for item in ownership:
        cap_ref = str(item.get("reference", ""))
        if cap_ref not in selected:
            continue
        owner = item.get("owner") or {}
        owner_key = (str(owner.get("reference", "")), str(owner.get("pin", "")))
        if cap_ref not in symbols or owner_key not in pins_by_terminal or (cap_ref, "1") not in pins_by_terminal or (cap_ref, "2") not in pins_by_terminal:
            raise ValueError(f"decoupling ownership cannot resolve {cap_ref}: {owner_key}")
        owner_pin = pins_by_terminal[owner_key]
        rail_pin = pins_by_terminal[(cap_ref, "1")]
        ground_pin = pins_by_terminal[(cap_ref, "2")]
        if point_key(owner_pin["position"]) != point_key(rail_pin["position"]):
            raise ValueError(f"{cap_ref}: rail pin is not directly co-located with owner {owner_key}")
        outward = _cardinal_vector(float(owner_pin["outward_angle"]))
        desired_offset = (-outward[0] * 3.81, -outward[1] * 3.81)
        pin_offset = (0.0, -3.81)
        candidates = [0.0, 90.0, 180.0, 270.0]
        angle = min(candidates, key=lambda candidate: sum(
            abs(a - b) for a, b in zip(_rotate_screen_vector(pin_offset, candidate), desired_offset)))
        center = [_snap(float(owner_pin["position"][0]) - desired_offset[0]),
                  _snap(float(owner_pin["position"][1]) - desired_offset[1])]
        ground_offset = _rotate_screen_vector((0.0, 3.81), angle)
        ground_position = [_snap(center[0] + ground_offset[0]), _snap(center[1] + ground_offset[1])]
        ground_refs = [str(symbol["reference"]) for symbol in graph["symbols"]
                       if symbol.get("is_power_symbol") and symbol.get("lib_id") == "power:GND"
                       and point_key(symbol["position"]) == point_key(ground_pin["position"])]
        if len(ground_refs) != 1:
            raise ValueError(f"{cap_ref}: expected one direct GND symbol at pin 2")
        cap = symbols[cap_ref]
        gnd = symbols[ground_refs[0]]
        gnd_direction = (int(round(float(ground_offset[0]) / 3.81)),
                         int(round(float(ground_offset[1]) / 3.81)))
        gnd_angle = { (0, 1): 0.0, (0, -1): 180.0,
                      (1, 0): 90.0, (-1, 0): 270.0 }.get(gnd_direction)
        if gnd_angle is None:
            raise ValueError(f"{cap_ref}: non-cardinal GND orientation")
        operations.extend([
            {"op": "transform_symbol", "target": cap["mcp_ref"],
             "arguments": {"position": center, "angle": angle}},
            {"op": "transform_symbol", "target": gnd["mcp_ref"],
             "arguments": {"position": ground_position, "angle": gnd_angle}},
        ])
        decisions.append({"capacitor": cap_ref, "owner": owner_key, "owner_outward_angle": owner_pin["outward_angle"],
                          "capacitor_position": center, "capacitor_angle": angle,
                          "ground_symbol": ground_refs[0], "ground_position": ground_position,
                          "ground_angle": gnd_angle, "connection_mode": "direct_local"})
    return {
        "schema_version": "owner_local_decoupling_reflow.v1", "operations": operations,
        "decisions": decisions,
        "policy": "owner pin is exact rail anchor; capacitor and GND extend outward from that pin; no anonymous parallel bank",
    }


def compile_chip_centric_logical_reflow_plan(
    schematic_path: Path, *, max_local_branch_components: int = 4, clearance_mm: float = 7.62,
    anchor_references: list[str] | None = None,
) -> dict[str, Any]:
    """Compile the bounded experimental reflow without mutating ``schematic_path``."""
    if max_local_branch_components < 1:
        raise ValueError("max_local_branch_components must be at least 1")
    if clearance_mm < 2 * GRID_MM:
        raise ValueError("clearance_mm must be at least two schematic grid steps")
    graph, root = read_graph(schematic_path), load(schematic_path)
    topology = generate_netlist(schematic_path)["topology"]
    symbols = {str(item["reference"]): item for item in graph["symbols"]}
    pins = list_pin_locations(schematic_path)
    pins_by_terminal = {(str(pin["reference"]), str(pin["number"])): pin for pin in pins}
    physical_find = schematic_wire_groups(graph, pins).find
    label_counts = Counter(_net_name(item["text"]) for item in graph["labels"])
    terminal_count_by_reference: Counter[str] = Counter(
        str(node["reference"]) for net in topology.get("nets", []) for node in net.get("nodes", [])
        if str(node.get("reference", "")) in symbols
    )
    two_terminal_refs = {
        reference for reference, count in terminal_count_by_reference.items()
        if count == 2 and not symbols[reference].get("is_power_symbol")
    }
    explicit_anchors = set(anchor_references or [])
    missing_anchors = sorted(explicit_anchors - symbols.keys())
    if missing_anchors:
        raise ValueError(f"unknown explicit anchor references: {missing_anchors}")
    inferred_anchors = {
        reference for reference in symbols
        if not symbols[reference].get("is_power_symbol") and reference not in two_terminal_refs
    }
    # Supplying owners is a scope selection, not an additive hint.  Otherwise
    # asking to repair one connector can silently move an unrelated inferred
    # oscillator/IC branch elsewhere on the sheet.
    anchor_refs = explicit_anchors if explicit_anchors else inferred_anchors
    # Owner choice counts the local branches an anchor already serves.  GND and rail nets are
    # excluded: every decoupling capacitor on the sheet shares them, so counting them would rank
    # an anchor by how many unrelated parts share its ground.
    peripheral_degree: Counter[str] = Counter()
    for candidate_net in topology.get("nets", []):
        candidate_name = _net_name(candidate_net.get("name"))
        if is_rail_net_name(candidate_name):
            continue
        candidate_terms = [(str(node["reference"]), str(node["pin"]))
                           for node in candidate_net.get("nodes", [])
                           if str(node.get("reference", "")) in symbols]
        candidate_branches = {reference for reference, _ in candidate_terms
                              if reference in two_terminal_refs}
        for reference, _ in candidate_terms:
            if reference in inferred_anchors:
                peripheral_degree[reference] += len(candidate_branches)

    relocations: list[dict[str, Any]] = []
    direct_nets: list[dict[str, Any]] = []
    preserved_nets: list[dict[str, Any]] = []
    used_branch_components: set[str] = set()
    for net in sorted(topology.get("nets", []), key=lambda item: _net_name(item.get("name"))):
        name = _net_name(net.get("name"))
        terminals = [(str(node["reference"]), str(node["pin"]))
                     for node in net.get("nodes", []) if str(node.get("reference", "")) in symbols]
        anchors = sorted({reference for reference, _ in terminals if reference in anchor_refs})
        explicit_net_anchors = sorted({reference for reference, _ in terminals
                                       if reference in explicit_anchors})
        branches = sorted({reference for reference, _ in terminals
                           if reference in two_terminal_refs and reference not in explicit_anchors})
        record: dict[str, Any] = {"net": name, "anchors": anchors, "branch_components": branches,
                                  "terminal_count": len(terminals)}
        if is_rail_net_name(name):
            record["reason"] = "power_net_uses_symbols_or_labels"
        else:
            selected_anchor = None
            if len(explicit_net_anchors) == 1:
                selected_anchor = explicit_net_anchors[0]
            elif (not explicit_anchors and len(anchors) > 1 and len(branches) == 1
                  and all(reference in inferred_anchors for reference in anchors)):
                selected_anchor = min(anchors, key=lambda reference: (
                    peripheral_degree[reference], 0 if reference.startswith("J") else 1, reference))
            # Do not detach a branch that is already physically wired to one
            # of the candidate anchors (the connector-side R3/R4 pattern is a
            # common example).  Prefer that existing anchor; relocating the
            # resistor to another consumer would orphan the connector pin.
            if branches:
                branch_terminals = [item for item in terminals if item[0] == branches[0]]
                physically_connected = []
                for candidate in anchors:
                    candidate_terms = [item for item in terminals if item[0] == candidate]
                    if not branch_terminals or not candidate_terms:
                        continue
                    branch_roots = {physical_find(point_key(pins_by_terminal[item]["position"]))
                                    for item in branch_terminals if item in pins_by_terminal}
                    candidate_roots = {physical_find(point_key(pins_by_terminal[item]["position"]))
                                       for item in candidate_terms if item in pins_by_terminal}
                    if branch_roots.intersection(candidate_roots):
                        physically_connected.append(candidate)
                if physically_connected:
                    selected_anchor = min(physically_connected, key=lambda reference: (
                        0 if reference in explicit_net_anchors else 1,
                        0 if reference.startswith("J") else 1, reference))
            if (selected_anchor is not None and len(branches) == 1 and label_counts[name] >= 2
                    and branches[0] not in used_branch_components
                    and all(terminal in pins_by_terminal for terminal in terminals)):
                # A connector or IC explicitly selected by the caller is a valid
                # local owner even when the named net has other remote consumers.
                # Remove only the short label stubs at this owner and the branch;
                # labels at the other consumers remain the cross-block boundary.
                anchor_ref = selected_anchor
                branch_ref = branches[0]
                anchor_terminal = next(item for item in terminals if item[0] == anchor_ref)
                branch_terminal = next(item for item in terminals if item[0] == branch_ref)
                anchor_pin = pins_by_terminal[anchor_terminal]
                branch_pin = pins_by_terminal[branch_terminal]
                already_direct = physical_find(point_key(anchor_pin["position"])) == physical_find(point_key(branch_pin["position"]))
                if not already_direct:
                    relocation = _relocate_two_terminal_branch_operation(
                        symbols[branch_ref], branch_pin, anchor_pin, clearance_mm,
                    )
                    blocker = _relocation_blocker(relocation, symbols[branch_ref], anchor_pin,
                                                  graph, root)
                    if blocker:
                        record.update({"status": "label_boundary",
                                       "reason": f"direct_path_blocked:{blocker}"})
                        preserved_nets.append(record)
                        continue
                    relocations.append(relocation)
                record.update({"anchor_terminal": {"reference": anchor_ref, "pin": anchor_terminal[1]},
                               "branch_terminal": {"reference": branch_ref, "pin": branch_terminal[1]},
                               "status": "direct",
                               "already_direct": already_direct,
                               "retains_remote_label_boundary": len(terminals) > 2,
                               "owner_selection": "explicit" if anchor_ref in explicit_anchors else "minimum_peripheral_degree"})
                direct_nets.append(record)
                used_branch_components.add(branch_ref)
                continue
        if is_rail_net_name(name):
            pass                              # keeps power_net_uses_symbols_or_labels
        elif len(anchors) != 1:
            record["reason"] = "cross_anchor_or_unanchored_net_uses_labels"
        elif len(branches) > max_local_branch_components:
            record["reason"] = "local_branch_component_budget_exceeded_uses_labels"
        elif len(terminals) != 2 or len(branches) != 1:
            record["reason"] = "multi_terminal_local_tree_not_in_experiment"
        elif label_counts[name] != 2:
            record["reason"] = "requires_exactly_two_existing_labels"
        elif branches[0] in used_branch_components:
            record["reason"] = "branch_component_already_owned_by_another_direct_net"
        elif any(terminal not in pins_by_terminal for terminal in terminals):
            record["reason"] = "terminal_pin_not_uniquely_resolved"
        else:
            anchor_ref = anchors[0]
            branch_ref = branches[0]
            anchor_terminal = next(item for item in terminals if item[0] == anchor_ref)
            branch_terminal = next(item for item in terminals if item[0] == branch_ref)
            anchor_pin = pins_by_terminal[anchor_terminal]
            branch_pin = pins_by_terminal[branch_terminal]
            relocation = _relocate_two_terminal_branch_operation(
                symbols[branch_ref], branch_pin, anchor_pin, clearance_mm,
            )
            blocker = _relocation_blocker(relocation, symbols[branch_ref], anchor_pin, graph, root)
            if blocker:
                record.update({"status": "label_boundary",
                               "reason": f"direct_path_blocked:{blocker}"})
                preserved_nets.append(record)
                continue
            relocations.append(relocation)
            record.update({"anchor_terminal": {"reference": anchor_ref, "pin": anchor_terminal[1]},
                           "branch_terminal": {"reference": branch_ref, "pin": branch_terminal[1]},
                           "status": "direct"})
            direct_nets.append(record)
            used_branch_components.add(branch_ref)
            continue
        record["status"] = "label_boundary"
        preserved_nets.append(record)

    ground_operations, ground_decisions = _ground_orientation_operations(graph, pins)
    direct_cleanup: list[dict[str, Any]] = []
    active_direct_nets = [item for item in direct_nets if not item.get("already_direct")]
    for item in active_direct_nets:
        direct_cleanup.extend(local_label_cleanup(
            schematic_path,
            [item["anchor_terminal"], item["branch_terminal"]], item["net"],
        ))
    branch_detach, boundary_rebuilds = _branch_boundary_label_stubs(graph, pins, active_direct_nets)
    # A relocated two-terminal branch may have a native power symbol attached
    # to its opposite pin (for example a resistor pulled down to GND).  Move
    # that symbol with the pin; otherwise the branch silently loses its power
    # connection even though the selected signal wire is valid.
    moved_power_refs: set[str] = set()
    power_moves: list[dict[str, Any]] = []
    if active_direct_nets and relocations:
        fd, candidate_name = tempfile.mkstemp(prefix=f".{schematic_path.stem}.power-move-",
                                                suffix=".kicad_sch", dir=schematic_path.parent)
        os.close(fd)
        candidate = Path(candidate_name)
        shutil.copy2(schematic_path, candidate)
        try:
            apply_operations(candidate, relocations, dry_run=False)
            candidate_pins = {(str(pin["reference"]), str(pin["number"])): pin
                              for pin in list_pin_locations(candidate)}
            candidate_symbols = {str(item["reference"]): item for item in read_graph(candidate)["symbols"]}
            pins_by_ref = {(str(pin["reference"]), str(pin["number"])): pin for pin in pins}
            power_symbols = [item for item in graph["symbols"] if item.get("is_power_symbol")]
            for item in active_direct_nets:
                branch_ref = item["branch_terminal"]["reference"]
                branch_pin_numbers = [number for reference, number in pins_by_ref if reference == branch_ref]
                moved_branch = candidate_symbols.get(branch_ref)
                if moved_branch is None:
                    continue
                for number in branch_pin_numbers:
                    old_pin = pins_by_ref[(branch_ref, number)]
                    attached_power = next((power for power in power_symbols
                                           if point_key(power["position"]) == point_key(old_pin["position"])), None)
                    if attached_power is None:
                        continue
                    new_pin = candidate_pins.get((branch_ref, number))
                    if new_pin is None:
                        continue
                    target_angle = 180.0 if float(new_pin["position"][1]) < float(moved_branch["position"][1]) else 0.0
                    power_moves.append({"op": "transform_symbol", "target": attached_power["mcp_ref"],
                                        "arguments": {"position": new_pin["position"], "angle": target_angle}})
                    moved_power_refs.add(str(attached_power["reference"]))
        finally:
            candidate.unlink(missing_ok=True)
    ground_operations = [operation for decision in ground_decisions
                         if not set(decision.get("group", [])) & moved_power_refs
                         for operation in decision["operations"]]
    for decision in ground_decisions:
        decision.pop("operations", None)
    # A direct-net cleanup may share the same stub delete with the generic
    # branch detachment pass.  Keep one exact operation in the transaction.
    pre_operations: list[dict[str, Any]] = []
    seen_deletions: set[tuple[str, str]] = set()
    for operation in [*direct_cleanup, *branch_detach]:
        key = _delete_key(operation)
        if key not in seen_deletions:
            pre_operations.append(operation)
            seen_deletions.add(key)
    operations = [*pre_operations, *relocations, *power_moves, *ground_operations]
    if active_direct_nets:
        fd, candidate_name = tempfile.mkstemp(prefix=f".{schematic_path.stem}.chip-logical-",
                                                suffix=".kicad_sch", dir=schematic_path.parent)
        os.close(fd)
        candidate = Path(candidate_name)
        shutil.copy2(schematic_path, candidate)
        try:
            apply_operations(candidate, operations, dry_run=False)
            for item in active_direct_nets:
                candidate_pins = {(str(pin["reference"]), str(pin["number"])): pin
                                  for pin in list_pin_locations(candidate)}
                anchor_pin = candidate_pins[(item["anchor_terminal"]["reference"], item["anchor_terminal"]["pin"])]
                branch_pin = candidate_pins[(item["branch_terminal"]["reference"], item["branch_terminal"]["pin"])]
                start, end = anchor_pin["position"], branch_pin["position"]
                if start[0] != end[0] and start[1] != end[1]:
                    raise ValueError(f"{item['net']}: planned direct wire is not orthogonal")
                # Removing both local stubs would keep the physical connection
                # but make KiCad derive a new anonymous net name.  Keep one
                # local name at the anchor endpoint even when a remote label
                # remains: KiCad only joins the remote label boundary to this
                # newly drawn wire when both sides carry the net name.
                direct_operations = [
                    {"op": "add_wire", "arguments": {"start": start, "end": end}},
                ]
                direct_operations.append(
                    {"op": "add_label", "arguments": {"text": item["net"], "position": start}}
                )
                operations.extend(direct_operations)
                apply_operations(candidate, direct_operations, dry_run=False)
                item["direct_wire"] = {"start": start, "end": end}
            for item in boundary_rebuilds:
                pin = candidate_pins[(item["reference"], item["pin"])]
                direction = _cardinal_vector(float(pin["outward_angle"]))
                start = pin["position"]
                end = [_snap(float(start[0]) + direction[0] * float(item["length"])),
                       _snap(float(start[1]) + direction[1] * float(item["length"]))]
                rebuilt = [
                    {"op": "add_wire", "arguments": {"start": start, "end": end}},
                    {"op": "add_label", "arguments": {
                        "text": item["text"], "position": end, "label_type": item["label_type"],
                    }},
                ]
                operations.extend(rebuilt)
                apply_operations(candidate, rebuilt, dry_run=False)
        finally:
            candidate.unlink(missing_ok=True)
    # Collapse the local duplicate labels created by the new direct wires
    # while retaining disconnected remote boundaries.  Running the same
    # physical-component deduper here keeps this endpoint safe on its own;
    # callers may still invoke the standalone deduplication API later.
    if active_direct_nets:
        fd, candidate_name = tempfile.mkstemp(prefix=f".{schematic_path.stem}.chip-dedup-",
                                                suffix=".kicad_sch", dir=schematic_path.parent)
        os.close(fd)
        candidate = Path(candidate_name)
        shutil.copy2(schematic_path, candidate)
        try:
            apply_operations(candidate, operations, dry_run=False)
            operations.extend(compile_schematic_net_label_deduplication_plan(candidate)["operations"])
        finally:
            candidate.unlink(missing_ok=True)
    return {
        "schema_version": "experimental_chip_centric_logical_reflow.v1",
        "operations": operations,
        "direct_nets": direct_nets,
        "preserved_nets": preserved_nets,
        "ground_symbols": ground_decisions,
        "policy": {
            "max_local_branch_components": max_local_branch_components,
            "anchor_selection": "explicit references constrain scope; infer non-two-terminal owners only when omitted",
            "direct_connection_scope": "one_anchor_one_arbitrary_two_terminal_component_existing_label_pair",
            "cross_anchor_nets": "preserve_labels",
            "power_nets": "preserve_standard_power_symbols",
            "gnd_orientation": "shared_power_attachment_rules",
            "field_text": "horizontal_after_symbol_transform",
        },
    }


def _replay_reflow_plan(path: Path, plan_id: str, kind: str, check_key: str,
                        dry_run: bool) -> WriteResult:
    result, plan = replay_write_plan(path, plan_id, kind, dry_run, _verified_write)
    if plan is not None:
        result.checks[check_key] = plan["metadata"][check_key]
    return result


def _planned_reflow_write(path: Path, kind: str, operations: list[dict[str, Any]],
                          check_key: str, check: dict[str, Any], dry_run: bool,
                          expected_snapshot_sha256: str | None) -> WriteResult:
    """Milestone-verified, topology-preserving write whose dry run returns ``plan_id``.

    A moved symbol changes the object location cited by existing ERC and static findings, so the
    milestone report is retained while exact netlist identity stays the fail-closed condition.
    """
    result = _verified_write(path, operations, dry_run, True, validation_level="milestone",
                             expected_snapshot_sha256=expected_snapshot_sha256,
                             accept_new_findings=True)
    result.checks[check_key] = check
    return record_dry_run_plan(result, path, kind, operations, preserve_topology=True,
                               validation_level="milestone", accept_new_findings=True,
                               metadata={check_key: check})


@mcp.tool()
def experimental_chip_centric_logical_reflow(
    schematic_path: str,
    max_local_branch_components: Annotated[int, Field(ge=1)] = 4,
    clearance_mm: Annotated[float, Field(ge=2.54)] = 7.62,
    anchor_references: list[str] | None = None,
    expected_snapshot_sha256: str | None = None,
    phase_token: str | None = None,
    plan_id: str | None = None,
    dry_run: bool = True,
) -> WriteResult:
    """Experimental, topology-guarded local reflow for ``topology_write``.

    A direct wire is emitted only for a graph-proven two-terminal local branch
    between one selected anchor and existing same-name labels.  A selected
    anchor may retain a remote labelled consumer; the owner endpoint keeps one
    local label so the newly drawn wire retains its named logical net.  Any
    reference may be an explicit anchor; otherwise only non-two-terminal symbols
    are inferred as anchors.  Other nets remain label boundaries.  A successful dry run
    returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``.
    """
    kind, check_key = "experimental_chip_centric_logical_reflow", "chip_centric_logical_reflow"
    try:
        path = resolve_schematic_path(schematic_path)
        authorize_if_governed(new_context(), path, phase_token, kind, {"topology_write"})
        if plan_id:
            return _replay_reflow_plan(path, plan_id, kind, check_key, dry_run)
        compiled = compile_chip_centric_logical_reflow_plan(
            path, max_local_branch_components=max_local_branch_components, clearance_mm=clearance_mm,
            anchor_references=anchor_references,
        )
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error_code=error_code_of(exc), message=str(exc))
    return _planned_reflow_write(
        path, kind, compiled["operations"], check_key,
        {key: compiled[key] for key in ("schema_version", "direct_nets", "preserved_nets",
                                        "ground_symbols", "policy")},
        dry_run, expected_snapshot_sha256,
    )


@mcp.tool()
def experimental_normalize_schematic_text_orientation(
    schematic_path: str,
    expected_snapshot_sha256: str | None = None,
    phase_token: str | None = None,
    plan_id: str | None = None,
    dry_run: bool = True,
) -> WriteResult:
    """Experimental copied-schematic text cleanup; editable text becomes horizontal.

    It changes only placed fields, net labels, and free text.  Native pin names
    and pin numbers remain symbol-library artwork, so no electrical symbol is
    rewritten merely to change its text appearance.  A successful dry run returns ``plan_id``;
    apply with ``plan_id`` and ``dry_run=false``.
    """
    kind, check_key = ("experimental_normalize_schematic_text_orientation",
                       "horizontal_text_normalization")
    try:
        path = resolve_schematic_path(schematic_path)
        authorize_if_governed(new_context(), path, phase_token, kind, {"topology_write"})
        if plan_id:
            return _replay_reflow_plan(path, plan_id, kind, check_key, dry_run)
        compiled = compile_horizontal_text_normalization_plan(path)
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error_code=error_code_of(exc), message=str(exc))
    return _planned_reflow_write(
        path, kind, compiled["operations"], check_key,
        {key: compiled[key] for key in ("schema_version", "counts", "limitations")},
        dry_run, expected_snapshot_sha256,
    )


@mcp.tool()
def experimental_deduplicate_schematic_net_labels(
    schematic_path: str,
    expected_snapshot_sha256: str | None = None,
    phase_token: str | None = None,
    plan_id: str | None = None,
    dry_run: bool = True,
) -> WriteResult:
    """Collapse equal labels after a physical connection joins their components.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``.
    """
    kind, check_key = "experimental_deduplicate_schematic_net_labels", "net_label_deduplication"
    try:
        path = resolve_schematic_path(schematic_path)
        authorize_if_governed(new_context(), path, phase_token, kind, {"topology_write"})
        if plan_id:
            return _replay_reflow_plan(path, plan_id, kind, check_key, dry_run)
        compiled = compile_schematic_net_label_deduplication_plan(path)
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error_code=error_code_of(exc), message=str(exc))
    return _planned_reflow_write(
        path, kind, compiled["operations"], check_key,
        {key: compiled[key] for key in ("schema_version", "counts", "power_label_semantics",
                                        "policy")},
        dry_run, expected_snapshot_sha256,
    )


@mcp.tool()
def experimental_reflow_owner_local_decoupling(
    schematic_path: str,
    ownership: list[dict[str, Any]] | None = None,
    references: list[str] | None = None,
    expected_snapshot_sha256: str | None = None,
    phase_token: str | None = None,
    plan_id: str | None = None,
    dry_run: bool = True,
) -> WriteResult:
    """Reorient contract-owned bypass capacitors outward while preserving direct-local wiring.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``.
    """
    kind, check_key = "experimental_reflow_owner_local_decoupling", "owner_local_decoupling_reflow"
    try:
        path = resolve_schematic_path(schematic_path)
        authorize_if_governed(new_context(), path, phase_token, kind, {"topology_write"})
        if plan_id:
            if ownership is not None or references is not None:
                raise ValueError("supply either ownership/references or plan_id, not both")
            return _replay_reflow_plan(path, plan_id, kind, check_key, dry_run)
        if not ownership:
            raise ValueError("ownership is required, or supply plan_id")
        compiled = compile_owner_decoupling_reflow_plan(path, ownership, references=references)
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error_code=error_code_of(exc), message=str(exc))
    return _planned_reflow_write(
        path, kind, compiled["operations"], check_key,
        {key: compiled[key] for key in ("schema_version", "decisions", "policy")},
        dry_run, expected_snapshot_sha256,
    )


__all__ = [
    "compile_chip_centric_logical_reflow_plan",
    "experimental_chip_centric_logical_reflow",
    "compile_horizontal_text_normalization_plan",
    "experimental_normalize_schematic_text_orientation",
    "compile_schematic_net_label_deduplication_plan",
    "experimental_deduplicate_schematic_net_labels",
    "compile_owner_decoupling_reflow_plan",
    "experimental_reflow_owner_local_decoupling",
]
