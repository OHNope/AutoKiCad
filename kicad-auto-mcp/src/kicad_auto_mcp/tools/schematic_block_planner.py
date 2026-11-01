"""One block planner for every part that serves one exact pin.

``place_block_attached_parts`` plans the pin-attached parts of a block together: decoupling
capacitors, pull-ups, pull-downs, shunts (switches, LEDs) and series parts.  Each request names
the part, its owner pin and a role.  The relation is declared, never inferred from value,
reference or a shared net name:

- ``decoupling``: one pin is on the owner pin's net, the other on ``ground`` (default ``GND``)
  through a ground power symbol.  A rail power symbol on the owner pin tip (and PWR_FLAG) is
  re-posed on the new wiring with the owner pin's last part.
- ``pullup`` / ``pulldown`` / ``shunt``: the owner is a signal pin; the far pin carries a rail
  (pull-up) or ground power symbol, re-posed on the moved far pin.
- ``series``: the far pin reaches its net through local labels of one name; one label is redrawn
  on a short stub.  A request whose owner pin is a series part's far pin is a chain (series R ->
  LED -> GND): it is planned after that part, beside its moved far pin.

The planner works on the shared ``schematic_scene`` obstacle model.  Every waiting pin's outward
lane is reserved, so an earlier part never stands across it; parts are ordered (chains, then
series parts, which need the straight lane, then decoupling, then pull/shunt rows along each side);
a part that finds no pose is retried ahead of up to ``_BACKTRACK_DEPTH`` parts placed just before
it.  A part already wired to its owner pin is re-planned with the rest when that wiring holds
nothing but the owner pin, requested parts and power symbols.

A request that cannot be wired locally is not an error.  A signal pin with more than
``MAX_PASSIVES_PER_PIN`` parts (already wired plus requested; rail and ground pins are not
counted) is too dense to draw beside the pin, and a part with no legal pose keeps its labels.  Both
are advisory ``label_boundary`` decisions, and the rest of the block is still placed.

Net membership is the invariant: the candidate is rejected unless every physical pin keeps the
same named-net group, every planned direct wire joins its pins, and every written object reads back
with the predicted geometry.  Readability is a gate too: a candidate that adds any text overlap
the presentation lint measures (text on text, text on a foreign body) is rejected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..sch.connectivity import is_ground_net, net_partition, pin_island, schematic_wire_groups
from ..core.hash_utils import file_sha256
from ..core.net_names import is_rail_net_name
from ..sch.pins import list_pin_locations
from ..sch.schematic import load, point_key, read_graph
from ..sch.schematic_attached_parts import (
    AttachedPartError, JunctionTracker, commit_pose, new_plan, owner_power_poses, pending_lane,
    search_pose, verify_candidate,
)
from ..sch.schematic_scene import (
    GRID_MM, OUTWARD, SCREEN_ANGLE, Cell, Removal, Scene, SymbolPoser, cell, mm, power_member,
    power_pose_operations, power_template, symbol_cells,
)
from .schematic_write_verification import _verified_write
from ..app.sch_workflow import authorize_if_governed
from ..app.context import new_context
from ..core.errors import error_code_of
from ..runtime.server_core import (WriteResult, mcp, resolve_schematic_path, write_plan_error,
                                   write_response)
from ..sch.symbol_geometry import placed_symbol_geometry
from ..runtime.write_plans import (WritePlanError, applied_write_plans, consume_write_plan,
                                   load_write_plan, persist_write_plan)


SCHEMA_VERSION = "block_attached_parts.v1"
_PLAN_KIND = "place_block_attached_parts"
_TOOL = "place_block_attached_parts"
ROLES = ("decoupling", "pullup", "pulldown", "shunt", "series")
MAX_PASSIVES_PER_PIN = 2
_LANE_RESERVE = 4             # grid cells past a waiting pin's label kept free of other parts
_BACKTRACK_DEPTH = 3
_ROLE_ORDER = {"series": 0, "decoupling": 1, "pullup": 2, "pulldown": 2, "shunt": 2}


# ----------------------------------------------------------------------------------- resolution

def _resolve(path: Path, graph: dict[str, Any], pins: list[dict[str, Any]],
             requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(requests, list) or not requests:
        raise AttachedPartError("requests_required", "requests must be a non-empty list")
    symbols = {str(item["reference"]): item for item in graph["symbols"]}
    by_key = {(str(pin["reference"]), str(pin["number"])): pin for pin in pins}
    pins_by_ref: dict[str, list[dict[str, Any]]] = {}
    for pin in pins:
        pins_by_ref.setdefault(str(pin["reference"]), []).append(pin)
    partition = net_partition(graph, pins)
    groups = schematic_wire_groups(graph, pins)
    power_refs = {reference for reference, item in symbols.items() if item.get("is_power_symbol")}
    requested = [str((request or {}).get("part") or "").strip() if isinstance(request, dict) else ""
                 for request in requests]
    resolved: list[dict[str, Any]] = []
    for index, request in enumerate(requests):
        if not isinstance(request, dict):
            raise AttachedPartError("invalid_request", f"requests[{index}] must be an object")
        part, role = requested[index], str(request.get("role") or "").strip()
        owner = request.get("owner_pin") or {}
        owner_key = (str(owner.get("reference") or "").strip(), str(owner.get("pin") or "").strip())
        if role not in ROLES:
            raise AttachedPartError("invalid_role", f"requests[{index}].role must be one of {list(ROLES)}")
        if not part or requested.count(part) > 1:
            raise AttachedPartError("invalid_part", f"requests[{index}].part must be a unique reference")
        symbol = symbols.get(part)
        part_pins = pins_by_ref.get(part, [])
        if symbol is None or symbol.get("is_power_symbol") or len(part_pins) != 2:
            raise AttachedPartError("invalid_part", f"{part} must be an existing two-terminal symbol")
        if owner_key not in by_key or owner_key[0] == part or owner_key[0] in power_refs:
            raise AttachedPartError("owner_pin_not_found",
                                    f"requests[{index}].owner_pin {owner_key} was not found")
        owner_root = partition["pin_root"][owner_key]
        owner_names = sorted(partition["names"].get(owner_root, set()))
        rail_owner = bool(partition["power"].get(owner_root)) or any(is_rail_net_name(name) for name in owner_names)
        if role != "decoupling" and partition["power"].get(owner_root):
            raise AttachedPartError("owner_pin_on_power_net",
                                    f"{owner_key} is on a power net; declare its parts as decoupling")
        near = [pin for pin in part_pins if partition["pin_root"][(part, str(pin["number"]))] == owner_root]
        if len(near) != 1:
            raise AttachedPartError(
                "owner_net_mismatch",
                f"{part} needs exactly one pin already on the net of {owner_key}; the planner only "
                "rewires within the existing net membership", {"owner_net_names": owner_names})
        near_pin = near[0]
        far_pin = next(pin for pin in part_pins if pin is not near_pin)
        ground = str(request.get("ground") or "GND").strip()
        if role == "decoupling" and not is_ground_net(
                partition, partition["pin_root"][(part, str(far_pin["number"]))], ground):
            raise AttachedPartError("rail_net_mismatch",
                                    f"{part} needs one pin on the net of {owner_key} and one on {ground}",
                                    {"owner_net_names": owner_names})
        owner_pin = by_key[owner_key]
        owner_island = pin_island(groups, point_key(owner_pin["position"]), graph, pins)
        attached = sorted({str(pin["reference"]) for pin in owner_island["pins"]
                           if str(pin["reference"]) not in power_refs and str(pin["reference"]) != owner_key[0]
                           and len(pins_by_ref.get(str(pin["reference"]), [])) == 2})
        item = {
            "index": index, "part": part, "role": role, "symbol": symbol, "ground": ground,
            "owner_key": owner_key, "owner_pin": owner_pin, "near_pin": near_pin, "far_pin": far_pin,
            "owner_island": owner_island,
            "near_island": pin_island(groups, point_key(near_pin["position"]), graph, pins),
            "far_island": pin_island(groups, point_key(far_pin["position"]), graph, pins),
            "wired_parts": attached, "owner_net_names": owner_names, "rail_owner": rail_owner,
            "already_direct": part in attached,
            "parent": owner_key[0] if owner_key[0] in requested else None,
        }
        try:
            _resolve_far(path, item, symbols, power_refs)
        except AttachedPartError:
            if not item["already_direct"]:
                raise
            item["fixed_wiring"] = True        # stays as wired; its far side is not redrawn
        resolved.append(item)
    by_part = {item["part"]: item for item in resolved}
    for item in resolved:
        parent = by_part.get(item["parent"])
        if parent is not None and (parent["role"] != "series"
                                   or str(parent["far_pin"]["number"]) != item["owner_key"][1]):
            raise AttachedPartError(
                "chain_owner_not_series_far_pin",
                f"{item['part']} is chained to {parent['part']}: its owner pin must be the far pin of a "
                "series request")
    return resolved


def _resolve_far(path: Path, item: dict[str, Any], symbols: dict[str, dict[str, Any]],
                 power_refs: set[str]) -> None:
    part, role, island = item["part"], item["role"], item["far_island"]
    foreign = [f"{pin['reference']}:{pin['number']}" for pin in island["pins"]
               if str(pin["reference"]) not in power_refs and str(pin["reference"]) != part]
    if foreign or island["no_connects"]:
        raise AttachedPartError(
            "far_pin_shared", f"{part} pin {item['far_pin']['number']} is wired to "
            f"{foreign or 'a no-connect'}; only a label or power-symbol attachment can move with the part")
    members = [power_member(path, symbols[str(pin["reference"])])
               for pin in island["pins"] if str(pin["reference"]) in power_refs]
    if role == "series":
        names = sorted({str(label["text"]).lstrip("/") for label in island["labels"]})
        if members or len(names) != 1:
            raise AttachedPartError(
                "series_far_side_not_label",
                f"{part} far pin must reach its net through local labels of one name only",
                {"labels": names, "power_symbols": [member["reference"] for member in members]})
        item["far_label"] = names[0]
        return
    if any(member["kind"] == "flag" for member in members):
        raise AttachedPartError("pwr_flag_on_part", f"{part} far attachment carries a PWR_FLAG; move it first")
    wanted = "rail" if role == "pullup" else "ground"
    kept = [member for member in members if member["kind"] == wanted
            and (role != "decoupling" or item["ground"] in {member["value"], member["lib_id"].split(":", 1)[-1]})]
    if not kept or len(kept) != len(members):
        raise AttachedPartError(
            "far_power_mismatch", f"{part} ({role}) far pin must carry only {wanted} power symbols",
            {"power_symbols": [(member["reference"], member["kind"]) for member in members]})
    item["far_power"], item["far_power_extra"] = kept[0], [member["reference"] for member in kept[1:]]


def _tool_wiring_history(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Per part, the decoupling placements this planner applied earlier, newest first."""
    history: dict[str, list[dict[str, Any]]] = {}
    for plan in applied_write_plans(path, _PLAN_KIND):
        for decision in plan.get("metadata", {}).get("decisions", []):
            if decision.get("status") == "planned" and decision.get("wire_segments"):
                history.setdefault(str(decision["part"]), []).append(decision)
    return history


def _rehome(item: dict[str, Any], symbols: dict[str, dict[str, Any]],
            prior: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Undo this planner's own earlier wiring of a decoupling part so it can serve another pin.

    Applies only when the near-side wiring is exactly the wire set a recorded placement drew and
    the only other physical pin on it is that placement's owner pin.  Power symbols re-posed onto
    that wiring go back to the previous owner pin tip, so it keeps its net name.
    """
    part, island = item["part"], item["near_island"]
    if item["role"] != "decoupling" or island["labels"] or island["no_connects"]:
        return None
    foreign = sorted({(str(pin["reference"]), str(pin["number"])) for pin in island["pins"]
                      if str(pin["reference"]) != part
                      and not symbols.get(str(pin["reference"]), {}).get("is_power_symbol")})
    wires = {frozenset((point_key(wire["start"]), point_key(wire["end"]))): wire for wire in island["wires"]}
    for decision in prior:
        owner = decision.get("owner_pin") or {}
        previous = (str(owner.get("reference")), str(owner.get("pin")))
        segments = {frozenset((point_key(start), point_key(end))) for start, end in decision["wire_segments"]}
        if foreign != [previous] or segments != set(wires):
            continue
        previous_pin = next(pin for pin in island["pins"]
                            if (str(pin["reference"]), str(pin["number"])) == previous)
        tip = point_key(previous_pin["position"])
        return {"deletes": [{"op": "delete_wire", "target": {"locator": {
                    "start": wire["start"], "end": wire["end"]}}} for wire in wires.values()]
                + [{"op": "delete_junction", "target": {"locator": {"position": junction["position"]}}}
                   for junction in island["junctions"]],
                "removed": Removal(wires={str(wire.get("uuid")) for wire in wires.values()},
                                   junctions={point_key(junction["position"]) for junction in island["junctions"]}),
                "previous_owner": {"reference": previous[0], "pin": previous[1]},
                "previous_owner_pin": previous_pin,
                "previous_owner_power": sorted({str(pin["reference"]) for pin in island["pins"]
                                                if symbols.get(str(pin["reference"]), {}).get("is_power_symbol")
                                                and point_key(pin["position"]) != tip})}
    return None


def _strip(island: dict[str, Any], part: str, keep: str | None, symbols: dict[str, dict[str, Any]],
           side: str, detach: dict[str, Any]) -> None:
    """Delete an attachment island the move rebuilds: wires, labels, junctions, power symbols."""
    for pin in island["pins"]:
        reference = str(pin["reference"])
        if reference in {part, keep}:
            continue
        symbol = symbols.get(reference, {})
        if str(symbol.get("lib_id") or "") == "power:PWR_FLAG":
            raise AttachedPartError("pwr_flag_on_part", f"{part} {side} attachment carries {reference}; "
                                    "move PWR_FLAG first")
        if not symbol.get("is_power_symbol"):
            raise AttachedPartError("near_pin_shared", f"{part} {side} pin is wired to {reference}:"
                                    f"{pin['number']}; only a label or power-symbol attachment can be replaced")
        detach["deletes"].append({"op": "delete_symbol", "target": {"locator": {"reference": reference}}})
        detach["removed"].symbols.add(reference)
    if island["no_connects"]:
        raise AttachedPartError("no_connect_on_part", f"{part} {side} pin carries a no-connect marker")
    for wire in island["wires"]:
        detach["deletes"].append({"op": "delete_wire", "target": {"locator": {"start": wire["start"], "end": wire["end"]}}})
        detach["removed"].wires.add(str(wire.get("uuid")))
    for label in island["labels"]:
        detach["deletes"].append({"op": "delete_label", "target": {"locator": {
            "text": label["text"], "position": label["position"]}}})
        detach["removed"].labels.add(str(label.get("uuid")))
    for junction in island["junctions"]:
        detach["deletes"].append({"op": "delete_junction", "target": {"locator": {"position": junction["position"]}}})
        detach["removed"].junctions.add(point_key(junction["position"]))


def _detach(item: dict[str, Any], symbols: dict[str, dict[str, Any]], history: dict[str, list[dict[str, Any]]],
            lifted: bool) -> dict[str, Any]:
    """Deletes for the near attachment (unless its owner island is lifted as a whole) and the far
    attachment; the kept far power symbol is re-posed by the plan."""
    detach: dict[str, Any] = {"deletes": [], "removed": Removal(symbols={item["part"]}), "rehome": None}
    if not lifted:
        rehome = _rehome(item, symbols, history.get(item["part"], []))
        if rehome is not None:
            detach["rehome"] = rehome
            detach["deletes"].extend(rehome["deletes"])
            detach["removed"].wires |= rehome["removed"].wires
            detach["removed"].junctions |= rehome["removed"].junctions
            detach["removed"].symbols |= set(rehome["previous_owner_power"])
        else:
            _strip(item["near_island"], item["part"], None, symbols, "near", detach)
    far_keep = (item.get("far_power") or {}).get("reference")
    _strip(item["far_island"], item["part"], far_keep, symbols, "far", detach)
    if far_keep:
        detach["removed"].symbols.add(far_keep)
    return detach


def _liftable_owners(items: list[dict[str, Any]], symbols: dict[str, dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Owner pins whose wiring to their already-wired requested parts can be redrawn as a whole:
    it holds the owner pin, those parts' near pins and power symbols only.  The owner's own label
    stays on its stub (a wire from the pin tip to the label), which is kept."""
    lifts: dict[tuple[str, str], dict[str, Any]] = {}
    by_owner: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in items:
        if item["already_direct"] and not item["parent"] and not item.get("fixed_wiring"):
            by_owner.setdefault(item["owner_key"], []).append(item)
    for owner_key, members in by_owner.items():
        island = members[0]["owner_island"]
        tip = point_key(members[0]["owner_pin"]["position"])
        allowed = {owner_key} | {(item["part"], str(item["near_pin"]["number"])) for item in members}
        pins = {(str(pin["reference"]), str(pin["number"])) for pin in island["pins"]
                if not symbols.get(str(pin["reference"]), {}).get("is_power_symbol")}
        flags = [pin for pin in island["pins"]
                 if str(symbols.get(str(pin["reference"]), {}).get("lib_id") or "") == "power:PWR_FLAG"]
        anchors = {point_key(label["position"]) for label in island["labels"]}
        stubs = [wire for wire in island["wires"]
                 if {point_key(wire["start"]), point_key(wire["end"])} & {tip}
                 and {point_key(wire["start"]), point_key(wire["end"])} - {tip} <= anchors]
        kept = {point for wire in stubs for point in (point_key(wire["start"]), point_key(wire["end"]))} | {tip}
        if island["no_connects"] or not pins <= allowed or flags or not anchors <= kept:
            continue
        redrawn = [wire for wire in island["wires"] if wire not in stubs]
        lifts[owner_key] = {
            "parts": [item["part"] for item in members],
            "deletes": [{"op": "delete_wire", "target": {"locator": {"start": wire["start"], "end": wire["end"]}}}
                        for wire in redrawn]
            + [{"op": "delete_junction", "target": {"locator": {"position": junction["position"]}}}
               for junction in island["junctions"]],
            "removed": Removal(wires={str(wire.get("uuid")) for wire in redrawn},
                               junctions={point_key(junction["position"]) for junction in island["junctions"]}),
            "power": sorted({str(pin["reference"]) for pin in island["pins"]
                             if symbols.get(str(pin["reference"]), {}).get("is_power_symbol")}),
        }
    return lifts


# -------------------------------------------------------------------------------------- planning

@dataclass
class _State:
    scene: Scene
    plan: dict[str, Any]
    junctions: JunctionTracker
    placements: dict[str, dict[str, Any]] = field(default_factory=dict)
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    group_axis: dict[tuple[Any, ...], tuple[int, int]] = field(default_factory=dict)
    terminals: dict[tuple[str, str], list[Cell]] = field(default_factory=dict)
    reposed_owners: set[tuple[str, str]] = field(default_factory=set)
    owner_cells: dict[tuple[str, str], set[Cell]] = field(default_factory=dict)

    def copy(self) -> "_State":
        junctions = JunctionTracker.__new__(JunctionTracker)
        junctions.pins, junctions.wires = dict(self.junctions.pins), list(self.junctions.wires)
        junctions.existing, junctions.touched = set(self.junctions.existing), set(self.junctions.touched)
        plan = {"deletes": list(self.plan["deletes"]), "moves": list(self.plan["moves"]),
                "adds": list(self.plan["adds"]),
                "expected": {"symbols": dict(self.plan["expected"]["symbols"]),
                             "labels": list(self.plan["expected"]["labels"]),
                             "wires": list(self.plan["expected"]["wires"])}}
        return _State(self.scene.copy(), plan, junctions, dict(self.placements), dict(self.decisions),
                      dict(self.group_axis), {key: list(value) for key, value in self.terminals.items()},
                      set(self.reposed_owners), {key: set(value) for key, value in self.owner_cells.items()})


def _group_key(item: dict[str, Any]) -> tuple[str, int, str, str]:
    far = item.get("far_label") or (item.get("far_power") or {}).get("value", "")
    return (item["owner_key"][0], int(item["owner_pin"]["outward_angle"]) % 360, item["role"], far)


def _side_order(item: dict[str, Any]) -> tuple[float, float]:
    """Along the owner side, starting from the end the far symbols point to.

    Pull-ups (rail up) go top to bottom and pull-downs bottom to top on a left/right side, so
    each part sits on its own pin's extended line and the lines placed later pass beside the
    earlier bodies: a crossing-free staircase.  Top/bottom sides go left to right.
    """
    x, y = (float(value) for value in item["owner_pin"]["position"])
    if int(item["owner_pin"]["outward_angle"]) % 180 != 0:
        return (x, y)
    return (-y, x) if item["role"] in {"pulldown", "shunt", "decoupling"} else (y, x)


def _order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_part = {item["part"]: item for item in items}

    def depth(item: dict[str, Any]) -> int:
        return 1 + depth(by_part[item["parent"]]) if item["parent"] in by_part else 0

    return sorted(items, key=lambda item: (depth(item), _ROLE_ORDER[item["role"]], _group_key(item),
                                           _side_order(item)))


def _chained_owner(item: dict[str, Any], parent: dict[str, Any]) -> dict[str, Any]:
    """The child's owner pin and island at its parent's planned pose: the moved far pin and the
    label stub drawn on it."""
    far, axis = parent["far"], parent["axis"]
    stub_end = parent["attachment"]["stub_end"]
    owner_pin = {**item["owner_pin"], "position": mm(far), "outward_angle": SCREEN_ANGLE[axis]}
    return {**item, "owner_pin": owner_pin, "owner_island": {
        "wires": [{"start": mm(far), "end": mm(stub_end), "uuid": None}],
        "labels": [{"text": parent["attachment"]["label"], "position": mm(stub_end)}],
        "junctions": [], "no_connects": [], "pins": [owner_pin]}}


class _Planner:
    def __init__(self, path: Path, graph: dict[str, Any], pins: list[dict[str, Any]], root: list[Any],
                 active: list[dict[str, Any]], detaches: dict[str, dict[str, Any]],
                 lifts: dict[tuple[str, str], dict[str, Any]], radius_mm: float) -> None:
        self.path, self.radius_mm = path, radius_mm
        self.active, self.detaches, self.lifts = active, detaches, lifts
        symbols = {str(item["reference"]): item for item in graph["symbols"]}
        removed = Removal()
        for detach in detaches.values():
            for name in ("symbols", "wires", "labels", "junctions"):
                getattr(removed, name).update(getattr(detach["removed"], name))
        for lift in lifts.values():
            removed.wires |= lift["removed"].wires
            removed.junctions |= lift["removed"].junctions
        # Power symbols on an owner pin tip, or on owner wiring redrawn as a whole, are re-posed
        # with the last part placed on that owner.  Until then their footprint stays reserved.
        self.members: dict[tuple[str, str], list[dict[str, Any]]] = {}
        geometry = {entry["reference"]: entry for entry in placed_symbol_geometry(root)}
        reserved: dict[tuple[str, str], dict[Cell, str]] = {}
        for item in active:
            key = item["owner_key"]
            if key in self.members:
                continue
            tip = point_key(item["owner_pin"]["position"])
            references = set(lifts.get(key, {}).get("power", []))
            references |= {str(pin["reference"]) for pin in item["owner_island"]["pins"]
                           if symbols.get(str(pin["reference"]), {}).get("is_power_symbol")
                           and point_key(pin["position"]) == tip}
            references -= removed.symbols
            if not references:
                continue
            self.members[key] = sorted((power_member(path, symbols[reference]) for reference in references),
                                       key=lambda member: (member["kind"] == "flag", member["reference"]))
            removed.symbols |= references
            cells: set[Cell] = set()
            for reference in references:
                solid, text = symbol_cells(geometry[reference])
                cells |= solid | text
            reserved[key] = {value: "x" for value in cells}
        self.removed = removed
        self.scene = Scene.from_schematic(root, graph, removed)
        for key, cells in reserved.items():
            self.scene.reserve(("power", key), cells)
        self.poser = SymbolPoser(root)
        self.templates: dict[str, Any] = {}
        for item in active:
            if item.get("far_power"):
                self.templates[item["far_power"]["reference"]] = power_template(root, path, item["far_power"])
        for members in self.members.values():
            for member in members:
                self.templates[member["reference"]] = power_template(root, path, member)
        self.root, self.symbols = root, symbols
        for item in active:
            if not item["parent"]:            # a chained part's pin moves with its parent
                self.scene.reserve(("lane", item["part"]), pending_lane(self.scene, item, _LANE_RESERVE))
        self.junctions = JunctionTracker(graph, pins, removed.symbols, removed.wires, removed.junctions)

    def _attempt(self, state: _State, item: dict[str, Any], later: list[dict[str, Any]]) -> bool:
        if item["parent"]:
            parent = state.placements.get(item["parent"])
            if parent is None:
                return False
            item = _chained_owner(item, parent)
        key = item["owner_key"]
        item = {**item, "drawn_owner_cells": state.owner_cells.get(key, set())}
        final = key in self.members and key not in state.reposed_owners and not any(
            other["owner_key"] == key for other in later)
        ignore: tuple[Any, ...] = (("lane", item["part"]),) + ((("power", key),) if final else ())
        placed = search_pose(state.scene, self.poser, self.templates, item, radius_mm=self.radius_mm,
                             removed_wires=self.removed.wires, group_axis=state.group_axis.get(_group_key(item)),
                             ignore_reserved=ignore,
                             owner_power={"members": self.members[key], "templates": self.templates,
                                          "terminals": state.terminals.get(key, [])} if final else None)
        if placed is None:
            return False
        state.scene.release(("lane", item["part"]))
        if final:
            state.scene.release(("power", key))
            state.reposed_owners.add(key)
        state.group_axis.setdefault(_group_key(item), placed["axis"])
        state.terminals.setdefault(key, []).append(placed["terminal"])
        state.owner_cells[key] = state.owner_cells.get(key, set()) | set(placed["path"][:-1])
        state.plan["deletes"].extend(self.detaches[item["part"]]["deletes"])
        lift = self.lifts.get(key)
        if lift and item["part"] in lift["parts"] and not any(
                part in state.placements for part in lift["parts"]):
            state.plan["deletes"].extend(lift["deletes"])
        decision = commit_pose(state.scene, self.path, item, placed, state.plan, state.junctions)
        state.placements[item["part"]] = {**placed, "attachment": {**placed["attachment"],
                                                                  "label": item.get("far_label")}}
        state.decisions[item["part"]] = decision
        return True

    def run(self) -> tuple[_State, set[str]]:
        state = _State(self.scene, new_plan(), self.junctions)
        placed: list[tuple[dict[str, Any], _State]] = []
        failed: set[str] = set()
        pending = _order(self.active)
        while pending:
            item = pending.pop(0)
            before = state.copy()
            if self._attempt(state, item, pending):
                placed.append((item, before))
                continue
            state = before
            recovered = False
            # Bounded backtracking: retry the part ahead of the last few parts placed before it.
            for depth in range(1, min(_BACKTRACK_DEPTH, len(placed)) + 1):
                tail = placed[-depth:]
                if any(entry[0]["part"] == item["parent"] for entry in tail):
                    break                      # a chained part never goes before its parent
                trial = tail[0][1].copy()
                sequence = [item] + [entry[0] for entry in tail]
                entries: list[tuple[dict[str, Any], _State]] = []
                for position, candidate in enumerate(sequence):
                    snapshot = trial.copy()
                    if not self._attempt(trial, candidate, sequence[position + 1:] + pending):
                        break
                    entries.append((candidate, snapshot))
                else:
                    state, placed, recovered = trial, placed[:-depth] + entries, True
                    break
            if not recovered:
                failed.add(item["part"])
        return state, failed

    def unposed_lifts(self, state: _State) -> set[tuple[str, str]]:
        """Lifted owners whose power symbols found no pose or whose parts did not all place: their
        wiring is gone, so they are recompiled with the wiring kept."""
        broken = set()
        for key, lift in self.lifts.items():
            if not all(part in state.placements for part in lift["parts"]):
                broken.add(key)
            elif key in self.members and key not in state.reposed_owners:
                broken.add(key)
        return broken


def _compile_pass(path: Path, graph: dict[str, Any], pins: list[dict[str, Any]], root: list[Any],
                  items: list[dict[str, Any]], radius_mm: float, fixed: set[str],
                  kept_wiring: set[tuple[str, str]]) -> dict[str, Any]:
    symbols = {str(entry["reference"]): entry for entry in graph["symbols"]}
    history = _tool_wiring_history(path)
    lifts = {key: lift for key, lift in _liftable_owners(items, symbols).items() if key not in kept_wiring}
    lifted_parts = {part for lift in lifts.values() for part in lift["parts"]}
    per_pin: dict[tuple[str, str], set[str]] = {}
    for item in items:
        per_pin.setdefault(item["owner_key"], set()).update(item["wired_parts"])
        per_pin[item["owner_key"]].add(item["part"])
    decisions: dict[str, dict[str, Any]] = {}
    active: list[dict[str, Any]] = []
    for item in items:
        decision = {"part": item["part"], "role": item["role"],
                    "owner_pin": {"reference": item["owner_key"][0], "pin": item["owner_key"][1]},
                    "near_pin": str(item["near_pin"]["number"]), "far_pin": str(item["far_pin"]["number"]),
                    "owner_net_names": item["owner_net_names"]}
        if item["parent"]:
            decision["chained_to"] = item["parent"]
        decisions[item["part"]] = decision
        if item["already_direct"] and item["part"] not in lifted_parts:
            decision["status"] = "already_direct"
        elif not item["rail_owner"] and len(per_pin[item["owner_key"]]) > MAX_PASSIVES_PER_PIN:
            decision.update({"status": "label_boundary", "reason": "pin_attachment_budget_exceeded",
                             "pin_parts": sorted(per_pin[item["owner_key"]]),
                             "max_passives_per_pin": MAX_PASSIVES_PER_PIN})
        elif item["part"] in fixed:
            decision.update({"status": "label_boundary", "reason": "no_legal_local_placement",
                             "search_radius_mm": radius_mm})
        else:
            active.append(item)
    # A chained part whose parent stays put serves the parent's pin where it is.
    moving = {item["part"] for item in active}
    for item in active:
        if item["parent"] and item["parent"] not in moving:
            item["parent"] = None
    detaches = {item["part"]: _detach(item, symbols, history, item["part"] in lifted_parts) for item in active}
    planner = _Planner(path, graph, pins, root, active, detaches, lifts, radius_mm)
    restored = _restore_rehomed(planner, active)
    state, failed = planner.run()
    for key, members in planner.members.items():
        if key not in state.reposed_owners:      # left on the owner tip: still a connection there
            for _ in members:
                state.junctions.add_pin(cell(next(item for item in active if item["owner_key"] == key)
                                             ["owner_pin"]["position"]))
    plan = state.plan
    plan["deletes"][:0], plan["adds"][:0] = restored["deletes"], restored["adds"]
    plan["expected"]["symbols"].update(restored["expected"])
    requirements = []
    for item in active:
        decision = decisions[item["part"]]
        if item["part"] in failed:
            decision.update({"status": "label_boundary", "reason": "no_legal_local_placement",
                             "search_radius_mm": radius_mm})
            continue
        decision.update(state.decisions[item["part"]])
        detach = detaches[item["part"]]
        if item["part"] in lifted_parts:
            decision["replanned"] = True
        if detach["rehome"]:
            decision["rehomed_from"] = detach["rehome"]["previous_owner"]
        if item["part"] in restored["by_part"]:
            decision["restored_previous_owner_power_symbols"] = restored["by_part"][item["part"]]
        decision["group"] = dict(zip(("owner", "side", "role", "far_net"), _group_key(item)))
        requirements.append({
            "id": f"attached-{item['part']}", "connectivity_mode": "direct_local_wires",
            "pins": [{"reference": item["part"], "pin": str(item["near_pin"]["number"])},
                     {"reference": item["owner_key"][0], "pin": item["owner_key"][1]}]})
    ordered = [decisions[item["part"]] for item in items]
    return {
        "failed": failed, "broken_lifts": planner.unposed_lifts(state),
        "operations": _dedupe(plan["deletes"]) + plan["moves"] + plan["adds"] + state.junctions.operations(),
        "decisions": ordered,
        "advisories": [decision for decision in ordered if decision["status"] == "label_boundary"],
        "local_connection_requirements": requirements,
        "expected_geometry": plan["expected"],
    }


def _restore_rehomed(planner: _Planner, active: list[dict[str, Any]]) -> dict[str, Any]:
    """A re-homed capacitor's old owner pin keeps its power symbols: those this planner had
    re-posed onto the wiring it now removes go back onto that pin's tip first."""
    result: dict[str, Any] = {"deletes": [], "adds": [], "expected": {}, "by_part": {}}
    for item in active:
        rehome = planner.detaches[item["part"]]["rehome"]
        if not rehome or not rehome["previous_owner_power"]:
            continue
        previous = rehome["previous_owner_pin"]
        tip = cell(previous["position"])
        members = [power_member(planner.path, planner.symbols[reference]) for reference in rehome["previous_owner_power"]]
        for member in members:
            planner.templates[member["reference"]] = power_template(planner.root, planner.path, member)
        poses = owner_power_poses(planner.scene, planner.templates, members,
                                  [(tip, OUTWARD.get(int(previous["outward_angle"]) % 360))], set())
        if poses is None:
            raise AttachedPartError(
                "rehome_previous_owner_power_no_slot",
                f"{item['part']} cannot leave {previous['reference']}:{previous['number']}: "
                f"no clear side of that pin for {rehome['previous_owner_power']}")
        result["by_part"][item["part"]] = []
        for pose in poses:
            delete, add = power_pose_operations(planner.path, pose)
            result["deletes"].append(delete)
            result["adds"].append(add)
            result["expected"][pose["reference"]] = {
                "body": pose["geometry"]["body"],
                "fields": {entry["name"]: entry["box"] for entry in pose["geometry"]["fields"]}}
            planner.scene.add_power(pose["geometry"], f"body:{pose['reference']}")
            planner.junctions.add_pin(tip)
            result["by_part"][item["part"]].append({"reference": pose["reference"],
                                                    "position": add["arguments"]["position"],
                                                    "angle": add["arguments"]["angle"]})
    return result


def _dedupe(operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, result = set(), []
    for operation in operations:
        key = repr(operation)
        if key not in seen:
            seen.add(key)
            result.append(operation)
    return result


def compile_block_attached_plan(path: Path, requests: list[dict[str, Any]],
                                search_radius_mm: float = 25.4) -> dict[str, Any]:
    """Compile until stable: a part found unplaceable stays where it is, and owner wiring that
    could not be redrawn as a whole is kept, so both are recompiled as fixed obstacles."""
    graph, pins, root = read_graph(path), list_pin_locations(path), load(path)
    items = _resolve(path, graph, pins, requests)
    fixed: set[str] = set()
    kept_wiring: set[tuple[str, str]] = set()
    while True:
        compiled = _compile_pass(path, graph, pins, root, items, search_radius_mm, fixed, kept_wiring)
        if compiled["broken_lifts"] - kept_wiring:
            kept_wiring |= compiled["broken_lifts"]
            continue
        if compiled["failed"] - fixed:
            fixed |= compiled["failed"]
            continue
        break
    return {
        "schema_version": SCHEMA_VERSION,
        "operations": compiled["operations"],
        "decisions": compiled["decisions"],
        "advisories": compiled["advisories"],
        "local_connection_requirements": compiled["local_connection_requirements"],
        "expected_geometry": compiled["expected_geometry"],
        "policy": {"grid_mm": GRID_MM, "search_radius_mm": search_radius_mm,
                   "max_passives_per_pin": MAX_PASSIVES_PER_PIN},
    }


@mcp.tool()
def place_block_attached_parts(
    schematic_path: str,
    requests: list[dict[str, Any]] | None = None,
    phase_token: str | None = None,
    expected_snapshot_sha256: str | None = None,
    plan_id: str | None = None,
    search_radius_mm: float = 25.4,
    dry_run: bool = True,
    response_profile: Literal["compact", "summary", "full"] = "compact",
) -> WriteResult:
    """Plan a block's pin-attached parts together, move each beside its exact owner pin and wire it.

    ``requests``: ``[{part: "C4", owner_pin: {reference: "J2", pin: "4"}, role: "decoupling",
    ground: "GND"}, {part: "R2", owner_pin: {reference: "J2", pin: "3"}, role: "pullup"},
    {part: "D2", owner_pin: {reference: "R10", pin: "2"}, role: "shunt"}]``; role one of
    ``decoupling``, ``pullup``, ``pulldown``, ``shunt``, ``series``.  The part's near pin must
    already share the owner pin's net.  Decoupling: the other pin carries ``ground``; a rail symbol
    on the owner tip is re-posed on the new wiring.  Pull-up/pull-down/shunt: the far power symbol
    is re-posed on the moved pin.  Series: one far label is redrawn on a 2.54 mm stub; a request
    whose owner pin is that series part's far pin is chained beside it.  A part already wired to
    its pin is re-planned with the block when that wiring holds nothing else.  A signal pin with
    more than two parts, or a part with no legal pose, keeps its labels under ``advisories``
    (``label_boundary``); that is not a failure.  A dry run returns ``plan_id``; apply with
    ``plan_id`` (no payload).  Fails closed if net membership would change, written geometry
    differs from the plan, or the result adds a text overlap (``new_text_overlap``).
    """
    try:
        if response_profile not in {"compact", "summary", "full"}:
            raise ValueError("response_profile must be compact, summary or full")
        path = resolve_schematic_path(schematic_path)
        authorize_if_governed(new_context(), path, phase_token, _TOOL, {"topology_write"})
        if plan_id:
            if requests:
                raise ValueError("supply either requests or plan_id, not both")
            plan = load_write_plan(path, plan_id, _PLAN_KIND, file_sha256(path))
            operations = plan["operations"]
            metadata = plan.get("metadata", {})
            expected = plan["base_snapshot_sha256"]
        else:
            if not dry_run and not expected_snapshot_sha256:
                raise ValueError("apply requires plan_id or expected_snapshot_sha256")
            compiled = compile_block_attached_plan(path, requests or [], search_radius_mm)
            operations = compiled["operations"]
            metadata = {key: compiled[key] for key in
                        ("schema_version", "decisions", "advisories", "local_connection_requirements",
                         "expected_geometry", "policy")}
            expected = expected_snapshot_sha256
            plan = persist_write_plan(path, _PLAN_KIND, operations, file_sha256(path), metadata=metadata)
        verification = verify_candidate(path, operations, metadata["local_connection_requirements"],
                                        metadata["expected_geometry"], text_gate=True)
    except WritePlanError as exc:
        return write_plan_error(exc, dry_run)
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run,
                           error_code=error_code_of(exc), message=str(exc),
                           checks={"details": getattr(exc, "details", {})})
    report = {key: value for key, value in metadata.items() if key != "expected_geometry"}
    checks = {"block_attached_parts": {**report, "verification": verification}}
    if not verification["passed"]:
        code = ("topology_changed" if not verification["membership_unchanged"]
                or verification["direct_local_wires_failed"]
                else "label_on_collinear_wire_joint" if verification["new_collinear_joint_labels"]
                else "geometry_readback_mismatch" if verification["geometry_readback_mismatches"]
                else "new_text_overlap")
        return WriteResult(success=False, dry_run=dry_run, error_code=code,
                           rolled_back=not dry_run, checks=checks,
                           message="candidate changes net membership, misses a direct wire, leaves a "
                                   "label on a collinear wire joint, writes geometry that differs "
                                   "from the plan, or adds a text overlap")
    advisory_count = len(metadata.get("advisories", []))
    if not operations:
        return WriteResult(success=True, dry_run=dry_run, changed=False, checks=checks,
                           message=(f"nothing to place; {advisory_count} request(s) keep their labels"
                                    if advisory_count else "every part is already wired to its pin"))
    result = _verified_write(path, operations, dry_run, False, validation_level="fast",
                             expected_snapshot_sha256=expected)
    result.checks.update(checks)
    result.plan_id = plan["plan_id"]
    if result.success and not dry_run:
        consume_write_plan(path, plan["plan_id"], {
            "applied_by": "plan_id" if plan_id else "requests",
            "after_snapshot_sha256": result.after_snapshot_sha256})
    if dry_run and result.success:
        result.message = "preview only; apply with plan_id and dry_run=false"
    if result.success and advisory_count:
        result.message = f"{result.message}; {advisory_count} request(s) keep their labels (advisories)"
    return write_response(result, path, "block-attached-parts", response_profile, plan_id=plan["plan_id"])


__all__ = ["compile_block_attached_plan", "place_block_attached_parts"]
