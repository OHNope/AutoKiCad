"""Stitching-via planning on a filled GND pour.

This module decides *where* ground-stitching vias should go (the pattern: grid, signal-via
proximity, edge ring, priority fences, per-island fallback) and returns a plan (points,
per-region counts, dropped-with-reason).  It never mutates a board or a workspace -- the
``stitch_pcb_workspace_vias`` tool builds ``add_via`` operations from the plan and applies them,
which also re-fills the pour and runs DRC.

Legality is the routing engine's, never this module's: every candidate site is judged in one
``judge_candidates`` request under the project ``RoutingRules`` (netclass clearances, courtyard
rules, hole rules, board edge, keepouts forbidding vias), and the accepted set once more together
(``check_copper``), which drops a via that breaks a rule against another planned one.  What stays
here is the pattern and the pour geometry: a site must sit on the GND fill of every poured layer
with its annulus inside it, outside any caller keepout polygon and any keepout forbidding pours.

The point-in-pour and point-in-polygon primitives are reused from
:mod:`kicad_auto_mcp.pcb.pcb_postfill`.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .pcb_layer_roles import board_stackup
from .pcb_reference_plane import ReferenceCopper, TRANSITION_CHECK, return_via_serves, transition_targets
from .pcb_review_policy import thresholds
from .pcb_board import read_pcb_graph
from .pcb_routing_engine import check_copper, judge_candidates, routing_timeout_s
from .pcb_routing_rules import RoutingRules
from ..core.geometry import point_in_polygon, point_polygon_distance, polygon_boundary_distance
from .pcb_zones import pour_zones

#: FR4 relative permittivity for the wavelength estimate.  λ = c/(f·√εr).
DEFAULT_ER = 4.2
#: Fallback concern frequency when none is supplied, so the default spacing still
#: lands in the 3–6 mm band (2.4 GHz → λ≈61 mm → λ/14.1 ≈ 4.3 mm).
DEFAULT_FREQUENCY_HZ = 2.4e9
#: Hard floor/ceiling for a spacing estimate, regardless of frequency.
SPACING_MIN_MARGIN_MM = 0.5  # added to via_drill
SPACING_MAX_MM = 12.0

#: Default via geometry for a stitching via: small and cheap, per the house rule.
DEFAULT_VIA_SIZE_MM = 0.6
DEFAULT_VIA_DRILL_MM = 0.3

Point = tuple[float, float]


def estimate_stitching_spacing_mm(freq_hz: float | None = None,
                                  er: float = DEFAULT_ER,
                                  via_drill_mm: float = DEFAULT_VIA_DRILL_MM,
                                  ) -> dict[str, float]:
    """Estimate stitching-via spacing from the highest concern frequency.

    Returns ``spacing_mm`` (the λ/20–λ/10 geometric mean, clamped),
    ``min_spacing_mm``, ``max_spacing_mm`` and ``wavelength_mm`` so a caller can
    see the band the density came from, not just the single number.
    """
    if freq_hz is None or not isinstance(freq_hz, (int, float)) or freq_hz <= 0:
        freq_hz = DEFAULT_FREQUENCY_HZ
    root_er = math.sqrt(max(er, 1.0))
    wavelength_mm = 299_792_458_000.0 / float(freq_hz) / root_er
    lo = wavelength_mm / 20.0
    hi = wavelength_mm / 10.0
    spacing = math.sqrt(lo * hi)
    floor = via_drill_mm + SPACING_MIN_MARGIN_MM
    spacing = min(max(spacing, floor), SPACING_MAX_MM)
    return {"spacing_mm": round(spacing, 6), "min_spacing_mm": round(lo, 6),
            "max_spacing_mm": round(hi, 6), "wavelength_mm": round(wavelength_mm, 6)}


def _polygon_list(polygon: list[dict[str, float]]) -> list[Point]:
    return [(float(p["x_mm"]), float(p["y_mm"])) for p in polygon]


def _poured_polygons(graph: dict[str, Any], gnd_code: int) -> dict[str, list[list[Point]]]:
    """GND filled-polygon contours, keyed by copper layer."""
    poured: dict[str, list[list[Point]]] = {}
    for zone in pour_zones(graph):
        if zone.get("net") != gnd_code:
            continue
        for filled in zone.get("filled_polygons", []) or []:
            outline = filled.get("outline") or []
            if len(outline) < 3:
                continue
            layer = str(filled.get("layer") or zone.get("layer") or "")
            if layer:
                poured.setdefault(layer, []).append(_polygon_list(outline))
    return poured


#: Maximum chord sagitta when an arc is checked as a polyline.
_ARC_SAGITTA_MM = 0.005


def _arc_segments(arc: dict[str, Any], max_sagitta_mm: float = _ARC_SAGITTA_MM
                  ) -> list[tuple[Point, Point]]:
    """Chords of a start/mid/end arc with sagitta <= ``max_sagitta_mm`` (collinear -> 1 chord)."""
    s = _point_xy(arc.get("start") or {})
    e = _point_xy(arc.get("end") or {})
    mid = arc.get("mid")
    if not mid:
        return [(s, e)]
    m = _point_xy(mid)
    d = 2.0 * (s[0] * (m[1] - e[1]) + m[0] * (e[1] - s[1]) + e[0] * (s[1] - m[1]))
    if abs(d) < 1e-12:
        return [(s, e)]
    s2, m2, e2 = s[0] ** 2 + s[1] ** 2, m[0] ** 2 + m[1] ** 2, e[0] ** 2 + e[1] ** 2
    ux = (s2 * (m[1] - e[1]) + m2 * (e[1] - s[1]) + e2 * (s[1] - m[1])) / d
    uy = (s2 * (e[0] - m[0]) + m2 * (s[0] - e[0]) + e2 * (m[0] - s[0])) / d
    radius = math.hypot(s[0] - ux, s[1] - uy)
    a0 = math.atan2(s[1] - uy, s[0] - ux)
    ccw = (math.atan2(e[1] - uy, e[0] - ux) - a0) % math.tau
    if (math.atan2(m[1] - uy, m[0] - ux) - a0) % math.tau > ccw:
        ccw -= math.tau  # the mid point is on the clockwise side
    step = math.tau if radius <= max_sagitta_mm else 2.0 * math.acos(1.0 - max_sagitta_mm / radius)
    count = max(1, math.ceil(abs(ccw) / max(step, 1e-6)))
    points = [s] + [(ux + radius * math.cos(a0 + ccw * i / count),
                     uy + radius * math.sin(a0 + ccw * i / count)) for i in range(1, count)] + [e]
    return list(zip(points, points[1:]))


def keepout_layer_set(keepout: dict[str, Any], copper_layers: set[str] | list[str]) -> set[str]:
    """Every copper layer a keepout applies to (``layers`` plus ``layer``; ``*.Cu``/``F&B.Cu``)."""
    copper = set(copper_layers)
    names = [str(n) for n in (keepout.get("layers") or [])] + [str(keepout.get("layer") or "")]
    resolved: set[str] = set()
    for name in names:
        if name in {"*.Cu", "*"}:
            resolved |= copper
        elif name == "F&B.Cu":
            resolved |= {"F.Cu", "B.Cu"}
        elif name:
            resolved.add(name)
    return resolved


def _all_keepouts(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Board rule-area keepouts plus placed footprint keepouts (e.g. an antenna keepout)."""
    objects = graph.get("objects", {})
    keepouts = list(objects.get("keepouts", []) or [])
    for footprint in objects.get("footprints", []) or []:
        for keepout in footprint.get("footprint_keepouts") or []:
            outline = keepout.get("placed_outline") or keepout.get("outline") or []
            keepouts.append({**keepout, "outline": outline})
    return keepouts


class _Keepouts:
    """The keepout regions a site must stay out of that are no copper rule: a caller polygon
    (an antenna keepout) and a board rule area forbidding pours.  Copper rules are the engine's."""

    def __init__(self, graph: dict[str, Any], via_size_mm: float,
                 keepout_polygons_mm: list[list[Point]], include_board_keepout_objects: bool,
                 via_span_layers: list[str]):
        self.radius = via_size_mm / 2.0
        self.explicit = list(keepout_polygons_mm)
        span = set(via_span_layers)
        self.pours = [_polygon_list(keepout.get("outline") or [])
                      for keepout in (_all_keepouts(graph) if include_board_keepout_objects else [])
                      if (keepout.get("forbid") or {}).get("copperpour")
                      and keepout_layer_set(keepout, span) & span]

    def blocked(self, x: float, y: float) -> str | None:
        for polygon in self.pours:
            if len(polygon) >= 3 and point_polygon_distance((x, y), polygon) < self.radius:
                return "keepout"
        for polygon in self.explicit:
            if len(polygon) >= 3 and point_polygon_distance((x, y), polygon) < self.radius:
                return "explicit_keepout"
        return None


def _point_xy(value: dict[str, Any]) -> tuple[float, float]:
    return float(value.get("x_mm", 0.0)), float(value.get("y_mm", 0.0))


def _board_outline(graph: dict[str, Any]) -> list[Point] | None:
    outer = (graph.get("board") or {}).get("outline_geometry") or {}
    points = outer.get("outer") or []
    if len(points) < 3:
        return None
    return [(float(p["x_mm"]), float(p["y_mm"])) for p in points]


def _centroid_of(polygon: list[Point]) -> Point:
    xs = [p[0] for p in polygon]
    ys = [p[1] for p in polygon]
    return sum(xs) / len(xs), sum(ys) / len(ys)


def _polygon_stitch_candidates(polygon: list[Point], via_size_mm: float,
                               limit: int = 4096) -> tuple[list[Point], bool]:
    """Bounded centre-first samples; containment and collisions remain caller gates."""
    xs, ys = [p[0] for p in polygon], [p[1] for p in polygon]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    step = max(0.02, min(0.1, via_size_mm / 6.0))
    nx, ny = max(1, math.ceil((x1 - x0) / step)), max(1, math.ceil((y1 - y0) / step))
    limited = (nx + 1) * (ny + 1) + 2 > limit
    while (nx + 1) * (ny + 1) + 2 > limit:
        step *= 1.25
        nx, ny = max(1, math.ceil((x1 - x0) / step)), max(1, math.ceil((y1 - y0) / step))
    points = {(round(x0 + (x1 - x0) * ix / nx, 5),
               round(y0 + (y1 - y0) * iy / ny, 5))
              for ix in range(nx + 1) for iy in range(ny + 1)}
    points.update([(cx, cy), _centroid_of(polygon)])
    return sorted(points, key=lambda p: ((p[0] - cx) ** 2 + (p[1] - cy) ** 2,
                                         p[1], p[0])), limited


def _return_sites(centre: Point, radius: float):
    x, y = centre
    for r in (radius / 2, radius):
        for angle in range(8):
            theta = math.radians(angle * 45)
            yield x + r * math.cos(theta), y + r * math.sin(theta)
    steps = math.floor(radius * 10)
    offsets = sorted((i * i + j * j, i, j) for i in range(-steps, steps + 1)
                     for j in range(-steps, steps + 1) if i * i + j * j <= (radius * 10) ** 2)
    for _, i, j in offsets:
        yield x + i / 10, y + j / 10


def plan_stitching_vias(board: Path, net_name: str = "GND",
                        gnd_code: int | None = None,
                        spacing_mm: float | None = None,
                        max_concern_frequency_hz: float | None = None,
                        edge_ring_enabled: bool = True,
                        edge_ring_margin_mm: float = 1.0,
                        priority_footprint_refs: list[str] | None = None,
                        via_size_mm: float = DEFAULT_VIA_SIZE_MM,
                        via_drill_mm: float = DEFAULT_VIA_DRILL_MM,
                        layers: list[str] | None = None,
                        keepout_polygons_mm: list[list[list[float]]] | None = None,
                        include_board_keepout_objects: bool = True,
                        *, rules: RoutingRules) -> dict[str, Any]:
    """Compute a stitching-via plan for a filled GND pour (read-only).

    ``rules`` are the project rules the engine judges every site under.
    """
    board_path = Path(board)
    graph = read_pcb_graph(board_path)
    board = graph.get("board", {})
    copper_layers = board.get("copper_layers") or ["F.Cu", "B.Cu"]
    target_layers = [layer for layer in (layers or ["F.Cu", "B.Cu"])
                     if layer in copper_layers] or copper_layers[:2]

    if gnd_code is None:
        codes = {int(net.get("code", 0)) for net in graph.get("objects", {}).get("nets", [])
                 if str(net.get("name", "")).casefold() == net_name.casefold()}
        if len(codes) != 1:
            return {"success": False, "status": "unsupported",
                    "reason": "gnd_net_not_unique",
                    "net_name": net_name, "matched_codes": sorted(codes)}
        gnd_code = codes.pop()

    poured = _poured_polygons(graph, gnd_code)
    pour_layers = sorted(layer for layer in target_layers if poured.get(layer))
    copper = ReferenceCopper(graph, board_stackup(board_path))
    targets = list(transition_targets(graph, copper))
    if not pour_layers and not layers and targets:
        target_layers = list(copper_layers)
        pour_layers = sorted(poured)
    if not pour_layers and not targets:
        return {"success": False, "status": "unsupported",
                "reason": "no_filled_gnd_zone",
                "net_name": net_name, "gnd_code": gnd_code, "target_layers": target_layers}

    spacing = estimate_stitching_spacing_mm(max_concern_frequency_hz, via_drill_mm=via_drill_mm)
    # ``min_spacing_mm``/``max_spacing_mm`` describe the λ/20-λ/10 band the *estimate*
    # came from; they never clamp an explicit ``spacing_mm``.  Say which one produced
    # the pitch, so a caller that passed 1.5 does not read the band's 3.05 as a clamp.
    spacing["source"] = "estimated_from_frequency"
    if spacing_mm is not None and spacing_mm > 0:
        spacing["spacing_mm"] = float(spacing_mm)
        spacing["source"] = "explicit"
    pitch = spacing["spacing_mm"]

    explicit_keepouts = [[(float(p[0]), float(p[1])) for p in poly]
                         for poly in (keepout_polygons_mm or []) if len(poly) >= 3]
    keepouts = _Keepouts(graph, via_size_mm, explicit_keepouts, include_board_keepout_objects,
                         list(copper_layers))
    through = [copper_layers[0], copper_layers[-1]]

    def via(x: float, y: float) -> dict[str, Any]:
        return {"op": "add_via", "arguments": {"at": [x, y], "size_mm": via_size_mm,
                                               "drill_mm": via_drill_mm, "layers": through,
                                               "net": gnd_code}}

    def _inside_pour(x: float, y: float) -> bool:
        # A via must sit on the GND pour on every layer that is poured, so it ties
        # those pours together.  A layer with no GND pour contributes no check.
        #
        # "On the pour" for one layer means inside ANY of that layer's filled
        # polygons: a real fill is a set of disjoint islands (the r1 test board has
        # three on F.Cu), so requiring containment in every polygon -- as this did --
        # is unsatisfiable the moment a layer fills into more than one island, and
        # the planner silently returns count 0 on a perfectly stitchable board.
        return all(any(point_in_polygon((x, y), polygon, include_boundary=True) for polygon in poured[layer])
                   for layer in pour_layers)

    def _pour_boundary_margin(x: float, y: float) -> float:
        """Min distance from (x, y) to the boundary of the pour polygon containing it."""
        margin = math.inf
        for layer in pour_layers:
            for polygon in poured[layer]:
                if point_in_polygon((x, y), polygon, include_boundary=True):
                    margin = min(margin, polygon_boundary_distance((x, y), polygon))
        return margin

    # Filled contours already exclude foreign copper by its clearance. Require the
    # annulus to fit, without eroding the cleared pocket by clearance a second time.
    boundary_margin = via_size_mm / 2.0 + 1e-6
    # Same-net vias keep no copper clearance; their drills keep Board Setup hole-to-hole.
    accepted_spacing = max(via_size_mm, via_drill_mm + rules.min_hole_to_hole_mm)
    # The engine's verdict per site; a site not judged yet is recorded and refused.
    verdicts: dict[tuple[float, float], str | None] = {}
    asked: dict[tuple[float, float], Point] = {}

    def _blocked(x: float, y: float) -> str | None:
        key = (round(x, 5), round(y, 5))
        if key not in verdicts:
            asked[key] = (x, y)
            return "unjudged"
        return verdicts[key]

    dropped: dict[str, int] = {}
    accepted: list[Point] = []
    accepted_set: set[tuple[float, float]] = set()
    on_pour: dict[tuple[float, float], str | None] = {}

    engine_blockers = {}
    rejected = {}
    nearest = {}
    return_radius = thresholds(TRANSITION_CHECK)["return_radius_mm"]

    def planned_via(point):
        return {"position": {"x_mm": point[0], "y_mm": point[1]}, "via_type": "through",
                "size_mm": via_size_mm, "net_name": net_name}

    def serving_site(target):
        for other in graph["objects"].get("vias", []):
            if return_via_serves(target, copper, other):
                return _point_xy(other["position"]), "existing"
        for point in accepted:
            if return_via_serves(target, copper, planned_via(point)):
                return point, "planned"
        return None

    def _try(x: float, y: float, target=None) -> bool:
        key = (round(x, 5), round(y, 5))
        if key not in on_pour:
            on_pour[key] = ("outside_pour" if not pour_layers or not _inside_pour(x, y) else
                            "pour_boundary_margin" if _pour_boundary_margin(x, y) < boundary_margin
                            else None)
        reason = on_pour[key]
        if reason is None and key in accepted_set:
            reason = "duplicate_site"
        if reason is None and any(math.dist((x, y), point) < accepted_spacing for point in accepted):
            reason = "planned_via_spacing"
        if reason is None:
            reason = keepouts.blocked(x, y) or _blocked(x, y)
        if reason is None and target is not None and not return_via_serves(target, copper, planned_via((x, y))):
            reason = "return_plane_contact"
        if reason:
            dropped[reason] = dropped.get(reason, 0) + 1
            if target is not None:
                distance = math.dist(target.centre, (x, y))
                if distance < nearest.get(target.key, math.inf):
                    nearest[target.key] = distance
                    rejected[target.key] = {"position": [x, y],
                                            "blocker": (engine_blockers.get(key, reason)
                                                        if verdicts.get(key) == reason else reason)}
            return False
        accepted.append((x, y))
        accepted_set.add(key)
        return True

    def run() -> tuple[dict[str, int], int]:
        """Every stage of the pattern once, against the verdicts judged so far."""
        nearest.clear()
        rejected.clear()
        dropped.clear()
        accepted.clear()
        accepted_set.clear()
        # 1. Grid scatter over the union of the poured polygons.
        grid_points: list[Point] = []
        for layer in pour_layers:
            for polygon in poured[layer]:
                xs = [p[0] for p in polygon]
                ys = [p[1] for p in polygon]
                x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
                before = len(grid_points)
                ix = math.ceil(x0 / pitch)
                while ix * pitch <= x1:
                    iy = math.ceil(y0 / pitch)
                    while iy * pitch <= y1:
                        grid_points.append((round(ix * pitch, 5), round(iy * pitch, 5)))
                        iy += 1
                    ix += 1
                if len(grid_points) == before:
                    # The lattice is absolute (nodes at integer multiples of the pitch), so an
                    # island narrower than the pitch can contain no node at all.  Without this
                    # the island contributes neither a site nor a drop, and a caller reading
                    # ``count: 0`` cannot tell "pitch too coarse" from "everything collided".
                    dropped["pitch_exceeds_pour_extent"] = \
                        dropped.get("pitch_exceeds_pour_extent", 0) + 1
        for x, y in grid_points:
            _try(x, y)

        region_counts = {"grid": len(accepted)}
        grid_count = len(accepted)

        # A grid via or a via placed for another pair can already join both fills.
        for target in targets:
            if target.unserved_reason(net_name) is None and not serving_site(target):
                for x, y in _return_sites(target.centre, return_radius):
                    if _try(x, y, target):
                        break
        region_counts["signal_via_proximity"] = len(accepted) - grid_count

        # 3. Board edge ring.
        if edge_ring_enabled:
            outline = _board_outline(graph)
            if outline is not None:
                cx, cy = _centroid_of(outline)
                edge_before = len(accepted)
                for i in range(len(outline)):
                    a = outline[i]
                    b = outline[(i + 1) % len(outline)]
                    steps = max(1, int(math.ceil(_seg_len(a, b) / pitch)))
                    for k in range(steps + 1):
                        t = k / steps
                        bx = a[0] + (b[0] - a[0]) * t
                        by = a[1] + (b[1] - a[1]) * t
                        ddx, ddy = bx - cx, by - cy
                        dlen = math.hypot(ddx, ddy) or 1.0
                        _try(bx - ddx / dlen * edge_ring_margin_mm, by - ddy / dlen * edge_ring_margin_mm)
                region_counts["edge_ring"] = len(accepted) - edge_before
            else:
                dropped["no_board_outline"] = dropped.get("no_board_outline", 0) + 1

        # 4. Priority footprint fences around the refs the caller names.
        refs = set(priority_footprint_refs or [])
        footprints = graph.get("objects", {}).get("footprints", []) or []
        fence_before = len(accepted)
        for fp in footprints:
            ref = str(fp.get("reference", ""))
            if ref not in refs:
                continue
            bbox = fp.get("bbox")
            if isinstance(bbox, dict) and all(k in bbox for k in ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm")):
                cx = (bbox["min_x_mm"] + bbox["max_x_mm"]) / 2.0
                cy = (bbox["min_y_mm"] + bbox["max_y_mm"]) / 2.0
                half_diag = math.hypot(bbox["max_x_mm"] - bbox["min_x_mm"],
                                       bbox["max_y_mm"] - bbox["min_y_mm"]) / 2.0
                for angle in range(8):
                    theta = math.radians(angle * 45.0)
                    radius = half_diag + 0.5
                    _try(cx + radius * math.cos(theta), cy + radius * math.sin(theta))
        region_counts["priority_fence"] = len(accepted) - fence_before

        # 5. A coarse absolute grid can miss a small pad-bearing copper component.
        # Cover every still-unserved filled polygon using the same physical gates.
        existing_stitches = [_point_xy(via["position"])
                             for via in graph.get("objects", {}).get("vias", []) or []
                             if via.get("net") == gnd_code
                             and set(pour_layers).issubset(set(via.get("layers") or []))]
        fallback_before = len(accepted)
        for layer in pour_layers:
            for polygon in poured[layer]:
                if any(point_in_polygon(p, polygon, include_boundary=True) for p in existing_stitches + accepted):
                    continue
                candidates, limited = _polygon_stitch_candidates(polygon, via_size_mm)
                if not any(point_in_polygon((x, y), polygon, include_boundary=True) and _try(x, y) for x, y in candidates):
                    reason = "polygon_fallback_budget_limited" if limited else "polygon_fallback_no_legal_sample"
                    dropped[reason] = dropped.get(reason, 0) + 1
        region_counts["polygon_fallback"] = len(accepted) - fallback_before
        return region_counts, grid_count

    # A first pass refuses every site, so it visits every site any later pass can reach (a
    # stage tries more sites the fewer it has accepted); one request judges them all.
    run()
    sites = list(asked.values())
    for key, verdict in zip(asked, judge_candidates(
            board_path, graph, [[via(x, y)] for x, y in sites], rules=rules,
            timeout_s=routing_timeout_s())):
        verdicts[key] = None if verdict is None else str(verdict["kind"])
        if verdict:
            engine_blockers[key] = verdict
    # Revisit the pattern after a joint rejection so counts, replacement sites and target
    # coverage all describe the vias that can actually be replayed.
    while True:
        region_counts, grid_count = run()
        together = check_copper(board_path, graph, [via(x, y) for x, y in accepted], rules=rules,
                                timeout_s=routing_timeout_s()) if accepted else {}
        conflicts = together.get("findings") or []
        if not conflicts:
            break
        for finding in conflicts:
            point = accepted[int(finding["operation_index"])]
            key = tuple(round(v, 5) for v in point)
            verdicts[key] = "planned_via_conflict"
            engine_blockers[key] = {"step": "planned_via_conflict", **finding}

    rows = []
    for target in targets:
        served = serving_site(target)
        row = {"target_id": target.finding_id, "via_id": target.via["object_id"],
               "net": target.via["net_name"], "layers": list(target.layers),
               "position": list(target.centre), "status": "served" if served else "unserved"}
        if served:
            point, source = served
            row["served_by"] = {"position": list(point), "source": source,
                                "distance_mm": math.dist(target.centre, point)}
        else:
            row["reason"] = target.unserved_reason(net_name) or "no_legal_site_within_radius"
            if target.key in rejected:
                row["nearest_blocked"] = rejected[target.key]
        rows.append(row)
    accepted.sort(key=lambda p: (round(p[1], 4), round(p[0], 4)))
    return {
        "success": bool(pour_layers),
        **({} if pour_layers else {"status": "unsupported", "reason": "no_filled_gnd_zone"}),
        "net_name": net_name,
        "gnd_code": gnd_code,
        "pour_layers": pour_layers,
        "target_layers": target_layers,
        "spacing": spacing,
        "via": {"size_mm": via_size_mm, "drill_mm": via_drill_mm, "layers": through},
        "layer_change_targets": rows,
        "unserved_layer_changes": [row for row in rows if row["status"] == "unserved"],
        "points": [list(p) for p in accepted],
        "count": len(accepted),
        "region_counts": region_counts,
        "grid_count": grid_count,
        "dropped": dropped,
    }


def _seg_len(a: Point, b: Point) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])
