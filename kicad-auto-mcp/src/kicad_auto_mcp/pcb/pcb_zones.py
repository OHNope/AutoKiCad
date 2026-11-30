"""Multi-zone creation support: ``pad_connection="auto"`` classification and zone overlap rules.

A KiCad zone carries exactly one net and one ``pad_connection`` mode.  Per-region solid/thermal
is expressed by multiple non-overlapping zones on the same layer, so a batch that pours several
planes (GND + power rails) must reject same-layer outline overlap up front and resolve ``auto`` to
a concrete mode before any zone op is built (``auto`` is not a KiCad token).

This module owns the two pieces of that logic that are self-contained enough to unit test in
isolation:

* :func:`resolve_auto_pad_connection` — classify a zone's relevant pads and pick the concrete
  mode that satisfies the majority, returning per-pad evidence.
* :func:`zones_overlap` — strict positive-area overlap between two same-layer outlines, where
  merely sharing an edge or a corner is legal (adjacent pours are legitimate).
"""

from __future__ import annotations

from typing import Any
from ..core.geometry import point_in_polygon, polygon_points, segments_cross


#: SMD pads at or below this land area (mm^2) are flooded solid under ``auto``.  Small pads have
#: little copper around them, so a solid connection does not meaningfully wick heat; spokes are
#: for the big/isolated pads sitting over open copper that need to shed heat slowly during
#: rework.
SOLID_PAD_AREA_MM2 = 1.0

#: An SMD pad within this centre distance (mm) of another same-net relevant pad is flooded solid
#: under ``auto``: a dense local cluster already shares copper, so a spoke relief buys nothing and
#: only adds a place for the pour to starve.
PROXIMITY_RADIUS_MM = 3.0


def pour_zones(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Authored pours. Teardrops are real local copper, but do not make their net a plane."""
    return [z for z in graph.get("objects", {}).get("zones", []) if not z.get("teardrop_type")]


def _pad_is_tht(pad: dict[str, Any]) -> bool:
    """A pad is through-hole when KiCad says so or when it carries a drill."""
    return str(pad.get("pad_type") or "") == "thru_hole" or bool(pad.get("drill"))


def _pad_area_mm2(pad: dict[str, Any]) -> float:
    size = pad.get("size") or {}
    return float(size.get("x_mm") or 0.0) * float(size.get("y_mm") or 0.0)


def _centre_distance(a: dict[str, Any], b: dict[str, Any]) -> float:
    return ((float(a.get("x_mm") or 0.0) - float(b.get("x_mm") or 0.0)) ** 2 +
            (float(a.get("y_mm") or 0.0) - float(b.get("y_mm") or 0.0)) ** 2) ** 0.5


def _relevant_pads(graph: dict[str, Any], net_code: int, layer: str,
                   outline: list[list[float]]) -> list[dict[str, Any]]:
    """Same-net pads a zone on ``layer`` inside ``outline`` actually connects.

    SMD pads count only when their layer list includes ``layer``; through-hole pads span every
    copper layer.  A pad whose centre sits outside the zone outline is not connected by that zone
    and does not vote.
    """
    outline_pts = [{"x_mm": point[0], "y_mm": point[1]} for point in outline]
    relevant: list[dict[str, Any]] = []
    for pad in graph["objects"]["pads"]:
        if pad.get("net") != net_code:
            continue
        if not _pad_is_tht(pad) and layer not in (pad.get("layers") or []):
            continue
        position = pad.get("position") or {}
        point = (position.get("x_mm"), position.get("y_mm"))
        if point[0] is None or point[1] is None:
            continue
        if not point_in_polygon(point, polygon_points(outline_pts), include_boundary=True):
            continue
        relevant.append(pad)
    return relevant


def resolve_auto_pad_connection(graph: dict[str, Any], net_code: int, layer: str,
                                outline: list[list[float]]) -> tuple[str, list[dict[str, Any]]]:
    """Resolve ``pad_connection="auto"`` for one zone to a concrete KiCad mode.

    Returns ``(resolved_mode, evidence)`` where ``evidence`` is one row per relevant pad inside
    ``outline``.  Per-pad preference: through-hole pads thermal; small SMD pads, or SMD pads near
    another same-net relevant pad, solid; remaining SMD pads thermal.  The aggregate mode is the
    majority preference, except that the exact ``{SMD -> solid, THT -> thermal}`` split is
    expressed natively as ``thru_hole_only``.
    """
    pads = _relevant_pads(graph, net_code, layer, outline)
    for pad in pads:
        position = pad.get("position") or {}
        pad["_near"] = any(
            _centre_distance(position, other.get("position") or {}) <= PROXIMITY_RADIUS_MM
            for other in pads if other is not pad
        )

    classified: list[tuple[dict[str, Any], bool, str]] = []
    for pad in pads:
        is_tht = _pad_is_tht(pad)
        area = _pad_area_mm2(pad)
        if is_tht:
            preferred = "thermal"
        elif area <= SOLID_PAD_AREA_MM2 or pad["_near"]:
            preferred = "solid"
        else:
            preferred = "thermal"
        classified.append((pad, is_tht, preferred))

    evidence: list[dict[str, Any]] = [
        {
            "object_id": pad.get("object_id"), "reference": pad.get("reference"),
            "number": pad.get("number"), "pad_type": pad.get("pad_type"),
            "area_mm2": round(_pad_area_mm2(pad), 6),
            "near_other_same_net": bool(pad["_near"]),
            "preferred_mode": preferred, "resolved_zone_mode": None, "matches": None,
        }
        for pad, _is_tht, preferred in classified
    ]

    solid_count = sum(1 for _pad, _is_tht, preferred in classified if preferred == "solid")
    thermal_count = len(classified) - solid_count
    if not classified:
        mode = "thermal"  # no pads to connect; KiCad's native default
    elif thermal_count == 0:
        mode = "solid"
    elif solid_count == 0:
        mode = "thermal"
    elif _is_clean_tht_split(classified):
        mode = "thru_hole_only"
    else:
        mode = "solid" if solid_count > thermal_count else "thermal"

    for row, (_pad, is_tht, preferred) in zip(evidence, classified):
        row["resolved_zone_mode"] = mode
        row["matches"] = _row_matches(preferred, is_tht, mode)
    return mode, evidence


def _is_clean_tht_split(classified: list[tuple[dict[str, Any], bool, str]]) -> bool:
    """True when the mixture is exactly ``{SMD -> solid, THT -> thermal}``.

    ``thru_hole_only`` natively floods SMD pads and reliefs through-hole pads, so it expresses
    that split with no mismatched pad.  Any pad voting against its type's default (a large
    isolated SMD pad preferring thermal, for instance) forces the majority path instead.
    """
    has_smd_solid = any(not is_tht and preferred == "solid" for _pad, is_tht, preferred in classified)
    has_tht_thermal = any(is_tht and preferred == "thermal" for _pad, is_tht, preferred in classified)
    if not (has_smd_solid and has_tht_thermal):
        return False
    return all((not is_tht and preferred == "solid") or (is_tht and preferred == "thermal")
               for _pad, is_tht, preferred in classified)


def _row_matches(preferred: str, is_tht: bool, mode: str) -> bool:
    """Whether the resolved zone mode serves this pad's stated preference.

    ``thru_hole_only`` makes SMD pads solid and through-hole pads thermal, so under it an
    SMD-solid pad and a THT-thermal pad are both served; every other mode either serves the
    preference outright or not at all.
    """
    if mode == "thru_hole_only":
        return (preferred == "solid" and not is_tht) or (preferred == "thermal" and is_tht)
    return preferred == mode


# --- strict same-layer outline overlap --------------------------------------


def _collinear_shared_edge(p1: list[float], p2: list[float],
                           q1: list[float], q2: list[float]) -> tuple[tuple[float, float],
                                                                     tuple[float, float]] | None:
    """Return ``(midpoint, unit_normal)`` of the collinear overlap of segments p1p2 and q1q2.

    ``None`` when the segments are not collinear or do not share a positive-length segment.
    """
    def cross(o: list[float], a: list[float], b: list[float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    if abs(cross(p1, p2, q1)) > 1e-9 or abs(cross(p1, p2, q2)) > 1e-9:
        return None
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    length = (dx * dx + dy * dy) ** 0.5
    if length <= 1e-9:
        return None
    ux, uy = dx / length, dy / length
    t_q1 = (q1[0] - p1[0]) * ux + (q1[1] - p1[1]) * uy
    t_q2 = (q2[0] - p1[0]) * ux + (q2[1] - p1[1]) * uy
    low = max(0.0, min(t_q1, t_q2))
    high = min(length, max(t_q1, t_q2))
    if high - low <= 1e-9:
        return None
    t_mid = (low + high) / 2.0
    midpoint = (p1[0] + t_mid * ux, p1[1] + t_mid * uy)
    return midpoint, (-uy, ux)


def zones_overlap(a: list[list[float]], b: list[list[float]]) -> bool:
    """Strict positive-area overlap between two simple polygons.

    Shared edges and shared corners are legal (adjacent zones); anything with positive overlap
    area — a proper edge crossing, one polygon strictly containing the other, coincident
    outlines, or two rectangles whose collinear edges overlap while both extend to the same side
    of that shared edge — is rejected, because two same-layer zones that overlap would
    double-fill the same copper (same net) or short two nets.
    """
    if {tuple(point) for point in a} == {tuple(point) for point in b}:
        return True
    polygon_a = [(float(point[0]), float(point[1])) for point in a]
    polygon_b = [(float(point[0]), float(point[1])) for point in b]
    for index in range(len(a)):
        p1, p2 = a[index], a[(index + 1) % len(a)]
        for other_index in range(len(b)):
            q1, q2 = b[other_index], b[(other_index + 1) % len(b)]
            if segments_cross(p1, p2, q1, q2):
                return True
            shared = _collinear_shared_edge(p1, p2, q1, q2)
            if shared is None:
                continue
            midpoint, normal = shared
            # The shared segment sits on both boundaries.  When the two polygons extend to the
            # SAME side of it (the overlapping-rectangles case: no vertex is strictly inside the
            # other and no edge properly crosses, yet the interiors overlap), a probe a hair off
            # the shared edge toward that side is strictly inside both.  When they are on
            # opposite sides (merely adjacent), each probe is inside exactly one polygon.
            for sign in (1.0, -1.0):
                probe = (midpoint[0] + sign * normal[0] * 1e-5,
                         midpoint[1] + sign * normal[1] * 1e-5)
                if point_in_polygon(probe, polygon_a, include_boundary=False) and \
                        point_in_polygon(probe, polygon_b, include_boundary=False):
                    return True
    for point in a:
        if point_in_polygon(point, polygon_b, include_boundary=False):
            return True
    for point in b:
        if point_in_polygon(point, polygon_a, include_boundary=False):
            return True
    return False
