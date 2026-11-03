"""Deterministic poses for standard power symbols and PWR_FLAG attached to one pin.

Angles are screen angles with 90 = up; ``o`` is the anchored pin's outward direction.

* ``o + 180`` points back into the owner body and is never used.
* A rail symbol drawn upward (VCC, +3V3) faces ``o``.
* A symbol drawn downward (GND, GNDA) faces down, or ``o`` when down points into the body.
* PWR_FLAG sharing a pin takes up, else left, else right, else down, skipping the forbidden
  direction and the direction the rail symbol already uses.
* A symbol alone on a pin sits on the pin tip.  A perpendicular preferred direction is kept only
  when it is clear there; otherwise the legacy outward pose is used.
* A rail symbol and a PWR_FLAG sharing a pin both move to the end of a short outward stub, so
  their perpendicular graphics clear the neighbouring pins.
* A PWR_FLAG added beside symbols already on the pin may instead take a free perpendicular slot
  at their point and leave them where they are (a capacitor wire leaving a connector pin outward
  blocks every outward pose).  A lone PWR_FLAG falls back to a perpendicular slot on the tip.
* A group already on an outward stub may move to the end of a longer stub when a PWR_FLAG cannot
  fit beside it, so on a 2.54 mm-pitch connector the pair clears its neighbours' graphics.
* Poses that keep clear of every still-unattached pin's outward corridor are tried first, with a
  new PWR_FLAG also free to take its other sides; a batch poses pins one at a time, and a flag
  facing a neighbour's corridor would leave that pin no pose at all.  Only when no such pose
  exists does the search fall back to the plain candidates above.

Every pose is checked against pin tips, wires, labels, junctions, no-connects and the other power
symbols.  Only the legacy outward single-symbol pose may be used with residual overlaps, and those
are reported instead of being silently accepted.  When no pose fits, the refusal lists the other
pins already on the same net that do have a clear pose, so the caller can anchor there instead.
"""

from __future__ import annotations

import copy
from typing import Any, Callable
from ..core.errors import KicadAutoError
from .connectivity import net_partition

GRAPHIC_LENGTH = 2.54
GRAPHIC_HALF_WIDTH = 1.27
STUB_LENGTHS = (2.54, 5.08, 7.62, 10.16)
CORRIDOR_LENGTH = STUB_LENGTHS[-1] + GRAPHIC_LENGTH
_EPS = 0.01
_VECTORS = {0: (1.0, 0.0), 90: (0.0, -1.0), 180: (-1.0, 0.0), 270: (0.0, 1.0)}
_SIDES = {0: "right", 90: "above", 180: "left", 270: "below"}
_DIRECTION_NAMES = {0: "right", 90: "up", 180: "left", 270: "down"}
_FLAG_ORDER = (90, 180, 0, 270)
#: How many alternative pins a refusal lists.
MAX_ALTERNATIVE_PINS = 5


class PowerAttachmentError(KicadAutoError, ValueError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.details = details or {}
        super().__init__(code, message, **self.details)


def _key(point: list[float] | tuple[float, float]) -> tuple[float, float]:
    return round(float(point[0]), 4), round(float(point[1]), 4)


def _cardinal(angle: float) -> int:
    value = int(round(float(angle))) % 360
    if value not in _VECTORS:
        raise PowerAttachmentError("pin_outward_angle_not_cardinal",
                                   f"power attachment needs a cardinal direction, got {angle}")
    return value


def _offset(point: tuple[float, float], direction: int, length: float) -> tuple[float, float]:
    vx, vy = _VECTORS[direction]
    return round(point[0] + vx * length, 4), round(point[1] + vy * length, 4)


def _segment_box(start: tuple[float, float], end: tuple[float, float]) -> tuple[float, ...]:
    return (min(start[0], end[0]), max(start[0], end[0]), min(start[1], end[1]), max(start[1], end[1]))


def _graphic_box(origin: tuple[float, float], direction: int) -> tuple[float, ...]:
    """Graphic extent excluding the connection point; the far tip is included."""
    near, far = _offset(origin, direction, _EPS), _offset(origin, direction, GRAPHIC_LENGTH)
    half = GRAPHIC_HALF_WIDTH - _EPS
    if _VECTORS[direction][0]:
        return (min(near[0], far[0]), max(near[0], far[0]), origin[1] - half, origin[1] + half)
    return (origin[0] - half, origin[0] + half, min(near[1], far[1]), max(near[1], far[1]))


def _overlaps(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return a[0] <= b[1] + 1e-9 and b[0] <= a[1] + 1e-9 and a[2] <= b[3] + 1e-9 and b[2] <= a[3] + 1e-9


class PowerAttachmentScene:
    """Mutable obstacle model for one planning request; batch items see earlier items."""

    def __init__(self, graph: dict[str, Any], pins: list[dict[str, Any]],
                 intrinsic_angle: Callable[[str], float],
                 pin_offset: Callable[[str, float], tuple[float, float]] | None = None) -> None:
        self._intrinsic = intrinsic_angle
        # Where the symbol's one pin sits relative to its origin, in schematic coordinates, at a
        # given angle.  KiCad's ``power`` symbols have the pin on the origin; imported ones
        # (OrCAD, Allegro) may not, and the symbol must then be shifted so the pin lands on the tip.
        self._pin_offset = pin_offset or (lambda lib_id, angle: (0.0, 0.0))
        self._intrinsic_cache: dict[str, float] = {}
        self._graph = graph
        self._all_pins = pins
        self.power: list[dict[str, Any]] = []
        for symbol in graph["symbols"]:
            lib_id = str(symbol.get("lib_id") or "")
            if symbol.get("is_power_symbol") and lib_id.startswith("power:") and symbol.get("position"):
                self.power.append({
                    "reference": str(symbol["reference"]), "lib_id": lib_id,
                    "value": symbol.get("value") or lib_id.split(":", 1)[1],
                    "position": _key(symbol["position"]),
                    "direction": _cardinal(float(symbol.get("angle", 0.0)) + self.intrinsic(lib_id)),
                    "mcp_ref": symbol.get("mcp_ref"),
                })
        power_refs = {item["reference"] for item in self.power}
        self.pins = [{"position": _key(pin["position"]), "mcp_ref": pin.get("mcp_ref"),
                      "outward": (_cardinal(pin["outward_angle"])
                                  if pin.get("outward_angle") is not None else None)}
                     for pin in pins if str(pin["reference"]) not in power_refs]
        self.wires = [{"start": _key(wire["start"]), "end": _key(wire["end"]),
                       "uuid": wire.get("uuid"), "mcp_ref": wire.get("mcp_ref")}
                      for wire in graph["wires"]]
        self.points = [{"kind": kind[:-1], "position": _key(item["position"]),
                        "mcp_ref": item.get("mcp_ref")}
                       for kind in ("labels", "junctions", "no_connects")
                       for item in graph.get(kind, []) if item.get("position")]

    def pin_offset(self, lib_id: str, angle: float) -> tuple[float, float]:
        return self._pin_offset(lib_id, angle)

    def intrinsic(self, lib_id: str) -> float:
        if lib_id not in self._intrinsic_cache:
            self._intrinsic_cache[lib_id] = float(self._intrinsic(lib_id))
        return self._intrinsic_cache[lib_id]

    def group_at(self, tip: tuple[float, float], outward: int) -> tuple[list[dict[str, Any]],
                                                                      dict[str, Any] | None]:
        """Power symbols on the pin tip, or at the far end of an existing outward stub."""
        at_tip = [item for item in self.power if item["position"] == tip]
        if at_tip:
            return at_tip, None
        for wire in self.wires:
            if tip not in (wire["start"], wire["end"]):
                continue
            far = wire["end"] if wire["start"] == tip else wire["start"]
            length = abs(far[0] - tip[0]) + abs(far[1] - tip[1])
            if far == tip or _offset(tip, outward, length) != far:
                continue
            members = [item for item in self.power if item["position"] == far]
            touching = [item for item in self.wires if far in (item["start"], item["end"])]
            if members and len(touching) == 1 and not any(pin["position"] == far for pin in self.pins):
                return members, wire
        return [], None

    def same_net_pins(self, tip: tuple[float, float]) -> list[dict[str, Any]]:
        """Other pins on the net of the pin at ``tip``, as the schematic was read.

        Pins join through wires, same-name labels and same-value power symbols; a pin with no
        outward direction cannot carry a power symbol and is left out.
        """
        if not any(pin.get("number") is not None and _key(pin["position"]) == tip
                   for pin in self._all_pins):
            return []
        # Power-symbol pins carry no net root, so only a component pin anchors the net.
        roots = net_partition(self._graph, self._all_pins)["pin_root"]
        anchored = [roots[key] for pin in self._all_pins
                    if pin.get("number") is not None and _key(pin["position"]) == tip
                    and (key := (str(pin["reference"]), str(pin["number"]))) in roots]
        if not anchored:
            return []
        root = anchored[0]
        return sorted((pin for pin in self._all_pins
                       if pin.get("number") is not None and _key(pin["position"]) != tip
                       and pin.get("outward_angle") is not None
                       and roots.get((str(pin["reference"]), str(pin["number"]))) == root),
                      key=lambda pin: (str(pin["reference"]), str(pin["number"])))

    def trial(self) -> "PowerAttachmentScene":
        """A copy that a plan may update without touching this scene."""
        clone = copy.copy(self)
        clone.power = list(self.power)
        clone.wires = list(self.wires)
        return clone

    def corridor_collisions(self, shapes: list[tuple[float, ...]],
                            tip: tuple[float, float]) -> bool:
        """Whether ``shapes`` enter the outward corridor of another pin with nothing attached."""
        occupied = {item["position"] for item in self.power}
        occupied |= {end for wire in self.wires for end in (wire["start"], wire["end"])}
        occupied |= {point["position"] for point in self.points}
        for pin in self.pins:
            if pin["outward"] is None or pin["position"] == tip or pin["position"] in occupied:
                continue
            corridor = _segment_box(_offset(pin["position"], pin["outward"], _EPS),
                                    _offset(pin["position"], pin["outward"], CORRIDOR_LENGTH))
            if any(_overlaps(shape, corridor) for shape in shapes):
                return True
        return False

    def collisions(self, shapes: list[tuple[float, ...]], ignore_refs: set[str],
                   ignore_wire: dict[str, Any] | None) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []

        def hit(box: tuple[float, ...]) -> bool:
            return any(_overlaps(shape, box) for shape in shapes)

        for pin in self.pins:
            if hit(_segment_box(pin["position"], pin["position"])):
                found.append({"kind": "pin", "mcp_ref": pin["mcp_ref"]})
        for point in self.points:
            if hit(_segment_box(point["position"], point["position"])):
                found.append({"kind": point["kind"], "mcp_ref": point["mcp_ref"]})
        for wire in self.wires:
            if ignore_wire is not None and wire is ignore_wire:
                continue
            if hit(_segment_box(wire["start"], wire["end"])):
                found.append({"kind": "wire", "mcp_ref": wire["mcp_ref"]})
        for item in self.power:
            if item["reference"] in ignore_refs:
                continue
            if hit(_graphic_box(item["position"], item["direction"])) or \
                    hit(_segment_box(item["position"], item["position"])):
                found.append({"kind": "power_symbol", "reference": item["reference"]})
        return found


def _kind(lib_id: str, intrinsic: float) -> str:
    if lib_id == "power:PWR_FLAG":
        return "flag"
    return "ground" if _cardinal(intrinsic) == 270 else "rail"


def _preferred(kind: str, outward: int, forbidden: int, taken: set[int]) -> int:
    if kind == "rail":
        return outward
    if kind == "ground":
        return 270 if forbidden != 270 else outward
    return next(angle for angle in _FLAG_ORDER if angle != forbidden and angle not in taken)


def _alternative_pins(scene: PowerAttachmentScene, tip: tuple[float, float],
                      new_symbols: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Same-net pins where ``new_symbols`` would have a clear pose, nearest first."""
    if not new_symbols:
        return []
    found: list[dict[str, Any]] = []
    for pin in scene.same_net_pins(tip):
        try:
            plan = plan_pin_power_attachment(scene.trial(), pin, new_symbols,
                                             suggest_alternatives=False)
        except PowerAttachmentError:
            continue
        if plan["placement"]["overlap_warnings"]:
            continue
        found.append({"pin": f"{pin['reference']}.{pin['number']}",
                      "position": list(_key(pin["position"])), "mcp_ref": pin.get("mcp_ref"),
                      "pin_side": plan["placement"]["pin_side"],
                      "pose": plan["placement"]["pose"],
                      "distance_mm": round(abs(pin["position"][0] - tip[0])
                                           + abs(pin["position"][1] - tip[1]), 4)})
    found.sort(key=lambda item: (item["distance_mm"], item["pin"]))
    return found[:MAX_ALTERNATIVE_PINS]


def plan_pin_power_attachment(scene: PowerAttachmentScene, pin: dict[str, Any],
                              new_symbols: list[dict[str, Any]],
                              suggest_alternatives: bool = True) -> dict[str, Any]:
    """Plan native operations placing ``new_symbols`` and re-posing symbols already on ``pin``.

    ``new_symbols`` items carry ``lib_id``, ``reference`` and ``value``; an empty list
    normalizes an existing group.  The scene is updated so later batch items see the result.
    A refusal for want of a clear pose lists ``alternative_pins``: other pins on the same net
    where ``new_symbols`` fit (``suggest_alternatives=False`` skips the search).
    """
    tip = _key(pin["position"])
    outward = _cardinal(pin["outward_angle"])
    forbidden = (outward + 180) % 360
    existing, stub_wire = scene.group_at(tip, outward)
    members = [{**item, "new": False} for item in existing] + [
        {"reference": str(item["reference"]), "lib_id": str(item["lib_id"]),
         "value": str(item.get("value") or str(item["lib_id"]).split(":", 1)[1]), "new": True}
        for item in new_symbols
    ]
    for item in members:
        item["kind"] = _kind(item["lib_id"], scene.intrinsic(item["lib_id"]))
    rails = [item for item in members if item["kind"] != "flag"]
    flags = [item for item in members if item["kind"] == "flag"]
    if not members:
        raise PowerAttachmentError("power_attachment_empty", "no power symbol to place on this pin")
    if len(rails) > 1 or len(flags) > 1:
        raise PowerAttachmentError(
            "pin_power_attachment_conflict",
            "a pin carries at most one rail power symbol and one PWR_FLAG; already present: "
            + ", ".join(f"{item['reference']} ({item['lib_id']})" for item in existing),
            {"existing": [item["reference"] for item in existing]},
        )

    directions: dict[str, int] = {}
    for item in rails:
        directions[item["reference"]] = _preferred(item["kind"], outward, forbidden, set())
    for item in flags:
        # A PWR_FLAG alone keeps the legacy outward pose; beside a rail it avoids the rail.
        directions[item["reference"]] = (outward if not rails else
                                         _preferred("flag", outward, forbidden, set(directions.values())))

    # Only a PWR_FLAG being added unlocks the flag-specific poses; re-posing an existing group
    # (an empty ``new_symbols``) keeps the plain rules.
    new_flag = any(item["new"] for item in flags)

    def flag_slots(pose: str, length: float, reused: bool) -> list[dict[str, Any]]:
        """Each new PWR_FLAG on a free side of the symbols already at this point, which stay put."""
        if not existing or not new_flag or any(item["kind"] != "flag" for item in members
                                               if item["new"]):
            return []
        kept = {item["reference"]: item["direction"] for item in existing}
        return [{"pose": pose, "length": length, "reused": reused, "flag_only": True,
                 "directions": {**kept, **{item["reference"]: angle for item in flags}}}
                for angle in _FLAG_ORDER if angle != forbidden and angle not in kept.values()]

    # The rail-plus-flag directions a stub pose may use: the preferred set, then a new flag on
    # each other free side.
    variants = [directions]
    if new_flag and rails:
        flag_ref = flags[0]["reference"]
        rail_directions = {directions[item["reference"]] for item in rails}
        variants += [{**directions, flag_ref: angle} for angle in _FLAG_ORDER
                     if angle not in {forbidden, directions[flag_ref], *rail_directions}]

    def candidate_list(stub_directions: list[dict[str, int]]) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        if stub_wire is not None:
            far = stub_wire["end"] if stub_wire["start"] == tip else stub_wire["start"]
            length = abs(far[0] - tip[0]) + abs(far[1] - tip[1])
            candidates.extend({"pose": "stub", "length": length, "directions": variant,
                               "reused": True} for variant in stub_directions)
            candidates.extend(flag_slots("stub", length, True))
            if new_flag:
                candidates.extend({"pose": "stub", "length": longer, "directions": variant,
                                   "extended": True}
                                  for longer in STUB_LENGTHS if longer > length + _EPS
                                  for variant in stub_directions)
        else:
            candidates.extend({"pose": "pin_tip", "length": 0.0, "directions": variant}
                              for variant in stub_directions)
            if len(members) == 1 and next(iter(directions.values())) != outward:
                candidates.append({"pose": "pin_tip", "length": 0.0, "fallback": "outward",
                                   "directions": {members[0]["reference"]: outward}})
            candidates.extend(flag_slots("pin_tip", 0.0, False))
            if len(members) == 1 and new_flag:
                candidates.extend({"pose": "pin_tip", "length": 0.0, "fallback": "perpendicular",
                                   "directions": {flags[0]["reference"]: angle}}
                                  for angle in _FLAG_ORDER if angle not in {outward, forbidden})
            candidates.extend({"pose": "stub", "length": length, "directions": variant}
                              for length in STUB_LENGTHS for variant in stub_directions)
        return candidates

    ignore = {item["reference"] for item in existing}
    chosen, first_collisions = None, None
    for candidates, keep_corridors in ((candidate_list(variants), True),
                                       (candidate_list([directions]), False)):
        for candidate in candidates:
            origin = _offset(tip, outward, candidate["length"])
            # Symbols kept in place were accepted before; only the new flag's graphic is checked.
            shapes = [_graphic_box(origin, direction)
                      for reference, direction in candidate["directions"].items()
                      if not candidate.get("flag_only") or reference not in ignore]
            if candidate["length"] and not candidate.get("reused"):
                shapes.append(_segment_box(_offset(tip, outward, _EPS), origin))
            collisions = scene.collisions(shapes, ignore, stub_wire)
            if not keep_corridors and first_collisions is None:
                first_collisions = collisions
            if not collisions and not (keep_corridors
                                       and scene.corridor_collisions(shapes, tip)):
                chosen = {**candidate, "origin": origin, "overlap_warnings": []}
                break
        if chosen is not None:
            break
    if chosen is None:
        legacy = len(members) == 1 and stub_wire is None
        if not legacy:
            alternatives = (_alternative_pins(scene, tip, new_symbols)
                            if suggest_alternatives else [])
            hint = (f"; same-net pins with a clear pose: "
                    f"{', '.join(item['pin'] for item in alternatives)} (anchor there instead)"
                    if alternatives else "; no other pin on this net has a clear pose")
            raise PowerAttachmentError(
                "power_attachment_no_clear_slot",
                f"no overlap-free pose for {', '.join(item['reference'] for item in members)} on "
                f"the {_SIDES[outward]} pin at {list(tip)}; nearest blockers: "
                f"{first_collisions[:5]}" + (hint if suggest_alternatives else ""),
                {"collisions": first_collisions[:5], "alternative_pins": alternatives},
            )
        # Single symbol with no clear pose keeps the pre-existing outward pose and says why.
        chosen = {"pose": "pin_tip", "length": 0.0, "fallback": "outward",
                  "directions": {members[0]["reference"]: outward}, "origin": tip,
                  "overlap_warnings": first_collisions[:5]}

    origin = chosen["origin"]
    deletes: list[dict[str, Any]] = []
    rotations: list[dict[str, Any]] = []
    adds: list[dict[str, Any]] = []
    report: list[dict[str, Any]] = []
    for item in members:
        direction = chosen["directions"][item["reference"]]
        angle = float((direction - scene.intrinsic(item["lib_id"])) % 360)
        action = "added" if item["new"] else None
        arguments = {"lib_id": item["lib_id"], "reference": item["reference"], "position": list(origin),
                     "value": item["value"], "unit": 1, "angle": angle, "properties": {}}
        if not item["new"]:
            if item["position"] != origin:
                # Delete and re-add: transform_symbol would drag every wire ending at the old point.
                deletes.append({"op": "delete_symbol", "target": item["mcp_ref"]})
                adds.append({"op": "add_symbol", "arguments": arguments})
                action = "moved"
            elif item["direction"] != direction:
                rotations.append({"op": "transform_symbol", "target": item["mcp_ref"],
                                  "arguments": {"angle": angle}})
                action = "rotated"
            else:
                action = "unchanged"
        else:
            dx, dy = scene.pin_offset(item["lib_id"], angle)
            if dx or dy:
                arguments["position"] = [round(origin[0] - dx, 4), round(origin[1] - dy, 4)]
            adds.append({"op": "add_symbol", "arguments": arguments})
        report.append({"reference": item["reference"], "lib_id": item["lib_id"],
                       "direction": _DIRECTION_NAMES[direction],
                       "angle": angle, "position": list(origin), "action": action,
                       **({"symbol_position": arguments["position"]}
                          if arguments["position"] != list(origin) else {})})
    wires = []
    if chosen.get("extended"):
        deletes.insert(0, {"op": "delete_wire", "target": {"locator": {
            "start": list(stub_wire["start"]), "end": list(stub_wire["end"])}}})
        scene.wires = [wire for wire in scene.wires if wire is not stub_wire]
    if chosen["length"] and not chosen.get("reused"):
        wires.append({"op": "add_wire", "arguments": {"start": list(tip), "end": list(origin)}})

    scene.power = [item for item in scene.power if item["reference"] not in ignore]
    for item in members:
        scene.power.append({"reference": item["reference"], "lib_id": item["lib_id"],
                            "value": item["value"], "position": origin,
                            "direction": chosen["directions"][item["reference"]],
                            "mcp_ref": {"kind": "symbol", "locator": {"reference": item["reference"]}}})
    if wires:
        scene.wires.append({"start": tip, "end": origin, "uuid": None,
                            "mcp_ref": {"kind": "wire", "locator": {"start": list(tip),
                                                                    "end": list(origin)}}})
    return {
        "operations": [*deletes, *rotations, *wires, *adds],
        "placement": {
            "pin_side": _SIDES[outward], "pose": chosen["pose"],
            "stub_length_mm": chosen["length"], "stub_reused": bool(chosen.get("reused")),
            "stub_extended": bool(chosen.get("extended")),
            "position": list(origin), "fallback": chosen.get("fallback"),
            "symbols": report, "overlap_warnings": chosen["overlap_warnings"],
        },
    }
