#!/usr/bin/env python3
"""Extract board items inside a region for the region-render tool.

Runs under the KiCad-bundled python (the one with ``pcbnew``), NOT the server's
interpreter::

    <kicad-python> pcb_render_extract.py BOARD.kicad_pcb x0 y0 x1 y1

Emits one JSON object to stdout: the board content bounding box plus every
footprint, pad and track whose bounding box intersects the region, in board
millimetres and with model-facing names (footprint reference, pad alias
``ref.number``, net name).  The server turns this dump into SVG text labels so
the rendered image is self-describing.  Raw object ids / KiCad uuids are never
emitted -- this is the model-facing surface.

Each pad also carries its drawn geometry -- ``size`` (w, h), ``shape``,
``rotation_deg`` (the pad's WORLD orientation, which is what a renderer needs;
the footprint's own rotation does not turn the pad shape) and its effective
``clearance`` -- so the renderer can letter the label inside the pad and trace
the pad's clearance ring the way the PCB editor does.  The component boundary
is NOT emitted here: it is the courtyard, plotted by kicad-cli from the real
F.CrtYd/B.CrtYd polygons, because a footprint's bounding box is not its
envelope (a T-shaped courtyard's bbox claims area that is actually free).

Every pad, track and via carries the copper ``layers`` it occupies, so the renderer letters
only what lies on a rendered layer; a via is a track with ``via: true`` and its diameter as
``width``, and an arc carries its ``mid`` point.

The region ``x0 y0 x1 y1`` is a board-millimetre axis-aligned box.  A tiny
``wxApp`` assert may print to stderr on first load; it is harmless and stdout
remains valid JSON.
"""

from __future__ import annotations

import json
import sys

import pcbnew

_MM = 1_000_000

#: Pad shapes the renderer knows how to trace.  Anything else (trapezoid,
#: chamfered, custom) degrades to ``rect``, which the renderer offsets with a
#: clearance-radius corner -- close enough to read, and never a wrong claim
#: about a shape we did not model.
_PAD_SHAPES = {
    getattr(pcbnew, "PAD_SHAPE_CIRCLE", -1): "circle",
    getattr(pcbnew, "PAD_SHAPE_OVAL", -2): "oval",
    getattr(pcbnew, "PAD_SHAPE_RECTANGLE", -3): "rect",
    getattr(pcbnew, "PAD_SHAPE_ROUNDRECT", -4): "roundrect",
}


def _corner_radius(pad) -> float:
    """The pad's corner radius in mm (0 for a shape that has none)."""
    try:
        return pad.GetRoundRectCornerRadius() / _MM
    except Exception:
        return 0.0


def _v(point) -> tuple[float, float]:
    return (point.x / _MM, point.y / _MM)


def _copper_layers(board, item) -> list[str]:
    """The copper layer names ``item`` occupies, in stack order."""
    return [board.GetLayerName(layer) for layer in item.GetLayerSet().Seq()
            if board.GetLayerName(layer).endswith(".Cu")]


def main() -> int:
    if len(sys.argv) != 6:
        print("usage: pcb_render_extract.py BOARD.kicad_pcb x0 y0 x1 y1", file=sys.stderr)
        return 2
    board_path, x0, y0, x1, y1 = sys.argv[1], *[float(v) for v in sys.argv[2:6]]
    region = pcbnew.BOX2I(
        pcbnew.VECTOR2I(int(x0 * _MM), int(y0 * _MM)),
        pcbnew.VECTOR2I(int((x1 - x0) * _MM), int((y1 - y0) * _MM)))

    def inside(x: float, y: float) -> bool:
        return x0 <= x <= x1 and y0 <= y <= y1

    def box_intersects(box) -> bool:
        p, s = box.GetPosition(), box.GetSize()
        return not (p.x + s.x < region.GetPosition().x or
                    p.y + s.y < region.GetPosition().y or
                    p.x > region.GetPosition().x + region.GetSize().x or
                    p.y > region.GetPosition().y + region.GetSize().y)

    board = pcbnew.LoadBoard(board_path)

    # Board content bbox = union of footprint bboxes (copper + courtyard) and
    # track/via bboxes.  Only used to warn when a requested region misses the
    # board; a superset of the plotted copper is fine.
    mins: list[float] = [float("inf"), float("inf")]
    maxs: list[float] = [float("-inf"), float("-inf")]

    def grow(box) -> None:
        p, s = box.GetPosition(), box.GetSize()
        lo = (p.x / _MM, p.y / _MM)
        hi = ((p.x + s.x) / _MM, (p.y + s.y) / _MM)
        mins[0] = min(mins[0], lo[0]); mins[1] = min(mins[1], lo[1])
        maxs[0] = max(maxs[0], hi[0]); maxs[1] = max(maxs[1], hi[1])

    footprints: list[dict] = []
    pads: list[dict] = []
    tracks: list[dict] = []

    for fp in board.GetFootprints():
        grow(fp.GetBoundingBox())
        pos = _v(fp.GetPosition())
        if not inside(*pos):
            # still show a footprint whose bbox reaches the region even if its
            # origin sits just outside, so a nearby component is named.
            fp_ok = box_intersects(fp.GetBoundingBox())
        else:
            fp_ok = True
        if fp_ok:
            footprints.append({
                "ref": fp.GetReference(), "x": pos[0], "y": pos[1],
                "side": "back" if fp.IsFlipped() else "front",
            })
        for pad in fp.Pads():
            grow(pcbnew.BOX2I(pad.GetPosition(), pad.GetSize()))
            q = _v(pad.GetPosition())
            if inside(*q):
                size = pad.GetSize()
                pads.append({
                    "alias": f"{fp.GetReference()}.{pad.GetNumber()}",
                    "x": q[0], "y": q[1],
                    "net": pad.GetNetname(),
                    "size": [size.x / _MM, size.y / _MM],
                    "shape": _PAD_SHAPES.get(pad.GetShape(), "rect"),
                    # The pad's world orientation: a footprint rotation moves a
                    # pad but does not necessarily turn its shape, so this is
                    # read off the pad and never derived from the footprint.
                    "rotation_deg": pad.GetOrientationDegrees(),
                    "corner_radius": _corner_radius(pad),
                    "clearance": pad.GetOwnClearance(pad.GetLayer()) / _MM,
                    "layers": _copper_layers(board, pad),
                })

    for track in board.GetTracks():
        s, e = _v(track.GetStart()), _v(track.GetEnd())
        grow(pcbnew.BOX2I(track.GetStart(), track.GetEnd()))
        tbox = pcbnew.BOX2I(
            pcbnew.VECTOR2I(int(min(s[0], e[0]) * _MM), int(min(s[1], e[1]) * _MM)),
            pcbnew.VECTOR2I(int(abs(e[0] - s[0]) * _MM), int(abs(e[1] - s[1]) * _MM)))
        if box_intersects(tbox):
            via = track.Type() == pcbnew.PCB_VIA_T
            row = {
                "start": s, "end": e,
                "layer": track.GetLayerName(),
                "layers": _copper_layers(board, track) if via else [track.GetLayerName()],
                "net": track.GetNetname(),
                "width": track.GetWidth() / _MM,
                "via": via,
            }
            if track.Type() == pcbnew.PCB_ARC_T:
                row["mid"] = _v(track.GetMid())
            tracks.append(row)

    board_bbox = ([round(mins[0], 3), round(mins[1], 3),
                   round(maxs[0], 3), round(maxs[1], 3)]
                  if mins[0] != float("inf") else None)
    print(json.dumps({
        "board_bbox_mm": board_bbox,
        "footprints": footprints,
        "pads": pads,
        "tracks": tracks,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
