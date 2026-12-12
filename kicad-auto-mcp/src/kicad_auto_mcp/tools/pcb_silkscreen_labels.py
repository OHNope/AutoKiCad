"""Read-only planner for new silkscreen labels: connector pin names, connector titles, free text.

A pin label is bound to the net of its pad, never to a pin number the caller typed, so it cannot
name the wrong pin.  Exposed pads, other parts' bodies, the board edge and the labels already
planned are hard obstacles, and a pin label must be nearer to its own pad than to any other pad of
the connector.  Existing silk is only a cost: a label crosses it when every clean position is
farther away than the crossing is worth.  Text extents are the stroke-font estimate of
``pcb_silkscreen``; DRC after ``apply_pcb_workspace_patch`` is the verdict.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Annotated, Any, Iterator

from pydantic import Field

from ..core.geometry import box_edges, point_in_polygon, segment_box_distance, segment_distance
from ..pcb.pcb_contracts import SilkscreenConnectorLabels, SilkscreenTextBlock
from ..runtime.server_core import error_response, mcp, resolve_board_path
from .pcb_silkscreen import SilkScene, justified_box, text_floors

SCHEMA_VERSION = "pcb_silkscreen_labels_plan.v1"
Box = tuple[float, float, float, float]
Point = tuple[float, float]

_DIRECTIONS = {"below": (0, 1), "above": (0, -1), "right": (1, 0), "left": (-1, 0)}
#: Distance in mm a label moves away rather than accept the overlap.
_TEXT_COST, _LINE_COST, _OWN_BODY_COST = 3.0, 2.0, 1.0
#: Narrower glyphs fit a fine pin pitch; vertical text reads worse than either.
_WIDTH_RATIOS = {1.0: 0.0, 0.85: 0.2, 0.7: 0.4}
_VERTICAL_COST = 0.6
#: What one aligned row may cost over each pin taking its own best position.
_ALIGNMENT_WORTH = 2.5
_MAX_PIN_GAP_MM = 4.0
_TEXT_GRID_MM = 1.0
_ENOUGH_ROOM_MM = 2.0


def _box_gap(a: Box, b: Box) -> float:
    return math.hypot(max(a[0] - b[2], b[0] - a[2], 0.0), max(a[1] - b[3], b[1] - a[3], 0.0))


def _near(a: Box, b: Box, distance: float) -> bool:
    return (a[0] - b[2] <= distance and b[0] - a[2] <= distance and
            a[1] - b[3] <= distance and b[1] - a[3] <= distance)


def _segment_bbox(start: Point, end: Point, margin: float) -> Box:
    return (min(start[0], end[0]) - margin, min(start[1], end[1]) - margin,
            max(start[0], end[0]) + margin, max(start[1], end[1]) + margin)


def _union(boxes: list[Box]) -> Box:
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _bbox(envelope: dict[str, Any] | None) -> Box | None:
    box = (envelope or {}).get("bbox")
    return (box["min_x_mm"], box["min_y_mm"], box["max_x_mm"], box["max_y_mm"]) if box else None


class _Placer:
    def __init__(self, board: Path, clearance: float) -> None:
        self.scene = SilkScene(board, clearance)
        self.clearance = clearance
        self.floors = text_floors(board)
        self.footprints = {fp["reference"]: fp for fp in self.scene.graph["objects"]["footprints"]}
        self.placed: list[tuple[str, Box]] = []
        objects, outline = self.scene.graph["objects"], self.scene.outline
        self.pads = {side: [box for _, sides, box in self.scene.pads if side in sides] for side in "FB"}
        self.bodies = {side: [(fp["reference"], box) for fp in objects["footprints"] if fp["layer"][0] == side
                              and (box := _bbox(fp["envelopes"].get("assembly_body")))] for side in "FB"}
        self.texts = {side: [item["box"] for item in [*self.scene.fields, *self.scene.board_texts]
                             if self.scene.on_silk(item) and item["layer"][0] == side] for side in "FB"}
        self.lines = {side: [(_segment_bbox(start, end, width / 2), start, end, width / 2)
                             for _, layer, (start, end, width) in self.scene.silk if layer[0] == side]
                      for side in "FB"}
        self.edges = [(_segment_bbox(outline[i - 1], outline[i], 0.0), outline[i - 1], outline[i])
                      for i in range(len(outline))]
        self.operations: list[dict[str, Any]] = []

    def font(self, height: float | None = None) -> tuple[float, float]:
        height = max(height or 1.0, self.floors["min_text_height"] or 0.0)
        return height, max(round(height * 0.15, 3), self.floors["min_text_thickness"] or 0.0)

    def box(self, text: str, centre: tuple[float, float], angle: float, height: float, width: float,
            thickness: float) -> Box:
        return justified_box(centre, angle, text, (height, width), thickness, set())

    def blocked(self, box: Box, side: str, owner: str | None) -> bool:
        c = self.clearance
        if any(_near(box, pad, c) for pad in self.pads[side]):
            return True
        if any(placed == side and _near(box, other, c) for placed, other in self.placed):
            return True
        if any(reference != owner and _near(box, body, 0.0) for reference, body in self.bodies[side]):
            return True
        return len(self.scene.outline) >= 3 and (
            not point_in_polygon((box[0], box[1]), self.scene.outline, include_boundary=False) or
            any(_near(box, edge_box, c) and segment_box_distance(start, end, box) < c
                for edge_box, start, end in self.edges))

    def crossings(self, box: Box, side: str) -> dict[str, int]:
        c = self.clearance
        return {"texts": sum(1 for text in self.texts[side] if _near(box, text, c)),
                "lines": sum(1 for line_box, start, end, half in self.lines[side]
                             if _near(box, line_box, c) and
                             segment_box_distance(start, end, box) < c + half)}

    def cost(self, box: Box, side: str, owner_body: Box | None) -> float:
        hit = self.crossings(box, side)
        covered = owner_body is not None and _box_gap(box, owner_body) <= 0.0
        return hit["texts"] * _TEXT_COST + hit["lines"] * _LINE_COST + covered * _OWN_BODY_COST

    def add(self, text: str, centre: tuple[float, float], angle: float, height: float, width: float,
            thickness: float, side: str) -> dict[str, Any]:
        box = self.box(text, centre, angle, height, width, thickness)
        hit = self.crossings(box, side)
        self.placed.append((side, box))
        position = [round(centre[0], 3), round(centre[1], 3)]
        self.operations.append({"op": "add_board_text", "arguments": {
            "text": text, "position": position, "layer": f"{side}.SilkS", "rotation_deg": angle,
            "text_height_mm": round(height, 3), "text_width_mm": round(width, 3),
            "text_thickness_mm": round(thickness, 3)}})
        return {"position": position, "crosses_silk": bool(hit["texts"] or hit["lines"])}

    # --- pin labels -----------------------------------------------------------------------------

    def pin_candidates(self, pin: dict[str, Any], pads: list[Box], side: str, body: Box | None,
                       ) -> Iterator[tuple[tuple[Any, ...], float, tuple[Any, ...]]]:
        """``(style, cost, placement)`` of one pin; pins sharing a style form an aligned row."""
        height, thickness = self.font()
        pad = pin["box"]
        row = _union(pads)
        lean = (((body[0] + body[2] - row[0] - row[2]) / 2, (body[1] + body[3] - row[1] - row[3]) / 2)
                if body else (0.0, 0.0))
        for name, (dx, dy) in _DIRECTIONS.items():
            # A side-entry connector's housing lies on one side of its pins and hides what is
            # printed there once it is fitted.
            under_housing = dx * lean[0] + dy * lean[1] > 1.0
            for angle in (0.0, 90.0):
                for ratio, narrow in _WIDTH_RATIOS.items():
                    width = height * ratio
                    size = self.box(pin["label"], (0.0, 0.0), angle, height, width, thickness)
                    for step in range(int(_MAX_PIN_GAP_MM / 0.1)):
                        gap = self.clearance + 0.1 * step
                        centre = (pin["centre"][0] + dx * ((pad[2] - pad[0]) / 2 + gap + size[2]),
                                  pin["centre"][1] + dy * ((pad[3] - pad[1]) / 2 + gap + size[3]))
                        box = self.box(pin["label"], centre, angle, height, width, thickness)
                        own = _box_gap(box, pad)
                        if any(_box_gap(box, other) <= own for other in pads if other != pad):
                            continue
                        if under_housing and _box_gap(box, body) <= 0.0:
                            continue
                        if self.blocked(box, side, pin["reference"]):
                            continue
                        yield ((name, angle, ratio, step),
                               gap + narrow + (_VERTICAL_COST if angle else 0.0) + self.cost(box, side, body),
                               (centre, angle, height, width, thickness, box))

    def connector(self, spec: SilkscreenConnectorLabels) -> dict[str, Any]:
        footprint = self.footprints.get(spec.reference)
        if footprint is None:
            raise ValueError(f"no footprint {spec.reference} on the board")
        side = footprint["layer"][0]
        body = _bbox(footprint["envelopes"].get("assembly_body"))
        pads, pins = [], []
        for pad in self.scene.graph["objects"]["pads"]:
            if pad["footprint_id"] != footprint["object_id"]:
                continue
            centre = (pad["position"]["x_mm"], pad["position"]["y_mm"])
            angle = math.radians(float(pad.get("rotation_deg") or 0.0))
            sx, sy = pad["size"]["x_mm"] / 2, pad["size"]["y_mm"] / 2
            hx = abs(sx * math.cos(angle)) + abs(sy * math.sin(angle))
            hy = abs(sx * math.sin(angle)) + abs(sy * math.cos(angle))
            box = (centre[0] - hx, centre[1] - hy, centre[0] + hx, centre[1] + hy)
            pads.append(box)
            net = str(pad.get("net_name") or "")
            if net and pad["number"]:
                pins.append({"reference": spec.reference, "pad": pad["number"], "net": net, "centre": centre,
                             "box": box, "label": spec.net_labels.get(net) or net.rsplit("/", 1)[-1]})
        unknown = sorted(set(spec.net_labels) - {pin["net"] for pin in pins})
        if unknown:
            raise ValueError(f"{spec.reference} has no pad on net {unknown}; its nets are "
                             f"{sorted({pin['net'] for pin in pins})}")
        options = [{style: (cost, placement) for style, cost, placement in
                    self.pin_candidates(pin, pads, side, body)} for pin in pins]
        # One aligned row for the whole connector, when some style is free at every pin, the labels
        # do not touch each other and the row crosses little; otherwise every pin takes its own
        # best position.
        shared = set.intersection(*(set(option) for option in options)) if options else set()
        rows = sorted(shared, key=lambda style: (sum(option[style][0] for option in options), style))
        row = next((style for style in rows if not any(
            _box_gap(a[style][1][5], b[style][1][5]) < self.clearance
            for index, a in enumerate(options) for b in options[:index])), None)
        if row and (sum(option[row][0] for option in options) >
                    sum(min(cost for cost, _ in option.values()) for option in options) + _ALIGNMENT_WORTH):
            row = None
        labels, unresolved = [], []
        for pin, option in zip(pins, options):
            facts = {"pad": pin["pad"], "net": pin["net"], "label": pin["label"]}
            styles = [row] if row else sorted(option, key=lambda style: (option[style][0], style))
            placement = next((option[style][1] for style in styles if not any(
                placed == side and _box_gap(option[style][1][5], other) < self.clearance
                for placed, other in self.placed)), None)
            if placement is None:
                unresolved.append({**facts, "cause": "no_free_position"})
                continue
            labels.append({**facts, **self.add(pin["label"], *placement[:5], side)})
        result = {"reference": spec.reference, "aligned": row is not None, "pins": labels}
        if spec.title:
            anchor = _bbox(footprint["envelopes"].get("courtyard")) or _union(pads)
            title = self.title(spec.title, spec.reference, anchor, side)
            if title is None:
                unresolved.append({"title": spec.title, "cause": "no_free_position"})
            else:
                result["title"] = {"text": spec.title, **title}
        return {**result, **({"unresolved": unresolved} if unresolved else {})}

    def title(self, text: str, reference: str, anchor: Box, side: str) -> dict[str, Any] | None:
        height, thickness = self.font()
        half = self.box(text, (0.0, 0.0), 0.0, height, height, thickness)
        cx, cy = (anchor[0] + anchor[2]) / 2, (anchor[1] + anchor[3]) / 2
        best: tuple[float, tuple[float, float]] | None = None
        for dx, dy in _DIRECTIONS.values():
            reach = ((anchor[3] - anchor[1]) if dx else (anchor[2] - anchor[0])) / 2
            for gap_step in range(10):
                gap = self.clearance + 0.3 * gap_step
                for slide_step in range(-int(reach / 0.5), int(reach / 0.5) + 1):
                    slide = 0.5 * slide_step
                    centre = ((cx + dx * ((anchor[2] - anchor[0]) / 2 + gap + half[2]), cy + slide) if dx else
                              (cx + slide, cy + dy * ((anchor[3] - anchor[1]) / 2 + gap + half[3])))
                    box = self.box(text, centre, 0.0, height, height, thickness)
                    if self.blocked(box, side, reference):
                        continue
                    cost = gap + 0.2 * abs(slide) + self.cost(box, side, None)
                    if best is None or cost < best[0]:
                        best = (cost, centre)
        return self.add(text, best[1], 0.0, height, height, thickness, side) if best else None

    # --- free text ------------------------------------------------------------------------------

    def text_block(self, spec: SilkscreenTextBlock) -> dict[str, Any] | None:
        """The roomiest spot of the front side; room beyond ``_ENOUGH_ROOM_MM`` is not worth more."""
        height, thickness = self.font(spec.text_height_mm)
        outline = self.scene.outline
        if len(outline) < 3:
            raise ValueError("the board has no closed outline to place free text in")
        half = self.box(spec.text, (0.0, 0.0), 0.0, height, height, thickness)
        parts = [box for fp in self.scene.graph["objects"]["footprints"] if fp["layer"].startswith("F.")
                 if (box := _bbox(fp["envelopes"].get("courtyard")))]
        parts += [*self.pads["F"], *self.texts["F"], *(box for side, box in self.placed if side == "F")]
        vias = [(via["position"]["x_mm"], via["position"]["y_mm"], via["size_mm"] / 2)
                for via in self.scene.graph["objects"]["vias"]]
        best: tuple[tuple[float, float, float, float], tuple[float, float]] | None = None
        xs, ys = [p[0] for p in outline], [p[1] for p in outline]
        for row in range(int((max(ys) - min(ys)) / _TEXT_GRID_MM) + 1):
            for column in range(int((max(xs) - min(xs)) / _TEXT_GRID_MM) + 1):
                centre = (min(xs) + column * _TEXT_GRID_MM, min(ys) + row * _TEXT_GRID_MM)
                box = (centre[0] + half[0], centre[1] + half[1], centre[0] + half[2], centre[1] + half[3])
                if not point_in_polygon((box[0], box[1]), outline, include_boundary=False):
                    continue
                room = min((_box_gap(box, part) for part in parts), default=_ENOUGH_ROOM_MM)
                if room < self.clearance:
                    continue
                room = min(room, min(min(segment_distance(start, end, *edge) for edge in box_edges(box))
                                     for _, start, end in self.edges))
                if room < self.clearance or self.crossings(box, "F")["lines"]:
                    continue
                covered = sum(1 for x, y, r in vias if _box_gap(box, (x - r, y - r, x + r, y + r)) <= 0.0)
                key = (-min(room, _ENOUGH_ROOM_MM), covered, centre[1], centre[0])
                if best is None or key < best[0]:
                    best = (key, centre)
        return self.add(spec.text, best[1], 0.0, height, height, thickness, "F") if best else None


def plan_silkscreen_labels(board: Path, connectors: list[SilkscreenConnectorLabels],
                           texts: list[SilkscreenTextBlock], clearance_mm: float = 0.1) -> dict[str, Any]:
    if not connectors and not texts:
        raise ValueError("give at least one connector or text")
    placer = _Placer(board, float(clearance_mm))
    connector_rows = [placer.connector(spec) for spec in connectors]
    text_rows = [{"text": spec.text, **(placer.text_block(spec) or {"unresolved": "no_free_position"})}
                 for spec in texts]
    return {"success": True, "schema_version": SCHEMA_VERSION, "board_path": str(board),
            "connectors": connector_rows, "texts": text_rows, "operations": placer.operations,
            "apply_with": "apply_pcb_workspace_patch",
            "verdict": "estimate from stroke-font boxes; run DRC after apply"}


@mcp.tool()
def plan_pcb_silkscreen_labels(board_path: str, connectors: list[SilkscreenConnectorLabels] | None = None,
                               texts: list[SilkscreenTextBlock] | None = None,
                               clearance_mm: Annotated[float, Field(ge=0)] = 0.1) -> dict[str, Any]:
    """Place new silkscreen labels: connector pin names, connector titles and free text.

    Read-only; apply ``operations`` unchanged with ``apply_pcb_workspace_patch``, then read DRC.
    Pin names come from each pad's net.  Pads, other parts' bodies and the board edge are never
    covered; existing silk is avoided when possible (``crosses_silk``).  A label with no legal
    position is listed as ``unresolved``.  Labels are added, so run it once per board.
    """
    try:
        return plan_silkscreen_labels(resolve_board_path(board_path), connectors or [], texts or [],
                                      clearance_mm)
    except Exception as exc:
        return error_response(exc)


__all__ = ["plan_pcb_silkscreen_labels", "plan_silkscreen_labels"]
