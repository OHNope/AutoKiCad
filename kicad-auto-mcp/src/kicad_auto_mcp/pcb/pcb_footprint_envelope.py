"""Footprint placement envelope: the library outline, extended to what the footprint occupies.

A courtyard is the library author's claim about the area a footprint occupies, and KiCad trusts it
for its own courtyard-overlap check.  Imported libraries routinely get it wrong.  The Camera_Sub
``FFC_24P_0P5`` courtyard stops at x = +-5.6 while its 2 x 2.5 mm mounting pads sit at x = +-7.44,
so a gate that reads only the courtyard let the pad-distance pass park a switch 0.01 mm from a pad
and called it legal.  Silk outlines drawn past the courtyard did the same to DRC, leaving dozens of
``silk_overlap`` / ``silk_over_copper`` warnings behind a gate-legal placement.

The placement envelope is therefore the union of the base outline (courtyard, else fab body, else
land pattern) with every pad, the F.Fab/B.Fab body and every footprint silk graphic that reaches
outside it.  The fab body matters as much as the pads: the Camera_Sub ``SOT23-5`` courtyard is the
pad box (+-1.2 mm along the body axis) while the body is +-1.45 mm, so two of them at 2.9 mm pitch
passed every courtyard check with their bodies touching, and JLCPCB rejected the PCBA order.
Members that stay inside the base add nothing and are not stored, so a well-formed footprint's
envelope is exactly its courtyard and nothing downstream changes for it.  ``polygon_roles`` names
each member (``courtyard``, ``pad:<number>``, ``fab_body``, ``silk``) so a finding can say which
part of the envelope is responsible, and ``diagnostics`` reports the library defect
(``courtyard_smaller_than_pads`` / ``_fab`` / ``_silk``) with the protrusion depth.

A courtyard that hugs its pads (``courtyard_hugs_pads``: within ``COURTYARD_HUG_TOLERANCE_MM`` of
the pad box on every side) is reported too, although it adds nothing to the envelope: such a
courtyard almost certainly leaves out the body and has no assembly margin, so with neither a fab
body nor silk to extend it the envelope is only the land pattern.

Silk is an optional layer of the envelope: ``include_silk_extent=False`` strips it again
(:func:`without_silk_extension`).  Pads and the fab body are never optional -- a neighbour on a
pad is a short and one on a body is a part the assembler cannot place, not a cosmetic warning.
Footprint *text* (reference/value fields) is never part of the envelope; it moves independently
and belongs to the silkscreen cleanup tools.
"""

from __future__ import annotations

import math
import re
from typing import Any, Iterable

from ..core.geometry import (clip_to_convex, cross, place_point, point_in_polygon,
                             polygon_boundary_distance, polygon_points, polygon_twice_area)


#: A pad or silk outline counts as outside the base outline only beyond this distance.  Library
#: coordinates are rounded to 0.01 mm, so anything under a micrometre is float noise.
ENVELOPE_PROTRUSION_TOLERANCE_MM = 0.001
#: A zero-width stroke still occupies its centreline; give it a hairline so it has an area.
MIN_STROKE_WIDTH_MM = 0.01
#: A courtyard whose bounding box is within this distance of the pad box on every side hugs the
#: pads.  IPC-7351 courtyards add 0.1-0.5 mm to the larger of body and lands.
COURTYARD_HUG_TOLERANCE_MM = 0.05
SILK_LAYERS = frozenset({"F.SilkS", "B.SilkS"})

Point = dict[str, float]
Polygon = list[Point]


def member_layer(role: str) -> str:
    """Which layer of the envelope a member role belongs to: ``base``, ``pads``, ``fab`` or ``silk``.

    The fab extension's role is ``fab_body``: a footprint whose base outline *is* its fab body has
    base members named ``fab``.
    """
    if role == "silk":
        return "silk"
    if role == "fab_body":
        return "fab"
    if role == "pad" or role.startswith("pad:"):
        return "pads"
    return "base"


def stroke_polygon(start: Point, end: Point, width: float) -> Polygon:
    """A rectangle covering one stroked segment, round end caps included."""
    half = max(float(width), MIN_STROKE_WIDTH_MM) / 2
    dx, dy = end["x_mm"] - start["x_mm"], end["y_mm"] - start["y_mm"]
    length = math.hypot(dx, dy)
    ux, uy = (dx / length, dy / length) if length > 1e-9 else (1.0, 0.0)
    nx, ny = -uy * half, ux * half
    sx, sy = start["x_mm"] - ux * half, start["y_mm"] - uy * half
    ex, ey = end["x_mm"] + ux * half, end["y_mm"] + uy * half
    return [{"x_mm": sx + nx, "y_mm": sy + ny}, {"x_mm": ex + nx, "y_mm": ey + ny},
            {"x_mm": ex - nx, "y_mm": ey - ny}, {"x_mm": sx - nx, "y_mm": sy - ny}]


def disk_polygon(center: Point, radius: float, count: int = 36) -> Polygon:
    """A polygon circumscribing a disk, so it never under-covers the circle."""
    reach = radius / math.cos(math.pi / count)
    return [{"x_mm": center["x_mm"] + reach * math.cos(2 * math.pi * index / count),
             "y_mm": center["y_mm"] + reach * math.sin(2 * math.pi * index / count)}
            for index in range(count)]


def expanded_rectangle(points: Iterable[Point], margin: float) -> Polygon:
    points = list(points)
    min_x = min(point["x_mm"] for point in points) - margin
    min_y = min(point["y_mm"] for point in points) - margin
    max_x = max(point["x_mm"] for point in points) + margin
    max_y = max(point["y_mm"] for point in points) + margin
    return [{"x_mm": min_x, "y_mm": min_y}, {"x_mm": max_x, "y_mm": min_y},
            {"x_mm": max_x, "y_mm": max_y}, {"x_mm": min_x, "y_mm": max_y}]


def protrusion_mm(polygon: Polygon, base: list[Polygon]) -> float:
    """How far ``polygon`` reaches outside the union of ``base``, sampled at vertices and midpoints.

    Sampling edge midpoints as well as vertices catches a rectangular pad bridging a notch of a
    non-convex courtyard with all four corners inside it.
    """
    outline = [polygon_points(item) for item in base if len(item) >= 3]
    points = polygon_points(polygon)
    samples = points + [((first[0] + second[0]) / 2, (first[1] + second[1]) / 2)
                        for first, second in zip(points, points[1:] + points[:1])]
    worst = 0.0
    for sample in samples:
        if any(point_in_polygon(sample, item, include_boundary=True) for item in outline):
            continue
        worst = max(worst, min((polygon_boundary_distance(sample, item) for item in outline),
                               default=0.0))
    return worst


def _natural_key(number: str) -> tuple[Any, ...]:
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", number))


def _bbox(points: Iterable[Point]) -> dict[str, float] | None:
    points = list(points)
    if not points:
        return None
    return {"min_x_mm": min(point["x_mm"] for point in points),
            "min_y_mm": min(point["y_mm"] for point in points),
            "max_x_mm": max(point["x_mm"] for point in points),
            "max_y_mm": max(point["y_mm"] for point in points)}


def _union_bbox(boxes: Iterable[dict[str, float] | None]) -> dict[str, float] | None:
    boxes = [box for box in boxes if box]
    if not boxes:
        return None
    return {"min_x_mm": min(box["min_x_mm"] for box in boxes),
            "min_y_mm": min(box["min_y_mm"] for box in boxes),
            "max_x_mm": max(box["max_x_mm"] for box in boxes),
            "max_y_mm": max(box["max_y_mm"] for box in boxes)}


def courtyard_hug_diagnostic(base_local_bbox: dict[str, float],
                             pad_members: list[tuple[str, Polygon]]) -> dict[str, Any] | None:
    """``courtyard_hugs_pads`` when the courtyard box is within the hug tolerance of the pad box.

    ``max_margin_mm`` is the courtyard's largest margin over the pad box on any side; a negative
    value means the pads stick out on every side.
    """
    pads = _bbox(point for _, polygon in pad_members for point in polygon)
    if pads is None:
        return None
    margin = max(pads["min_x_mm"] - base_local_bbox["min_x_mm"],
                 base_local_bbox["max_x_mm"] - pads["max_x_mm"],
                 pads["min_y_mm"] - base_local_bbox["min_y_mm"],
                 base_local_bbox["max_y_mm"] - pads["max_y_mm"])
    if margin > COURTYARD_HUG_TOLERANCE_MM + 1e-9:
        return None
    return {"code": "courtyard_hugs_pads", "max_margin_mm": round(margin, 6)}


def extend_envelope(source: str, base_polygons: list[Polygon] | None,
                    base_local_bbox: dict[str, float],
                    pad_members: list[tuple[str, Polygon]],
                    silk_members: list[Polygon],
                    fab_members: list[Polygon] | None = None) -> dict[str, Any]:
    """Union the base outline with every pad, fab-body and silk member that protrudes from it.

    ``base_polygons`` is ``None`` when the base outline could not be read as polygons; the
    protrusion test then runs against its bounding box, and the caller can only widen the box.
    Returns the protruding members with their roles, the per-layer ``diagnostics`` (plus the
    advisory ``courtyard_hugs_pads``, which has no ``layer`` and adds no member) and the union
    ``local_bbox``.
    """
    base = base_polygons or [expanded_rectangle(
        [{"x_mm": base_local_bbox["min_x_mm"], "y_mm": base_local_bbox["min_y_mm"]},
         {"x_mm": base_local_bbox["max_x_mm"], "y_mm": base_local_bbox["max_y_mm"]}], 0.0)]
    polygons: list[Polygon] = []
    roles: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    for layer, members in (("pads", pad_members),
                           ("fab", [("fab_body", polygon) for polygon in fab_members or []]),
                           ("silk", [("silk", polygon) for polygon in silk_members])):
        if (source, layer) in {("pad_envelope", "pads"), ("fab", "fab")}:
            continue  # the land pattern or the fab body is already the base
        kept: list[tuple[str, Polygon, float]] = []
        for role, polygon in members:
            depth = protrusion_mm(polygon, base)
            if depth > ENVELOPE_PROTRUSION_TOLERANCE_MM:
                kept.append((role, polygon, depth))
        if not kept:
            continue
        polygons.extend(polygon for _, polygon, _ in kept)
        roles.extend(role for role, _, _ in kept)
        diagnostic: dict[str, Any] = {
            "code": f"{source}_smaller_than_{layer}", "layer": layer,
            "member_count": len(kept),
            "max_protrusion_mm": round(max(depth for _, _, depth in kept), 6),
            "local_bbox": _bbox(point for _, polygon, _ in kept for point in polygon),
        }
        if layer == "pads":
            diagnostic["pad_numbers"] = sorted({role.partition(":")[2] for role, _, _ in kept},
                                               key=_natural_key)
        diagnostics.append(diagnostic)
    extension = list(diagnostics)
    if source == "courtyard" and (hug := courtyard_hug_diagnostic(base_local_bbox, pad_members)):
        diagnostics.append(hug)
    return {
        "envelope_source": "+".join([source, *(item["layer"] for item in extension)]),
        "polygons": polygons, "roles": roles, "diagnostics": diagnostics,
        "local_bbox": _union_bbox([base_local_bbox, *(item["local_bbox"] for item in extension)]),
    }


def without_silk_extension(envelope: dict[str, Any] | None,
                           position: Point, rotation_deg: float
                           ) -> tuple[dict[str, Any] | None, dict[str, float] | None]:
    """Return ``(envelope, placed_bbox)`` with the silk members removed, or the input unchanged.

    The library diagnostics are kept -- the silk still protrudes, it is just not being enforced --
    and ``envelope_source`` drops its ``+silk`` suffix so a reader can tell which policy applied.
    """
    diagnostics = (envelope or {}).get("diagnostics") or []
    if not any(item.get("layer") == "silk" for item in diagnostics):
        return envelope, None
    roles = envelope.get("polygon_roles") or []
    keep = [index for index, role in enumerate(roles) if member_layer(role) != "silk"]
    stripped = dict(envelope)
    for key in ("geometry", "placed_geometry"):
        geometry = envelope.get(key)
        if geometry and len(geometry.get("polygons") or []) == len(roles):
            stripped[key] = {**geometry,
                             "polygons": [geometry["polygons"][index] for index in keep]}
    if roles:
        stripped["polygon_roles"] = [roles[index] for index in keep]
    stripped["envelope_source"] = "+".join(
        part for part in str(envelope.get("envelope_source", "")).split("+") if part != "silk")
    stripped["local_bbox"] = _union_bbox(
        [envelope.get("base_local_bbox") or envelope.get("local_bbox"),
         *(item.get("local_bbox") for item in diagnostics if item.get("layer") != "silk")])
    placed = (stripped.get("placed_geometry") or {}).get("polygons")
    if placed:
        bbox = _bbox(point for polygon in placed for point in polygon)
    else:
        local = stripped["local_bbox"]
        corners = [place_point(x, y, (position["x_mm"], position["y_mm"]), rotation_deg)
                   for x in (local["min_x_mm"], local["max_x_mm"])
                   for y in (local["min_y_mm"], local["max_y_mm"])]
        bbox = _bbox({"x_mm": x, "y_mm": y} for x, y in corners)
    return stripped, bbox


def apply_silk_extent_policy(graph: dict[str, Any], include_silk_extent: bool
                             ) -> dict[str, dict[str, Any]]:
    """Strip silk members from every footprint envelope in ``graph`` unless silk is included.

    Mutates ``graph`` (callers own their copy from ``read_pcb_graph``) and returns the original
    envelopes it replaced, keyed by footprint ``object_id``, so a caller can still measure what
    the silk would have collided with.
    """
    if include_silk_extent:
        return {}
    originals: dict[str, dict[str, Any]] = {}
    for footprint in graph.get("objects", {}).get("footprints", []):
        envelope = footprint.get("placement_envelope")
        stripped, bbox = without_silk_extension(envelope, footprint["position"],
                                                footprint["rotation_deg"])
        if stripped is envelope:
            continue
        originals[footprint["object_id"]] = envelope
        footprint["placement_envelope"] = stripped
        footprint["bbox"] = bbox
    return originals


def _is_convex(polygon: list[tuple[float, float]]) -> bool:
    signs = {value > 0 for first, second, third in zip(polygon, polygon[1:] + polygon[:1],
                                                       polygon[2:] + polygon[:2])
             if abs(value := cross(first, second, third)) > 1e-12}
    return len(signs) <= 1


def envelope_area_mm2(envelope: dict[str, Any]) -> float | None:
    """Area of the envelope: the base outline plus the part of each member outside it.

    Summing member areas would count a pad twice where it overlaps the courtyard.  Each convex
    member (every pad, stroke and disk) is clipped against the base exactly; a concave silk polygon
    and overlaps between extension members are counted whole, so the value is a slight upper bound
    only for those.
    """
    polygons = (envelope.get("geometry") or {}).get("polygons")
    if not polygons:
        return None
    roles = envelope.get("polygon_roles") or []
    if len(roles) != len(polygons):
        roles = ["base"] * len(polygons)
    base = [polygon_points(polygon) for polygon, role in zip(polygons, roles)
            if member_layer(role) == "base"]
    area = sum(abs(polygon_twice_area(polygon)) / 2 for polygon in base)
    for polygon, role in zip(polygons, roles):
        if member_layer(role) == "base":
            continue
        member = polygon_points(polygon)
        own = abs(polygon_twice_area(member)) / 2
        if _is_convex(member):
            own -= sum(abs(polygon_twice_area(clip_to_convex(item, member))) / 2
                       for item in base)
        area += max(0.0, own)
    return area


def copper_relevant_polygons(footprint: dict[str, Any]) -> list[Polygon]:
    """The placed envelope without silk and fab-body members: what a track escaping a pad meets.

    A track runs under silk and under a component body alike; only the base outline and the pads
    stand in its way.
    """
    envelope = footprint.get("placement_envelope") or {}
    placed = (envelope.get("placed_geometry") or {}).get("polygons") or []
    roles = envelope.get("polygon_roles") or []
    if len(roles) != len(placed):
        return list(placed)
    return [polygon for polygon, role in zip(placed, roles)
            if member_layer(role) not in {"silk", "fab"}]


__all__ = [
    "COURTYARD_HUG_TOLERANCE_MM", "ENVELOPE_PROTRUSION_TOLERANCE_MM", "SILK_LAYERS",
    "apply_silk_extent_policy", "copper_relevant_polygons", "courtyard_hug_diagnostic",
    "disk_polygon", "envelope_area_mm2", "expanded_rectangle", "extend_envelope", "member_layer",
    "protrusion_mm", "stroke_polygon", "without_silk_extension",
]
