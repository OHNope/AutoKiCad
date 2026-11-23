"""Routing corridors reserved at placement: copper that routing will certainly need, before it exists.

The placement gate sees footprints and pads only.  A part can therefore pass it while sitting
exactly where a differential pair or a wide power trunk will have to run, and the conflict
surfaces only after that copper is routed (the Stamp-P4 camera adapter: four 0402s in a row
that the MIPI pairs and the 3V3 trunk then boxed in).  This module predicts those corridors from
intent that already exists and reserves them as keep-outs for *other* footprints' bodies:

* ``pin_field_escape`` -- the outward fan of every fine-pitch row and the two ends of a two-row
  field's channel (:func:`pcb_placement_fanout.pin_field_escape_regions`).  Owned by the field's
  footprint, so it moves and turns with it.
* ``differential_pair`` -- the pair's centreline as the routing engine's coarse planner
  finds it at the current placement, as wide as the coupled copper (two traces and the copper
  gap), when the semantic handoff (``pcb_guidance.special_net_classification``) or a declared
  special routing profile names the pair.  A profile's ``coupled_regions`` replace the planned
  path; its ``escape_regions`` add to it.  Without the engine, or when the planner finds no
  path, the corridor is the straight band between the terminals and says so (``geometry``).
* ``power_trunk`` -- a source-rooted spanning tree of straight bands at the rail's track width, for
  a ``power_tree`` rail whose netclass/budget width exceeds the default track width.
* ``signal_path`` -- a declared ``pcb_guidance.signal_paths`` trunk of class clock, high_speed or
  data: driver (or host) -> each series part -> the first receiver at the net's track width, each
  leg along the coarse planner's path like a pair (rec11: a straight band missed the L-shaped
  trunk a footprint keep-out forced), its straight band when it cannot plan one.  Only the
  chain's own parts are exempt: a branch part (pull-up, test point) on any
  trunk, its own included, is what this warns about (rec10: the shortening pass moved four
  pull-ups into the SD bus; rec9: a trunk ran through its own pull-up).

A corridor never keeps out the copper that owns it: every footprint with a pad on the corridor's
nets (and the pin field's own footprint) is exempt, except on a ``signal_path`` trunk, where only
the chain's own parts are.  Corridors are side-aware like envelopes: a
body only intrudes on a corridor whose layers include its side, and a through-hole part reaches
the other side only with its drilled pads.

Only ``differential_pair`` intrusions block (``BLOCKING_KINDS``): the pair's endpoints are fixed by
intent, the band is the minimum the coupled pair occupies, and a body on it forces a detour that
costs skew and coupling.  The other kinds warn, and the layout planners treat them as a soft cost
(``WARNING_CORRIDOR_COST_MM``): a fan-out region near a fine-pitch IC is where its decoupling parts
belong and tracks pass under courtyards (the access and field-capacity checks already block proven
copper seals), and a trunk's path is a straight-line estimate that routing may legitimately bend.
A fixed intruder (locked or anchored) never blocks: no move can clear it.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterator

from ..core.errors import KicadAutoError
from ..core.geometry import place_point, polygons_bbox
from . import pcb_routing_engine as engine
from .pcb_footprint_envelope import disk_polygon, stroke_polygon
from .pcb_placement_access import AccessRules, copper_layers_of
from .pcb_placement_fanout import PinClearance, pin_clearances, pin_field_escape_regions
from .pcb_routing_rules import resolve_routing_rules
from .pcb_placement_geometry import (_box_gap, _envelopes_collide, _fixed, _footprint_sides,
                                     _hole_polygons, _local_to_board)
from .pcb_board_constraints import project_edge_clearance_floor
from .pcb_design_rules import (board_design_rules, default_netclass_of, project_hole_rules,
                               project_sibling, read_netclasses, resolve_design_rules,
                               resolve_net_track_widths)
from .pcb_timing_budget import board_delays, pair_skew_budget, skew_limit_mm
from .pcb_semantic_inputs import (board_semantic_documents, semantic_power_tree,
                                  workspace_declared_pairs)
from .pcb_via_tiers import project_via_tiers
from ..sch.power_tree import SINK_ROLES, SOURCE_ROLES


CORRIDOR_SCHEMA = "pcb_routing_corridors.v1"
PIN_FIELD_ESCAPE = "pin_field_escape"
DIFFERENTIAL_PAIR = "differential_pair"
POWER_TRUNK = "power_trunk"
SIGNAL_PATH = "signal_path"
#: Declared path classes whose trunk is reserved; low-speed and analog paths route anywhere.
_TRUNK_CLASSES = frozenset({"clock", "high_speed", "data"})
#: Corridor kinds whose intrusion blocks the gate and that the layout planners keep clear.
BLOCKING_KINDS = frozenset({DIFFERENTIAL_PAIR})
#: What a body entering a warning corridor costs the layout planners and the shortening pass, in
#: millimetres of displacement or wire length: worth a detour, never a hard reject.
WARNING_CORRIDOR_COST_MM = 2.0
#: Coarse-lattice step bounds for planning a pair centreline (half the coupled width, clamped):
#: fine enough to find a channel between neighbouring pads, coarse enough to stay cheap.
PAIR_PATH_GRID_MM = (0.25, 0.5)
#: Planned pair paths kept across gate calls, keyed by the exact planner request.
_PAIR_PATH_CACHE: OrderedDict[str, tuple[list[list[tuple[float, float]]] | None, dict[str, Any]]] \
    = OrderedDict()
#: Bound on that cache and on each corridor's per-owner-placement shape cache.
_CACHE_LIMIT = 256
#: Bound on the rows the compact corridor summary carries.
SUMMARY_LIMIT = 12

Polygon = list[tuple[float, float]]


def _net_name(value: Any) -> str:
    return str(value or "").strip().lstrip("/")


def _positive(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and \
            math.isfinite(float(value)) and value > 0:
        return float(value)
    return None


def _region_polygon(region: Any) -> Polygon | None:
    """A special routing profile region (``bbox_mm`` or ``center_mm`` + ``radius_mm``)."""
    if not isinstance(region, dict):
        return None
    box = region.get("bbox_mm")
    if isinstance(box, (list, tuple)) and len(box) == 4:
        x0, y0, x1, y1 = (float(value) for value in box)
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    centre, radius = region.get("center_mm"), _positive(region.get("radius_mm"))
    if isinstance(centre, (list, tuple)) and len(centre) == 2 and radius is not None:
        return [(point["x_mm"], point["y_mm"]) for point in disk_polygon(
            {"x_mm": float(centre[0]), "y_mm": float(centre[1])}, radius, 16)]
    return None


def project_track_widths(board: Path, scalar: float | None
                         ) -> tuple[float | None, dict[str, float] | None, str]:
    """Project-netclass widths for the fan-out check: ``(default_width, per_net_map, source)``.

    ``default_width`` is the Default netclass ``track_width`` (``None`` without a readable
    ``.kicad_pro``).  ``per_net_map`` holds every net whose class width differs from the scalar
    actually used.  Any failure degrades to "no project evidence", never to an error: the gate
    must still run on a bare board.
    """
    try:
        project = project_sibling(board, ".kicad_pro")
        default_width: float | None = None
        if project is not None:
            entry = default_netclass_of(read_netclasses(project)) or {}
            value = entry.get("track_width")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                default_width = float(value)
        effective = scalar if scalar is not None else default_width
        if effective is None:
            return default_width, None, "none"
        resolved = resolve_net_track_widths(board, float(effective), None)
        return default_width, resolved.get("net_track_widths_mm"), str(resolved.get("source"))
    except Exception:  # noqa: BLE001 - project evidence is optional for the gate
        return None, None, "none"


def project_access_rules(board: Path) -> AccessRules:
    """The project floors the pad-access check runs at, with where each came from.

    The via is the project's Default netclass via (what routing will drop), the fine via the
    project's fine tier (``kicad_auto.via_tiers``), the minimum track width and hole rules come
    from Board Setup, the edge clearance is the DRC floor.
    """
    project = project_sibling(board, ".kicad_pro")
    via = resolve_design_rules(board, {"via_size_mm": None, "via_drill_mm": None})
    edge_clearance, edge_source = project_edge_clearance_floor(board)
    minimum = board_design_rules(project).get("min_track_width")
    holes = project_hole_rules(board, project)
    has_minimum = isinstance(minimum, (int, float)) and not isinstance(minimum, bool) and minimum > 0
    fine = (project_via_tiers(project) or {}).get("fine")
    return AccessRules(
        via_diameter_mm=via["values"]["via_size_mm"], via_drill_mm=via["values"]["via_drill_mm"],
        edge_clearance_mm=edge_clearance, hole_to_hole_mm=holes["min_hole_to_hole_mm"],
        hole_clearance_mm=holes["min_hole_clearance_mm"],
        min_track_width_mm=float(minimum) if has_minimum else None,
        fine_via=(fine["diameter_mm"], fine["drill_mm"]) if fine else None,
        sources={"via": via["sources"]["via_size_mm"], "edge_clearance": edge_source,
                 "fine_via": "project_via_tiers" if fine else "not_configured",
                 "min_track_width": "project_board_setup" if has_minimum else "netclass_width"})


def routing_corridors_for_board(board: Path, graph: dict[str, Any], clearance_mm: float
                                ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The corridors the gate reserves on ``board`` at the project widths, for the planners.

    The same inputs :func:`validate_placement` resolves without explicit width overrides, and the
    pairs last declared to the gate for this workspace, so an automatic placement keeps clear
    exactly what the gate will check.
    """
    default_width, net_widths, _ = project_track_widths(board, None)
    width = default_width if default_width is not None else float(clearance_mm)
    return build_routing_corridors(
        graph, clearance_mm=float(clearance_mm),
        pin_clearance=pin_clearances(board, graph, resolve_routing_rules(
            board, graph, clearance_mm=float(clearance_mm))), track_width_mm=width,
        default_track_width_mm=width, net_track_widths_mm=net_widths,
        access_rules=project_access_rules(board), intent=routing_intent(board))


def routing_intent(board: Path, declared_pairs: list[dict[str, Any]] | None = None
                   ) -> dict[str, Any]:
    """The pairs and rails the corridors are built from, with where each came from.

    ``declared_pairs`` (``[{nets: [positive, negative], profile}]``, the shape the special router
    and the pair evaluator take) win over the semantic handoff for the same nets; ``None`` reads
    the pairs last declared for ``board``'s workspace
    (:func:`pcb_semantic_inputs.workspace_declared_pairs`).  The handoff is read from the
    generation workspace that owns ``board``; outside one there is none.

    Pair spacing is carried as the copper gap.  Each source states its own meaning once:
    ``pcb_guidance``'s ``target_spacing_mm`` is the gap, a special routing profile's is the
    centre-to-centre pitch; the pitch becomes a gap once the trace width is known.
    """

    pairs: dict[frozenset[str], dict[str, Any]] = {}
    delays: list[Any] = []

    def skew_limit(source: dict[str, Any]) -> float:
        # The pair's time budget as the length mismatch a route may leave (pcb_timing_budget).
        delays[:] = delays or [board_delays(board)]
        return skew_limit_mm(pair_skew_budget(source, delays[0]), delays[0])

    documents = board_semantic_documents(board)
    guidance = documents.get("pcb_guidance") or {}
    for item in guidance.get("special_net_classification") or []:
        if not isinstance(item, dict) or item.get("kind") != "differential_pair":
            continue
        nets = [_net_name(item.get("positive_net")), _net_name(item.get("negative_net"))]
        if not all(nets):
            continue
        pairs[frozenset(nets)] = {
            "pair_id": str(item.get("pair_id") or "/".join(nets)), "nets": nets,
            "trace_width_mm": _positive(item.get("trace_width_mm")),
            "gap_mm": _positive(item.get("target_spacing_mm")), "pitch_mm": None,
            "skew_limit_mm": skew_limit(item),
            "layer": item.get("signal_layer"), "coupled": [], "escape": [],
            "source": "pcb_guidance.special_net_classification"}
    if declared_pairs is None:
        declared_pairs, declared = workspace_declared_pairs(board)
    else:
        declared = {"status": "given", "pair_count": len(declared_pairs)}
    for item in declared_pairs:
        nets = [_net_name(name) for name in (item or {}).get("nets") or []]
        if len(nets) != 2 or not all(nets):
            raise ValueError("declared_pairs items need nets [positive_net, negative_net]")
        profile = item.get("profile") or {}
        regions = {key: [polygon for polygon in map(_region_polygon, profile.get(key) or [])
                         if polygon] for key in ("coupled_regions", "escape_regions")}
        pairs[frozenset(nets)] = {
            "pair_id": str(profile.get("profile_id") or "/".join(nets)), "nets": nets,
            "trace_width_mm": _positive(profile.get("trace_width_mm")), "gap_mm": None,
            "pitch_mm": _positive(profile.get("target_spacing_mm")),
            "skew_limit_mm": skew_limit(profile),
            "pair_ends": profile.get("pair_ends"),
            "pair_nodes": profile.get("pair_nodes"), "pair_legs": profile.get("pair_legs"),
            "layer": None,
            "coupled": regions["coupled_regions"], "escape": regions["escape_regions"],
            "source": "declared_pairs"}
    rails = []
    tree = semantic_power_tree(documents) or {}
    ground = _net_name(tree.get("ground_net"))
    for rail in tree.get("rails") or []:
        if not isinstance(rail, dict) or not _net_name(rail.get("net")) or \
                _net_name(rail.get("net")) == ground:
            continue
        pins = [(pin, "source") for pin in rail.get("source_pins") or []
                if isinstance(pin, dict) and pin.get("role") in SOURCE_ROLES]
        pins += [(pin, "sink") for pin in rail.get("sink_pins") or []
                 if isinstance(pin, dict) and pin.get("role") in SINK_ROLES]
        pins += [({"reference": item.get("reference"), "pin": item.get("power_pin")}, "sink")
                 for item in rail.get("decoupling") or [] if isinstance(item, dict)]
        rails.append({"rail_id": str(rail.get("rail_id") or rail.get("net")),
                      "net": _net_name(rail.get("net")),
                      "pins": [(str(pin.get("reference") or ""), str(pin.get("pin") or ""), role)
                               for pin, role in pins],
                      "track_width_mm": _positive(rail.get("track_width_mm")),
                      "source": "power_tree"})
    paths = []
    for path in guidance.get("signal_paths") or []:
        if not isinstance(path, dict) or path.get("class") not in _TRUNK_CLASSES:
            continue
        anchor = str(path.get("driver") or path.get("host") or "")
        receivers = [str(item) for item in path.get("receivers") or []]
        if "." not in anchor or not receivers:
            continue
        series = [(str(item.get("ref")), str(item.get("driver_side_pin")))
                  for item in path.get("series_elements") or [] if isinstance(item, dict)]
        paths.append({"path_id": str(path.get("path_id")),
                      "anchor": tuple(anchor.split(".", 1)), "series": series,
                      "receiver": tuple(receivers[0].split(".", 1)),
                      "source": "pcb_guidance.signal_paths"})
    return {"pairs": sorted(pairs.values(), key=lambda item: item["pair_id"]), "rails": rails,
            "signal_paths": paths, "declared_pairs": declared}


def _inverse(point: tuple[float, float], footprint: dict[str, Any]) -> tuple[float, float]:
    """Board coordinates back into ``footprint``'s local frame (the inverse of ``place_point``)."""
    position = footprint["position"]
    return place_point(point[0] - position["x_mm"], point[1] - position["y_mm"], (0.0, 0.0),
                       -float(footprint["rotation_deg"]))


def _local(pad: dict[str, Any]) -> tuple[float, float]:
    local = pad.get("local_position") or {}
    return float(local.get("x_mm", 0.0)), float(local.get("y_mm", 0.0))


def _sides(layers: list[str]) -> list[str]:
    return sorted({"F" for layer in layers if layer == "F.Cu"} |
                  {"B" for layer in layers if layer == "B.Cu"})


def _spanning_segments(points: list[tuple[float, float]], roots: list[int]
                       ) -> list[tuple[int, int]]:
    """Prim's tree over ``points`` grown from ``roots`` (index 0 when none)."""
    if len(points) < 2:
        return []
    inside = set(roots or [0])
    edges: list[tuple[int, int]] = []
    while len(inside) < len(points):
        _, first, second = min((math.dist(points[a], points[b]), a, b)
                               for a in inside for b in range(len(points)) if b not in inside)
        inside.add(second)
        edges.append((first, second))
    return edges


def _band_corridor(kind: str, corridor_id: str, label: str, source: str, nets: list[str],
                   net_codes: set[int], layers: list[str], width: float,
                   anchors: list[tuple[str, tuple[float, float], tuple[float, float]]],
                   roots: list[int], board_pads: list[dict[str, Any]],
                   references: dict[str, str]) -> dict[str, Any]:
    """A corridor of straight bands between footprint-local anchors."""
    edges = _spanning_segments([board for _, _, board in anchors], roots)
    owners = sorted({footprint for footprint, _, _ in anchors})
    exempt = sorted({pad["footprint_id"] for pad in board_pads
                     if int(pad.get("net", 0) or 0) in net_codes} | set(owners))
    return {
        "corridor_id": corridor_id, "kind": kind, "label": label, "source": source,
        "blocking": kind in BLOCKING_KINDS, "nets": nets, "layers": layers,
        "sides": _sides(layers), "copper_width_mm": round(width, 6),
        "owner_footprint_ids": owners,
        "owner_references": sorted({references.get(item, "") for item in owners}),
        "exempt_footprint_ids": exempt,
        "segments": [{"from": [anchors[first][0], *anchors[first][1]],
                      "to": [anchors[second][0], *anchors[second][1]]}
                     for first, second in edges if anchors[first][0] != anchors[second][0]],
        "local_polygons": [], "static_polygons": [],
    }


def _align_terminal_leg(path: list[tuple[float, float]], grid: float) -> None:
    """Put the first lattice leg of ``path`` on its terminal's line, in place.

    The lattice rounds a terminal off its true coordinate by up to half a cell; left there, the
    whole leg leaving the terminal runs that far off the pair's real centreline.
    """
    if len(path) < 3:
        return
    terminal, first, second = path[0], path[1], path[2]
    for axis in (0, 1):
        if abs(first[axis] - second[axis]) < 1e-9 and \
                abs(terminal[axis] - first[axis]) <= grid / 2 + 1e-9:
            path[1] = (terminal[0], first[1]) if axis == 0 else (first[0], terminal[1])
            path[2] = (terminal[0], second[1]) if axis == 0 else (second[0], terminal[1])
            return


class _PairPath:
    """The coarse corridor planner's centreline for one pair, planned per placement of its owners.

    The pair is planned as one net between synthetic terminals at the pair-pad centroid of each
    owner footprint, at the full coupled width, so the centreline keeps the whole pair clear of
    obstacles.  What a pair must route around stays in: board outline and cutouts, keep-outs,
    other nets' copper and the pads of fixed footprints that do not own the pair.  Left out are
    the pair's own pads and copper, the owners' other pads (the pair leaves its own pin field
    split or necked down, which the pin-field checks judge, not at the coupled width), and the pads
    of every *movable* footprint that does not own the pair: the path follows where the pair
    would naturally run, and a part sitting there is then reported as an intruder instead of being
    routed around.
    """

    def __init__(self, graph: dict[str, Any], *, owners: list[str],
                 anchors: list[tuple[str, tuple[float, float]]], net: int, net_name: str,
                 net_codes: set[int], width: float, clearance: float, layers: list[str],
                 access_rules: AccessRules | None) -> None:
        objects = graph["objects"]
        self.owners, self.anchors = owners, anchors
        self.net, self.net_name, self.layers = net, net_name, layers

        def foreign(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [item for item in items or [] if int(item.get("net", 0) or 0) not in net_codes]

        self.pads = [pad for pad in foreign(objects["pads"]) if pad["footprint_id"] not in owners]
        self.footprints = {item["object_id"]: item for item in objects["footprints"]}
        # No source hash: a plan depends on the geometry sent, not on unrelated board edits.
        self.base = {
            "schema_version": graph.get("schema_version"), "source": {}, "board": graph["board"],
            "objects": {"nets": [], "zones": [], "keepouts": objects.get("keepouts") or [],
                        "board_edges": objects.get("board_edges") or [],
                        "tracks": foreign(objects.get("tracks")),
                        "arcs": foreign(objects.get("arcs")),
                        "vias": foreign(objects.get("vias"))}}
        grid = min(PAIR_PATH_GRID_MM[1], max(PAIR_PATH_GRID_MM[0], width / 2))
        self.params = {"coarse_grid_mm": round(grid, 3), "layers": layers,
                       "allow_vias": len(layers) > 1, "max_iterations": 1}
        # The engine's complete rule block; no board edge or hole-to-hole rule here.
        self.rules = {
            "track_width_mm": width, "clearance_mm": clearance, "min_clearance_mm": 0.0,
            "via_size_mm": access_rules.via_diameter_mm if access_rules else 0.6,
            "via_drill_mm": access_rules.via_drill_mm if access_rules else 0.3,
            "min_hole_to_hole_mm": 0.0,
            "min_hole_clearance_mm": (access_rules.hole_clearance_mm or 0.0) if access_rules else 0.0,
            "edge_clearance_mm": 0.0, "zones_block": False,
            "thermal_min_spokes": engine.KICAD_DEFAULT_MIN_SPOKES}
        self.fixed: frozenset[str] | None = None

    def __deepcopy__(self, memo: dict[int, Any]) -> "_PairPath":
        return self  # immutable inputs; plans are cached by everything they depend on

    def __call__(self, poses: dict[str, dict[str, float]], footprints: dict[str, dict[str, Any]]
                 ) -> tuple[list[list[tuple[float, float]]] | None, dict[str, Any]]:
        """``(polylines, status)`` at ``poses``; ``None`` polylines mean "use the straight band".

        Which footprints are fixed is read on first use, after the caller bound its anchors;
        callers cache the result per owner pose (:func:`_placed`).
        """
        if self.fixed is None:
            self.fixed = frozenset(object_id for object_id, footprint in footprints.items()
                                   if object_id not in self.owners and _fixed(footprint))
        return self._plan(poses, self.fixed)

    def _plan(self, poses: dict[str, dict[str, float]], fixed: frozenset[str]
              ) -> tuple[list[list[tuple[float, float]]] | None, dict[str, Any]]:
        if engine.binary_path() is None:
            return None, {"geometry": "straight_band",
                          "fallback_reason": "routing_engine_unavailable"}

        def placed(object_id: str, local: tuple[float, float]) -> dict[str, float]:
            x, y = _local_to_board(local[0], local[1], poses[object_id])
            return {"x_mm": round(x, 6), "y_mm": round(y, 6)}

        pads = [pad for pad in self.pads if pad["footprint_id"] in fixed]
        footprints = []
        for object_id in sorted(set(self.owners) | fixed):
            footprint = self.footprints.get(object_id)
            if footprint is None or object_id not in poses:
                continue
            keepouts = footprint.get("footprint_keepouts") or []
            if object_id in self.owners:
                keepouts = [{**item, "placed_outline": [
                    placed(object_id, (float(point["x_mm"]), float(point["y_mm"])))
                    for point in item.get("outline") or []]} for item in keepouts]
            footprints.append({"object_id": object_id, "reference": footprint.get("reference"),
                               "position": {key: poses[object_id][key] for key in ("x_mm", "y_mm")},
                               "bbox": footprint.get("bbox") if object_id in fixed else None,
                               "footprint_keepouts": keepouts})
        terminals = []
        for index, (owner, local) in enumerate(self.anchors):
            terminals.append({
                "object_id": f"pair-terminal:{index}", "footprint_id": owner,
                "pad_type": "smd", "shape": "circle", "position": placed(owner, local),
                "size": {"x_mm": self.rules["track_width_mm"],
                         "y_mm": self.rules["track_width_mm"]},
                "rotation_deg": 0.0, "layers": self.layers, "net": self.net,
                "net_name": self.net_name, "drill": None})
        graph = {**self.base, "objects": {**self.base["objects"], "pads": pads + terminals,
                                          "footprints": footprints}}
        groups = [[terminal["object_id"] for terminal in terminals]]
        request_key = hashlib.sha256(json.dumps(
            [graph, groups, self.params, self.rules], sort_keys=True, default=str).encode()).hexdigest()
        if request_key in _PAIR_PATH_CACHE:
            _PAIR_PATH_CACHE.move_to_end(request_key)
            return _PAIR_PATH_CACHE[request_key]
        try:
            plan = engine.plan_global_routes(graph, groups, rules=self.rules, timeout_s=60.0,
                                             **self.params)
        except (KicadAutoError, ValueError, OSError) as exc:
            result: tuple[list[list[tuple[float, float]]] | None, dict[str, Any]] = (
                None, {"geometry": "straight_band",
                       "fallback_reason": f"coarse_planner_error: {str(exc)[:160]}"})
        else:
            result = self._polylines(plan, terminals)
        _PAIR_PATH_CACHE[request_key] = result
        while len(_PAIR_PATH_CACHE) > _CACHE_LIMIT:
            _PAIR_PATH_CACHE.popitem(last=False)
        return result

    def _polylines(self, plan: dict[str, Any], terminals: list[dict[str, Any]]
                   ) -> tuple[list[list[tuple[float, float]]] | None, dict[str, Any]]:
        at = {terminal["object_id"]: (terminal["position"]["x_mm"], terminal["position"]["y_mm"])
              for terminal in terminals}
        polylines: list[list[tuple[float, float]]] = []
        for net in plan.get("nets") or []:
            for connection in net.get("connections") or []:
                runs = [[(float(x), float(y)) for x, y in run.get("points") or []]
                        for run in connection.get("corridors") or []]
                runs = [run for run in runs if run]
                if not runs:
                    continue
                # The coarse runs start and end on lattice cells; the band reaches the terminals.
                runs[0].insert(0, at[connection["start_pad_id"]])
                runs[-1].append(at[connection["end_pad_id"]])
                _align_terminal_leg(runs[0], self.params["coarse_grid_mm"])
                if len(runs) > 1 or len(runs[-1]) > 4:
                    runs[-1].reverse()
                    _align_terminal_leg(runs[-1], self.params["coarse_grid_mm"])
                    runs[-1].reverse()
                polylines.extend(runs)
        if not polylines:
            return None, {"geometry": "straight_band", "fallback_reason": (
                f"coarse_planner_no_path: {plan.get('status')}"
                + (f"/{plan['failure_kind']}" if plan.get("failure_kind") else ""))}
        return polylines, {"geometry": "coarse_path", "planner_status": plan.get("status"),
                           "coarse_grid_mm": (plan.get("metrics") or {}).get("coarse_grid_mm")}


class _ChainPath:
    """A signal path's legs, each planned like a pair path; a leg without one is straight."""

    def __init__(self, legs: list[_PairPath]) -> None:
        self.legs = legs

    def __deepcopy__(self, memo: dict[int, Any]) -> "_ChainPath":
        return self

    def __call__(self, poses: dict[str, dict[str, float]], footprints: dict[str, dict[str, Any]]
                 ) -> tuple[list[list[tuple[float, float]]] | None, dict[str, Any]]:
        polylines: list[list[tuple[float, float]]] = []
        fallbacks: list[str] = []
        for leg in self.legs:
            lines, status = leg(poses, footprints)
            if lines is None:
                fallbacks.append(str(status.get("fallback_reason")))
                lines = [[_local_to_board(local[0], local[1], poses[owner])
                          for owner, local in leg.anchors]]
            polylines.extend(lines)
        if len(fallbacks) == len(self.legs):
            return None, {"geometry": "straight_band", "fallback_reason": fallbacks[0]}
        return polylines, {"geometry": "coarse_path", **(
            {"straight_legs": len(fallbacks), "fallback_reason": fallbacks[0]} if fallbacks else {})}


def build_routing_corridors(graph: dict[str, Any], *, clearance_mm: float,
                            pin_clearance: PinClearance, track_width_mm: float,
                            default_track_width_mm: float,
                            net_track_widths_mm: dict[str, float] | None,
                            access_rules: AccessRules | None, intent: dict[str, Any]
                            ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Every corridor on the board and the intent items that produced none, with the reason.

    Geometry is stored relative to its owners (footprint-local anchors and outlines) so the same
    corridor follows a footprint through a planner's candidate poses; :func:`corridor_polygons`
    places it.  ``net_track_widths_mm`` is keyed by ``str(net_code)``.
    """
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    references = {key: str(item.get("reference", "")) for key, item in footprints.items()}
    copper = graph.get("board", {}).get("copper_layers") or ["F.Cu", "B.Cu"]
    pads = graph["objects"]["pads"]
    by_net: dict[str, list[dict[str, Any]]] = {}
    by_pin: dict[tuple[str, str], dict[str, Any]] = {}
    for pad in pads:
        if int(pad.get("net", 0) or 0) > 0:
            by_net.setdefault(_net_name(pad.get("net_name")), []).append(pad)
        by_pin.setdefault((str(pad.get("reference") or references.get(pad["footprint_id"], "")),
                           str(pad.get("number"))), pad)
    widths = net_track_widths_mm or {}

    def net_width(pad: dict[str, Any]) -> float:
        return float(widths.get(str(int(pad.get("net", 0) or 0)), track_width_mm))

    corridors: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for region in pin_field_escape_regions(graph, track_width_mm=track_width_mm,
                                           clearance=pin_clearance,
                                           net_track_widths_mm=net_track_widths_mm,
                                           access_rules=access_rules):
        owner = footprints[region["footprint_id"]]
        reference = references[owner["object_id"]]
        side = region["direction"] or "ends"
        pins = region["pad_numbers"]
        corridors.append({
            "corridor_id": (f"escape:{reference}:{region['region']}:{side}:"
                            f"{pins[0]}-{pins[-1]}"),
            "kind": PIN_FIELD_ESCAPE,
            "label": (f"{reference} pins {pins[0]}..{pins[-1]} "
                      + (f"outward fan ({side})" if region["direction"] else
                         "between-rows channel ends")),
            "source": "pad_geometry", "blocking": PIN_FIELD_ESCAPE in BLOCKING_KINDS,
            "nets": region["net_names"], "layers": region["layers"],
            "sides": _sides(region["layers"]),
            "owner_footprint_ids": [owner["object_id"]], "owner_references": [reference],
            "exempt_footprint_ids": [owner["object_id"]],
            "segments": [], "static_polygons": [],
            "local_polygons": [{"footprint_id": owner["object_id"], "points": [
                list(_inverse(corner, owner)) for corner in ((x0, y0), (x1, y0), (x1, y1),
                                                             (x0, y1))]}
                               for x0, y0, x1, y1 in region["boxes"]],
        })

    for pair in intent.get("pairs") or []:
        positive, negative = (by_net.get(name, []) for name in pair["nets"])
        if not positive or not negative:
            skipped.append({"kind": DIFFERENTIAL_PAIR, "id": pair["pair_id"],
                            "reason": "pair_nets_not_on_board"})
            continue
        members = positive + negative
        terminals: dict[str, list[dict[str, Any]]] = {}
        for pad in members:
            terminals.setdefault(pad["footprint_id"], []).append(pad)
        width = pair["trace_width_mm"] or net_width(positive[0])
        # One spacing unit for sizing: the copper gap (a profile's pitch less the trace width).
        gap = pair["gap_mm"] or (pair["pitch_mm"] - width
                                 if pair["pitch_mm"] and pair["pitch_mm"] > width else None)
        gap = gap or clearance_mm
        copper_width = 2 * width + gap
        layers = ([pair["layer"]] if pair["layer"] in copper else
                  sorted({layer for pad in members for layer in copper_layers_of(pad, copper)}))
        anchors = []
        for footprint_id, group in sorted(terminals.items()):
            local = [_local(pad) for pad in group]
            board = [(pad["position"]["x_mm"], pad["position"]["y_mm"]) for pad in group]
            anchors.append((footprint_id,
                            (sum(x for x, _ in local) / len(local),
                             sum(y for _, y in local) / len(local)),
                            (sum(x for x, _ in board) / len(board),
                             sum(y for _, y in board) / len(board))))
        net_codes = {int(pad.get("net", 0) or 0) for pad in members}
        corridor = _band_corridor(
            DIFFERENTIAL_PAIR, f"pair:{pair['pair_id']}",
            f"{pair['pair_id']} {pair['nets'][0]}/{pair['nets'][1]}", pair["source"],
            pair["nets"], net_codes, layers, copper_width, anchors, [], pads, references)
        corridor.update({"trace_width_mm": round(width, 6), "gap_mm": round(gap, 6),
                         "geometry": "straight_band"})
        if pair["coupled"]:
            corridor["segments"] = []
            corridor["geometry"] = "profile_coupled_regions"
        elif corridor["segments"]:
            plan_layers = [layer for layer in layers if layer in {"F.Cu", "B.Cu"}] or layers
            corridor["path_planner"] = _PairPath(
                graph, owners=corridor["owner_footprint_ids"],
                anchors=[(owner, local) for owner, local, _ in anchors],
                net=int(positive[0]["net"]), net_name=_net_name(positive[0].get("net_name")),
                net_codes=net_codes, width=copper_width, clearance=clearance_mm,
                layers=plan_layers, access_rules=access_rules)
        corridor["static_polygons"] = [[list(point) for point in polygon]
                                       for polygon in pair["coupled"] + pair["escape"]]
        if not corridor["segments"] and not corridor["static_polygons"]:
            skipped.append({"kind": DIFFERENTIAL_PAIR, "id": pair["pair_id"],
                            "reason": "single_terminal_footprint"})
            continue
        corridors.append(corridor)

    for rail in intent.get("rails") or []:
        rail_pads = by_net.get(rail["net"], [])
        # The rail's own budget width: the power tree's, or its netclass/explicit per-net width.
        # A rail with neither runs at the default width and needs no reserved trunk.
        width = max([rail["track_width_mm"] or 0.0] +
                    [float(widths[str(int(pad.get("net", 0) or 0))]) for pad in rail_pads[:1]
                     if str(int(pad.get("net", 0) or 0)) in widths])
        if not rail_pads or width <= default_track_width_mm + 1e-9:
            skipped.append({"kind": POWER_TRUNK, "id": rail["rail_id"],
                            "reason": "rail_not_on_board" if not rail_pads else
                            "width_not_above_default"})
            continue
        anchors, roots, seen = [], [], set()
        for reference, number, role in rail["pins"]:
            pad = by_pin.get((reference, number))
            if pad is None or _net_name(pad.get("net_name")) != rail["net"] or \
                    pad["object_id"] in seen:
                continue
            seen.add(pad["object_id"])
            if role == "source":
                roots.append(len(anchors))
            anchors.append((pad["footprint_id"], _local(pad),
                            (pad["position"]["x_mm"], pad["position"]["y_mm"])))
        corridor = _band_corridor(
            POWER_TRUNK, f"trunk:{rail['rail_id']}", f"{rail['net']} trunk {width:g} mm",
            rail["source"], [rail["net"]], {int(rail_pads[0].get("net", 0) or 0)},
            sorted({layer for pad in rail_pads for layer in copper_layers_of(pad, copper)
                    if layer in {"F.Cu", "B.Cu"}}), width, anchors, roots, pads, references)
        if not corridor["segments"]:
            skipped.append({"kind": POWER_TRUNK, "id": rail["rail_id"],
                            "reason": "fewer_than_two_endpoint_footprints"})
            continue
        corridors.append(corridor)

    for path in intent.get("signal_paths") or []:
        chain = [by_pin.get(path["anchor"])]
        for reference, pin in path["series"]:
            entry = by_pin.get((reference, pin))
            exit_pad = next((pad for pad in pads if entry is not None
                             and pad["footprint_id"] == entry["footprint_id"]
                             and pad["object_id"] != entry["object_id"]
                             and int(pad.get("net", 0) or 0) > 0), None)
            chain += [entry, exit_pad]
        chain.append(by_pin.get(path["receiver"]))
        if any(pad is None for pad in chain):
            skipped.append({"kind": SIGNAL_PATH, "id": path["path_id"],
                            "reason": "path_pins_not_on_board"})
            continue
        anchors = [(pad["footprint_id"], _local(pad), (pad["position"]["x_mm"],
                                                       pad["position"]["y_mm"])) for pad in chain]
        corridor = _band_corridor(
            SIGNAL_PATH, f"path:{path['path_id']}", f"{path['path_id']} trunk", path["source"],
            sorted({_net_name(pad.get("net_name")) for pad in chain}),
            {int(pad.get("net", 0) or 0) for pad in chain},
            sorted({layer for pad in chain for layer in copper_layers_of(pad, copper)
                    if layer in {"F.Cu", "B.Cu"}}),
            max(net_width(pad) for pad in chain), anchors, [0], pads, references)
        # Only the chain's own parts may sit on the trunk.  A branch part shares the path's net
        # but not its line: a pull-up on its own trunk is the rec9 failure, so it warns too.
        corridor["exempt_footprint_ids"] = list(corridor["owner_footprint_ids"])
        if not corridor["segments"]:
            skipped.append({"kind": SIGNAL_PATH, "id": path["path_id"],
                            "reason": "fewer_than_two_endpoint_footprints"})
            continue
        # Each leg (driver -> series entry, series exit -> next, ... -> receiver) is one net.
        corridor["geometry"] = "straight_band"
        legs = [
            _PairPath(graph, owners=sorted({start["footprint_id"], end["footprint_id"]}),
                      anchors=[(pad["footprint_id"], _local(pad)) for pad in (start, end)],
                      net=int(start.get("net", 0) or 0), net_name=_net_name(start.get("net_name")),
                      net_codes={int(start.get("net", 0) or 0)}, width=net_width(start),
                      clearance=clearance_mm, access_rules=access_rules,
                      layers=[layer for layer in corridor["layers"]] or ["F.Cu"])
            for start, end in zip(chain[0::2], chain[1::2])
            if start["footprint_id"] != end["footprint_id"]]
        if legs:
            corridor["path_planner"] = _ChainPath(legs)
        corridors.append(corridor)
    return corridors, skipped


def _anchor(value: list[Any], poses: dict[str, dict[str, float]]) -> tuple[float, float] | None:
    pose = poses.get(value[0])
    return None if pose is None else _local_to_board(float(value[1]), float(value[2]), pose)


def _owner_pose_key(corridor: dict[str, Any], poses: dict[str, dict[str, float]]) -> tuple:
    return tuple((round(poses[owner]["x_mm"], 4), round(poses[owner]["y_mm"], 4),
                  round(float(poses[owner]["rotation_deg"]) % 360.0, 3))
                 if owner in poses else None for owner in corridor["owner_footprint_ids"])


def _placed(corridor: dict[str, Any], poses: dict[str, dict[str, float]],
            footprints: dict[str, dict[str, Any]]
            ) -> tuple[list[Polygon], dict[str, Any], tuple[float, float, float, float] | None]:
    """The corridor placed at ``poses``, how its shape was obtained, and its bounding box.

    Owner-local outlines and profile regions as given; a pair's band along its planned path, or
    along the straight segments between its terminals when no path was planned (the status says
    why).  ``footprints`` decides which bodies a pair path may run through (movable ones).  The
    shape depends on the owners' poses only, and is cached per owner placement.
    """
    cache = corridor.setdefault("placed_cache", {})
    key = _owner_pose_key(corridor, poses)
    if key in cache:
        return cache[key]
    polygons: list[Polygon] = [[(float(x), float(y)) for x, y in polygon]
                               for polygon in corridor.get("static_polygons") or []]
    for item in corridor.get("local_polygons") or []:
        pose = poses.get(item["footprint_id"])
        if pose is not None:
            polygons.append([_local_to_board(float(x), float(y), pose)
                             for x, y in item["points"]])
    status = {"geometry": corridor["geometry"]} if "geometry" in corridor else {}
    planner = corridor.get("path_planner")
    paths, status = planner(poses, footprints) if planner is not None else (None, status)
    if paths is None:
        paths = []
        for segment in corridor.get("segments") or []:
            start, end = _anchor(segment["from"], poses), _anchor(segment["to"], poses)
            if start is not None and end is not None:
                paths.append([start, end])
    for path in paths:
        for start, end in zip(path, path[1:]):
            band = stroke_polygon({"x_mm": start[0], "y_mm": start[1]},
                                  {"x_mm": end[0], "y_mm": end[1]}, corridor["copper_width_mm"])
            polygons.append([(point["x_mm"], point["y_mm"]) for point in band])
    if len(cache) >= _CACHE_LIMIT:
        cache.clear()
    cache[key] = (polygons, status, polygons_bbox(polygons) if polygons else None)
    return cache[key]


def corridor_polygons(corridor: dict[str, Any], poses: dict[str, dict[str, float]],
                      footprints: dict[str, dict[str, Any]]) -> list[Polygon]:
    """The corridor's polygons at ``poses`` (see :func:`_placed`)."""
    return _placed(corridor, poses, footprints)[0]


def intruder_polygons(corridor: dict[str, Any], footprint: dict[str, Any],
                      pose: dict[str, float], envelope: list[Polygon]) -> list[Polygon]:
    """What of ``footprint`` must keep clear of ``corridor``; empty when it is exempt.

    The envelope on a side the corridor runs on; on the other side only drilled pads reach it.
    """
    if footprint["object_id"] in corridor["exempt_footprint_ids"] or not corridor["sides"]:
        return []
    if _footprint_sides(footprint) & set(corridor["sides"]):
        return envelope
    return _hole_polygons(pose, footprint)


def _intrusions(corridors: list[dict[str, Any]] | None, footprints: dict[str, dict[str, Any]],
                poses: dict[str, dict[str, float]], object_id: str, polygons: list[Polygon],
                clearance: float, placed_ids: set[str] | None, blocking: bool
                ) -> Iterator[dict[str, Any]]:
    footprint = footprints[object_id]
    for corridor in corridors or ():
        if corridor["blocking"] is not blocking:
            continue
        if placed_ids is not None and any(
                owner not in placed_ids and not _fixed(footprints[owner])
                for owner in corridor["owner_footprint_ids"] if owner in footprints):
            continue
        test = intruder_polygons(corridor, footprint, poses[object_id], polygons)
        if not test:
            continue
        placed, _, box = _placed(corridor, poses, footprints)
        if box is not None and _box_gap(box, polygons_bbox(test)) < clearance and \
                _envelopes_collide(test, placed, clearance):
            yield corridor


def corridor_collision(corridors: list[dict[str, Any]] | None,
                       footprints: dict[str, dict[str, Any]],
                       poses: dict[str, dict[str, float]], object_id: str,
                       polygons: list[Polygon], clearance: float,
                       placed_ids: set[str] | None = None) -> bool:
    """Whether a planner's candidate pose puts a body into a blocking corridor.

    Only corridors whose owners are all placed (``placed_ids``, or fixed) apply, and an owner is
    never rejected for the corridor it drags along: the planner keeps intruders out of a corridor,
    it does not refuse to place a corridor's endpoints.
    """
    return any(_intrusions(corridors, footprints, poses, object_id, polygons, clearance,
                           placed_ids, True))


def corridor_warning_cost(corridors: list[dict[str, Any]] | None,
                          footprints: dict[str, dict[str, Any]],
                          poses: dict[str, dict[str, float]], object_id: str,
                          polygons: list[Polygon], clearance: float,
                          placed_ids: set[str] | None = None) -> float:
    """The planners' soft cost of a body in warning corridors: ``WARNING_CORRIDOR_COST_MM`` each.

    Same applicability as :func:`corridor_collision`, for the corridors that only warn.
    """
    return WARNING_CORRIDOR_COST_MM * sum(1 for _ in _intrusions(
        corridors, footprints, poses, object_id, polygons, clearance, placed_ids, False))


def corridor_rows(corridors: list[dict[str, Any]], poses: dict[str, dict[str, float]],
                  footprints: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The corridors as the receipt exposes them: identity, rule, shape source and polygons."""
    rows = []
    for corridor in corridors:
        polygons, status, _ = _placed(corridor, poses, footprints)
        rows.append({
            **{key: corridor[key] for key in ("corridor_id", "kind", "label", "source",
                                              "blocking", "nets", "layers",
                                              "owner_references")},
            **{key: corridor[key] for key in ("copper_width_mm", "trace_width_mm", "gap_mm")
               if key in corridor},
            **status,
            "polygons_mm": [[[round(x, 4), round(y, 4)] for x, y in polygon]
                            for polygon in polygons],
        })
    return rows


def corridor_summary(rows: list[dict[str, Any]], intrusions: list[dict[str, Any]],
                     skipped: list[dict[str, Any]], declared_pairs: dict[str, Any] | None = None
                     ) -> dict[str, Any]:
    """A bounded view of the reserved corridors and their intrusions for compact receipts."""
    ordered = sorted(intrusions, key=lambda item: (not item["blocking"], -item["shortfall_mm"]))
    by_kind: dict[str, int] = {}
    for row in rows:
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1

    def bbox(row: dict[str, Any]) -> list[float] | None:
        points = [point for polygon in row["polygons_mm"] for point in polygon]
        if not points:
            return None
        return [min(x for x, _ in points), min(y for _, y in points),
                max(x for x, _ in points), max(y for _, y in points)]

    return {
        "schema_version": CORRIDOR_SCHEMA,
        "corridor_count": len(rows), "by_kind": dict(sorted(by_kind.items())),
        "blocking_kinds": sorted(BLOCKING_KINDS),
        "intrusion_count": len(intrusions),
        "blocking_intrusion_count": sum(1 for item in intrusions if item["blocking"]),
        "intrusions": [{key: item.get(key) for key in (
            "corridor_id", "corridor_kind", "intruder", "blocking", "shortfall_mm", "message")}
            for item in ordered[:SUMMARY_LIMIT]],
        "intrusions_truncated": len(intrusions) > SUMMARY_LIMIT,
        "corridors": [{key: row[key] for key in (
            "corridor_id", "kind", "label", "blocking", "copper_width_mm", "geometry",
            "fallback_reason") if key in row} | {"bbox_mm": bbox(row)}
            for row in rows[:SUMMARY_LIMIT]],
        "corridors_truncated": len(rows) > SUMMARY_LIMIT,
        "skipped_intent": skipped,
        "declared_pairs": declared_pairs,
    }


__all__ = [
    "BLOCKING_KINDS", "CORRIDOR_SCHEMA", "DIFFERENTIAL_PAIR", "PIN_FIELD_ESCAPE", "POWER_TRUNK",
    "WARNING_CORRIDOR_COST_MM", "build_routing_corridors", "corridor_collision",
    "corridor_polygons", "corridor_rows", "corridor_summary", "corridor_warning_cost",
    "intruder_polygons", "routing_intent",
]
