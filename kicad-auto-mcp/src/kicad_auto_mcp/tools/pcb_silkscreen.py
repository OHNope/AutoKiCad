"""Read-only silkscreen cleanup planner: bounded Reference-field moves for DRC silk warnings.

KiCad reports a reference designator printed over a pad (``silk_over_copper``), over another
footprint's silk (``silk_overlap``) or too close to the board edge (``silk_edge_clearance``).
The planner also refuses a position inside another footprint's courtyard
(``silk_over_footprint``): KiCad does not report it, but the label would name the wrong part.
This planner estimates those conflicts with axis-aligned text boxes, then proposes, per
conflicting field, the first conflict-free position around the footprint courtyard (above,
below, left, right; horizontal then vertical text), and as a fallback moves the field to the
fabrication layer or hides it.  Text extents are a stroke-font estimate, so the counts are
estimates: DRC after ``apply_pcb_workspace_patch`` is the verdict.

Text below the fabricator's legibility floor is a manufacturing finding, not a cosmetic one:
KiCad reports it as ``text_height`` / ``text_thickness`` against Board Setup
``min_text_height`` / ``min_text_thickness`` (written there by the fabrication profile).  With
``normalize_text`` the planner raises every visible silk text below those floors to them --
footprint fields and board-level ``gr_text`` alike -- *before* it searches positions, so a
field is placed at the size it will be printed at.  A resized field that no longer fits falls
back like any other conflict.  Board-level texts are design content: they are resized and their
remaining conflicts reported (``board_texts``), never moved.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from ..pcb.pcb_board import (field_hidden, footprint_field, footprint_local_to_board, load_board,
                             node_uuid, read_pcb_graph)
from ..core.sexpr_lite import (atom as _atom, child as _child, children as _children,
                               number as _number, tag as _tag)
from ..runtime.server_core import error_response, mcp, resolve_board_path
from ..core.geometry import point_in_polygon, segment_box_distance
from ..core.fileio import load_project_document

SCHEMA_VERSION = "pcb_silkscreen_cleanup_plan.v2"
#: Stroke-font advance per character as a fraction of the font width.
_CHAR_ADVANCE = 0.9
_GRAPHICS = {"fp_line", "fp_rect", "fp_arc", "fp_circle", "fp_poly"}
_BOARD_GRAPHICS = {"gr_line", "gr_rect", "gr_arc", "gr_circle", "gr_poly"}

Box = tuple[float, float, float, float]
Segment = tuple[tuple[float, float], tuple[float, float], float]


def _natural(reference: str) -> tuple[Any, ...]:
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", reference))


def _expand(box: Box, margin: float) -> Box:
    return (box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin)


def _overlaps(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]




def _stroke(node: list[Any]) -> float:
    stroke = _child(node, "stroke")
    width = _atom(stroke, "width", default=None) if stroke else None
    return _number(width if width is not None else _atom(node, "width", default=0.12), 0.12)


def _graphic_segments(node: list[Any], origin: dict[str, float] | None, rotation: float) -> list[Segment]:
    def world(name_or_xy: Any) -> tuple[float, float] | None:
        point = _child(node, name_or_xy) if isinstance(name_or_xy, str) else name_or_xy
        if not point or len(point) < 3:
            return None
        local = {"x_mm": _number(point[1]), "y_mm": _number(point[2])}
        placed = footprint_local_to_board(local, origin, rotation) if origin is not None else local
        return placed["x_mm"], placed["y_mm"]

    kind, width = _tag(node[0]), _stroke(node)
    start, mid, end = world("start"), world("mid"), world("end")
    if kind.endswith("_line") and start and end:
        return [(start, end, width)]
    if kind.endswith("_arc") and start and mid and end:
        return [(start, mid, width), (mid, end, width)]
    if kind.endswith("_rect") and start and end:
        local_start, local_end = _child(node, "start"), _child(node, "end")
        corners = [world([None, local_start[1], local_start[2]]), world([None, local_end[1], local_start[2]]),
                   world([None, local_end[1], local_end[2]]), world([None, local_start[1], local_end[2]])]
        return [(corners[i - 1], corners[i], width) for i in range(4)]
    if kind.endswith("_circle"):
        centre = world("center")
        if centre and end:
            radius = math.dist(centre, end)
            ring = [(centre[0] + radius * math.cos(math.pi * i / 8),
                     centre[1] + radius * math.sin(math.pi * i / 8)) for i in range(16)]
            return [(ring[i - 1], ring[i], width) for i in range(16)]
    if kind.endswith("_poly"):
        pts = _child(node, "pts")
        ring = [point for item in (_children(pts, "xy") if pts else []) if (point := world(item))]
        return [(ring[i - 1], ring[i], width) for i in range(len(ring))] if len(ring) > 1 else []
    return []


def _field_record(node: list[Any], field_node: list[Any], name: str, footprint: dict[str, Any]) -> dict[str, Any]:
    at = _child(field_node, "at") or [None, 0, 0]
    world = footprint_local_to_board({"x_mm": _number(at[1]), "y_mm": _number(at[2])}, footprint["origin"], footprint["rotation"])
    effects = _child(field_node, "effects") or []
    font = _child(effects, "font") if effects else None
    size = _child(font, "size") if font else None
    justify = _child(effects, "justify") if effects else None
    text = str(field_node[2]) if len(field_node) > 2 else ""
    record = {
        "reference": footprint["reference"], "footprint_uuid": footprint["uuid"], "field": name,
        "text": text, "layer": str(_atom(field_node, "layer")), "hidden": field_hidden(field_node),
        # KiCad's ``at`` is the text *anchor*: its left edge under ``justify left``, not its centre.
        "anchor": (world["x_mm"], world["y_mm"]), "angle": _number(at[3]) if len(at) > 3 else 0.0,
        "size": (_number(size[1], 1.27), _number(size[2], 1.27)) if size and len(size) > 2 else (1.27, 1.27),
        "thickness": _number(_atom(font, "thickness", default=0.15), 0.15) if font else 0.15,
        "justify": {str(item) for item in (justify or [])[1:]},
    }
    record["box"] = _record_box(record)
    return record


def _record_box(record: dict[str, Any], anchor: tuple[float, float] | None = None,
                angle: float | None = None) -> Box:
    return justified_box(record["anchor"] if anchor is None else anchor,
                          record["angle"] if angle is None else angle,
                          record["text"], record["size"], record["thickness"], record["justify"])


def text_floors(board: Path) -> dict[str, float | None]:
    """Board Setup ``min_text_height`` / ``min_text_thickness`` from the sibling project."""
    project = board.with_suffix(".kicad_pro")
    floors: dict[str, float | None] = {"min_text_height": None, "min_text_thickness": None}
    if not project.is_file():
        return floors
    rules = ((load_project_document(project).get("board") or {}).get("design_settings") or {}).get("rules") or {}
    for name in floors:
        value = rules.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            floors[name] = float(value)
    return floors


def justified_box(anchor: tuple[float, float], angle: float, text: str, size: tuple[float, float],
                   thickness: float, justify: set[str]) -> Box:
    """Axis-aligned box of a board text anchored per its ``justify`` flags."""
    lines = text.split("\n") or [""]
    width = max(1, max(len(line) for line in lines)) * size[1] * _CHAR_ADVANCE + thickness
    height = size[0] * len(lines) + thickness
    x0, x1 = (0.0, width) if "left" in justify else (-width, 0.0) if "right" in justify else (-width / 2, width / 2)
    if "mirror" in justify:
        x0, x1 = -x1, -x0
    y0, y1 = (0.0, height) if "top" in justify else (-height, 0.0) if "bottom" in justify else (-height / 2, height / 2)
    rad = math.radians(angle)
    corners = [(x * math.cos(rad) + y * math.sin(rad), -x * math.sin(rad) + y * math.cos(rad))
               for x in (x0, x1) for y in (y0, y1)]
    return (anchor[0] + min(c[0] for c in corners), anchor[1] + min(c[1] for c in corners),
            anchor[0] + max(c[0] for c in corners), anchor[1] + max(c[1] for c in corners))


def _board_text_record(node: list[Any]) -> dict[str, Any]:
    at = _child(node, "at") or [None, 0, 0]
    effects = _child(node, "effects") or []
    font = _child(effects, "font") if effects else None
    size = _child(font, "size") if font else None
    justify = _child(effects, "justify") if effects else None
    record = {
        "kicad_uuid": node_uuid(node), "text": str(node[1]) if len(node) > 1 else "",
        "layer": str(_atom(node, "layer")), "anchor": (_number(at[1]), _number(at[2])),
        "angle": _number(at[3]) if len(at) > 3 else 0.0,
        "size": (_number(size[1], 1.0), _number(size[2], 1.0)) if size and len(size) > 2 else (1.0, 1.0),
        "thickness": _number(_atom(font, "thickness", default=0.15), 0.15) if font else 0.15,
        "justify": {str(item) for item in (justify or [])[1:]},
    }
    # Its own identity, so board-level silk graphics (owner None) are obstacles to it.
    record["footprint_uuid"] = f"board_text:{record['kicad_uuid']}"
    record["box"] = _record_box(record)
    return record


def _below_floor(record: dict[str, Any], floors: dict[str, float | None]) -> bool:
    height, thickness = floors.get("min_text_height"), floors.get("min_text_thickness")
    return bool((height and record["size"][0] < height - 1e-9) or
                (thickness and record["thickness"] < thickness - 1e-9))


def _normalized(record: dict[str, Any], floors: dict[str, float | None]) -> tuple[tuple[float, float], float]:
    """The record's size and stroke raised to the floors; the width keeps the aspect ratio."""
    height, width = record["size"]
    target = max(height, floors.get("min_text_height") or 0.0)
    factor = target / height if height > 0 else 1.0
    return (target, width * factor), max(record["thickness"], floors.get("min_text_thickness") or 0.0)


class SilkScene:
    def __init__(self, board: Path, clearance: float) -> None:
        root, graph = load_board(board), read_pcb_graph(board)
        self.clearance, self.graph = clearance, graph
        self.footprints: dict[str, dict[str, Any]] = {}
        self.fields: list[dict[str, Any]] = []
        self.silk: list[tuple[str | None, str, Segment]] = []
        graph_footprints = {item["kicad_uuid"]: item for item in graph["objects"]["footprints"]}
        for node in _children(root, "footprint"):
            side = "B" if str(_atom(node, "layer")).startswith("B.") else "F"
            uuid = node_uuid(node)
            graph_footprint = graph_footprints.get(uuid)
            if graph_footprint is None:
                raise ValueError(f"missing graph footprint {uuid}")
            footprint = {"uuid": uuid, "side": side, "origin": graph_footprint["position"],
                         "rotation": graph_footprint["rotation_deg"],
                         "reference": graph_footprint["reference"]}
            self.footprints[uuid] = footprint
            for name in ("Reference", "Value"):
                try:
                    self.fields.append(_field_record(node, footprint_field(node, name), name, footprint))
                except ValueError:
                    continue
            for item in node[1:]:
                if isinstance(item, list) and item and _tag(item[0]) in _GRAPHICS:
                    layer = str(_atom(item, "layer"))
                    if layer.endswith(".SilkS"):
                        self.silk.extend((uuid, layer, seg) for seg in
                                         _graphic_segments(item, footprint["origin"], footprint["rotation"]))
            courtyard = ((graph_footprints.get(uuid) or {}).get("envelopes") or {}).get("courtyard") or {}
            bbox = courtyard.get("bbox")
            footprint["anchor"] = ((bbox["min_x_mm"], bbox["min_y_mm"], bbox["max_x_mm"], bbox["max_y_mm"])
                                   if bbox else None)
        self.board_texts: list[dict[str, Any]] = []
        for node in root[1:]:
            if isinstance(node, list) and node and _tag(node[0]) in _BOARD_GRAPHICS:
                layer = str(_atom(node, "layer"))
                if layer.endswith(".SilkS"):
                    self.silk.extend((None, layer, seg) for seg in _graphic_segments(node, None, 0.0))
            elif isinstance(node, list) and node and _tag(node[0]) == "gr_text":
                if str(_atom(node, "layer")).endswith(".SilkS"):
                    self.board_texts.append(_board_text_record(node))
        self.pads: list[tuple[str, set[str], Box]] = []
        by_reference = {fp["reference"]: uuid for uuid, fp in self.footprints.items()}
        for pad in graph["objects"]["pads"]:
            x, y = pad["position"]["x_mm"], pad["position"]["y_mm"]
            sx, sy = pad["size"]["x_mm"] / 2, pad["size"]["y_mm"] / 2
            angle = math.radians(float(pad.get("rotation_deg") or 0.0))
            hx = abs(sx * math.cos(angle)) + abs(sy * math.sin(angle))
            hy = abs(sx * math.sin(angle)) + abs(sy * math.cos(angle))
            layers = set(pad.get("layers") or [])
            sides = {side for side in ("F", "B")
                     if {f"{side}.Cu", "*.Cu", f"{side}.Mask", "*.Mask"} & layers}
            owner = by_reference.get(pad.get("reference"), "")
            self.pads.append((owner, sides, (x - hx, y - hy, x + hx, y + hy)))
            fp = self.footprints.get(owner)
            if fp is not None and fp["anchor"] is None:
                fp.setdefault("_pad_boxes", []).append((x - hx, y - hy, x + hx, y + hy))
        for fp in self.footprints.values():
            if fp["anchor"] is None and fp.get("_pad_boxes"):
                boxes = fp.pop("_pad_boxes")
                fp["anchor"] = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                                max(b[2] for b in boxes), max(b[3] for b in boxes))
        outline = (graph["board"].get("outline_geometry") or {}).get("outer") or []
        self.outline = [(point["x_mm"], point["y_mm"]) for point in outline]

    def on_silk(self, field: dict[str, Any]) -> bool:
        return field["layer"].endswith(".SilkS") and not field.get("hidden", False)

    def conflicts(self, field: dict[str, Any], box: Box) -> list[str]:
        side, owner, c = field["layer"][0], field.get("footprint_uuid"), self.clearance
        reasons: list[str] = []
        grown = _expand(box, c)
        if any(side in sides and _overlaps(grown, pad_box) for _, sides, pad_box in self.pads):
            reasons.append("silk_over_copper")
        # KiCad reports a field against its own footprint's silk too, so every silk stroke on the
        # side is an obstacle.
        overlap = any(layer[0] == side and segment_box_distance(a, b, _expand(box, c + width / 2)) == 0.0
                      for fp, layer, (a, b, width) in self.silk)
        overlap = overlap or any(
            other is not field and other.get("footprint_uuid") != owner and self.on_silk(other)
            and other["layer"][0] == side and _overlaps(grown, other["box"]) for other in self.fields)
        overlap = overlap or any(
            text is not field and text["layer"][0] == side and _overlaps(grown, text["box"])
            for text in self.board_texts)
        if overlap:
            reasons.append("silk_overlap")
        # A reference printed on another part's body labels the wrong part (and is hidden once it
        # is fitted): another footprint's courtyard is an obstacle, even though KiCad DRC is silent.
        if any(uuid != owner and fp.get("anchor") and fp["side"] == side and _overlaps(grown, fp["anchor"])
               for uuid, fp in self.footprints.items()):
            reasons.append("silk_over_footprint")
        if len(self.outline) >= 3:
            corners = [(grown[0], grown[1]), (grown[2], grown[1]), (grown[2], grown[3]), (grown[0], grown[3])]
            if (not all(point_in_polygon(point, self.outline, include_boundary=False) for point in corners) or
                    any((segment_box_distance(self.outline[i - 1], self.outline[i], grown) == 0.0)
                        for i in range(len(self.outline)))):
                reasons.append("silk_edge_clearance")
        return reasons

    def candidates(self, field: dict[str, Any]) -> list[tuple[str, tuple[float, float], float]]:
        anchor = self.footprints[field["footprint_uuid"]]["anchor"]
        if anchor is None:
            return []
        cx, cy = (anchor[0] + anchor[2]) / 2, (anchor[1] + anchor[3]) / 2
        result: list[tuple[str, tuple[float, float], float]] = []
        for gap in (self.clearance + 0.05, self.clearance + 0.5):
            for angle in (0.0, 90.0):
                # Box of the text anchored at the origin: its half extents, and where its centre
                # sits relative to the anchor (non-zero for ``justify left``/``right``).
                box = _record_box(field, (0.0, 0.0), angle)
                hw, hh = (box[2] - box[0]) / 2, (box[3] - box[1]) / 2
                ox, oy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
                for side, centre in (("above", (cx, anchor[1] - gap - hh)),
                                     ("below", (cx, anchor[3] + gap + hh)),
                                     ("left", (anchor[0] - gap - hw, cy)),
                                     ("right", (anchor[2] + gap + hw, cy))):
                    result.append((side, (centre[0] - ox, centre[1] - oy), angle))
        return result


def _counts(scene: SilkScene, fields: list[dict[str, Any]],
            floors: dict[str, float | None] | None = None) -> dict[str, int]:
    counts = {"conflicting_fields": 0, "silk_over_copper": 0, "silk_overlap": 0, "silk_edge_clearance": 0,
              "silk_over_footprint": 0, "text_below_floor": 0}
    for field in fields:
        reasons = scene.conflicts(field, field["box"]) if scene.on_silk(field) else []
        counts["conflicting_fields"] += bool(reasons)
        for reason in reasons:
            counts[reason] += 1
    if floors:
        counts["text_below_floor"] = sum(
            1 for record in [*fields, *scene.board_texts]
            if scene.on_silk(record) and _below_floor(record, floors))
    return counts


def plan_silkscreen_cleanup(board: Path, clearance_mm: float = 0.1, max_moves: int = 100,
                            fallback: str = "fab", normalize_text: bool = True) -> dict[str, Any]:
    if clearance_mm < 0 or max_moves < 1:
        raise ValueError("clearance_mm must be >= 0 and max_moves >= 1")
    if fallback not in {"fab", "hide", "none"}:
        raise ValueError("fallback must be fab, hide or none")
    scene = SilkScene(board, float(clearance_mm))
    floors = text_floors(board) if normalize_text else {"min_text_height": None, "min_text_thickness": None}
    # Reference fields are moved; a Value field printed on silk is only resized or re-layered.
    silk_fields = [field for field in scene.fields
                   if field["field"] == "Reference" or scene.on_silk(field)]
    counts_before = _counts(scene, silk_fields, floors)
    reference_counts: dict[tuple[str, str], int] = {}
    for field in silk_fields:
        key = (field["reference"], field["field"])
        reference_counts[key] = reference_counts.get(key, 0) + 1
    operations: list[dict[str, Any]] = []
    moves: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    board_texts: list[dict[str, Any]] = []
    deferred = 0
    # Board-level texts first: they are fixed design content, so footprint fields must be placed
    # around the size they will be printed at.
    for text in scene.board_texts:
        resized = _below_floor(text, floors)
        before = {"text_height_mm": round(text["size"][0], 4), "text_thickness_mm": round(text["thickness"], 4)}
        if resized:
            size, thickness = _normalized(text, floors)
            text.update(size=size, thickness=thickness)
            text["box"] = _record_box(text)
            operations.append({"op": "update_board_text", "target": {"kicad_uuid": text["kicad_uuid"]},
                               "arguments": {"text_height_mm": round(size[0], 4),
                                             "text_thickness_mm": round(thickness, 4)}})
        reasons = scene.conflicts(text, text["box"])
        if resized or reasons:
            board_texts.append({"kicad_uuid": text["kicad_uuid"], "text": text["text"], "layer": text["layer"],
                                "position": [round(text["anchor"][0], 4), round(text["anchor"][1], 4)],
                                "resized": resized, "before": before,
                                **({"after": {"text_height_mm": round(text["size"][0], 4),
                                              "text_thickness_mm": round(text["thickness"], 4)}} if resized else {}),
                                "reasons": reasons,
                                **({"action_needed": "move_or_remove_with_update_board_text"} if reasons else {})})
    for field in sorted(silk_fields, key=lambda item: (_natural(item["reference"]), item["field"])):
        if not scene.on_silk(field):
            continue
        resize = _below_floor(field, floors)
        reasons = scene.conflicts(field, field["box"])
        original = (field["size"], field["thickness"], field["box"])
        if resize:
            size, thickness = _normalized(field, floors)
            field.update(size=size, thickness=thickness)
            field["box"] = _record_box(field)
            reasons = scene.conflicts(field, field["box"])
        if not reasons and not resize:
            continue
        if reference_counts[(field["reference"], field["field"])] != 1:
            field.update(size=original[0], thickness=original[1], box=original[2])
            unresolved.append({"reference": field["reference"], "field": field["field"], "reasons": reasons,
                               "cause": "ambiguous_reference"})
            continue
        if len(operations) >= max_moves:
            field.update(size=original[0], thickness=original[1], box=original[2])
            deferred += 1
            continue
        target = {"reference": field["reference"]}
        font = ({"text_height_mm": round(field["size"][0], 4), "text_thickness_mm": round(field["thickness"], 4)}
                if resize else {})
        if not reasons:
            operations.append({"op": "move_footprint_field", "target": target,
                               "arguments": {"field": field["field"], **font}})
            moves.append({"reference": field["reference"], "field": field["field"], "action": "resize",
                          "resolved": ["text_below_floor"]})
            continue
        chosen = None
        if field["field"] == "Reference":
            for side, position, angle in scene.candidates(field):
                box = _record_box(field, position, angle)
                if not scene.conflicts(field, box):
                    chosen = (side, position, angle, box)
                    break
        resolved = reasons + (["text_below_floor"] if resize else [])
        if chosen is not None:
            side, position, angle, box = chosen
            field.update(anchor=position, angle=angle, box=box)
            operations.append({"op": "move_footprint_field", "target": target, "arguments": {
                "field": field["field"], "position": [round(position[0], 4), round(position[1], 4)],
                "rotation_deg": angle, **font}})
            moves.append({"reference": field["reference"], "field": field["field"],
                          "action": f"move_{side}" + ("_resized" if resize else ""), "resolved": resolved})
        elif fallback == "none":
            if resize:
                operations.append({"op": "move_footprint_field", "target": target,
                                   "arguments": {"field": field["field"], **font}})
            unresolved.append({"reference": field["reference"], "field": field["field"], "reasons": reasons,
                               "cause": "no_free_position", **({"resized": True} if resize else {})})
        else:
            # Off the silkscreen the floor no longer applies: keep the library size.
            field.update(size=original[0], thickness=original[1], box=original[2])
            arguments = ({"field": field["field"], "layer": f"{field['layer'][0]}.Fab"} if fallback == "fab"
                         else {"field": field["field"], "visible": False})
            field.update(layer=arguments.get("layer", field["layer"]), hidden=fallback == "hide")
            operations.append({"op": "move_footprint_field", "target": target, "arguments": arguments})
            moves.append({"reference": field["reference"], "field": field["field"],
                          "action": "to_fab" if fallback == "fab" else "hide", "resolved": resolved})
    return {
        "success": True, "schema_version": SCHEMA_VERSION, "board_path": str(board),
        "clearance_mm": clearance_mm,
        "text_floors_mm": floors if normalize_text else None,
        "counts_before": counts_before,
        "counts_after_estimated": _counts(scene, silk_fields, floors),
        "moves": moves, "operations": operations,
        **({"board_texts": board_texts} if board_texts else {}),
        **({"unresolved": unresolved} if unresolved else {}),
        **({"deferred_by_max_moves": deferred} if deferred else {}),
        "apply_with": "apply_pcb_workspace_patch",
        "verdict": "estimate from stroke-font boxes; run DRC after apply",
    }


@mcp.tool()
def plan_pcb_silkscreen_cleanup(board_path: str, clearance_mm: Annotated[float, Field(ge=0)] = 0.1, max_moves: Annotated[int, Field(ge=1)] = 100,
                                fallback: Literal["fab", "hide", "none"] = "fab",
                                normalize_text: bool = True,
                                response_profile: Literal["summary", "full"] = "summary") -> dict[str, Any]:
    """Propose silkscreen ops: raise text to the fab floor, then move fields off pads/silk/edge.

    Summary returns ``operations`` and ``board_texts`` whole (they are what you apply and
    resolve) and previews eight ``moves`` / ``unresolved`` rows; full returns every list.
    Read-only.  ``normalize_text`` (default) raises every visible silk text below Board Setup
    ``min_text_height`` / ``min_text_thickness`` to those floors -- footprint fields through
    ``move_footprint_field`` (``text_height_mm``/``text_thickness_mm``), board-level ``gr_text``
    through ``update_board_text`` -- because text under the fabricator's floor is a manufacturing
    finding (DRC ``text_height``/``text_thickness``), not a cosmetic one.  Fields are then placed
    at that size: positions around the courtyard (above/below/left/right, horizontal then
    vertical); if none is free, ``fallback`` moves the field to Fab, hides it, or leaves it in
    ``unresolved``.  Board texts are resized but never moved; their remaining conflicts are listed
    in ``board_texts``.  Counts (including ``text_below_floor``) are estimates; DRC after
    ``apply_pcb_workspace_patch`` is the verdict.
    """
    try:
        plan = plan_silkscreen_cleanup(resolve_board_path(board_path), clearance_mm, max_moves, fallback,
                                      normalize_text)
        if response_profile == "summary":
            for key in ("moves", "unresolved"):
                if key in plan:
                    rows = plan[key]
                    plan[key] = rows[:8]
                    plan[f"{key}_count"] = len(rows)
                    plan[f"{key}_truncated"] = len(rows) > 8
        return plan
    except Exception as exc:
        return error_response(exc)


__all__ = ["SilkScene", "justified_box", "text_floors", "plan_silkscreen_cleanup", "plan_pcb_silkscreen_cleanup"]
