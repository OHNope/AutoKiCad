"""Small entry point executed by KiCad's bundled Python interpreter.

Fills every copper zone with KiCad's native ZONE_FILLER, saves the board, and
reports a per-zone state hash.

KiCad's ZONE_FILLER is all-or-nothing: it re-zones the whole board, so a fill
cannot be scoped to a subset of layers without clearing the untouched zones.
The per-zone ``filled_polygon_sha256`` is therefore the audit mechanism for the
"refill touched layers; prove the untouched layer unchanged" rule: after any
fill, every zone on the board carries a hash over its filled polygon outlines
(plus net/layer/uuid), so the caller compares the untouched layer's hashes
against the previous fill and proves it serialized identically — no separate
per-layer refill or its DRC is needed.
"""

from __future__ import annotations

import hashlib
import json
import sys

import pcbnew


def _zone_state(board: "pcbnew.BOARD", zone: "pcbnew.ZONE") -> dict:
    layer_id = zone.GetLayer()
    layer_name = board.GetLayerName(layer_id)
    base = {
        "uuid": str(zone.GetUuid() if hasattr(zone, "GetUuid") else ""),
        "net_name": zone.GetNetname(),
        "layer": layer_name,
        "filled": bool(zone.IsFilled()),
    }
    if not zone.IsFilled():
        base["filled_polygon_count"] = 0
        base["filled_polygon_sha256"] = None
        return base
    polys = zone.GetFilledPolysList(layer_id)
    # Iterate every vertex of the whole poly set (outer contours *and* holes /
    # clearance notches), because a foreign copper cutout changes the vertex set
    # even when the outer outline count does not. VertexCount()/CVertex(i) walk
    # the global list; Outline(i).PointCount() alone would miss the detail.
    points: list[tuple[float, float]] = []
    for vertex_index in range(polys.VertexCount()):
        p = polys.CVertex(vertex_index)
        points.append((round(p.x / 1_000_000.0, 6), round(p.y / 1_000_000.0, 6)))
    # Sort so a stable polygon emitted in a different vertex order still hashes
    # identically; the point set is what the fill state is.
    points.sort()
    digest = hashlib.sha256(json.dumps({
        "net": base["net_name"], "layer": layer_name, "uuid": base["uuid"],
        "points": points,
    }, sort_keys=True).encode("utf-8")).hexdigest()
    base["filled_polygon_count"] = polys.VertexCount()
    base["filled_polygon_sha256"] = f"sha256:{digest}"
    return base


def main() -> None:
    path = sys.argv[1]
    board = pcbnew.LoadBoard(path)
    zones = board.Zones()
    if len(zones) == 0:
        raise ValueError("board has no zones to fill")

    # ZONE_FILLER skips zones that already carry filled polygons (their
    # NeedRefill() flag is clear on load), so a refill after a copper change
    # would silently keep the stale fill. UnFill every zone first so the fill
    # recomputes against the current board.
    for zone in zones:
        zone.UnFill()
    pcbnew.ZONE_FILLER(board).Fill(zones)
    pcbnew.SaveBoard(path, board)

    filled = sum(1 for zone in zones if zone.IsFilled())
    polygons = sum(zone.GetFilledPolysList(zone.GetFirstLayer()).VertexCount()
                   for zone in zones if zone.IsFilled())
    print(json.dumps({
        "zone_count": len(zones),
        "filled_zone_count": filled,
        "filled_polygon_count": polygons,
        "zones": [_zone_state(board, zone) for zone in zones],
    }, sort_keys=True))


if __name__ == "__main__":
    main()
