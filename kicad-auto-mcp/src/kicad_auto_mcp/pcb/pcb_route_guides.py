"""Routing cost terms built from the request: soft corridors (``cost.guides``) and plane damage
(``cost.planes``), in the engine's versioned request shapes.

Corridors are built per net, never per connection (the detailed route may join pads differently
from the global plan), and differential-pair nets are skipped by default: a pair shares its
cost model and would be pulled apart by two lane corridors.
"""

from __future__ import annotations

from typing import Any

from ..core.geometry import xy
from ..core.hash_utils import canonical_json_sha256
from .pcb_board import sample_arc

GUIDES_SCHEMA = "routing_guides.v1"
PLANES_SCHEMA = "routing_plane_damage.v1"


def _net_codes(graph: dict[str, Any]) -> dict[str, int]:
    return {str(net["name"]): int(net["code"]) for net in graph["objects"]["nets"]
            if int(net.get("code") or 0) > 0}


def guides_request(graph: dict[str, Any], guides: dict[str, Any],
                   pair_nets: set[int]) -> dict[str, Any] | None:
    """``cost.guides`` for the engine, or None when every corridor belongs to a skipped pair net.

    ``guides`` is the ``RouteGuides`` argument as a dict; net names resolve to codes and an
    unknown net is refused.
    """
    codes = _net_codes(graph)
    corridors = []
    for corridor in guides["corridors"]:
        name = corridor["net"]
        if name not in codes:
            raise ValueError(f"guides: net {name!r} is not on the board")
        if codes[name] in pair_nets and not guides["include_pairs"]:
            continue
        row = {"net": codes[name], "polyline_mm": corridor["polyline_mm"],
               "half_width_mm": corridor["half_width_mm"]}
        if corridor.get("layers") is not None:
            row["layers"] = corridor["layers"]
        corridors.append(row)
    if not corridors:
        return None
    return {"schema_version": GUIDES_SCHEMA, "coordinate_system": "board_mm",
            **({"try_waypoints": True} if guides.get("try_waypoints") else {}),
            "outside_factor": guides["outside_factor"],
            "pad_exempt_radius_mm": guides["pad_exempt_radius_mm"], "corridors": corridors}


def corridors_from_global_plan(plan: dict[str, Any], *, half_width_mm: float | None = None,
                               ) -> list[dict[str, Any]]:
    """A global route plan's corridor polylines as ``RouteGuides.corridors``, merged per net.

    The half-width is at least 0.75 of the plan's coarse cell: a coarse corridor is a staircase.
    The corridor applies to every layer (the detailed router picks its own layer).
    """
    cell = float(plan["metrics"]["coarse_grid_mm"])
    half = max(half_width_mm or 0.0, 0.75 * cell)
    out = []
    for net in plan["nets"]:
        for connection in net.get("connections", []):
            for run in connection.get("corridors", []):
                if len(run["points"]) >= 2:
                    out.append({"net": net["net_name"], "polyline_mm": run["points"],
                                "half_width_mm": half})
    return out


def routing_pad_layout(objects: dict[str, Any]) -> list[str]:
    """Compare placed pads across router outputs, retaining repeated or anonymous pads."""
    keys = ("kicad_uuid", "reference", "number", "net_name", "position", "rotation_deg",
            "size", "layers", "shape")
    return sorted(canonical_json_sha256({k: pad[k] for k in keys}) for pad in objects["pads"])


def corridors_from_reference(target: dict[str, Any], reference: dict[str, Any],
                             nets: set[str], layers: list[str] | None,
                             half_width_mm: float) -> list[dict[str, Any]]:
    """Use reference copper only as layer-specific soft costs in the target's coordinates."""
    if half_width_mm <= 0:
        raise ValueError("corridor half-width must be positive")
    if routing_pad_layout(target) != routing_pad_layout(reference):
        raise ValueError("reference pad identities, nets or placement differ from the target")
    corridors = []
    for track in reference["tracks"] + reference["arcs"]:
        if track["net_name"] not in nets or (layers and track["layer"] not in layers):
            continue
        points = sample_arc(track)[0] if "mid" in track else [track["start"], track["end"]]
        corridors.append({"net": track["net_name"], "layers": [track["layer"]],
                          "half_width_mm": half_width_mm, "polyline_mm": [list(xy(p)) for p in points]})
    if not corridors:
        raise ValueError("reference has no signal tracks on the requested nets and layers")
    return corridors


def planes_request(graph: dict[str, Any], planes: dict[str, Any]) -> dict[str, Any]:
    """``cost.planes`` for the engine from the ``PlaneDamage`` argument as a dict."""
    codes = _net_codes(graph)
    if planes["pour_net"] not in codes:
        raise ValueError(f"plane_damage: net {planes['pour_net']!r} is not on the board")
    return {"schema_version": PLANES_SCHEMA, "pour_net": codes[planes["pour_net"]],
            "pour_layers": planes["pour_layers"], "track_factor": planes["track_factor"],
            "antipad_clearance_mm": planes["antipad_clearance_mm"],
            "min_web_mm": planes["min_web_mm"], "via_penalty_mm": planes["via_penalty_mm"]}
