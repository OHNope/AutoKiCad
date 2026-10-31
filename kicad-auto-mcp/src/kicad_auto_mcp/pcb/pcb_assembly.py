"""Vendor-neutral assembly data: which footprints get placed, where, and how they are rotated.

Three pieces live here because every assembly vendor needs them:

* the assembly view of a board: footprints with their mounting type, DNP/exclusion flags,
  properties and pads in the footprint-local frame;
* fitting a vendor footprint (pads, y up, origin-relative) onto a board footprint's pads,
  which yields the vendor's rotation offset and origin offset in the footprint-local frame;
* the global-library record of such a correction, keyed by vendor, vendor part and a
  fingerprint of the board footprint's pad geometry, so the next board reuses it.

Frames.  KiCad stores y down and turns a footprint clockwise in file coordinates; placement
files (and the vendors) use y up with counter-clockwise rotation.  Everything here that is
called ``*_up`` is in that y-up frame.  A correction ``(a, t)`` means: the vendor footprint,
rotated by ``a`` and moved by ``t`` in the board footprint's local y-up frame, lands on the
board pads.  A footprint at ``(x, y)`` rotated ``r`` therefore goes into a placement file as
rotation ``r + a`` at ``(x, -y) + R(r) t``.
"""

from __future__ import annotations

import datetime as dt
import math
import random
from pathlib import Path
from typing import Any

from ..core.geometry import point_segment_distance
from ..core.hash_utils import canonical_json_sha256
from ..sch import global_library
from .pcb_board import _footprint_attr_flags, load_board, node_uuid, read_pcb_graph
from .pcb_footprint_envelope import protrusion_mm
from ..core.sexpr_lite import children as _children


#: A pad further than this from every vendor pad is unmatched; a fit whose worst pad is further
#: than this is rejected.  0.4 mm is above the largest land difference seen on a real part
#: (SOT23-5 rows 3.15 vs 2.6 mm) and below half a 0.95 mm pitch.
FIT_TOLERANCE_MM = 0.4
#: Origin offsets below this stay at the KiCad origin: they come from land-size differences,
#: not from a moved origin, and a placement machine does not resolve them.
SNAP_OFFSET_MM = 0.1
MPN_PROPERTIES = ("MPN", "Manufacturer_Part_Number", "Manufacturer Part Number", "MFR_PN")
VENDOR_PART_PROPERTIES = {
    "jlcpcb": ("LCSC", "LCSC Part", "LCSC Part #", "LCSC#", "LCSC Part Number",
               "JLCPCB Part #", "JLCPCB", "JLC"),
}
CORRECTION_SCHEMA = "assembly_placement_correction.v1"


# --- board view -------------------------------------------------------------------------------

def _rotate(x: float, y: float, degrees: float) -> tuple[float, float]:
    radians = math.radians(degrees)
    cos, sin = math.cos(radians), math.sin(radians)
    if abs(degrees % 90) < 1e-9:
        cos, sin = round(cos), round(sin)
    return x * cos - y * sin, x * sin + y * cos


def footprint_name(library_id: str) -> str:
    return library_id.split(":", 1)[-1]


def read_assembly_board(board_path: Path) -> dict[str, Any]:
    """Return footprints with mounting type, flags, properties and local pads, plus the outline."""
    graph = read_pcb_graph(board_path)
    raw = {node_uuid(node): node for node in _children(load_board(board_path), "footprint")}
    pads_by_footprint: dict[str, list[dict[str, Any]]] = {}
    for pad in graph["objects"]["pads"]:
        pads_by_footprint.setdefault(pad["footprint_id"], []).append(pad)
    footprints = []
    for footprint in graph["objects"]["footprints"]:
        node = raw.get(footprint.get("kicad_uuid"))
        kind, flags = _footprint_attr_flags(node) if node is not None else (None, set())
        properties = {str(item[1]): str(item[2]) for item in _children(node or [], "property")
                      if len(item) > 2}
        pads = []
        for pad in pads_by_footprint.get(footprint["object_id"], []):
            local = pad["local_position"]
            pads.append({
                "number": pad["number"], "pad_type": pad["pad_type"],
                "x_up": local["x_mm"], "y_up": -local["y_mm"],
                "size": pad["size"], "local_rotation_deg": pad.get("local_rotation_deg", 0.0),
                "layers": pad["layers"], "position": pad["position"],
            })
        footprints.append({
            "reference": footprint["reference"],
            "uuid": footprint.get("kicad_uuid"),
            "library_id": footprint["library_id"],
            "footprint": footprint_name(footprint["library_id"]),
            "value": footprint.get("value") or properties.get("Value", ""),
            "side": "bottom" if footprint["layer"] == "B.Cu" else "top",
            "position": footprint["position"],
            "rotation_deg": footprint["rotation_deg"],
            "mount": kind,
            "flags": sorted(flags),
            "properties": properties,
            "pads": pads,
            "courtyard_bbox": ((footprint.get("envelopes") or {}).get("courtyard") or {}).get("bbox"),
            "body_bbox": ((footprint.get("envelopes") or {}).get("assembly_body") or {}).get("bbox"),
        })
    return {"footprints": footprints, "board": graph["board"], "graph": graph}


def assembly_exclusion_reasons(footprint: dict[str, Any]) -> list[str]:
    """Return why a footprint is not machine-placed; empty when it is."""
    reasons = [flag for flag in ("dnp", "exclude_from_pos_files", "exclude_from_bom", "board_only")
               if flag in footprint["flags"]]
    reference = footprint["reference"]
    if not reference or reference.startswith("#") or "*" in reference or reference == "?":
        reasons.append("virtual_reference")
    if footprint["mount"] == "through_hole":
        reasons.append("through_hole")
    if not any(pad["pad_type"] in {"smd", "thru_hole"} for pad in footprint["pads"]):
        reasons.append("no_copper_pads")
    return reasons


def footprint_mpn(footprint: dict[str, Any]) -> str:
    return next((footprint["properties"][name].strip() for name in MPN_PROPERTIES
                 if footprint["properties"].get(name, "").strip()), "")


def footprint_vendor_part(footprint: dict[str, Any], vendor: str) -> str:
    for name in VENDOR_PART_PROPERTIES.get(vendor, ()):
        value = footprint["properties"].get(name, "").strip().upper()
        if value:
            return value
    return ""


# --- fitting ----------------------------------------------------------------------------------

def _enclosing_circle(points: list[tuple[float, float]]) -> tuple[tuple[float, float], float]:
    """Smallest enclosing circle (Welzl, iterative); deterministic shuffle."""
    shuffled = points[:]
    random.Random(0).shuffle(shuffled)

    def two(a, b):
        centre = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        return centre, math.dist(a, centre)

    def three(a, b, c):
        d = 2 * (a[0] * (b[1] - c[1]) + b[0] * (c[1] - a[1]) + c[0] * (a[1] - b[1]))
        if abs(d) < 1e-12:
            return max((two(a, b), two(a, c), two(b, c)), key=lambda item: item[1])
        sa, sb, sc = a[0] ** 2 + a[1] ** 2, b[0] ** 2 + b[1] ** 2, c[0] ** 2 + c[1] ** 2
        centre = ((sa * (b[1] - c[1]) + sb * (c[1] - a[1]) + sc * (a[1] - b[1])) / d,
                  (sa * (c[0] - b[0]) + sb * (a[0] - c[0]) + sc * (b[0] - a[0])) / d)
        return centre, math.dist(a, centre)

    def covers(circle, point):
        return math.dist(circle[0], point) <= circle[1] + 1e-9

    circle = (shuffled[0], 0.0)
    for i, p in enumerate(shuffled):
        if covers(circle, p):
            continue
        circle = (p, 0.0)
        for j in range(i):
            q = shuffled[j]
            if covers(circle, q):
                continue
            circle = two(p, q)
            for k in range(j):
                if not covers(circle, shuffled[k]):
                    circle = three(p, q, shuffled[k])
    return circle


def _fit_rotation(board: list[dict[str, Any]], vendor: list[dict[str, Any]],
                  angle: float, mirror: bool) -> dict[str, Any]:
    def vendor_point(pad):
        x = -pad["x_mm"] if mirror else pad["x_mm"]
        return _rotate(x, pad["y_mm"], angle)

    placed = [(pad["number"], *vendor_point(pad)) for pad in vendor]
    # Start from the pad centroids: robust to renumbered pads, then refine on matched pairs.
    bx = sum(pad["x_up"] for pad in board) / len(board)
    by = sum(pad["y_up"] for pad in board) / len(board)
    vx = sum(p[1] for p in placed) / len(placed)
    vy = sum(p[2] for p in placed) / len(placed)
    t = (bx - vx, by - vy)
    pairs: list[tuple[dict[str, Any], tuple[str, float, float]]] = []
    for _ in range(4):
        pairs = []
        for pad in board:
            point = (pad["x_up"], pad["y_up"])

            def distance(candidate):
                return math.dist(point, (candidate[1] + t[0], candidate[2] + t[1]))

            same = [c for c in placed if c[0] == pad["number"] and distance(c) <= FIT_TOLERANCE_MM]
            pairs.append((pad, min(same or placed, key=distance)))
        deltas = [(pad["x_up"] - c[1], pad["y_up"] - c[2]) for pad, c in pairs]
        t = (sum(d[0] for d in deltas) / len(deltas), sum(d[1] for d in deltas) / len(deltas))
    deltas = [(pad["x_up"] - c[1], pad["y_up"] - c[2]) for pad, c in pairs]
    residuals = [math.dist(d, t) for d in deltas]
    minimax_centre, minimax_radius = _enclosing_circle(deltas)
    matched_vendor = {id(c) for _, c in pairs}
    return {
        "rotation_offset_deg": angle % 360,
        "mirror": mirror,
        "offset_up": t,
        "max_residual_mm": max(residuals),
        "minimax_offset_up": minimax_centre,
        "minimax_residual_mm": minimax_radius,
        "same_number": sum(pad["number"] == c[0] for pad, c in pairs),
        "renumbered": sorted({f"{pad['number']}->{c[0]}" for pad, c in pairs if pad["number"] != c[0]}),
        "unmatched_vendor_pads": len(placed) - len(matched_vendor),
    }


def fit_footprint(footprint: dict[str, Any], vendor_pads: list[dict[str, Any]]) -> dict[str, Any]:
    """Fit vendor pads onto the board footprint's copper pads over the four right-angle rotations.

    A rotation is acceptable when every board pad lies within ``FIT_TOLERANCE_MM`` of a vendor
    pad and the pad counts agree.  Among acceptable rotations the one keeping the most pad
    numbers wins (polarity), then the smallest turn.  The translation is the least-squares
    offset over matched pads; the minimax offset is reported beside it because the two differ
    when the lands differ in size, and neither is then exact.
    """
    board = [pad for pad in footprint["pads"] if pad["pad_type"] in {"smd", "thru_hole"}]
    wanted_layer = {"top", "multi"} if footprint["side"] == "top" else {"bottom", "multi"}
    vendor = [pad for pad in vendor_pads if pad["layer"] in wanted_layer] or vendor_pads
    if not board or not vendor:
        return {"status": "no_fit", "reason": "no_pads"}
    mirror = footprint["side"] == "bottom"
    trials = [_fit_rotation(board, vendor, angle, mirror) for angle in (0, 90, 180, 270)]
    acceptable = [trial for trial in trials if trial["max_residual_mm"] <= FIT_TOLERANCE_MM
                  and len(board) == len(vendor)]
    if not acceptable:
        best = min(trials, key=lambda trial: trial["max_residual_mm"])
        return {"status": "no_fit", "reason": "pad_count_mismatch" if len(board) != len(vendor)
                else "residual_above_tolerance", "board_pads": len(board), "vendor_pads": len(vendor),
                "best_residual_mm": round(best["max_residual_mm"], 4),
                "best_rotation_offset_deg": best["rotation_offset_deg"]}
    acceptable.sort(key=lambda trial: (-trial["same_number"],
                                       min(trial["rotation_offset_deg"], 360 - trial["rotation_offset_deg"])))
    best = acceptable[0]
    alternatives = [trial["rotation_offset_deg"] for trial in acceptable[1:]
                    if trial["same_number"] == best["same_number"]]
    raw = best["offset_up"]
    snapped = math.hypot(*raw) < SNAP_OFFSET_MM
    return {
        "status": "ok",
        "rotation_offset_deg": best["rotation_offset_deg"],
        "offset_mm": {"x": 0.0, "y": 0.0} if snapped else {"x": raw[0], "y": raw[1]},
        "snapped_to_origin": snapped,
        "raw_offset_mm": {"x": raw[0], "y": raw[1]},
        "minimax_offset_mm": {"x": best["minimax_offset_up"][0], "y": best["minimax_offset_up"][1]},
        "max_residual_mm": best["max_residual_mm"],
        "minimax_residual_mm": best["minimax_residual_mm"],
        "pads": len(board),
        "same_number_pads": best["same_number"],
        "renumbered_pads": best["renumbered"],
        "equivalent_rotations": alternatives,
        "mirrored": mirror,
    }


def placement_pose(footprint: dict[str, Any], rotation_offset_deg: float,
                   offset_mm: dict[str, float]) -> dict[str, float]:
    """Return the vendor placement pose (y up, absolute) of a footprint under a correction."""
    rotation = footprint["rotation_deg"]
    dx, dy = _rotate(offset_mm["x"], offset_mm["y"], rotation)
    x_up = footprint["position"]["x_mm"] + dx
    y_up = -footprint["position"]["y_mm"] + dy
    return {"x_mm": x_up, "y_mm": y_up, "rotation_deg": (rotation + rotation_offset_deg) % 360}


def placed_vendor_body(pose: dict[str, float], body: list[list[dict[str, float]]],
                       mirror: bool = False) -> list[list[dict[str, float]]]:
    """Vendor body polygons (y up, footprint frame) placed at ``pose``, in board coordinates.

    A bottom-side part is mirrored in x before it turns, exactly as :func:`fit_footprint` mirrors
    the vendor pads, so the body lands where the pads did.  The result is in the KiCad frame
    (y down), like every other board polygon.
    """
    placed = []
    for polygon in body:
        points = []
        for point in polygon:
            x = -point["x_mm"] if mirror else point["x_mm"]
            dx, dy = _rotate(x, point["y_mm"], pose["rotation_deg"])
            points.append({"x_mm": pose["x_mm"] + dx, "y_mm": -(pose["y_mm"] + dy)})
        placed.append(points)
    return placed


def vendor_body_overhang(pose: dict[str, float], body: list[list[dict[str, float]]],
                         outline: dict[str, float] | None, *, mirror: bool = False,
                         outline_polygon: list[dict[str, float]] | None = None) -> float:
    """How far the vendor body polygons, placed at ``pose`` (y up), reach past the board edge.

    Measured against the board outline polygon when there is one, so a rounded or notched corner
    counts, and against the outline bbox otherwise.
    """
    if not body or not outline:
        return 0.0
    placed = placed_vendor_body(pose, body, mirror)
    if outline_polygon and len(outline_polygon) >= 3:
        return max((protrusion_mm(polygon, [outline_polygon]) for polygon in placed
                    if len(polygon) >= 3), default=0.0)
    return max((_bbox_overhang({"min_x_mm": point["x_mm"], "max_x_mm": point["x_mm"],
                                "min_y_mm": point["y_mm"], "max_y_mm": point["y_mm"]}, outline)
                for polygon in placed for point in polygon), default=0.0)


def pad_fingerprint(footprint: dict[str, Any]) -> str:
    """Hash the footprint-local copper pad geometry: same land pattern, same fingerprint."""
    pads = sorted((pad["number"], pad["pad_type"], round(pad["x_up"], 3), round(pad["y_up"], 3),
                   round(pad["size"]["x_mm"], 3), round(pad["size"]["y_mm"], 3),
                   round(pad["local_rotation_deg"] % 180, 1))
                  for pad in footprint["pads"] if pad["pad_type"] in {"smd", "thru_hole"})
    return canonical_json_sha256({"side": footprint["side"], "pads": pads})


# --- global-library correction records -----------------------------------------------------

def correction_key(vendor: str, vendor_part: str, fingerprint: str) -> str:
    return f"{vendor}|{vendor_part}|{fingerprint}"


def find_correction(key: str) -> dict[str, Any] | None:
    return global_library.find_assembly_placement(key)


def _same_correction(record: dict[str, Any], rotation: float, offset: dict[str, float]) -> bool:
    stored = record.get("offset_mm") or {}
    return (abs((record.get("rotation_offset_deg", 0) - rotation) % 360) < 1e-6
            and abs(stored.get("x", 0) - offset["x"]) <= 0.01
            and abs(stored.get("y", 0) - offset["y"]) <= 0.01)


def reconcile_correction(*, vendor: str, vendor_part: str, footprint: dict[str, Any],
                         fit: dict[str, Any], source: dict[str, Any], refs: list[str],
                         visually_confirmed: bool, project: str) -> dict[str, Any]:
    """Compare a fresh fit with the stored correction and publish the result.

    * no record: publish the fit (``verification=fit``);
    * same correction: keep, promoting to ``visual_confirmed`` when the order file says so;
    * different correction over a ``fit`` record: replace it (the vendor footprint changed) and
      keep the old one in ``history``;
    * different correction over a ``visual_confirmed`` record: keep the confirmed record, use
      it, and report the disagreement.  A visual check outranks arithmetic.
    """
    fingerprint = pad_fingerprint(footprint)
    key = correction_key(vendor, vendor_part, fingerprint)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    record = find_correction(key)
    event = {"at": now, "project": project, "refs": refs}
    audit = "new"
    if record is None:
        record = {"schema_version": CORRECTION_SCHEMA, "record_key": key, "vendor": vendor,
                  "vendor_part": vendor_part, "pad_fingerprint": fingerprint,
                  "footprint_lib_id": footprint["library_id"], "side": footprint["side"],
                  "rotation_offset_deg": fit["rotation_offset_deg"], "offset_mm": fit["offset_mm"],
                  "max_residual_mm": round(fit["max_residual_mm"], 4), "vendor_footprint": source,
                  "verification": "fit", "history": [{**event, "event": "fit"}]}
    elif _same_correction(record, fit["rotation_offset_deg"], fit["offset_mm"]):
        audit = "match"
        record = dict(record)
    elif record.get("verification") == "visual_confirmed":
        audit = "disagrees_with_confirmed"
        record = dict(record)
        record["history"] = [*record.get("history", []),
                             {**event, "event": "fit_disagreed",
                              "rotation_offset_deg": fit["rotation_offset_deg"],
                              "offset_mm": fit["offset_mm"]}]
    else:
        audit = "replaced"
        previous = {name: record.get(name) for name in ("rotation_offset_deg", "offset_mm",
                                                         "vendor_footprint")}
        record = {**record, "rotation_offset_deg": fit["rotation_offset_deg"],
                  "offset_mm": fit["offset_mm"], "max_residual_mm": round(fit["max_residual_mm"], 4),
                  "vendor_footprint": source,
                  "history": [*record.get("history", []), {**event, "event": "refit", "previous": previous}]}
    if visually_confirmed and record.get("verification") != "visual_confirmed" and audit != "disagrees_with_confirmed":
        record["verification"] = "visual_confirmed"
        record["history"] = [*record.get("history", []), {**event, "event": "visual_confirmed"}]
    published = False
    if audit != "match" or visually_confirmed:
        global_library.publish_assembly_placement(record)
        published = True
    return {"record": record, "audit": audit, "published": published}


# --- checks -----------------------------------------------------------------------------------

def _bbox_overhang(inner: dict[str, float], outer: dict[str, float]) -> float:
    return max(outer["min_x_mm"] - inner["min_x_mm"], inner["max_x_mm"] - outer["max_x_mm"],
               outer["min_y_mm"] - inner["min_y_mm"], inner["max_y_mm"] - outer["max_y_mm"], 0.0)


def edge_overhang(footprints: list[dict[str, Any]], outline: dict[str, float] | None) -> list[dict[str, Any]]:
    """Placed footprints whose courtyard (else fab body) extends past the outline bounding box."""
    if not outline:
        return []
    rows = []
    for footprint in footprints:
        box = footprint.get("courtyard_bbox") or footprint.get("body_bbox")
        if box and (amount := _bbox_overhang(box, outline)) > 0.05:
            rows.append({"ref": footprint["reference"], "overhang_mm": round(amount, 3),
                         "envelope": "courtyard" if footprint.get("courtyard_bbox") else "fab"})
    return rows


def corner_copper(graph: dict[str, Any], outline: dict[str, float] | None,
                  radius_mm: float) -> dict[str, list[str]]:
    """Copper objects (pads, tracks, vias) within ``radius_mm`` of each outline-bbox corner.

    Pads and vias count by their copper extent, tracks by their centreline plus half width.
    Zones are ignored: a tooling hole through a pour only removes a little copper.
    """
    if not outline:
        return {}
    corners = {"top_left": (outline["min_x_mm"], outline["min_y_mm"]),
               "top_right": (outline["max_x_mm"], outline["min_y_mm"]),
               "bottom_left": (outline["min_x_mm"], outline["max_y_mm"]),
               "bottom_right": (outline["max_x_mm"], outline["max_y_mm"])}
    objects = graph["objects"]
    found: dict[str, list[str]] = {}
    for name, corner in corners.items():
        hits = set()
        for pad in objects["pads"]:
            reach = max(pad["size"]["x_mm"], pad["size"]["y_mm"]) / 2
            if math.dist(corner, (pad["position"]["x_mm"], pad["position"]["y_mm"])) <= radius_mm + reach:
                hits.add(f"pad {pad['reference']}.{pad['number']}")
        for via in objects.get("vias", []):
            position = via.get("position") or {}
            if position and math.dist(corner, (position["x_mm"], position["y_mm"])) <= \
                    radius_mm + (via.get("size_mm") or 0) / 2:
                hits.add(f"via {via.get('net_name') or ''}".strip())
        for track in [*objects.get("tracks", []), *objects.get("arcs", [])]:
            start, end = track.get("start") or {}, track.get("end") or {}
            if start and end and point_segment_distance(corner, (start["x_mm"], start["y_mm"]),
                                                        (end["x_mm"], end["y_mm"])) <= \
                    radius_mm + (track.get("width_mm") or 0) / 2:
                hits.add(f"track {track.get('net_name') or ''}".strip())
        found[name] = sorted(hits)
    return found


def bbox_dimensions(outline: dict[str, float] | None) -> list[float] | None:
    if not outline:
        return None
    return [round(outline["max_x_mm"] - outline["min_x_mm"], 3),
            round(outline["max_y_mm"] - outline["min_y_mm"], 3)]


def board_project_name(board_path: Path) -> str:
    return board_path.stem
