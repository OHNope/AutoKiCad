"""Small structural gates shared by PCB routing transactions."""

from __future__ import annotations

from typing import Any

from ..core.geometry import box_contains, pad_contains_point, pad_world_bbox, xy
from .pcb_layer_roles import occupied_copper_layers


def find_via_in_pad_violations(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Return via/pad copper overlaps, including same-net overlaps.

    Use exact standard pad shapes, retaining the conservative bound for incomplete outlines.
    A blind or buried via occupies every copper layer between its ends.
    """
    copper = [str(layer) for layer in (graph.get("board", {}).get("copper_layers") or [])]
    pads = (graph.get("objects") or {}).get("pads") or []
    vias = (graph.get("objects") or {}).get("vias") or []
    pad_bounds = [(pad, pad_world_bbox(pad), occupied_copper_layers(pad, copper))
                  for pad in pads if pad.get("position")]
    violations: list[dict[str, Any]] = []
    for via in vias:
        vx, vy = xy(via.get("position") or {"x_mm": 0.0, "y_mm": 0.0})
        radius = float(via.get("size_mm", 0.0) or 0.0) / 2.0
        via_layers = occupied_copper_layers(via, copper)
        for pad, bounds, layers in pad_bounds:
            shared = via_layers & layers
            tolerance = radius + 1e-6
            if not shared or not box_contains(bounds, (vx, vy), tolerance):
                continue
            exact = (pad.get("shape") in {"rect", "roundrect", "circle", "oval"}
                     and not pad.get("chamfer_corners") and pad.get("pad_type") != "np_thru_hole")
            if exact and not pad_contains_point(pad, (vx, vy), tolerance):
                continue
            violations.append({
                "via_id": via.get("object_id"), "pad_id": pad.get("object_id"),
                "via_net": via.get("net"), "pad_net": pad.get("net"),
                "via_position": {"x_mm": vx, "y_mm": vy},
                "pad_position": pad["position"],
                "pad_alias": f"{pad.get('reference', '?')}.{pad.get('number', '?')}",
                "layers": sorted(shared),
            })
    return violations


def assert_no_new_via_in_pad(before: dict[str, Any], after: dict[str, Any]) -> None:
    """Refuse a write that puts a via into a pad; overlaps ``before`` already has are the design's."""
    known = {(item["via_id"], item["pad_id"]) for item in find_via_in_pad_violations(before)}
    violations = [item for item in find_via_in_pad_violations(after)
                  if (item["via_id"], item["pad_id"]) not in known]
    if violations:
        first = violations[0]
        raise ValueError(
            "via_in_pad_forbidden: "
            f"via={first['via_id']} pad={first['pad_alias']}({first['pad_id']}) "
            f"layers={','.join(first['layers'])} position={first['via_position']} "
            f"pad_position={first['pad_position']} count={len(violations)}"
        )
