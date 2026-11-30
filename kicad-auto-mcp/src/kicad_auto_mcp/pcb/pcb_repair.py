from __future__ import annotations

import math
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_workspace_tx import write_board_operations
from .pcb_placement_constraints import _apply_edge_anchors, _compile_relationships
from .pcb_layout import _local_move_feasible, placement_constraint_score
from .pcb_placement_geometry import _optional_line_outline_polygon
from .pcb_design_rules import copy_board_with_rules
from .pcb_routing import plan_global_routes
from .pcb_routing_rules import RoutingRules, rebind_routing_rules
from ..core.geometry import (box_contains, grid_shell_offsets, pad_world_bbox, point_in_polygon,
                             polygon_points, xy)
from .pcb_layer_roles import occupied_copper_layers
from .pcb_zones import pour_zones


ROUTING_SCORE_WEIGHT = 1_000_000_000
REMOVAL_OPERATIONS = {"remove_track", "remove_arc_track", "remove_via"}


def _empty_layout_feedback() -> dict[str, Any]:
    return {"schema_version": "pcb_layout_feedback.v1", "required": False, "reason": None,
            "pad_escape_deficits": [], "channel_overflow": [], "blocking_clusters": [],
            "placement_variable": False, "feedback_resource_count": 0}


def _feedback_score(feedback: dict[str, Any]) -> int:
    escape = sum(int(item.get("deficit", 0))
                 for item in feedback.get("pad_escape_deficits", []))
    overflow = sum(int(item.get("overflow", 0))
                   for item in feedback.get("channel_overflow", []))
    return escape * 1000 + overflow * 100


def _relationship_footprint_ids(relationships: list[dict[str, Any]]) -> set[str]:
    result: set[str] = set()
    for relation in relationships:
        for key in ("source", "target"):
            value = relation.get(key)
            if isinstance(value, str):
                result.add(value)
        result.update(item for item in relation.get("members", []) if isinstance(item, str))
    return result


def _placement_context(graph: dict[str, Any], placement_constraints: list[dict[str, Any]] | None,
                       clearance_mm: float, apply_pose: bool = False,
                       anchor_mismatches: list[dict[str, Any]] | None = None) -> tuple[
                           dict[str, dict[str, Any]], dict[str, dict[str, float]],
                           list[dict[str, Any]], list[tuple[float, float]] | None, set[str]]:
    """Bind persisted anchors before a repair planner inspects movable objects.

    ``read_pcb_graph`` intentionally returns a neutral graph.  Repair must reconstruct the same
    semantic anchor/body interpretation used by initial placement before it filters candidates or
    evaluates a move; otherwise an antenna courtyard silently becomes a movable module envelope
    after the first board round-trip.  An imported board with no Edge.Cuts is a valid pre-board
    displacement input: relative geometry is checked, while mechanical containment is deferred.
    """
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    poses = {object_id: {"x_mm": item["position"]["x_mm"],
                         "y_mm": item["position"]["y_mm"],
                         "rotation_deg": item["rotation_deg"]}
             for object_id, item in footprints.items()}
    constraints = placement_constraints or []
    _apply_edge_anchors(graph, footprints, poses, constraints, clearance_mm, apply_pose=apply_pose,
                        mismatches=anchor_mismatches)
    relationships = _compile_relationships(footprints, constraints)
    outline = _optional_line_outline_polygon(graph)
    return footprints, poses, relationships, outline, _relationship_footprint_ids(relationships)


def _combined_score(routing_score: int, layout_score: int) -> int:
    return int(routing_score) * ROUTING_SCORE_WEIGHT + int(layout_score)


#: Micrometre resolution, so the two repair-strategy weights compare as exact
#: integers and candidate ordering stays reproducible.
REPAIR_COST_SCALE = 1000


def _ripped_copper_mm(graph: dict[str, Any], removals: list[dict[str, Any]]) -> float:
    """Total routed length a candidate destroys to make room for its move.

    Vias have no length, so they contribute nothing here; what this measures is
    the routing work thrown away, which is exactly what ``preserve_good_routes``
    is meant to price.
    """
    targets = {item["target"]["object_id"] for item in removals}
    total = 0.0
    for kind in ("tracks", "arcs"):
        for item in graph["objects"].get(kind, []):
            if item["object_id"] not in targets:
                continue
            start, end = item["start"], item["end"]
            total += math.hypot(end["x_mm"] - start["x_mm"], end["y_mm"] - start["y_mm"])
    return total


def _pour_connected_pad_ids(graph: dict[str, Any]) -> set[str]:
    """Pads whose centre lies inside a same-net copper zone (pour / plane).

    A pad whose connection is through the copper pour re-connects via the zone
    fill after a move, so tracks attached to it carry no re-routing cost -- the
    decoupling-cap GND end, a resistor's GND end, etc.  Detection uses the zone
    outline (the pour region) and, when filled, the filled polygons.
    """
    zones = pour_zones(graph)
    if not zones:
        return set()
    copper = graph.get("board", {}).get("copper_layers") or ("F.Cu", "B.Cu")
    pour_ids: set[str] = set()
    for pad in graph["objects"]["pads"]:
        net = int(pad.get("net", 0))
        if net <= 0:
            continue
        pad_layers = occupied_copper_layers(pad, copper)
        centre = xy(pad["position"])
        for zone in zones:
            if int(zone.get("net", 0)) != net:
                continue
            if pad_layers.isdisjoint(occupied_copper_layers(zone, copper)):
                continue
            candidates: list[list[dict[str, float]]] = []
            for filled in zone.get("filled_polygons") or []:
                outline = filled.get("outline") or []
                if outline:
                    candidates.append(outline)
            if not candidates and zone.get("outline"):
                candidates.append(zone["outline"])
            for raw in candidates:
                if point_in_polygon(centre, polygon_points(raw), include_boundary=True):
                    pour_ids.add(pad["object_id"])
                    break
            if pad["object_id"] in pour_ids:
                break
    return pour_ids


def _incident_track_count(graph: dict[str, Any], footprint_ids: str | list[str],
                          pour_pad_ids: set[str] | None = None) -> tuple[int, int]:
    """Count track/arc segments attached to a footprint's (or footprints') pads.

    Returns ``(total, effective)``.  ``total`` counts every segment whose
    endpoint lies on one of the footprint's pads.  ``effective`` is the
    collateral-relevant count: a segment attached only to pour-connected pads
    (the GND end of a decoupling cap, a resistor to the pour) carries no
    re-routing cost because the pad re-connects through the zone fill, so it is
    excluded.  A segment touching at least one non-pour pad counts once.

    This is the user's design rule: collateral cost is proportional to connected
    tracks -- 0 incident tracks is effectively free, 1 is cheap, N costs Nx.
    """
    ids = [footprint_ids] if isinstance(footprint_ids, str) else list(footprint_ids)
    pads = [pad for pad in graph["objects"]["pads"] if pad["footprint_id"] in ids]
    if not pads:
        return 0, 0
    pour = pour_pad_ids if pour_pad_ids is not None else _pour_connected_pad_ids(graph)
    non_pour_ids = {pad["object_id"] for pad in pads} - pour
    total = 0
    effective = 0
    for kind in ("tracks", "arcs"):
        for segment in graph["objects"].get(kind, []):
            touches_any = False
            touches_non_pour = False
            for pad in pads:
                rect = pad_world_bbox(pad)
                for point in (segment["start"], segment["end"]):
                    if box_contains(rect, xy(point), 0.02):
                        touches_any = True
                        if pad["object_id"] in non_pour_ids:
                            touches_non_pour = True
                        break
                if touches_non_pour:
                    break
            if touches_any:
                total += 1
                if touches_non_pour:
                    effective += 1
    return total, effective


def _repair_cost(compiled: dict[str, Any] | None, displacement_mm: float,
                 ripped_copper_mm: float, incident_track_count: int = 0) -> int:
    """Price one repair's collateral: how far it moves, how much copper it kills,
    and how many tracks are attached to the moved footprint.

    This is the third tier of the selection key, under routability and placement
    legality: it never lets a worse-routing candidate win, it only decides between
    candidates that are equally good on both.  Without a profile the tier is flat,
    which reproduces the pre-profile ordering exactly.

    ``incident_track_count`` is the *effective* count (pour-connected pads'
    tracks excluded): a zero-track footprint prices near zero, a one-track
    passive is cheap, and an N-track component costs Nx the per-track penalty.
    """
    if compiled is None:
        return 0
    strategy = compiled["repair_strategy"]
    return round(REPAIR_COST_SCALE * (
        float(strategy["displacement_penalty"]) * displacement_mm +
        float(strategy["preserve_good_routes"]) * ripped_copper_mm +
        float(strategy["incident_track_penalty"]) * incident_track_count
    ))


def _needs_zone_refill(graph: dict[str, Any]) -> bool:
    return any(item.get("filled_polygons") for item in graph.get("objects", {}).get("zones", []))


def _candidate_footprints(graph: dict[str, Any], feedback: dict[str, Any],
                          explicit_ids: list[str] | None,
                          semantic_ids: set[str] | None = None) -> list[str]:
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    pads = {item["object_id"]: item for item in graph["objects"]["pads"]}
    selected = set(explicit_ids or [])
    weight: dict[str, int] = {}
    if not explicit_ids:
        for object_id in semantic_ids or set():
            if object_id in footprints:
                # Semantic participants are eligible even when routing feedback is empty.  Routing
                # evidence still wins ordering when it names a concrete pad or blocking cluster.
                selected.add(object_id)
                weight[object_id] = max(weight.get(object_id, 0), 2)
    for item in feedback.get("pad_escape_deficits", []):
        pad = pads.get(item.get("pad_id"))
        if pad:
            selected.add(pad["footprint_id"])
            weight[pad["footprint_id"]] = weight.get(pad["footprint_id"], 0) + \
                int(item.get("deficit", 0)) * 10 + 100
    # The footprints bounding a congested gap (the coarse plan's blocking clusters) are what
    # a move can widen; the more tracks over capacity, the stronger the evidence.
    for cluster in feedback.get("blocking_clusters", []):
        for object_id in cluster.get("footprint_ids", []):
            if object_id in footprints:
                selected.add(object_id)
                weight[object_id] = weight.get(object_id, 0) + \
                    int(cluster.get("overflow", 0)) * 10 + 100
    unknown = selected - set(footprints)
    if unknown:
        raise ValueError(f"local displacement footprint targets are missing: {sorted(unknown)}")
    return sorted((object_id for object_id in selected
                   if not footprints[object_id]["locked"] and
                   not footprints[object_id].get("layout_anchor")),
                  key=lambda object_id: (-weight.get(object_id, 0), object_id))


def _incident_closure(graph: dict[str, Any], footprint_id: str) -> tuple[list[int], list[dict[str, Any]]]:
    nets = sorted({pad["net"] for pad in graph["objects"]["pads"]
                   if pad["footprint_id"] == footprint_id and pad["net"] > 0})
    operations: list[dict[str, Any]] = []
    for kind, operation in (("tracks", "remove_track"), ("arcs", "remove_arc_track"),
                            ("vias", "remove_via")):
        for item in graph["objects"][kind]:
            if item["net"] not in nets:
                continue
            if not item.get("kicad_uuid"):
                raise ValueError(f"incident {kind[:-1]} lacks an exact UUID: {item['object_id']}")
            operations.append({"op": operation, "target": {
                "object_id": item["object_id"], "kicad_uuid": item["kicad_uuid"],
            }})
    return nets, operations


def _uncaptured_incident_nets(graph: dict[str, Any], incident_nets: list[int],
                              covered_nets: set[int]) -> set[int]:
    """Return incident nets whose existing copper cannot be rebuilt by this repair call.

    A passive footprint with only unrouted power/GND pads is safe to move: there is no copper to
    rip up and no ordinary route to rebuild.  Once a track, via, or filled zone exists, the net is
    required in the caller's complete pad-group closure and is never silently filtered out.
    """
    copper_nets = {item.get("net") for kind in ("tracks", "arcs", "vias")
                   for item in graph.get("objects", {}).get(kind, [])
                   if item.get("net") in incident_nets}
    # Filled zones are explicitly rebuilt by the caller after the move.  Treating them as an
    # uncaptured incident would reject the otherwise safe GND/+3.3V repair path even though no
    # zone-specific routing group is needed.
    return copper_nets - covered_nets


def plan_local_displacement(
    board: Path, layout_feedback: dict[str, Any], net_pad_groups: list[list[str]],
    rules: RoutingRules, grid_mm: float = 0.5,
    coarse_grid_mm: float = 1.0, trust_region_mm: float = 2.0,
    max_candidates: int = 64, footprint_ids: list[str] | None = None,
    placement_constraints: list[dict[str, Any]] | None = None,
    allow_vias: bool = True,
    style_profile: dict[str, Any] | None = None,
    resource_feedback: dict[str, int] | None = None,
    excluded_footprint_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Plan one bounded, evidence-driven footprint move without mutating the board.

    Each candidate is scored by a coarse global plan under ``rules``.

    A compiled profile's ``repair_strategy`` tier prices the collateral of each
    candidate -- how far the footprint travels and how much routed copper the move
    destroys -- as a tie-break under routability and placement legality.

    ``resource_feedback`` carries congestion learned in earlier rounds into this
    one's scoring, and ``excluded_footprint_ids`` drops footprints a caller has
    already given up on, so a repeated repair stops re-proposing what it has
    already tried.
    """
    if layout_feedback.get("schema_version") != "pcb_layout_feedback.v1":
        raise ValueError("layout_feedback must use pcb_layout_feedback.v1")
    if grid_mm <= 0 or coarse_grid_mm <= 0 or trust_region_mm <= 0 or max_candidates <= 0:
        raise ValueError("grid/trust region/candidate budget must be positive")
    clearance_mm = rules.clearance_mm
    graph = read_pcb_graph(board)
    pads = {item["object_id"]: item for item in graph["objects"]["pads"]}
    footprints, poses, relationships, board_outline, semantic_ids = _placement_context(
        graph, placement_constraints, clearance_mm,
    )
    selected = [object_id for object_id in _candidate_footprints(
        graph, layout_feedback, footprint_ids, semantic_ids,
    ) if object_id not in set(excluded_footprint_ids or [])]
    if not selected:
        return {"success": False, "status": "blocked", "reason": "no_movable_feedback_footprint",
                "candidate_count": 0, "operations": [], "affected_net_pad_groups": []}
    group_nets: list[tuple[int, list[str]]] = []
    seen_group_nets: set[int] = set()
    for group in net_pad_groups:
        if len(set(group)) < 2:
            raise ValueError("each net_pad_group requires at least two unique pads")
        group_pads = [pads[item] for item in group if item in pads]
        if (len(group_pads) != len(group) or len({item["net"] for item in group_pads}) != 1 or
                group_pads[0]["net"] <= 0):
            raise ValueError("net_pad_groups must contain existing pads from one net")
        net = group_pads[0]["net"]
        if net in seen_group_nets:
            raise ValueError("net_pad_groups must contain at most one group per net")
        seen_group_nets.add(net)
        group_nets.append((net, group))

    pour_pad_ids = _pour_connected_pad_ids(graph)
    candidates: list[dict[str, Any]] = []
    for object_id in selected:
        incident_nets, removals = _incident_closure(graph, object_id)
        ripped_copper_mm = _ripped_copper_mm(graph, removals)
        total_tracks, effective_tracks = _incident_track_count(
            graph, object_id, pour_pad_ids)
        affected_groups = [group for net, group in group_nets if net in incident_nets]
        covered_nets = {net for net, _ in group_nets if net in incident_nets}
        if _uncaptured_incident_nets(graph, incident_nets, covered_nets):
            continue
        footprint = footprints[object_id]
        if not footprint.get("kicad_uuid"):
            raise ValueError(f"local displacement footprint lacks an exact UUID: {object_id}")
        original = poses[object_id]
        for dx, dy in grid_shell_offsets(trust_region_mm, grid_mm, max_candidates):
            candidate_poses = deepcopy(poses)
            candidate_poses[object_id]["x_mm"] = round(original["x_mm"] + dx, 6)
            candidate_poses[object_id]["y_mm"] = round(original["y_mm"] + dy, 6)
            if not _local_move_feasible(
                graph, candidate_poses, object_id, clearance_mm, board_outline, relationships,
            ):
                continue
            move = {"op": "move_footprint", "target": {
                "object_id": object_id, "kicad_uuid": footprint["kicad_uuid"],
            }, "arguments": {"position": [candidate_poses[object_id]["x_mm"],
                                             candidate_poses[object_id]["y_mm"]]}}
            with tempfile.TemporaryDirectory(prefix="kicad-auto-local-displacement-") as temp_dir:
                scratch = Path(temp_dir) / board.name
                copy_board_with_rules(board, scratch)
                scratch_operations = [*removals, move]
                if _needs_zone_refill(graph):
                    scratch_operations.append({"op": "fill_zones"})
                write_board_operations(scratch, scratch_operations)
                global_plan = (plan_global_routes(
                    scratch, net_pad_groups, rebind_routing_rules(rules, graph, read_pcb_graph(scratch)), coarse_grid_mm=coarse_grid_mm,
                    allow_vias=allow_vias, resource_feedback=resource_feedback, semantic_board=board,
                ) if net_pad_groups else {
                    "success": True, "status": "no_routable_groups",
                    "layout_feedback": _empty_layout_feedback(),
                })
            feedback = global_plan.get("layout_feedback") or {}
            routing_score = _feedback_score(feedback)
            layout_score = placement_constraint_score(
                graph, candidate_poses, clearance_mm, relationships, board_outline,
            )
            displacement = math.hypot(dx, dy)
            combined_score = _combined_score(routing_score, layout_score)
            candidate_operations = [*removals, move]
            if _needs_zone_refill(graph):
                candidate_operations.append({"op": "fill_zones"})
            candidates.append({
                "footprint_id": object_id, "reference": footprint["reference"],
                "from": [original["x_mm"], original["y_mm"]],
                "to": move["arguments"]["position"], "displacement_mm": round(displacement, 6),
                "incident_nets": incident_nets, "affected_net_pad_groups": affected_groups,
                "operations": candidate_operations, "layout_feedback": feedback,
                "global_plan_status": global_plan.get("status"),
                "routable": global_plan.get("success") is True,
                "score": combined_score + round(displacement * 100),
                "routing_score": routing_score,
                "layout_score": layout_score, "combined_score": combined_score,
                "ripped_copper_mm": round(ripped_copper_mm, 6),
                "incident_track_count": total_tracks,
                "effective_incident_track_count": effective_tracks,
                "repair_cost": _repair_cost(style_profile, displacement, ripped_copper_mm,
                                            effective_tracks),
            })
    if not candidates:
        return {"success": False, "status": "blocked", "reason": "no_legal_local_candidate",
                "candidate_count": 0, "operations": [], "affected_net_pad_groups": []}
    input_score = _feedback_score(layout_feedback)
    input_layout_score = placement_constraint_score(
        graph, poses, clearance_mm, relationships, board_outline,
    )
    input_combined_score = _combined_score(input_score, input_layout_score)
    improving = [item for item in candidates if item["combined_score"] < input_combined_score]
    if not improving:
        return {"success": False, "status": "blocked", "reason": "no_improving_local_candidate",
                "candidate_count": len(candidates), "operations": [],
                "affected_net_pad_groups": []}
    chosen = min(improving, key=lambda item: (item["combined_score"], not item["routable"], item["repair_cost"],
                                              item["displacement_mm"],
                                              item["footprint_id"], item["to"]))
    return {
        "success": True, "schema_version": "pcb_local_displacement_plan.v1",
        "status": "planned", "planner": "bounded_local_displacement.v1",
        "board_hash": graph["source"]["sha256"], "input_feedback_score": input_score,
        "input_layout_score": input_layout_score, "input_combined_score": input_combined_score,
        "routing_score_improvement": max(0, input_score - chosen["routing_score"]),
        "layout_score_improvement": input_layout_score - chosen["layout_score"],
        "combined_score_improvement": input_combined_score - chosen["combined_score"],
        "candidate_count": len(candidates), "selected": chosen,
        "operations": chosen["operations"],
        "affected_net_pad_groups": chosen["affected_net_pad_groups"],
        "blast_radius": {"footprint_ids": [chosen["footprint_id"]],
                         "incident_nets": chosen["incident_nets"],
                         "removed_copper_count": sum(
                             item.get("op") in REMOVAL_OPERATIONS for item in chosen["operations"]
                         )},
        "constraints": {"trust_region_mm": trust_region_mm, "grid_mm": grid_mm,
                        "hard_locked_and_anchored_frozen": True},
    }


def plan_joint_displacement(
    board: Path, footprint_ids: list[str], net_pad_groups: list[list[str]],
    rules: RoutingRules, grid_mm: float = 0.5,
    coarse_grid_mm: float = 1.0, trust_region_mm: float = 2.0,
    max_candidates: int = 64, placement_constraints: list[dict[str, Any]] | None = None,
    rotation_candidates_deg: list[float] | None = None, allow_position_swap: bool = False,
    allow_vias: bool = True,
    style_profile: dict[str, Any] | None = None,
    resource_feedback: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Plan one bounded joint move/rotation/swap for an exact footprint set.

    A joint move destroys the incident copper of every footprint it touches, so a
    compiled profile's ``repair_strategy`` tier matters more here than for a single
    move: it prices that collateral against travel when candidates tie on routing.
    """
    selected = list(dict.fromkeys(footprint_ids))
    if len(selected) < 2:
        raise ValueError("joint displacement requires at least two exact footprint IDs")
    if grid_mm <= 0 or trust_region_mm <= 0 or max_candidates <= 0:
        raise ValueError("grid/trust region/candidate budget must be positive")
    clearance_mm = rules.clearance_mm
    graph = read_pcb_graph(board)
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    pads = {item["object_id"]: item for item in graph["objects"]["pads"]}
    missing = set(selected) - set(footprints)
    if missing:
        raise ValueError(f"joint displacement targets are missing: {sorted(missing)}")
    footprints, _, relationships, outline, _ = _placement_context(
        graph, placement_constraints, clearance_mm,
    )
    if any(footprints[item]["locked"] or footprints[item].get("layout_anchor") for item in selected):
        raise ValueError("joint displacement cannot move locked or anchored footprints")
    if any(not footprints[item].get("kicad_uuid") for item in selected):
        raise ValueError("joint displacement targets require exact KiCad UUIDs")
    incident_nets: set[int] = set()
    removals_by_id: dict[str, dict[str, Any]] = {}
    for object_id in selected:
        nets, removals = _incident_closure(graph, object_id)
        incident_nets.update(nets)
        removals_by_id.update({item["target"]["object_id"]: item for item in removals})
    groups_by_net: dict[int, list[str]] = {}
    for group in net_pad_groups:
        group_pads = [pads.get(item) for item in group]
        if len(group) < 2 or any(item is None for item in group_pads):
            raise ValueError("net_pad_groups must contain at least two existing pads")
        nets = {item["net"] for item in group_pads if item}
        if len(nets) != 1 or next(iter(nets)) <= 0:
            raise ValueError("each net_pad_group must belong to one net")
        net = next(iter(nets))
        if net in groups_by_net:
            raise ValueError("net_pad_groups must contain at most one group per net")
        groups_by_net[net] = group
    if _uncaptured_incident_nets(graph, sorted(incident_nets), set(groups_by_net)):
        raise ValueError("net_pad_groups do not cover the complete joint incident-net closure")
    ripped_copper_mm = _ripped_copper_mm(graph, list(removals_by_id.values()))
    pour_pad_ids = _pour_connected_pad_ids(graph)
    total_tracks, effective_tracks = _incident_track_count(
        graph, selected, pour_pad_ids)
    affected_groups = [groups_by_net[net] for net in sorted(incident_nets) if net in groups_by_net]
    base_poses = {object_id: {"x_mm": item["position"]["x_mm"],
                              "y_mm": item["position"]["y_mm"],
                              "rotation_deg": item["rotation_deg"]}
                  for object_id, item in footprints.items()}
    translations = []
    for dx, dy in grid_shell_offsets(trust_region_mm, grid_mm, max_candidates):
        poses = deepcopy(base_poses)
        for object_id in selected:
            poses[object_id]["x_mm"] = round(poses[object_id]["x_mm"] + dx, 6)
            poses[object_id]["y_mm"] = round(poses[object_id]["y_mm"] + dy, 6)
        translations.append(("joint_translate", poses))
    alternatives: list[tuple[str, dict[str, dict[str, float]]]] = []
    for angle in rotation_candidates_deg or []:
        poses = deepcopy(base_poses)
        for object_id in selected:
            poses[object_id]["rotation_deg"] = float(angle) % 360
        alternatives.append(("joint_rotate", poses))
    if allow_position_swap and len(selected) == 2:
        poses = deepcopy(base_poses)
        first, second = selected
        poses[first]["x_mm"], poses[first]["y_mm"] = base_poses[second]["x_mm"], base_poses[second]["y_mm"]
        poses[second]["x_mm"], poses[second]["y_mm"] = base_poses[first]["x_mm"], base_poses[first]["y_mm"]
        alternatives.append(("position_swap", poses))
    # Reserve budget for explicitly requested rotation/swap modes.  Previously a full translation
    # shell consumed ``max_candidates`` and made those modes unreachable, so joint escalation was
    # silently less capable than its public options advertised.
    proposals = translations[:max(0, max_candidates - len(alternatives))] + alternatives[:max_candidates]
    if not proposals:
        proposals = alternatives[:max_candidates] or translations[:max_candidates]
    candidates = []
    for mode, poses in proposals[:max_candidates]:
        if not all(_local_move_feasible(graph, poses, object_id, clearance_mm, outline, relationships)
                   for object_id in selected):
            continue
        operations = list(removals_by_id.values())
        for object_id in selected:
            footprint = footprints[object_id]
            pose, before = poses[object_id], base_poses[object_id]
            if pose["x_mm"] != before["x_mm"] or pose["y_mm"] != before["y_mm"]:
                operations.append({"op": "move_footprint", "target": {
                    "object_id": object_id, "kicad_uuid": footprint["kicad_uuid"]},
                    "arguments": {"position": [pose["x_mm"], pose["y_mm"]]}})
            if pose["rotation_deg"] != before["rotation_deg"]:
                operations.append({"op": "rotate_footprint", "target": {
                    "object_id": object_id, "kicad_uuid": footprint["kicad_uuid"]},
                    "arguments": {"rotation_deg": pose["rotation_deg"]}})
        if _needs_zone_refill(graph):
            operations.append({"op": "fill_zones"})
        with tempfile.TemporaryDirectory(prefix="kicad-auto-joint-displacement-") as temp_dir:
            scratch = Path(temp_dir) / board.name
            copy_board_with_rules(board, scratch)
            write_board_operations(scratch, operations)
            global_plan = (plan_global_routes(scratch, net_pad_groups,
                                               rebind_routing_rules(rules, graph, read_pcb_graph(scratch)),
                                               coarse_grid_mm=coarse_grid_mm,
                                               allow_vias=allow_vias,
                                               resource_feedback=resource_feedback,
                                               semantic_board=board)
                           if net_pad_groups else {
                               "success": True, "status": "no_routable_groups",
                               "layout_feedback": _empty_layout_feedback(),
                           })
        feedback = global_plan.get("layout_feedback") or {}
        routing_score = _feedback_score(feedback)
        layout_score = placement_constraint_score(graph, poses, clearance_mm, relationships, outline)
        combined_score = _combined_score(routing_score, layout_score)
        travel = max(math.hypot(poses[item]["x_mm"] - base_poses[item]["x_mm"],
                                poses[item]["y_mm"] - base_poses[item]["y_mm"])
                     for item in selected)
        candidates.append({"mode": mode, "poses": {item: poses[item] for item in selected},
                           "operations": operations, "routing_score": routing_score,
                           "layout_score": layout_score, "combined_score": combined_score,
                           "score": combined_score, "layout_feedback": feedback,
                           "displacement_mm": round(travel, 6),
                           "ripped_copper_mm": round(ripped_copper_mm, 6),
                           "incident_track_count": total_tracks,
                           "effective_incident_track_count": effective_tracks,
                           "repair_cost": _repair_cost(style_profile, travel, ripped_copper_mm,
                                                       effective_tracks)})
    if not candidates:
        return {"success": False, "status": "blocked", "reason": "no_legal_joint_candidate",
                "operations": [], "candidate_count": 0}
    input_layout_score = placement_constraint_score(graph, base_poses, clearance_mm, relationships, outline)
    input_routing_score = _feedback_score(
        (plan_global_routes(board, net_pad_groups, rules, coarse_grid_mm=coarse_grid_mm,
                            allow_vias=allow_vias).get("layout_feedback") or {})
        if net_pad_groups else {}
    )
    input_combined_score = _combined_score(input_routing_score, input_layout_score)
    improving = [item for item in candidates if item["combined_score"] < input_combined_score]
    if not improving:
        return {"success": False, "status": "blocked", "reason": "no_improving_joint_candidate",
                "operations": [], "candidate_count": len(candidates)}
    selected_candidate = min(improving, key=lambda item: (item["combined_score"],
                                                          item["repair_cost"], item["mode"],
                                                          [(key, pose["x_mm"], pose["y_mm"], pose["rotation_deg"])
                                                           for key, pose in sorted(item["poses"].items())]))
    return {
        "success": True, "schema_version": "pcb_joint_displacement_plan.v1",
        "status": "planned", "planner": "bounded_joint_displacement.v1",
        "board_hash": graph["source"]["sha256"], "candidate_count": len(candidates),
        "input_layout_score": input_layout_score, "input_combined_score": input_combined_score,
        "routing_score_improvement": max(0, input_routing_score - selected_candidate["routing_score"]),
        "layout_score_improvement": input_layout_score - selected_candidate["layout_score"],
        "combined_score_improvement": input_combined_score - selected_candidate["combined_score"],
        "selected": selected_candidate, "operations": selected_candidate["operations"],
        "affected_net_pad_groups": affected_groups,
        "blast_radius": {"footprint_ids": selected, "incident_nets": sorted(incident_nets),
                         "removed_copper_count": len(removals_by_id)},
        "constraints": {"trust_region_mm": trust_region_mm, "grid_mm": grid_mm,
                        "hard_locked_and_anchored_frozen": True,
                        "allow_position_swap": allow_position_swap,
                        "rotation_candidates_deg": rotation_candidates_deg or []},
    }


