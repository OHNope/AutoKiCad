"""Small structural gates shared by PCB routing transactions."""

from __future__ import annotations

from typing import Any

from ..core.geometry import box_contains, pad_world_bbox, xy
from .pcb_layer_roles import occupied_copper_layers


def find_via_in_pad_violations(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Return via/pad copper overlaps, including same-net overlaps.

    The pad's copper is its rotation-aware world box -- the same pad geometry the router plans
    against -- and a blind/buried via collides with pads on every layer between its ends.
    """
    copper = [str(layer) for layer in (graph.get("board", {}).get("copper_layers") or [])]
    pads = (graph.get("objects") or {}).get("pads") or []
    vias = (graph.get("objects") or {}).get("vias") or []
    violations: list[dict[str, Any]] = []
    for via in vias:
        vx, vy = xy(via.get("position") or {"x_mm": 0.0, "y_mm": 0.0})
        radius = float(via.get("size_mm", 0.0) or 0.0) / 2.0
        via_layers = occupied_copper_layers(via, copper)
        for pad in pads:
            shared = via_layers & occupied_copper_layers(pad, copper)
            if not shared or not pad.get("position"):
                continue
            if box_contains(pad_world_bbox(pad, radius), (vx, vy), 1e-6):
                violations.append({
                    "via_id": via.get("object_id"), "pad_id": pad.get("object_id"),
                    "via_net": via.get("net"), "pad_net": pad.get("net"),
                    "via_position": {"x_mm": vx, "y_mm": vy},
                    "pad_position": pad["position"],
                    "pad_alias": f"{pad.get('reference', '?')}.{pad.get('number', '?')}",
                    "layers": sorted(shared),
                })
    return violations


def assert_no_via_in_pad(graph: dict[str, Any]) -> None:
    violations = find_via_in_pad_violations(graph)
    if violations:
        first = violations[0]
        raise ValueError(
            "via_in_pad_forbidden: "
            f"via={first['via_id']} pad={first['pad_alias']}({first['pad_id']}) "
            f"layers={','.join(first['layers'])} position={first['via_position']} "
            f"pad_position={first['pad_position']} count={len(violations)}"
        )
