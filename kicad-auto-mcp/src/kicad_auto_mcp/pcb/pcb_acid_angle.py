"""Acid-angle (酸角) detector: pads where two incident tracks meet at a bad angle.

The user's rule (established 2026-08-11, refined 2026-08-11) is a junction
constraint AT the pad: the angle between two tracks leaving the same pad must
be 45 degrees (or 135), never 90, and never an acute V.  The default acid-angle
gate reports only an acute pair (<45 deg, the fabrication "acid angle" that
traps etchant in a sharp V).  A 75-105 degree pair is a separate optional
right-angle house-rule review, not a fabrication acid-angle finding.  A
mid-run 45/135-degree branch is NOT an acid angle and is never examined:
detection is strictly per-pad, per copper layer, over the pad's directly-attached
segments.  Two tracks meeting at a pad on different layers are not an acid angle
(a via bridges them, not a V).

The detector is read-only and deterministic.  For every pad on the board it
gathers the directly-attached track/arc segments, computes the departure
direction of each, and flags the pairs whose junction angle lands in a
violation window.  The default window is ``[5, 43]`` (acute V, severity
``high``).  Callers may explicitly add ``[75, 105]`` for the separate
right-angle house-rule review; the legal octilinear junctions 45/135/180 fall
in the gaps.  This is distinct
from run-bend angles (a 90-degree corner along a track's run is a
``right_angle_bend``; this is a bad-angle V at a pad).

Each violation is classified by repair lever:

``routing``
    A 45-degree re-escape is geometrically possible at the current placement:
    a straight corridor along the junction's bisector is clear of the pad's
    pin field and foreign pads.  The fix is a search-level re-escape or a
    stub-then-branch: pull one track out of the pad as a short single stub and
    make the fan-out branch 45/135 degrees off-pad, without moving the
    component.

``displacement``
    Only a 90-degree exit fits: the 45-degree corridor is sealed by the pad's
    own footprint envelope or by neighboring geometry (a fine-pitch pin field,
    an adjacent pad, a crowded neighbourhood).  The fix is to move/rotate the
    component, or to re-topologize the net so the pad is not the branch point
    (leave from another pad of the same net label).

Each violating pair names the two tracks that make it (``track_a`` / ``track_b``
with their compact ``track:<net>:<layer>:<x1>,<y1>-><x2>,<y2>`` aliases, layer,
net, width and endpoints), so a caller can rip exactly one of them and re-route
it to a legal 45/135 exit.  The classification feeds the displacement skill: a
``displacement``-lever acid angle is a direct trigger for
``plan_pcb_local_displacement`` / ``plan_pcb_joint_displacement`` on the owning
footprint, priced by the connected-track cost model (Part 2).

Notes on the geometry model (this project's conventions):

- Pads are NOT rotated by footprint rotation here; a pad's world shape is the
  axis-aligned rect at ``pad["position"]`` with ``pad["size"]``.  The detector
  uses the actual world positions from the PCB graph, never a local frame.
- A segment is "directly attached" to a pad when an endpoint lies inside the
  pad's copper rect (with a small tolerance).  Segments that cross the pad
  boundary are *escapes*; segments fully inside the pad are *stitches* (the
  off-lattice pad stitches that make an equal-depth octilinear diagonal
  impossible).  Both are reported, and a violation is flagged on any bad-angle
  pair from the combined set -- this is what makes the C3 ``/USB_5V``
  pad's ``[45,135]`` stitch pair and its ``[0,90]`` escape pair both visible.
- Junctions are computed per copper layer: two tracks meeting at a pad on
  different layers are not an acid angle (a via bridges them, not a V).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_footprint_envelope import copper_relevant_polygons
from .pcb_layer_roles import occupied_copper_layers
from ..core.geometry import (box_contains, pad_world_bbox, point_in_polygon,
                             polygon_boundary_distance, polygon_points, segment_box_distance)
from .pcb_design_rules import resolve_design_rules

SCHEMA = "pcb_acid_angle.v1"

#: Default junction-angle violation window: the fabrication acute-V band.
#: The right-angle house-rule band is intentionally opt-in so ordinary pad
#: fanout does not get reported as a fabrication acid angle.
DEFAULT_ANGLE_WINDOW_DEG = ((5.0, 43.0),)
#: A junction pair below this angle is an acute "V" (severity high); at or above
#: it is the right-angle house rule (severity medium).
ACUTE_MAX_DEG = 45.0
#: Resolved-from-project fallbacks when the caller does not supply dimensions.
DEFAULT_TRACK_WIDTH_MM = 0.25
DEFAULT_CLEARANCE_MM = 0.2
#: How far the 45-degree corridor probe travels from the pad centre.
DEFAULT_PROBE_LENGTH_MM = 2.0
#: A segment endpoint within this distance of the pad's copper rect is "at" the pad.
PAD_ATTACH_TOL_MM = 0.02
#: Directions closer than this (degrees) are the same exit.
DIR_DEDUP_DEG = 2.0
#: A junction pair counts only when at least one of its directions reaches this
#: far (a micro-stitch of a few micrometres is noise, not a track).
MIN_REACH_MM = 0.08
#: Corridor half-width = track_width/2 + clearance, plus this safety margin.
_CORRIDOR_MARGIN_MM = 0.05

_LEVER_ROUTING = "routing"
_LEVER_DISPLACEMENT = "displacement"


def _angle_deg(dx: float, dy: float) -> float:
    return math.degrees(math.atan2(dy, dx)) % 360.0


def _junction_angle(first: float, second: float) -> float:
    """The smaller angle in [0, 180] between two compass directions."""
    delta = abs(first - second) % 360.0
    return min(delta, 360.0 - delta)


def _dedup_directions(entries: list[tuple[float, float, str, dict[str, Any]]],
                      tolerance: float = DIR_DEDUP_DEG) -> list[dict[str, Any]]:
    """Merge directions within ``tolerance`` degrees, keeping the longest reach.

    The merged entry keeps the ``segment`` of the entry with the longest reach,
    so a violating pair can name the exact track that carries that direction.
    """
    merged: list[dict[str, Any]] = []
    for angle, reach, kind, segment in sorted(
            entries, key=lambda item: (item[0], -item[1])):
        for existing in merged:
            if _junction_angle(existing["angle"], angle) <= tolerance:
                if reach > existing["reach"]:
                    existing["reach"] = reach
                    existing["segment"] = segment
                existing["kinds"].add(kind)
                break
        else:
            merged.append({"angle": round(angle, 6), "reach": round(reach, 6),
                           "kinds": {kind}, "segment": segment})
    return merged


def _incident_entries(pad: dict[str, Any], tracks: list[dict[str, Any]],
                      arcs: list[dict[str, Any]]) -> dict[str, list[tuple[float, float, str, dict[str, Any]]]]:
    """Per-layer departure entries for every segment directly attached to ``pad``.

    Returns ``{layer: [(angle_deg, reach_mm, kind, segment), ...]}`` where
    ``kind`` is ``"escape"`` (the segment crosses the pad's copper boundary) or
    ``"stitch"`` (both endpoints lie inside the pad -- an intra-pad bridge), and
    ``segment`` is the graph track/arc object that carries that direction (so a
    violating pair can name the exact tracks to rip).
    """
    rect = pad_world_bbox(pad)
    cx, cy = pad["position"]["x_mm"], pad["position"]["y_mm"]
    by_layer: dict[str, list[tuple[float, float, str, dict[str, Any]]]] = {}
    segments = [*tracks, *arcs]
    for segment in segments:
        layer = segment.get("layer")
        if not layer:
            continue
        start, end = segment["start"], segment["end"]
        sx, sy = start["x_mm"], start["y_mm"]
        ex, ey = end["x_mm"], end["y_mm"]
        start_in = box_contains(rect, (sx, sy), PAD_ATTACH_TOL_MM)
        end_in = box_contains(rect, (ex, ey), PAD_ATTACH_TOL_MM)
        if not start_in and not end_in:
            continue
        if start_in == end_in:
            # Both endpoints inside: an intra-pad stitch.  It still carries a
            # direction (the off-lattice stitches that feed the escapes).
            kind = "stitch"
            near_x, near_y = sx, sy
            far_x, far_y = ex, ey
            angle = _angle_deg(ex - sx, ey - sy)
            reach = math.hypot(ex - sx, ey - sy)
        else:
            kind = "escape"
            if start_in:
                near_x, near_y = sx, sy
                far_x, far_y = ex, ey
            else:
                near_x, near_y = ex, ey
                far_x, far_y = sx, sy
            angle = _angle_deg(far_x - near_x, far_y - near_y)
            reach = math.hypot(far_x - cx, far_y - cy)
        if reach < 1e-9:
            continue
        by_layer.setdefault(layer, []).append((angle, reach, kind, segment))
    return by_layer


def _footprint_envelope_polygons(footprint: dict[str, Any]) -> list[list[tuple[float, float]]]:
    return [polygon_points(raw) for raw in copper_relevant_polygons(footprint)]


def _corridor_blocker(pad: dict[str, Any], direction_deg: float, graph: dict[str, Any],
                      track_width_mm: float, clearance_mm: float,
                      probe_length_mm: float) -> tuple[bool, str | None]:
    """Test whether a straight exit corridor from ``pad`` along ``direction_deg`` is clear.

    The corridor is the segment from the pad centre along ``direction_deg`` for
    ``probe_length_mm``, inflated by ``track_width/2 + clearance``.  It is
    blocked by any other pad whose inflated rect the corridor reaches, or by a
    track-forbidding keepout.  Returns ``(clear, blocker_label)``.
    """
    cx, cy = pad["position"]["x_mm"], pad["position"]["y_mm"]
    rad = math.radians(direction_deg)
    ex = cx + math.cos(rad) * probe_length_mm
    ey = cy + math.sin(rad) * probe_length_mm
    half = track_width_mm / 2 + clearance_mm + _CORRIDOR_MARGIN_MM
    for other in graph["objects"]["pads"]:
        if other["object_id"] == pad["object_id"]:
            continue
        if segment_box_distance((cx, cy), (ex, ey), pad_world_bbox(other, half)) < half - 1e-9:
            return False, f"{other['reference']}.{other['number']}"
    copper = graph.get("board", {}).get("copper_layers") or ("F.Cu", "B.Cu")
    pad_layers = occupied_copper_layers(pad, copper)
    for keepout in graph["objects"]["keepouts"]:
        if not keepout.get("forbid", {}).get("tracks", False):
            continue
        if pad_layers.isdisjoint(occupied_copper_layers(keepout, copper)):
            continue
        polygon = polygon_points(keepout.get("outline") or [])
        if len(polygon) >= 3 and polygon_boundary_distance((ex, ey), polygon) < half - 1e-9:
            return False, "keepout"
    return True, None


def _corridor_reaches_own_envelope(pad: dict[str, Any], footprint: dict[str, Any],
                                   direction_deg: float,
                                   probe_length_mm: float) -> bool:
    """True when the corridor exits the pad's own footprint envelope.

    A pad buried deep inside a large footprint has no clean edge escape in this
    direction; the envelope boundary is farther than the probe.  This is the
    "blocked by the pad's own footprint envelope" lever signal.
    """
    polygons = _footprint_envelope_polygons(footprint)
    if not polygons:
        return True  # no envelope geometry -> nothing to block on
    cx, cy = pad["position"]["x_mm"], pad["position"]["y_mm"]
    rad = math.radians(direction_deg)
    # Sample along the corridor; a point outside the envelope means the corridor
    # escaped it.
    steps = max(4, int(probe_length_mm / 0.1))
    for step in range(1, steps + 1):
        distance = step * probe_length_mm / steps
        px = cx + math.cos(rad) * distance
        py = cy + math.sin(rad) * distance
        if not any(point_in_polygon((px, py), polygon, include_boundary=True) for polygon in polygons):
            return True
    return False


def _classify_lever(pad: dict[str, Any], footprint: dict[str, Any],
                    violating_pair: tuple[float, float], graph: dict[str, Any],
                    track_width_mm: float, clearance_mm: float,
                    probe_length_mm: float) -> dict[str, Any]:
    """Classify one violating junction pair into a repair lever.

    A 45-degree exit is possible when a bisector corridor of the pair is clear
    of the pad's pin field / foreign pads / keepouts AND reaches the pad's own
    footprint envelope boundary.  Otherwise only a 90-degree exit fits, and the
    lever is displacement.
    """
    first, second = violating_pair
    mid = (first + second) / 2.0
    # The two bisectors: one bisects the smaller (~90 deg) V, the other the
    # complementary opening.
    bisectors = [mid % 360.0, (mid + 90.0) % 360.0]
    probes: list[dict[str, Any]] = []
    for bisector in bisectors:
        clear, blocker = _corridor_blocker(pad, bisector, graph, track_width_mm,
                                           clearance_mm, probe_length_mm)
        reaches = _corridor_reaches_own_envelope(pad, footprint, bisector,
                                                 probe_length_mm)
        probes.append({
            "direction_deg": round(bisector, 6),
            "clear": clear and reaches,
            "blocked_by_pad": blocker,
            "reaches_own_envelope": reaches,
        })
    if any(probe["clear"] for probe in probes):
        lever = _LEVER_ROUTING
        evidence = [probe for probe in probes if probe["clear"]][0]
    else:
        lever = _LEVER_DISPLACEMENT
        evidence = probes[0]
    return {"lever": lever, "bisectors": probes, "clear_bisector": evidence}


def _normalize_windows(value: Any) -> list[tuple[float, float]]:
    """Normalize ``angle_window_deg`` to a list of ``(lo, hi)`` windows.

    Accepts a single ``(lo, hi)`` window (the historical form) or a list/tuple of
    windows.  The default is ``((5, 43),)``: only the fabrication acute-V band.
    Callers that also want the right-angle house rule can pass
    ``((5, 43), (75, 105))`` explicitly.
    """
    if (isinstance(value, (tuple, list)) and len(value) == 2
            and all(isinstance(v, (int, float)) for v in value)):
        return [(float(value[0]), float(value[1]))]
    return [(float(lo), float(hi)) for lo, hi in value]


def _angle_in_windows(angle: float, windows: list[tuple[float, float]]) -> bool:
    """True when ``angle`` falls in any violation window."""
    return any(lo <= angle <= hi for lo, hi in windows)


def _track_ref(segment: dict[str, Any]) -> dict[str, Any]:
    """Model-facing identity + geometry for one incident track/arc segment.

    The alias is the compact ``track:<net>:<layer>:<x1>,<y1>-><x2>,<y2>`` handle
    (matching the backend alias convention) so a caller can rip exactly one of
    the two tracks in a violating pair and re-route it; raw object ids / KiCad
    uuids are never leaked.
    """
    layer = str(segment.get("layer") or "?")
    net_name = str(segment.get("net_name") or "")
    start = segment.get("start") if isinstance(segment.get("start"), dict) else {}
    end = segment.get("end") if isinstance(segment.get("end"), dict) else {}

    def _fmt(value: Any) -> str:
        return f"{float(value):.3f}"

    alias = (f"track:{net_name or 'no-net'}:{layer}:"
             f"{_fmt(start.get('x_mm', 0.0))},{_fmt(start.get('y_mm', 0.0))}"
             f"->{_fmt(end.get('x_mm', 0.0))},{_fmt(end.get('y_mm', 0.0))}")
    return {
        "alias": alias,
        "layer": layer,
        "net": segment.get("net"),
        "net_name": net_name,
        "width_mm": segment.get("width_mm"),
        "start_mm": [round(float(start.get("x_mm", 0.0)), 4),
                     round(float(start.get("y_mm", 0.0)), 4)],
        "end_mm": [round(float(end.get("x_mm", 0.0)), 4),
                   round(float(end.get("y_mm", 0.0)), 4)],
    }


def detect_acid_angles(
    board: Path,
    *,
    track_width_mm: float = DEFAULT_TRACK_WIDTH_MM,
    clearance_mm: float = DEFAULT_CLEARANCE_MM,
    angle_window_deg: Any = DEFAULT_ANGLE_WINDOW_DEG,
    probe_length_mm: float = DEFAULT_PROBE_LENGTH_MM,
) -> dict[str, Any]:
    """Detect pads where two incident tracks meet at a bad angle (acid angles).

    Read-only and deterministic.  A pad whose directly-attached tracks contain a
    An acute pair is a default violation; a right-angle pair is included only
    when its ``[75, 105]`` window is explicitly supplied.  Mid-run 45/135-degree
    branches are never examined.  Returns a structured report with one entry per
    violating pad, per violating junction pair (each pair naming its two tracks
    and their geometry), plus aggregate counts per net and per footprint so a
    caller can gate or merely inform.

    ``track_width_mm`` / ``clearance_mm`` size the 45-degree corridor probe;
    they do not change which pads are detected (detection is purely geometric on
    the board's own track directions).  ``angle_window_deg`` is one ``(lo, hi)``
    window or a list of windows; the default ``((5, 43),)`` catches acute V's
    (severity ``high``).  Add ``(75, 105)`` explicitly for the right-angle house
    rule (severity ``medium``), leaving the legal octilinear junctions 45/135/180
    in the gaps.
    ``probe_length_mm`` is the corridor probe length.
    """
    windows = _normalize_windows(angle_window_deg)
    for lo, hi in windows:
        if lo < 0 or hi > 180 or lo >= hi:
            raise ValueError(
                "angle_window_deg windows must satisfy 0 <= lo < hi <= 180")
    if track_width_mm <= 0 or clearance_mm < 0 or probe_length_mm <= 0:
        raise ValueError("track_width/probe must be positive, clearance non-negative")

    graph = read_pcb_graph(board)
    tracks = graph["objects"]["tracks"]
    arcs = graph["objects"]["arcs"]
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    pads = graph["objects"]["pads"]

    violations: list[dict[str, Any]] = []
    for pad in pads:
        footprint = footprints.get(pad["footprint_id"])
        if footprint is None:
            continue
        by_layer = _incident_entries(pad, tracks, arcs)
        for layer, entries in by_layer.items():
            merged = _dedup_directions(entries)
            if len(merged) < 2:
                continue
            directions = [item["angle"] for item in merged]
            # Junction pairs are computed from the directions with a meaningful
            # reach; micro-stitches (< MIN_REACH_MM) stay visible in the direction
            # lists but never create a phantom junction.
            significant = [item for item in merged
                           if item["reach"] >= MIN_REACH_MM]
            # Collect every violating pair on this layer, then classify the pad's
            # lever from the union of all bisectors (any clear corridor => routing).
            pairs: list[dict[str, Any]] = []
            any_routing = False
            lever_evidence: list[dict[str, Any]] = []
            clear_bisector: dict[str, Any] | None = None
            for i in range(len(significant)):
                for j in range(i + 1, len(significant)):
                    a, b = significant[i], significant[j]
                    angle = _junction_angle(a["angle"], b["angle"])
                    if not _angle_in_windows(angle, windows):
                        continue
                    acute = angle < ACUTE_MAX_DEG
                    lever = _classify_lever(
                        pad, footprint, (a["angle"], b["angle"]), graph,
                        track_width_mm, clearance_mm, probe_length_mm,
                    )
                    pairs.append({
                        "track_a_deg": round(a["angle"], 3),
                        "track_b_deg": round(b["angle"], 3),
                        "junction_angle_deg": round(angle, 3),
                        "acute": acute,
                        "severity": "high" if acute else "medium",
                        "track_a": _track_ref(a["segment"]),
                        "track_b": _track_ref(b["segment"]),
                    })
                    lever_evidence.extend(lever["bisectors"])
                    if lever["lever"] == _LEVER_ROUTING:
                        any_routing = True
                        if clear_bisector is None:
                            clear_bisector = lever["clear_bisector"]
            if not pairs:
                continue
            # Deduplicate bisector probes across the pad's pairs.
            seen_probes: set[tuple[float, bool]] = set()
            unique_probes: list[dict[str, Any]] = []
            for probe in lever_evidence:
                key = (probe["direction_deg"], probe["clear"])
                if key in seen_probes:
                    continue
                seen_probes.add(key)
                unique_probes.append(probe)
            violations.append({
                "net": pad["net"],
                "net_name": str(pad["net_name"] or ""),
                "footprint": str(footprint["reference"] or ""),
                "pad": str(pad["number"] or ""),
                "alias": f"{footprint['reference']}.{pad['number']}",
                "layer": layer,
                "pad_centre_mm": [round(pad["position"]["x_mm"], 6),
                                  round(pad["position"]["y_mm"], 6)],
                "incident_directions_deg": [round(item, 3) for item in directions],
                "exit_directions_deg": [
                    round(item["angle"], 3) for item in merged
                    if "escape" in item["kinds"]],
                "stitch_directions_deg": [
                    round(item["angle"], 3) for item in merged
                    if "stitch" in item["kinds"]],
                "junction_angle_deg": round(pairs[0]["junction_angle_deg"], 3),
                "violating_pairs": pairs,
                "lever": _LEVER_ROUTING if any_routing else _LEVER_DISPLACEMENT,
                "severity": ("high" if any(
                    pair["severity"] == "high" for pair in pairs) else "medium"),
                "lever_evidence": unique_probes,
                "clear_bisector": clear_bisector,
            })

    violations.sort(key=lambda item: (item["footprint"], item["pad"],
                                      item["junction_angle_deg"], item["layer"]))
    nets: dict[int, int] = {}
    footprints_count: dict[str, int] = {}
    for item in violations:
        nets[item["net"]] = nets.get(item["net"], 0) + 1
        key = item["footprint"]
        footprints_count[key] = footprints_count.get(key, 0) + 1

    routing_count = sum(1 for item in violations if item["lever"] == _LEVER_ROUTING)
    displacement_count = sum(1 for item in violations
                             if item["lever"] == _LEVER_DISPLACEMENT)
    return {
        "schema_version": SCHEMA,
        "success": True,
        "board_hash": graph["source"]["sha256"],
        "config": {
            "track_width_mm": track_width_mm, "clearance_mm": clearance_mm,
            "angle_window_deg": windows,
            "probe_length_mm": probe_length_mm,
        },
        "total_violations": len(violations),
        "violating_pad_count": len({item["alias"] for item in violations}),
        "violating_net_count": len(nets),
        "violating_footprint_count": len(footprints_count),
        "lever_counts": {"routing": routing_count, "displacement": displacement_count},
        "violations": violations,
        "per_net": sorted(
            ({"net": code, "net_name": str(next(
                (p["net_name"] for p in pads if p["net"] == code), "")) or "",
              "count": count}
             for code, count in nets.items()),
            key=lambda item: (-item["count"], item["net"])),
        "per_footprint": sorted(
            ({"footprint": key, "count": count} for key, count in footprints_count.items()),
            key=lambda item: (-item["count"], item["footprint"])),
    }


def resolve_dimensions(board: Path, track_width_mm: float | None,
                        clearance_mm: float | None) -> tuple[float, float]:
    """Resolve routing dimensions exactly like the routing tools: the explicit value, else the
    sibling ``.kicad_pro`` Default netclass, else the builtin default."""
    values = resolve_design_rules(board, {"track_width_mm": track_width_mm,
                                          "clearance_mm": clearance_mm})["values"]
    return values["track_width_mm"], values["clearance_mm"]


__all__ = [
    "SCHEMA",
    "DEFAULT_ANGLE_WINDOW_DEG",
    "DEFAULT_TRACK_WIDTH_MM",
    "DEFAULT_CLEARANCE_MM",
    "DEFAULT_PROBE_LENGTH_MM",
    "detect_acid_angles",
    "resolve_dimensions",
    "_junction_angle",
    "_angle_in_windows",
    "_normalize_windows",
    "_track_ref",
    "_incident_entries",
    "_classify_lever",
    "_LEVER_ROUTING",
    "_LEVER_DISPLACEMENT",
]
