"""Assembly body spacing: where each placed part's body sits, and how far apart bodies are.

JLCPCB rejected the SC035HGS adapter PCBA order because SOT-23-5 bodies (2.9 x 1.6 mm) sat
long-axis-in-line at 2.9 mm and 2.85 mm pitch: body gaps of 0 and -0.05 mm against the 0.2 mm
the assembler requires.  KiCad DRC, the placement gate and pcb-review all passed, because each
measured the library courtyard, and the imported footprint had drawn it on the pad box.

This module measures the bodies.  A footprint's body is, best evidence first:

* ``fab``: its F.Fab/B.Fab outline (the polygons, else the box of what the layer draws);
* ``silk_outline``: the footprint-frame box of its silk graphics (centrelines, text excluded), a
  proxy for libraries that draw the body only on silk;
* ``courtyard``: the courtyard, which may be no larger than the pads;
* ``pads``: the land pattern, when there is nothing else.

Gaps are signed: positive is a real gap, negative is how deep two bodies overlap (exact for convex
bodies, the convex hulls' depth otherwise).  They are resolved to ``GAP_RESOLUTION_MM`` because
vendor outlines in 10 mil units put a nominal 0.2 mm gap at 0.1999 mm.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Iterable

from ..core.geometry import polygons_bbox
from .pcb_board import (_atom, _children, _graphic_points, _placed_polygons, _rectangle_polygon,
                        _sample_arc, _tag, _xy, load_board)
from .pcb_assembly import assembly_exclusion_reasons, read_assembly_board
from .pcb_footprint_envelope import (ENVELOPE_PROTRUSION_TOLERANCE_MM, SILK_LAYERS,
                                     courtyard_hug_diagnostic, protrusion_mm)
from .pcb_placement_geometry import _box_gap, polygon_sets_separation


#: JLCPCB's minimum gap between component bodies; other assemblers publish similar figures.
DEFAULT_MIN_BODY_GAP_MM = 0.2
GAP_RESOLUTION_MM = 0.001
SPACING_SCHEMA = "pcb_assembly_spacing.v1"
#: Tightest passing pairs reported beside the violations, so a clean board still shows its margin.
CLOSEST_PAIR_LIMIT = 10
#: Pairs whose bounding boxes are further apart than the minimum plus this are not measured.
CLOSEST_PAIR_WINDOW_MM = 0.5
#: Body sources that may sit inside the real body: the result is weaker evidence.
WEAK_BODY_SOURCES = frozenset({"courtyard", "pads"})
_SILK_GRAPHICS = frozenset({"fp_line", "fp_rect", "fp_arc", "fp_poly", "fp_circle"})

Polygon = list[tuple[float, float]]


def natural_key(reference: str) -> tuple[Any, ...]:
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", reference))


# --- signed gaps ------------------------------------------------------------------------------

def _convex_hull(points: Iterable[tuple[float, float]]) -> Polygon:
    ordered = sorted(set(points))
    if len(ordered) < 3:
        return ordered

    def half(sequence: list[tuple[float, float]]) -> Polygon:
        hull: Polygon = []
        for point in sequence:
            while len(hull) >= 2 and ((hull[-1][0] - hull[-2][0]) * (point[1] - hull[-2][1]) -
                                      (hull[-1][1] - hull[-2][1]) * (point[0] - hull[-2][0])) <= 0:
                hull.pop()
            hull.append(point)
        return hull[:-1]

    return half(ordered) + half(ordered[::-1])


def _penetration_depth(first: Polygon, second: Polygon) -> float:
    """Separating-axis overlap of two convex polygons; 0 when an axis separates or they touch."""
    depth = math.inf
    for polygon in (first, second):
        for start, end in zip(polygon, polygon[1:] + polygon[:1]):
            nx, ny = end[1] - start[1], start[0] - end[0]
            length = math.hypot(nx, ny)
            if length < 1e-12:
                continue
            nx, ny = nx / length, ny / length
            left = [x * nx + y * ny for x, y in first]
            right = [x * nx + y * ny for x, y in second]
            overlap = min(max(left), max(right)) - max(min(left), min(right))
            if overlap <= 0:
                return 0.0
            depth = min(depth, overlap)
    return 0.0 if math.isinf(depth) else depth


def signed_gap_mm(first: list[Polygon], second: list[Polygon]) -> float:
    """Distance between two bodies, negative by the overlap depth when they interpenetrate."""
    separation = polygon_sets_separation(first, second)[0]
    if separation > 0:
        return separation
    left_hulls = [_convex_hull(polygon) for polygon in first]
    right_hulls = [_convex_hull(polygon) for polygon in second]
    return -max((_penetration_depth(left, right) for left in left_hulls for right in right_hulls
                 if len(left) >= 3 and len(right) >= 3), default=0.0)


def resolve_gap(value: float) -> float:
    return round(round(value / GAP_RESOLUTION_MM) * GAP_RESOLUTION_MM, 6) + 0.0


def body_spacing(bodies: list[dict[str, Any]], min_gap_mm: float,
                 focus: set[str] | None = None) -> dict[str, Any]:
    """Every same-side pair of ``bodies`` closer than ``min_gap_mm``, plus the tightest passes.

    A body is ``{"reference", "side", "body_source", "polygons"}`` with polygons in one board
    frame.  ``focus`` limits the pairs to those naming at least one of its references.  A gap equal
    to the minimum at ``GAP_RESOLUTION_MM`` passes.
    """
    boxes = [polygons_bbox(body["polygons"]) for body in bodies]
    window = max(min_gap_mm, 0.0) + CLOSEST_PAIR_WINDOW_MM
    measured: list[dict[str, Any]] = []
    pair_count = 0
    for index, first in enumerate(bodies):
        for other in range(index + 1, len(bodies)):
            second = bodies[other]
            if first["side"] != second["side"]:
                continue
            if focus is not None and not {first["reference"], second["reference"]} & focus:
                continue
            pair_count += 1
            if _box_gap(boxes[index], boxes[other]) > window:
                continue
            gap = resolve_gap(signed_gap_mm(first["polygons"], second["polygons"]))
            ordered = sorted((first, second), key=lambda body: natural_key(body["reference"]))
            measured.append({"refs": [body["reference"] for body in ordered], "gap_mm": gap,
                             "side": first["side"],
                             "body_sources": [body["body_source"] for body in ordered]})
    measured.sort(key=lambda row: (row["gap_mm"], [natural_key(ref) for ref in row["refs"]]))
    violations = [row for row in measured if row["gap_mm"] < min_gap_mm - 1e-9]
    return {"min_gap_mm": min_gap_mm, "pair_count": pair_count, "violations": violations,
            "closest_pairs": [row for row in measured
                              if row["gap_mm"] >= min_gap_mm - 1e-9][:CLOSEST_PAIR_LIMIT]}


def describe_pair(row: dict[str, Any]) -> str:
    """``U2-U3 0.000 mm`` or ``U5-U6 overlap 0.050 mm``."""
    names = "-".join(row["refs"])
    gap = row["gap_mm"]
    return f"{names} overlap {-gap:.3f} mm" if gap < 0 else f"{names} {gap:.3f} mm"


# --- footprint bodies -------------------------------------------------------------------------

def _silk_outline_box(node: list[Any]) -> dict[str, float] | None:
    """Footprint-frame box of the footprint's silk graphics, at their centrelines."""
    points: list[dict[str, float]] = []
    for item in node[1:]:
        if not isinstance(item, list) or not item or _tag(item[0]) not in _SILK_GRAPHICS:
            continue
        if str(_atom(item, "layer")) not in SILK_LAYERS:
            continue
        kind = _tag(item[0])
        if kind == "fp_circle" and _xy(item, "center") and _xy(item, "end"):
            center, end = _xy(item, "center"), _xy(item, "end")
            radius = math.hypot(end["x_mm"] - center["x_mm"], end["y_mm"] - center["y_mm"])
            points += [{"x_mm": center["x_mm"] + dx, "y_mm": center["y_mm"] + dy}
                       for dx, dy in ((-radius, -radius), (radius, radius))]
            continue
        if kind == "fp_arc":
            try:
                points += _sample_arc({name: _xy(item, name) for name in ("start", "mid", "end")},
                                      maximum_step_deg=10.0)[0]
                continue
            except ValueError:
                pass
        points += _graphic_points(item)
    if not points:
        return None
    return {"min_x_mm": min(point["x_mm"] for point in points),
            "min_y_mm": min(point["y_mm"] for point in points),
            "max_x_mm": max(point["x_mm"] for point in points),
            "max_y_mm": max(point["y_mm"] for point in points)}


def silk_outline_boxes(board_path: Path) -> list[dict[str, float] | None]:
    """One silk-outline box per footprint, in board-file order (the ``read_pcb_graph`` order)."""
    return [_silk_outline_box(node) for node in _children(load_board(board_path), "footprint")]


def _envelope_body(envelope: dict[str, Any], footprint: dict[str, Any]) -> list[Polygon]:
    placed = (envelope.get("placed_geometry") or {}).get("polygons")
    if not placed and envelope.get("local_bbox"):
        placed = _placed_polygons([_rectangle_polygon(envelope["local_bbox"])],
                                  footprint["position"], footprint["rotation_deg"])
    return [[(point["x_mm"], point["y_mm"]) for point in polygon] for polygon in placed or []]


def footprint_body(footprint: dict[str, Any], silk_box: dict[str, float] | None
                   ) -> tuple[str, list[Polygon]]:
    """``(body_source, placed polygons)`` of a ``read_pcb_graph`` footprint, best evidence first."""
    envelopes = footprint.get("envelopes") or {}
    fab = envelopes.get("assembly_body") or {}
    if fab.get("status") not in {None, "absent"} and (polygons := _envelope_body(fab, footprint)):
        return "fab", polygons
    if silk_box:
        placed = _placed_polygons([_rectangle_polygon(silk_box)], footprint["position"],
                                  footprint["rotation_deg"])
        return "silk_outline", [[(point["x_mm"], point["y_mm"]) for point in placed[0]]]
    for role, source in (("courtyard", "courtyard"), ("land_pattern", "pads")):
        envelope = envelopes.get(role) or {}
        if envelope.get("status") not in {None, "absent"} and \
                (polygons := _envelope_body(envelope, footprint)):
            return source, polygons
    return "none", []


def _assembled(view: dict[str, Any]) -> Iterable[tuple[int, dict[str, Any], dict[str, Any]]]:
    """``(index, assembly footprint, graph footprint)`` for every part an assembler places.

    Through-hole parts stay in: their bodies are as physical as an SMD part's.
    """
    graph_footprints = view["graph"]["objects"]["footprints"]
    for index, (part, footprint) in enumerate(zip(view["footprints"], graph_footprints)):
        if not [reason for reason in assembly_exclusion_reasons(part) if reason != "through_hole"]:
            yield index, part, footprint


def board_bodies(view: dict[str, Any], board_path: Path) -> list[dict[str, Any]]:
    """The body of every assembled footprint of a ``read_assembly_board`` view, board frame."""
    silk = silk_outline_boxes(board_path)
    bodies = []
    for index, part, footprint in _assembled(view):
        source, polygons = footprint_body(footprint, silk[index] if index < len(silk) else None)
        if polygons:
            bodies.append({"reference": part["reference"], "footprint_id": footprint["object_id"],
                           "library_id": part["library_id"], "side": part["side"],
                           "body_source": source, "polygons": polygons})
    return bodies


# --- courtyard sanity -------------------------------------------------------------------------

def _local_polygons(envelope: dict[str, Any]) -> list[list[dict[str, float]]]:
    polygons = (envelope.get("geometry") or {}).get("polygons")
    if polygons:
        return list(polygons)
    return [_rectangle_polygon(envelope["local_bbox"])] if envelope.get("local_bbox") else []


def courtyard_findings(footprint: dict[str, Any], pads: list[dict[str, Any]],
                       silk_box: dict[str, float] | None) -> list[dict[str, Any]]:
    """What a footprint's courtyard fails to enclose, and whether it hugs the pads.

    The courtyard must enclose the pads and the body: the F.Fab body, or the silk outline when
    the footprint has no fab layer.  Codes: ``courtyard_missing``, ``courtyard_excludes_pads``,
    ``courtyard_excludes_fab_body``, ``courtyard_excludes_silk_outline``, ``courtyard_hugs_pads``.
    """
    envelopes = footprint.get("envelopes") or {}
    courtyard = envelopes.get("courtyard") or {}
    if courtyard.get("status") in {None, "absent"} or not courtyard.get("local_bbox"):
        return [{"code": "courtyard_missing"}]
    base = _local_polygons(courtyard)
    findings: list[dict[str, Any]] = []
    pad_geometry = (envelopes.get("land_pattern") or {}).get("geometry") or {}
    pad_members = [(str(pad.get("number", "")), polygon)
                   for pad, polygon in zip(pads, pad_geometry.get("polygons") or [])]
    excluded = [(number, depth) for number, polygon in pad_members
                if (depth := protrusion_mm(polygon, base)) > ENVELOPE_PROTRUSION_TOLERANCE_MM]
    if excluded:
        findings.append({"code": "courtyard_excludes_pads",
                         "max_protrusion_mm": round(max(depth for _, depth in excluded), 4),
                         "pad_numbers": sorted({number for number, _ in excluded},
                                               key=natural_key)})
    fab = envelopes.get("assembly_body") or {}
    if fab.get("status") not in {None, "absent"}:
        body, code = _local_polygons(fab), "courtyard_excludes_fab_body"
    else:
        body, code = ([_rectangle_polygon(silk_box)] if silk_box else []), \
            "courtyard_excludes_silk_outline"
    depth = max((protrusion_mm(polygon, base) for polygon in body), default=0.0)
    if depth > ENVELOPE_PROTRUSION_TOLERANCE_MM:
        findings.append({"code": code, "max_protrusion_mm": round(depth, 4)})
    if hug := courtyard_hug_diagnostic(courtyard["local_bbox"], pad_members):
        findings.append({"code": hug["code"], "max_margin_mm": round(hug["max_margin_mm"], 4)})
    return findings


# --- board report -----------------------------------------------------------------------------

def assembly_body_report(board_path: Path, min_gap_mm: float = DEFAULT_MIN_BODY_GAP_MM
                         ) -> dict[str, Any]:
    """Courtyard sanity per assembled footprint and same-side body spacing, for pcb-review."""
    if isinstance(min_gap_mm, bool) or not math.isfinite(float(min_gap_mm)) or min_gap_mm < 0:
        raise ValueError("min_gap_mm must be a non-negative finite number")
    view = read_assembly_board(board_path)
    silk = silk_outline_boxes(board_path)
    pads_by_footprint: dict[str, list[dict[str, Any]]] = {}
    for pad in view["graph"]["objects"]["pads"]:
        pads_by_footprint.setdefault(pad["footprint_id"], []).append(pad)
    courtyards: dict[str, dict[str, Any]] = {}
    for index, part, footprint in _assembled(view):
        findings = courtyard_findings(footprint, pads_by_footprint.get(footprint["object_id"], []),
                                      silk[index] if index < len(silk) else None)
        if not findings:
            continue
        row = courtyards.setdefault(part["library_id"], {
            "library_id": part["library_id"], "findings": findings, "references": [],
            "footprint_ids": []})
        row["references"].append(part["reference"])
        row["footprint_ids"].append(footprint["object_id"])
    bodies = board_bodies(view, board_path)
    spacing = body_spacing(bodies, float(min_gap_mm))
    by_reference = {body["reference"]: body for body in bodies}
    for row in [*spacing["violations"], *spacing["closest_pairs"]]:
        row["footprint_ids"] = [by_reference[ref]["footprint_id"] for ref in row["refs"]]
    sources: dict[str, list[str]] = {}
    for body in bodies:
        sources.setdefault(body["body_source"], []).append(body["reference"])
    return {
        "schema_version": SPACING_SCHEMA,
        "board": {"path": str(Path(board_path).resolve()),
                  "sha256": view["graph"]["source"]["sha256"]},
        "min_gap_mm": float(min_gap_mm),
        "body_count": len(bodies),
        "body_sources": {source: sorted(refs, key=natural_key)
                         for source, refs in sorted(sources.items())},
        "pair_count": spacing["pair_count"],
        "violations": spacing["violations"],
        "closest_pairs": spacing["closest_pairs"],
        "courtyard_findings": [courtyards[key] for key in sorted(courtyards)],
        "limitations": [
            "Bodies come from F.Fab/B.Fab, else the silk outline box, else the courtyard, else the "
            "pads; a courtyard or pad body can be smaller than the real part.",
            "DNP, board-only and position/BOM-excluded footprints are not assembled and not "
            "measured; through-hole parts are.",
            "Overlap depth is exact for convex bodies and the convex hulls' depth otherwise.",
        ],
    }


def measure_assembly_bodies(board: Path, min_gap_mm: float = DEFAULT_MIN_BODY_GAP_MM) -> dict[str, Any]:
    """The `pcb_assembly_spacing.v1` report; a provider failure becomes an `error` report."""
    try:
        return {**assembly_body_report(board, min_gap_mm), "status": "ok"}
    except Exception as exc:  # noqa: BLE001 - reported as a blocking provider error
        return {"schema_version": "pcb_assembly_spacing.v1", "status": "error", "error": str(exc),
                "min_gap_mm": min_gap_mm, "violations": [], "closest_pairs": [],
                "courtyard_findings": [], "body_sources": {}, "limitations": []}


def spacing_status(report: dict[str, Any]) -> str:
    if report.get("status") == "error":
        return "error"
    return "fail" if report["violations"] else "pass"


def courtyard_status(report: dict[str, Any]) -> str:
    if report.get("status") == "error":
        return "error"
    return "fail" if report["courtyard_findings"] else "pass"


def spacing_assumptions(report: dict[str, Any]) -> list[str]:
    weak = sorted(ref for source in WEAK_BODY_SOURCES
                  for ref in report.get("body_sources", {}).get(source, []))
    return [f"Minimum body gap {report['min_gap_mm']:g} mm (JLCPCB's assembly minimum by default).",
            *report.get("limitations", []),
            *([f"{len(weak)} footprint(s) have neither F.Fab nor silk and were measured by "
               f"courtyard or pads: {', '.join(weak[:20])}"] if weak else [])]


__all__ = [
    "CLOSEST_PAIR_LIMIT", "DEFAULT_MIN_BODY_GAP_MM", "GAP_RESOLUTION_MM", "SPACING_SCHEMA",
    "WEAK_BODY_SOURCES", "assembly_body_report", "board_bodies", "body_spacing",
    "courtyard_findings", "describe_pair", "footprint_body", "natural_key", "resolve_gap",
    "signed_gap_mm", "silk_outline_boxes", "measure_assembly_bodies", "spacing_status",
    "courtyard_status", "spacing_assumptions",
]
