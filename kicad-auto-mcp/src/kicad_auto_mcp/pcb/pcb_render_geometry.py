"""Project board graph objects into the renderer's region-label geometry."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.geometry import arc_bbox, arc_through
from .pcb_board import read_pcb_graph


def extract_render_geometry(board: Path, region: list[float]) -> dict[str, Any]:
    graph = read_pcb_graph(board)
    objects = graph["objects"]
    copper = graph["board"]["copper_layers"]
    x0, y0, x1, y1 = map(float, region)
    extents: list[tuple[float, float, float, float]] = []

    def contains_position(x: float, y: float) -> bool:
        return x0 <= x <= x1 and y0 <= y <= y1

    def intersects(box: tuple[float, float, float, float]) -> bool:
        return not (box[2] < x0 or box[0] > x1 or box[3] < y0 or box[1] > y1)

    footprints, pads, tracks = [], [], []
    for fp in objects["footprints"]:
        pos = fp["position"]
        x, y = pos["x_mm"], pos["y_mm"]
        bbox = fp.get("bbox")
        box = ((bbox["min_x_mm"], bbox["min_y_mm"], bbox["max_x_mm"], bbox["max_y_mm"])
               if bbox else (x, y, x, y))
        extents.append(box)
        if intersects(box):
            footprints.append({"ref": fp["reference"], "x": x, "y": y,
                               "side": "back" if fp["layer"].startswith("B.") else "front"})
    for pad in objects["pads"]:
        x, y = pad["position"]["x_mm"], pad["position"]["y_mm"]
        w, h = pad["size"]["x_mm"], pad["size"]["y_mm"]
        radius = max(w, h) / 2
        extents.append((x-radius, y-radius, x+radius, y+radius))
        if not contains_position(x, y):
            continue
        layers = copper if "*.Cu" in pad["layers"] else [layer for layer in pad["layers"] if layer.endswith(".Cu")]
        shape = pad["shape"] if pad["shape"] in {"circle", "oval", "rect", "roundrect"} else "rect"
        pads.append({"alias": f'{pad["reference"]}.{pad["number"]}', "x": x, "y": y,
                     "net": pad["net_name"], "size": [w, h], "shape": shape,
                     "rotation_deg": pad["rotation_deg"],
                     "corner_radius": min(w, h) * pad.get("roundrect_rratio", 0),
                     "clearance": pad.get("local_clearance_mm", 0.0), "layers": layers})
    for item in objects["tracks"] + objects["arcs"] + objects["vias"]:
        via = "position" in item
        start = item["position"] if via else item["start"]
        end = item["position"] if via else item["end"]
        s = (start["x_mm"], start["y_mm"]); e = (end["x_mm"], end["y_mm"])
        box = (min(s[0], e[0]), min(s[1], e[1]), max(s[0], e[0]), max(s[1], e[1]))
        if item.get("mid"):
            mid = (item["mid"]["x_mm"], item["mid"]["y_mm"])
            arc = arc_through(s, mid, e)
            if arc is not None:
                box = arc_bbox(arc)
        width = item["size_mm"] if via else item["width_mm"]
        radius = width / 2
        box = (box[0] - radius, box[1] - radius, box[2] + radius, box[3] + radius)
        extents.append(box)
        if not intersects(box):
            continue
        layers = item.get("layers", []) if via else [item["layer"]]
        if via and len(layers) == 2 and all(layer in copper for layer in layers):
            a, b = sorted((copper.index(layers[0]), copper.index(layers[1])))
            layers = copper[a:b+1]
        row = {"start": s, "end": e, "layer": layers[0] if layers else "",
               "layers": layers, "net": item["net_name"],
               "width": width, "via": via}
        if item.get("mid"):
            row["mid"] = (item["mid"]["x_mm"], item["mid"]["y_mm"])
        tracks.append(row)
    bbox = ([min(box[0] for box in extents), min(box[1] for box in extents),
             max(box[2] for box in extents), max(box[3] for box in extents)] if extents else None)
    return {"board_bbox_mm": bbox, "footprints": footprints, "pads": pads, "tracks": tracks}
