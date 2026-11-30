"""Prepare native zone fills on staged boards and verify the copper KiCad saved."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .fileio import load_project_document
from .kicad_install import KiCadCliError, executable
from .kicad_ipc import refill_zones
from .sexpr_lite import Symbol, child, children, dumps, loads, tag, text


def teardrop_type(zone: list) -> str:
    attr = child(zone, "attr")
    return text(child(attr, "teardrop"), "type") if attr else ""


def _pad_via_teardrops(root: list, enabled: bool | None) -> bool:
    """Apply the bulk switch, retaining each item's shape settings. Return whether any are on."""
    items = [pad for fp in children(root, "footprint") for pad in children(fp, "pad")
             if str(pad[2]) in {"smd", "thru_hole", "connect"}]
    any_enabled = False
    for item in items + children(root, "via"):
        settings = child(item, "teardrops")
        if settings is None:
            if not enabled or not text(item, "net"):
                continue
            # In a partial teardrops block KiCad parses these two flags differently from
            # their defaults on an item without a block. Keep the native item defaults.
            settings = [Symbol("teardrops"), [Symbol("allow_two_segments"), Symbol("yes")],
                        [Symbol("prefer_zone_connections"), Symbol("yes")]]
            item.append(settings)
        flag = child(settings, "enabled")
        if enabled is not None:
            value = [Symbol("enabled"), Symbol("yes" if enabled else "no")]
            if flag is None:
                settings.append(value)
            else:
                flag[:] = value
        any_enabled |= text(settings, "enabled") == "yes"
    return any_enabled


def _track_end_teardrops(board: Path) -> bool:
    project = board.with_suffix(".kicad_pro")
    if not project.is_file():
        return False
    design = load_project_document(project).get("board", {}).get("design_settings", {})
    return any(row.get("td_target_name") == "td_track_end" and row.get("td_enabled")
               for row in design.get("teardrop_parameters", []))


def _prepare_fill(board: Path, teardrops: bool | None) -> tuple[list[str], int, bool]:
    root = loads(board.read_text(encoding="utf-8"))
    enabled = _pad_via_teardrops(root, teardrops)
    general = child(root, "general")
    legacy = text(general, "legacy_teardrops") == "yes"
    regenerate = teardrops is not None or (not legacy and (enabled or _track_end_teardrops(board)))
    if legacy and teardrops is not None:
        child(general, "legacy_teardrops")[1] = Symbol("no")
    ids = []
    drops = []
    for zone in children(root, "zone"):
        if child(zone, "keepout"):
            continue
        if teardrop_type(zone):
            drops.append(zone)
        else:
            ids.append(text(zone, "uuid") or text(zone, "tstamp"))
        zone[:] = [item for item in zone if not (isinstance(item, list) and item and
                    tag(item[0]) in {"filled_polygon", "fill_segments"})]
    if regenerate and drops:
        # Old contours would obstruct the preliminary plane fill at a former track endpoint.
        obsolete = {id(zone) for zone in drops}
        root[:] = [node for node in root if id(node) not in obsolete]
    if not (ids or drops or regenerate):
        raise ValueError("board has no copper zones to fill")
    board.write_text(dumps(root) + "\n", encoding="utf-8")
    return ids, len(drops), regenerate


def zone_fill_receipt(board: Path) -> dict:
    root = loads(board.read_text(encoding="utf-8"))
    nets = {str(node[1]): str(node[2]) for node in children(root, "net") if len(node) > 2}
    zones = []
    for node in children(root, "zone"):
        if child(node, "keepout"):
            continue
        uuid = text(node, "uuid", None) or text(node, "tstamp", "")
        raw_net = str(text(node, "net", ""))
        net = text(node, "net_name", None) or nets.get(raw_net, raw_net)
        primary_layer = text(node, "layer", "")
        grouped: dict[str, list[tuple[float, float]]] = {}
        topology: dict[str, list[str]] = {}
        for polygon in children(node, "filled_polygon"):
            layer = text(polygon, "layer", primary_layer)
            if not layer:
                raise ValueError("filled zone polygon has no layer")
            topology.setdefault(layer, []).append(dumps(polygon))
            pts = child(polygon, "pts")
            if pts:
                grouped.setdefault(layer, []).extend(
                    (round(float(xy[1]), 6), round(float(xy[2]), 6))
                    for xy in children(pts, "xy") if len(xy) >= 3)
        layers = []
        for layer, points in sorted(grouped.items()):
            points.sort()
            data = {"net": net, "layer": layer, "uuid": uuid, "points": points,
                    "polygons": sorted(topology[layer])}
            digest = "sha256:" + hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            layers.append({"layer": layer, "filled_polygon_count": len(topology[layer]),
                           "filled_polygon_sha256": digest})
        overall = ("sha256:" + hashlib.sha256(json.dumps(layers, sort_keys=True).encode()).hexdigest()
                   if layers else None)
        zones.append({"uuid": uuid, "net_name": net, "layer": primary_layer,
                      **({"teardrop_type": kind} if (kind := teardrop_type(node)) else {}),
                      "filled": bool(layers), "layers": layers,
                      "filled_polygon_count": sum(item["filled_polygon_count"] for item in layers),
                      "filled_polygon_sha256": overall})
    drops = [z for z in zones if z.get("teardrop_type") and z["layer"].endswith(".Cu")]
    return {"zone_count": len(zones), "filled_zone_count": sum(z["filled"] for z in zones),
            "teardrop_count": len(drops), "filled_teardrop_count": sum(z["filled"] for z in drops),
            "filled_polygon_count": sum(z["filled_polygon_count"] for z in zones), "zones": zones}


def fill_pcb_zones(board: Path, *, teardrops: bool | None = None) -> dict:
    """Fill a staged board and rebind authored zones by UUID. Derived zones have live IDs
    in KiCad but can be saved without UUIDs. Verify their count across the save instead."""
    try:
        ids, previous_drops, regenerate = _prepare_fill(board, teardrops)
        result = refill_zones(board.resolve(), ids, regenerate_teardrops=regenerate,
                              existing_teardrops=previous_drops)
        payload = zone_fill_receipt(board)
        saved = payload["zones"]
        if sorted(z["uuid"] for z in saved if not z.get("teardrop_type")) != sorted(ids):
            raise ValueError("zone identities changed during refill")
        if sum("teardrop_type" in z for z in saved) != result.pop("live_teardrop_count"):
            raise ValueError("teardrop zones changed during save")
    except (ValueError, OSError) as exc:
        raise KiCadCliError("zone_fill", [executable()], 1, "", str(exc)) from exc
    return {"success": True, **result, **payload}
