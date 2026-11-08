"""Evidence extracted from KiCad's saved zone-fill polygons."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .sexpr_lite import child, children, dumps, loads, tag, text



def clear_zone_fill(board: Path) -> None:
    """Discard stale derived fills in a caller-owned staged board before native refill."""
    root = loads(board.read_text(encoding="utf-8"))
    zones = [node for node in children(root, "zone") if not child(node, "keepout")]
    if not zones:
        raise ValueError("board has no copper zones to fill")
    for zone in zones:
        zone[:] = [item for item in zone if not (isinstance(item, list) and item and
                    tag(item[0]) in {"filled_polygon", "fill_segments"})]
    board.write_text(dumps(root) + "\n", encoding="utf-8")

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
            layers.append({"layer": layer, "filled_polygon_count": len(points),
                           "filled_polygon_sha256": digest})
        overall = ("sha256:" + hashlib.sha256(json.dumps(layers, sort_keys=True).encode()).hexdigest()
                   if layers else None)
        zones.append({"uuid": uuid, "net_name": net, "layer": primary_layer,
                      "filled": bool(layers), "layers": layers,
                      "filled_polygon_count": sum(item["filled_polygon_count"] for item in layers),
                      "filled_polygon_sha256": overall})
    if not zones:
        raise ValueError("board has no copper zones to fill")
    return {"zone_count": len(zones), "filled_zone_count": sum(z["filled"] for z in zones),
            "filled_polygon_count": sum(z["filled_polygon_count"] for z in zones), "zones": zones}
