"""One obstacle model for every tool that places parts or draws wires on a schematic sheet.

The scene is rasterised on the 1.27 mm grid from KiCad-true geometry only
(``symbol_geometry``: library-graphics bodies, pin lines, fields, power graphics and labels with
their written justification, all calibrated against ``kicad-cli`` renders), plus wires,
junctions and no-connect markers.  Cells fall in typed layers, and the rules for each layer live
here and nowhere else:

- **solid**: symbol bodies (+0.5 mm clearance), pin tips and pin lines, pin names, power-symbol
  graphics, label anchors, junctions, no-connects, wire ends and corners.  Nothing may use them.
- **fixed text**: label text and free sheet text.  Parts, other text and wires keep off.  A wire
  never runs on from a label's wire end under its text: the KiCad editor would merge it with the
  label's wire and leave the label unconnected (``connectivity.mergeable_joint_labels``).  Only a
  label on a pin tip may have its own wire run straight on under its text (a ``lanes`` route).
- **movable text**: visible fields and power-symbol values.  Parts and other text keep off;
  wires may pass under them (field autoplace can move them).
- **wires**: a wire interior may only be crossed at a right angle, never run along or bent on;
  ends and corners are solid.  Wires a tool draws in the same batch are added the same way.
- **reserved lanes**: the outward lane of a pin still waiting for its part.  Parts and text keep
  off; a wire may cross at a right angle.  A reservation marked ``x`` (a power symbol that may
  still move) cannot be crossed at all.

Text claims every grid cell it touches, not only grid points inside its box.

Writers and this model must agree: ``geometry_readback`` re-reads written objects and compares
their boxes with what the planner predicted from the same model.
"""

from __future__ import annotations

import copy
import heapq
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Hashable, Iterable

from ..core.errors import KicadAutoError
from .authoring import add_symbol
from .edits import _label, transform_symbol_node
from .schematic import point_key, property_value
from .schematic_pin_anchors import intrinsic_power_angle, power_pin_offset
from .schematic_placement import SHEET_BOUNDS, SHEET_SIZES
from ..core.sexpr_lite import child as _first, tag as _tag
from .symbol_geometry import Box, label_box, placed_symbol_geometry, sheet_text_boxes


GRID_MM = 1.27
BODY_CLEARANCE_MM = 0.5
TEXT_TOUCH_MM = GRID_MM / 2 - 1e-3     # a grid cell spans half a pitch either side of its point
BEND_COST = 2
CROSSING_COST = 6
DIRECTIONS = ((1, 0), (-1, 0), (0, 1), (0, -1))
OUTWARD = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}
SCREEN_ANGLE = {vector: angle for angle, vector in OUTWARD.items()}
_LABEL_TAGS = {"label", "global_label", "hierarchical_label"}
_READBACK_TOLERANCE_MM = 1e-3

Cell = tuple[int, int]
Point = tuple[float, float]


class SceneError(KicadAutoError, ValueError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.details = details or {}
        super().__init__(code, message, **self.details)


# ---------------------------------------------------------------------------------------- grid

def cell(point: Iterable[float]) -> Cell:
    x, y = point
    return round(float(x) / GRID_MM), round(float(y) / GRID_MM)


def mm(value: Cell) -> list[float]:
    return [round(value[0] * GRID_MM, 4), round(value[1] * GRID_MM, 4)]


def box_cells(x0: int, y0: int, x1: int, y1: int) -> set[Cell]:
    return {(x, y) for x in range(min(x0, x1), max(x0, x1) + 1)
            for y in range(min(y0, y1), max(y0, y1) + 1)}


def area_cells(box: Box, margin: float) -> set[Cell]:
    """Grid points within ``margin`` of ``box``."""
    x0, y0, x1, y1 = box
    return box_cells(math.ceil((x0 - margin) / GRID_MM - 1e-9), math.ceil((y0 - margin) / GRID_MM - 1e-9),
                     math.floor((x1 + margin) / GRID_MM + 1e-9), math.floor((y1 + margin) / GRID_MM + 1e-9))


def body_cells(box: Box) -> set[Cell]:
    return area_cells(box, BODY_CLEARANCE_MM)


def text_cells(box: Box) -> set[Cell]:
    return area_cells(box, TEXT_TOUCH_MM)


def segment_cells(start: Cell, end: Cell) -> list[Cell]:
    if start[0] == end[0]:
        step = 1 if end[1] >= start[1] else -1
        return [(start[0], y) for y in range(start[1], end[1] + step, step)]
    if start[1] == end[1]:
        step = 1 if end[0] >= start[0] else -1
        return [(x, start[1]) for x in range(start[0], end[0] + step, step)]
    return sorted(box_cells(start[0], start[1], end[0], end[1]))   # a diagonal blocks its box


def rotate(vector: tuple[float, float], degrees: float) -> tuple[float, float]:
    """Rotate in Eeschema's Y-down screen frame by a multiple of 90 degrees."""
    turns = int(round(float(degrees) / 90.0)) % 4
    x, y = vector
    for _ in range(turns):
        x, y = y, -x
    return round(x, 4), round(y, 4)


def unit(vector: tuple[float, float]) -> tuple[int, int]:
    x, y = vector
    if abs(x) > 1e-6 and abs(y) > 1e-6:
        raise SceneError("pins_not_axial", "two-terminal part pins are not axis-aligned")
    return (0 if abs(x) < 1e-6 else (1 if x > 0 else -1),
            0 if abs(y) < 1e-6 else (1 if y > 0 else -1))


def compress(path: list[Cell], breaks: set[Cell] = frozenset()) -> list[tuple[Cell, Cell]]:
    """Wire segments along ``path``, also split at ``breaks``."""
    corners = [path[0]]
    for index in range(1, len(path) - 1):
        before = (path[index][0] - path[index - 1][0], path[index][1] - path[index - 1][1])
        after = (path[index + 1][0] - path[index][0], path[index + 1][1] - path[index][1])
        if before != after or path[index] in breaks:
            corners.append(path[index])
    corners.append(path[-1])
    return list(zip(corners, corners[1:]))


def shift(box: Box, dx: float, dy: float) -> Box:
    return (round(box[0] + dx, 4), round(box[1] + dy, 4), round(box[2] + dx, 4), round(box[3] + dy, 4))


def frame_cells(root: list[Any]) -> tuple[int, int, int, int]:
    """The schematic's drawing frame (its paper's usable bounds) in whole grid cells."""
    paper = _first(root, "paper")
    size = str(paper[1]) if paper is not None and len(paper) > 1 else "A4"
    bounds = dict(SHEET_SIZES).get(size, SHEET_BOUNDS)
    return (math.ceil(bounds[0] / GRID_MM - 1e-9), math.ceil(bounds[1] / GRID_MM - 1e-9),
            math.floor(bounds[2] / GRID_MM + 1e-9), math.floor(bounds[3] / GRID_MM + 1e-9))


# ------------------------------------------------------------------------------------ geometry

def symbol_cells(geometry: dict[str, Any]) -> tuple[set[Cell], set[Cell]]:
    """(solid, text) cells of one placed symbol: body, pin lines and pin names; its fields."""
    solid: set[Cell] = set()
    if geometry.get("body") is not None:
        solid |= body_cells(geometry["body"])
    for line in geometry.get("pin_lines", []):
        solid.update(segment_cells(cell(line["tip"]), cell(line["inner"])))
    for name in geometry.get("pin_names", []):
        solid |= text_cells(name["box"])
    text: set[Cell] = set()
    for item in geometry.get("fields", []):
        text |= text_cells(item["box"])
    return solid, text


def _symbol_node(root: list[Any], reference: str) -> list[Any]:
    for item in root[1:]:
        if isinstance(item, list) and item and _tag(item[0]) == "symbol" and property_value(item, "Reference") == reference:
            return item
    raise SceneError("symbol_not_found", f"symbol not found: {reference}")


class SymbolPoser:
    """Geometry of an existing symbol at a new pose, exactly as ``transform_symbol`` writes it.

    Geometry is translation invariant, so it is computed once per angle and shifted.
    """

    def __init__(self, root: list[Any]) -> None:
        self._head = [root[0], *(item for item in root[1:] if isinstance(item, list) and item
                                  and _tag(item[0]) in {"lib_symbols", "uuid"})]
        self._root = root
        self._cache: dict[tuple[str, float], tuple[Point, dict[str, Any]]] = {}

    def pose(self, reference: str, position: Iterable[float], angle: float) -> dict[str, Any]:
        key = (reference, float(angle) % 360)
        if key not in self._cache:
            node = copy.deepcopy(_symbol_node(self._root, reference))
            at = _first(node, "at")
            origin = (float(at[1]), float(at[2]))
            transform_symbol_node(node, list(origin), angle)
            (geometry,) = placed_symbol_geometry([*self._head, node])
            self._cache[key] = (origin, geometry)
        origin, geometry = self._cache[key]
        x, y = (float(value) for value in position)
        return translate_geometry(geometry, x - origin[0], y - origin[1])


def translate_geometry(geometry: dict[str, Any], dx: float, dy: float) -> dict[str, Any]:
    moved = lambda point: (round(point[0] + dx, 4), round(point[1] + dy, 4))
    return {
        **geometry,
        "position": list(moved(geometry["position"])),
        "body": shift(geometry["body"], dx, dy) if geometry.get("body") is not None else None,
        "fields": [{**item, "box": shift(item["box"], dx, dy)} for item in geometry["fields"]],
        "pin_names": [{**item, "box": shift(item["box"], dx, dy)} for item in geometry["pin_names"]],
        "pin_lines": [{**item, "tip": moved(item["tip"]), "inner": moved(item["inner"])}
                      for item in geometry["pin_lines"]],
    }


def label_geometry(text: str, position: Iterable[float], angle: float) -> Box:
    """The box of a local label as ``add_label`` writes it."""
    return label_box(_label(text, [float(value) for value in position], angle))


def power_member(path: Path, symbol: dict[str, Any]) -> dict[str, Any]:
    lib_id = str(symbol.get("lib_id") or "")
    intrinsic = intrinsic_power_angle(lib_id, path)
    kind = ("flag" if lib_id == "power:PWR_FLAG"
            else "ground" if int(round(intrinsic)) % 360 == 270 else "rail")
    return {"reference": str(symbol["reference"]), "lib_id": lib_id,
            "value": str(symbol.get("value") or lib_id.split(":", 1)[-1]),
            "intrinsic": intrinsic, "kind": kind}


def power_pose_operations(path: Path, pose: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Delete and re-add one power symbol with its pin at ``pose["origin"]`` (a cell), its graphic
    pointing ``pose["direction"]``, under the same reference."""
    symbol_angle = float((pose["direction"] - pose["intrinsic"]) % 360)
    dx, dy = power_pin_offset(pose["lib_id"], symbol_angle, path)
    origin = mm(pose["origin"])
    return ({"op": "delete_symbol", "target": {"locator": {"reference": pose["reference"]}}},
            {"op": "add_symbol", "arguments": {
                "lib_id": pose["lib_id"], "reference": pose["reference"],
                "position": [round(origin[0] - dx, 4), round(origin[1] - dy, 4)],
                "value": pose["value"], "unit": 1, "angle": symbol_angle, "properties": {}}})


_POWER_TEMPLATES: dict[tuple[str, str, str], dict[int, dict[str, Any]]] = {}


def power_template(root: list[Any], path: Path, member: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Per direction, the geometry of a re-posed power symbol relative to its pin tip.

    The symbol is written in memory exactly as ``power_pose_operations`` adds it and measured, so
    the value text sits where KiCad draws it rather than where a guess would put it.
    """
    key = (str(path.parent.resolve()), member["lib_id"], member["value"])
    if key in _POWER_TEMPLATES:
        return _POWER_TEMPLATES[key]
    probe = copy.deepcopy([root[0], *(item for item in root[1:] if isinstance(item, list) and item
                                      and _tag(item[0]) in {"lib_symbols", "uuid"})])
    origin = (0, 0)
    template: dict[int, dict[str, Any]] = {}
    for direction in (0, 90, 180, 270):
        reference = f"#PWRPROBE{direction}"
        _, add = power_pose_operations(path, {**member, "reference": reference, "origin": origin,
                                              "direction": direction})
        add_symbol(probe, path, **add["arguments"])
        geometry = next(item for item in placed_symbol_geometry(probe) if item["reference"] == reference)
        template[direction] = geometry
    _POWER_TEMPLATES[key] = template
    return template


def posed_power(template: dict[int, dict[str, Any]], tip: Cell, direction: int) -> dict[str, Any]:
    x, y = mm(tip)
    return translate_geometry(template[direction], x, y)


# --------------------------------------------------------------------------------------- scene

@dataclass
class Removal:
    """Objects a plan deletes or moves; the scene is built without them."""
    symbols: set[str] = field(default_factory=set)
    wires: set[str] = field(default_factory=set)            # uuids
    labels: set[str] = field(default_factory=set)           # uuids
    junctions: set[Point] = field(default_factory=set)
    no_connects: set[Point] = field(default_factory=set)


class Scene:
    def __init__(self, frame: tuple[int, int, int, int] | None = None) -> None:
        self.solid: set[Cell] = set()
        self.hard: set[Cell] = set()          # the solid cells of bodies, pins and power graphics
        self.fixed_text: set[Cell] = set()
        self.movable_text: set[Cell] = set()
        self.wires: dict[Cell, str] = {}
        self.reserved: dict[Hashable, dict[Cell, str]] = {}
        self.lanes: dict[Point, dict[Cell, str]] = {}
        self.owners: dict[Cell, str] = {}
        self.frame = frame

    # -- building -------------------------------------------------------------------------
    @classmethod
    def from_schematic(cls, root: list[Any], graph: dict[str, Any],
                       removed: Removal | None = None) -> "Scene":
        removed = removed or Removal()
        scene = cls(frame_cells(root))
        for item in placed_symbol_geometry(root):
            if item["reference"] not in removed.symbols:
                scene.add_symbol(item)
        for node in root[1:]:
            if not (isinstance(node, list) and node and _tag(node[0]) in _LABEL_TAGS):
                continue
            uuid_node = _first(node, "uuid")
            if uuid_node is not None and len(uuid_node) > 1 and str(uuid_node[1]) in removed.labels:
                continue
            scene.add_label_node(node)
        for item in sheet_text_boxes(root):
            if item["kind"] == "text":         # free text (block titles, notes) never moves
                scene._claim(text_cells(item["box"]), scene.fixed_text, f"note:{item['text'][:24]}")
        for wire in graph["wires"]:
            if str(wire.get("uuid")) not in removed.wires:
                scene.add_wire(cell(wire["start"]), cell(wire["end"]))
        for kind, gone, name in (("junctions", removed.junctions, "junction"),
                                 ("no_connects", removed.no_connects, "no_connect")):
            for item in graph.get(kind, []):
                if item.get("position") and point_key(item["position"]) not in gone:
                    scene.add_solid({cell(item["position"])}, name)
        return scene

    def _claim(self, cells: Iterable[Cell], layer: set[Cell], owner: str) -> None:
        for value in cells:
            layer.add(value)
            self.owners.setdefault(value, owner)

    def add_solid(self, cells: Iterable[Cell], owner: str, hard: bool = False) -> None:
        cells = set(cells)
        self._claim(cells, self.solid, owner)
        if hard:
            self.hard |= cells

    def add_symbol(self, geometry: dict[str, Any]) -> None:
        reference = geometry["reference"]
        solid, text = symbol_cells(geometry)
        self.add_solid(solid, f"body:{reference}", hard=True)
        for line in geometry.get("pin_lines", []):
            tip = cell(line["tip"])
            self.owners[tip] = f"pin:{reference}.{line['pin']}"
        self._claim(text, self.movable_text, f"text:{reference}")

    def add_label_node(self, node: list[Any]) -> None:
        box = label_box(node)
        at = _first(node, "at")
        if box is None or not at:
            return
        anchor_point = point_key([float(at[1]), float(at[2])])
        self.add_label(str(node[1]), anchor_point, box, round(float(at[3]) if len(at) > 3 else 0.0) % 360)

    def add_label(self, text: str, anchor_point: Point, box: Box, angle: int) -> None:
        owner = f"label:{text}"
        anchor = cell(anchor_point)
        self.add_solid({anchor}, owner)
        self.owners[anchor] = owner
        covered = text_cells(box)
        self._claim(covered, self.fixed_text, owner)
        horizontal = angle % 180 == 0
        lane = {value: ("h" if horizontal else "v") for value in covered
                if (value[1] == anchor[1] if horizontal else value[0] == anchor[0])}
        lane[anchor] = "h" if horizontal else "v"
        self.lanes[anchor_point] = lane

    def add_wire(self, start: Cell, end: Cell) -> None:
        cells = segment_cells(start, end)
        orientation = "h" if start[1] == end[1] else "v" if start[0] == end[0] else "x"
        for value in cells:
            self.owners.setdefault(value, "wire")
            if value in (start, end) or orientation == "x":
                self.solid.add(value)
            elif value in self.wires:
                # Two interiors on one cell: a crossing (never crossable again) or an overlap.
                if self.wires[value] == orientation:
                    self.solid.add(value)
                self.wires[value] = "x"
            else:
                self.wires[value] = orientation

    def add_power(self, geometry: dict[str, Any], owner: str) -> None:
        solid, text = symbol_cells(geometry)
        self.add_solid(solid, owner, hard=True)
        self._claim(text, self.movable_text, owner)

    def copy(self) -> "Scene":
        clone = Scene(self.frame)
        clone.solid, clone.hard = set(self.solid), set(self.hard)
        clone.fixed_text, clone.movable_text = set(self.fixed_text), set(self.movable_text)
        clone.wires, clone.owners = dict(self.wires), dict(self.owners)
        clone.reserved, clone.lanes = dict(self.reserved), dict(self.lanes)
        return clone

    def reserve(self, key: Hashable, cells: dict[Cell, str]) -> None:
        self.reserved[key] = dict(cells)

    def release(self, key: Hashable) -> None:
        self.reserved.pop(key, None)

    # -- queries --------------------------------------------------------------------------
    def within_frame(self, cells: Iterable[Cell]) -> bool:
        if self.frame is None:
            return True
        x0, y0, x1, y1 = self.frame
        return all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in cells)

    def _reserved_cells(self, ignore: Iterable[Hashable] = ()) -> set[Cell]:
        ignore = set(ignore)
        return set().union(*(set(cells) for key, cells in self.reserved.items() if key not in ignore))

    def part_conflict(self, cells: set[Cell], ignore_reserved: Iterable[Hashable] = ()) -> str | None:
        """What a part body, pin line or attachment graphic on ``cells`` would hit, if anything."""
        if not self.within_frame(cells):
            return "frame"
        for layer in (self.solid, self.fixed_text, self.movable_text, self.wires,
                      self._reserved_cells(ignore_reserved)):
            hit = cells & (layer if isinstance(layer, set) else set(layer))
            if hit:
                return self.owners.get(min(hit), "reserved_lane")
        return None

    def text_conflict(self, cells: set[Cell], ignore_reserved: Iterable[Hashable] = ()) -> str | None:
        """What new text on ``cells`` would hit: anything but a bare wire."""
        if not self.within_frame(cells):
            return "frame"
        for layer in (self.solid, self.fixed_text, self.movable_text, self._reserved_cells(ignore_reserved)):
            hit = cells & layer
            if hit:
                return self.owners.get(min(hit), "reserved_lane")
        return None

    def route(self, sources: dict[Cell, tuple[int, int] | None], goals: dict[Cell, Any], *,
              bounds: tuple[int, int, int, int], blocked: set[Cell] = frozenset(),
              lanes: dict[Cell, str] | None = None,
              enter: Callable[[Cell, tuple[int, int]], bool] | None = None,
              max_cost: int | None = None,
              ignore_reserved: Iterable[Hashable] = ()) -> tuple[list[Cell], int, Any] | None:
        """Cheapest orthogonal wire from any source into a goal under the layer rules.

        A source's heading prices a first-step bend.  ``lanes`` cells (text of a label on the
        source pin tip) pass straight along their orientation, never with a bend.  ``enter(goal,
        direction)`` vetoes how a goal is reached.  Returns the cell path, its cost and the goal's
        value.
        """
        lanes = lanes or {}
        reserved: dict[Cell, str] = {}
        ignore = set(ignore_reserved)
        for key, cells in self.reserved.items():
            if key not in ignore:
                reserved.update(cells)
        frame = self.frame
        if frame is not None:
            bounds = (max(bounds[0], frame[0]), max(bounds[1], frame[1]),
                      min(bounds[2], frame[2]), min(bounds[3], frame[3]))
        single = next(iter(goals)) if len(goals) == 1 else None

        def estimate(value: Cell) -> int:
            return abs(single[0] - value[0]) + abs(single[1] - value[1]) if single else 0

        queue: list[tuple[int, int, Cell, tuple[int, int] | None]] = []
        best: dict[tuple[Cell, Any], int] = {}
        previous: dict[tuple[Cell, Any], tuple[Cell, Any]] = {}
        for value, heading in sources.items():
            best[(value, heading)] = 0
            heapq.heappush(queue, (estimate(value), 0, value, heading))
        while queue:
            _, cost, here, heading = heapq.heappop(queue)
            if best.get((here, heading), 1 << 30) != cost:
                continue
            if here in goals and here not in sources:
                path = [here]
                state = (here, heading)
                while state in previous:
                    state = previous[state]
                    path.append(state[0])
                return list(reversed(path)), cost, goals[here]
            straight = here not in sources and (here in self.wires or here in lanes or here in reserved)
            for direction in DIRECTIONS:
                if straight and direction != heading:
                    continue                  # never bend on a crossed wire or a lane
                nxt = (here[0] + direction[0], here[1] + direction[1])
                if nxt in sources or not (bounds[0] <= nxt[0] <= bounds[2] and bounds[1] <= nxt[1] <= bounds[3]):
                    continue
                horizontal = direction[1] == 0
                if nxt in goals:
                    if enter is not None and not enter(nxt, direction):
                        continue
                    step = 1
                elif nxt in blocked:
                    continue
                elif (nxt in lanes and nxt not in self.solid and nxt not in self.wires
                      and nxt not in reserved):
                    if (lanes[nxt] == "h") != horizontal:
                        continue
                    step = 1
                elif nxt in self.solid or nxt in self.fixed_text:
                    continue
                elif nxt in self.wires or nxt in reserved:
                    orientation = self.wires.get(nxt) or reserved[nxt]
                    if nxt in self.wires and nxt in reserved and self.wires[nxt] != reserved[nxt]:
                        continue
                    if orientation == "x" or (orientation == "h") == horizontal:
                        continue              # only a perpendicular crossing is legal
                    step = 1 + CROSSING_COST
                else:
                    step = 1
                bend = heading is not None and direction != heading
                new_cost = cost + step + (BEND_COST if bend else 0)
                if max_cost is not None and new_cost > max_cost:
                    continue
                key = (nxt, direction)
                if new_cost < best.get(key, 1 << 30):
                    best[key] = new_cost
                    previous[key] = (here, heading)
                    heapq.heappush(queue, (new_cost + estimate(nxt), new_cost, nxt, direction))
        return None


# ------------------------------------------------------------------------------------ readback

def _box_equal(first: Box | None, second: Box | None) -> bool:
    if first is None or second is None:
        return first is second
    return all(abs(a - b) <= _READBACK_TOLERANCE_MM for a, b in zip(first, second))


def geometry_readback(root: list[Any], expected: dict[str, Any]) -> list[dict[str, Any]]:
    """Re-read written objects and compare their boxes with the planner's prediction.

    ``expected``: ``symbols`` maps a reference to its predicted ``body`` and ``fields``
    (name -> box); ``labels`` lists ``{text, position, box}``; ``wires`` lists ``[start, end]``.
    Returns one mismatch per object that differs or is missing.
    """
    mismatches: list[dict[str, Any]] = []
    actual = {item["reference"]: item for item in placed_symbol_geometry(root)}
    for reference, predicted in expected.get("symbols", {}).items():
        item = actual.get(reference)
        if item is None:
            mismatches.append({"kind": "symbol", "reference": reference, "issue": "missing"})
            continue
        if not _box_equal(predicted.get("body"), item["body"]):
            mismatches.append({"kind": "symbol_body", "reference": reference,
                               "expected": predicted.get("body"), "actual": item["body"]})
        fields = {entry["name"]: entry["box"] for entry in item["fields"]}
        for name, box in predicted.get("fields", {}).items():
            if not _box_equal(box, fields.get(name)):
                mismatches.append({"kind": "field", "reference": reference, "field": name,
                                   "expected": box, "actual": fields.get(name)})
    labels: dict[tuple[str, Point], list[Box]] = {}
    wires: set[frozenset[Point]] = set()
    for node in root[1:]:
        if not (isinstance(node, list) and node):
            continue
        if _tag(node[0]) in _LABEL_TAGS:
            at = _first(node, "at")
            if at:
                labels.setdefault((str(node[1]), point_key([float(at[1]), float(at[2])])), []).append(
                    label_box(node))
        elif _tag(node[0]) == "wire":
            pts = _first(node, "pts")
            ends = [item for item in pts[1:] if isinstance(item, list)] if pts else []
            if len(ends) == 2:
                wires.add(frozenset(point_key([float(end[1]), float(end[2])]) for end in ends))
    for label in expected.get("labels", []):
        boxes = labels.get((str(label["text"]), point_key(label["position"])), [])
        if not any(_box_equal(label["box"], box) for box in boxes):
            mismatches.append({"kind": "label", "text": label["text"], "position": list(label["position"]),
                               "expected": label["box"], "actual": boxes})
    for start, end in expected.get("wires", []):
        if frozenset((point_key(start), point_key(end))) not in wires:
            mismatches.append({"kind": "wire", "start": list(start), "end": list(end), "issue": "missing"})
    return mismatches


__all__ = [
    "BEND_COST", "CROSSING_COST", "Cell", "DIRECTIONS", "GRID_MM", "OUTWARD", "Removal",
    "SCREEN_ANGLE", "Scene", "SceneError", "SymbolPoser", "area_cells", "body_cells", "box_cells",
    "cell", "compress", "frame_cells", "geometry_readback", "label_geometry", "mm", "posed_power",
    "power_member", "power_pose_operations", "power_template", "rotate", "segment_cells", "shift",
    "symbol_cells", "text_cells", "translate_geometry", "unit",
]
