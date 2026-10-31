"""Compile a semantic ``power_tree.v1`` into a bounded PCB implementation plan.

The ordinary router intentionally does not infer power intent.  This module is the
small orchestration layer between the semantic rail description and the existing
track/zone primitives.  It never writes a board; the returned plan is an auditable
candidate for the caller to apply with the normal workspace mutation tools.
"""

from __future__ import annotations

from typing import Any

from ..sch.power_tree import validate_power_tree
from ..core.net_names import is_ground_net_name


SCHEMA_VERSION = "pcb_power_implementation_plan.v1"
#: Supply rails that get a zone by default (grounds always do); other rails route as tracks.
_ZONE_SUPPLY_NAMES = frozenset({"VCC", "VDD", "VBUS"})


def _net_name(value: Any) -> str:
    return str(value or "").strip().lstrip("/")


def _pad_index(graph: dict[str, Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for pad in (graph or {}).get("objects", {}).get("pads", []) or []:
        if not isinstance(pad, dict):
            continue
        reference = str(pad.get("reference") or "")
        number = str(pad.get("number") or pad.get("pin") or "")
        if reference and number:
            result[(reference, number)] = pad
    return result


def _board_bbox(graph: dict[str, Any] | None) -> list[list[float]] | None:
    outline = (graph or {}).get("board", {}).get("outline_bbox")
    if not isinstance(outline, dict):
        return None
    keys = ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm")
    if not all(isinstance(outline.get(key), (int, float)) for key in keys):
        return None
    return [
        [float(outline["min_x_mm"]), float(outline["min_y_mm"])],
        [float(outline["max_x_mm"]), float(outline["min_y_mm"])],
        [float(outline["max_x_mm"]), float(outline["max_y_mm"])],
        [float(outline["min_x_mm"]), float(outline["max_y_mm"])],
    ]


def _implementation_mode(net: str, sink_count: int) -> str:
    if is_ground_net_name(net) or net.upper() in _ZONE_SUPPLY_NAMES:
        return "zone"
    return "mixed" if sink_count > 1 else "track"


def _endpoint(
    entry: dict[str, Any], *, role: str, pads: dict[tuple[str, str], dict[str, Any]],
    net: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    reference = str(entry.get("reference") or "").strip()
    pin = str(entry.get("pin") or entry.get("pin_number") or "").strip()
    pad = pads.get((reference, pin))
    if pad is None:
        return {
            "role": role, "reference": reference, "pin": pin,
            "alias": f"{reference}.{pin}" if reference and pin else None,
            "net": net, "status": "unresolved",
        }, [{
            "code": "power_endpoint_not_found", "blocking": True,
            "endpoint": f"{reference}.{pin}", "role": role, "net": net,
            "suggested_correction": "refresh the PCB graph or correct the rail endpoint pin",
        }]
    actual_net = _net_name(pad.get("net_name"))
    if not actual_net:
        return {
            "role": role, "reference": reference, "pin": pin,
            "alias": f"{reference}.{pin}", "pad_id": pad.get("object_id"),
            "position": pad.get("position"), "layers": pad.get("layers"),
            "net": actual_net, "status": "net_unowned",
        }, [{
            "code": "power_endpoint_net_unowned", "blocking": True,
            "endpoint": f"{reference}.{pin}", "role": role, "declared_net": net,
            "suggested_correction": "assign the pad to the declared power net before routing",
        }]
    if actual_net != net:
        return {
            "role": role, "reference": reference, "pin": pin,
            "alias": f"{reference}.{pin}", "pad_id": pad.get("object_id"),
            "position": pad.get("position"), "layers": pad.get("layers"),
            "net": actual_net, "status": "net_mismatch",
        }, [{
            "code": "power_endpoint_net_mismatch", "blocking": True,
            "endpoint": f"{reference}.{pin}", "role": role,
            "declared_net": net, "actual_net": actual_net,
            "suggested_correction": "correct power_tree endpoint ownership or refresh the PCB graph",
        }]
    return {
        "role": role, "reference": reference, "pin": pin,
        "alias": f"{reference}.{pin}", "pad_id": pad.get("object_id"),
        "position": pad.get("position"), "layers": pad.get("layers"),
        "net": str(pad.get("net_name") or ""), "status": "resolved",
    }, []


def plan_power_implementation(
    power_tree: dict[str, Any], graph: dict[str, Any] | None = None,
    *, board_hash: str | None = None,
) -> dict[str, Any]:
    """Return one physical carrier/path/verification plan for every semantic rail."""
    findings = validate_power_tree(power_tree)
    if findings:
        return {
            "success": False, "schema_version": SCHEMA_VERSION, "status": "blocked",
            "blockers": findings, "rails": [], "forbidden_bridges": [],
            "validation_requirements": ["power_tree_validation"],
        }

    pads = _pad_index(graph)
    resolved_board_hash = board_hash or str((graph or {}).get("source", {}).get("sha256") or "")
    rails: list[dict[str, Any]] = []
    all_blockers: list[dict[str, Any]] = []
    for rail in power_tree.get("rails", []):
        rail_id = str(rail.get("rail_id"))
        net = _net_name(rail.get("net"))
        sinks = rail.get("sink_pins") if isinstance(rail.get("sink_pins"), list) else []
        sources = rail.get("source_pins") if isinstance(rail.get("source_pins"), list) else []
        decoupling = rail.get("decoupling") if isinstance(rail.get("decoupling"), list) else []
        endpoints: list[dict[str, Any]] = []
        blockers: list[dict[str, Any]] = []
        for entry in sources:
            if isinstance(entry, dict):
                endpoint, errors = _endpoint(entry, role="source", pads=pads, net=net)
                endpoints.append(endpoint)
                blockers.extend(errors)
        for entry in sinks:
            if isinstance(entry, dict):
                endpoint, errors = _endpoint(entry, role="sink", pads=pads, net=net)
                endpoints.append(endpoint)
                blockers.extend(errors)
        for entry in decoupling:
            if not isinstance(entry, dict):
                continue
            for role, key in (("decoupling_power", "power_pin"), ("decoupling_ground", "ground_pin")):
                endpoint, errors = _endpoint({
                    "reference": entry.get("reference"), "pin": entry.get(key),
                }, role=role, pads=pads,
                net=net if role == "decoupling_power" else _net_name(power_tree.get("ground_net")))
                endpoints.append(endpoint)
                blockers.extend(errors)
        mode = _implementation_mode(net, len(sinks))
        path_carrier = "zone" if mode == "zone" else "track"
        source_refs = [item for item in endpoints if item["role"] == "source"]
        sink_refs = [item for item in endpoints if item["role"] in {"sink", "decoupling_power"}]
        paths = [{
            "from": source.get("alias"), "to": sink.get("alias"),
            "from_pad_id": source.get("pad_id"), "to_pad_id": sink.get("pad_id"),
            "net": net, "carrier": path_carrier, "status": (
                "ready" if source.get("status") == "resolved" and sink.get("status") == "resolved"
                else "blocked"),
        } for source in source_refs for sink in sink_refs]
        zone = None
        if mode in {"zone", "mixed"}:
            zone = {
                "net": net, "layer": "B.Cu",
                "outline": _board_bbox(graph), "pad_connection": "thermal",
                "fill_required": True, "status": "ready" if _board_bbox(graph) else "geometry_required",
            }
            if zone["status"] != "ready":
                blockers.append({
                    "code": "power_zone_geometry_missing", "blocking": True,
                    "rail_id": rail_id, "net": net,
                    "suggested_correction": "bind a board-scope workspace with Edge.Cuts before creating the zone",
                })
        if not graph:
            blockers.append({
                "code": "power_board_geometry_missing", "blocking": True,
                "rail_id": rail_id,
                "suggested_correction": "supply board_path to resolve pad ownership and physical geometry",
            })
        implementation = {
            "rail_id": rail_id, "net": net, "mode": mode,
            "carrier": {"kind": mode, "track_width_mm": rail.get("track_width_mm"),
                         "clearance_mm": rail.get("clearance_mm"),
                         "layers": rail.get("layers") or ["F.Cu", "B.Cu"]},
            "endpoints": endpoints, "paths": paths, "zone": zone,
            "decoupling": [{"reference": entry.get("reference"),
                             "power_pin": entry.get("power_pin"),
                             "ground_pin": entry.get("ground_pin"),
                             "require_local_pair": True} for entry in decoupling if isinstance(entry, dict)],
            "forbidden_bridges": [bridge for bridge in power_tree.get("forbidden_bridges", [])
                                   if isinstance(bridge, dict) and rail_id in {
                                       bridge.get("from_rail_id"), bridge.get("to_rail_id")}],
            "validation_requirements": [
                "all source/sink/decoupling endpoints resolve to the declared net",
                "no forbidden rail bridge",
                "post-apply DRC and scope-aware connectivity adjudication",
            ],
            "implementation_notes": [
                "apply track paths with the workspace track primitive" if mode != "zone" else
                "connect source/sinks through the declared zone carrier",
                "create and fill the zone only after ordinary signal routing",
            ],
            "status": "blocked" if blockers else "ready", "blockers": blockers,
        }
        rails.append(implementation)
        all_blockers.extend({**item, "rail_id": rail_id} for item in blockers)

    forbidden = [bridge for bridge in power_tree.get("forbidden_bridges", [])
                 if isinstance(bridge, dict)]
    return {
        "success": not all_blockers, "schema_version": SCHEMA_VERSION,
        "status": "ready" if not all_blockers else "blocked",
        "board_hash": resolved_board_hash or None,
        "power_tree_schema": power_tree.get("schema_version"), "ground_net": _net_name(power_tree.get("ground_net")),
        "rails": rails, "forbidden_bridges": forbidden, "blockers": all_blockers,
        "validation_requirements": ["power_tree_validation", "rail_net_ownership", "forbidden_bridge_check",
                                     "post_apply_drc", "scope_aware_connectivity_adjudication"],
    }


__all__ = ["SCHEMA_VERSION", "plan_power_implementation"]
