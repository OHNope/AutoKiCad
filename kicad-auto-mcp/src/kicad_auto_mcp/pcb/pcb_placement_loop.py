"""Congestion-driven placement repair loop with best-snapshot rollback.

``plan_local_displacement`` and ``plan_joint_displacement`` each decide one
bounded move.  This module is the convergence controller around them: it keeps
re-planning against fresh routability feedback, escalates from a single
footprint to the blocking cluster when a single move stops helping, and -- the
part that makes the loop safe to run unattended -- returns the *best* snapshot it
saw rather than the last one it produced.

The returned operations are always expressed against the caller's input board:
final poses plus the incident copper closure computed on the original graph, so
they replay cleanly in one workspace transaction instead of depending on the
loop's intermediate scratch states.
"""

from __future__ import annotations

import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_design_rules import copy_board_with_rules
from .pcb_workspace_tx import write_board_operations
from .pcb_layout import placement_constraint_score
from .pcb_repair import (REMOVAL_OPERATIONS, _combined_score, _empty_layout_feedback,
                         _feedback_score, _incident_closure, _needs_zone_refill,
                         _placement_context, plan_joint_displacement, plan_local_displacement)
from .pcb_routing import plan_global_routes
from .pcb_routing_rules import RoutingRules, rebind_routing_rules


SCHEMA = "pcb_placement_repair_loop.v1"


def _poses(graph: dict[str, Any]) -> dict[str, dict[str, float]]:
    return {item["object_id"]: {"x_mm": item["position"]["x_mm"],
                                "y_mm": item["position"]["y_mm"],
                                "rotation_deg": item["rotation_deg"]}
            for item in graph["objects"]["footprints"]}


def _feedback_of(board: Path, net_pad_groups: list[list[str]], rules: RoutingRules,
                 coarse_grid_mm: float, allow_vias: bool,
                 placement_constraints: list[dict[str, Any]] | None = None,
                 resource_feedback: dict[str, int] | None = None,
                 semantic_board: Path | None = None) -> dict[str, Any]:
    clearance_mm = rules.clearance_mm
    plan = (plan_global_routes(board, net_pad_groups, rules, coarse_grid_mm=coarse_grid_mm,
                               allow_vias=allow_vias, resource_feedback=resource_feedback,
                               semantic_board=semantic_board) if net_pad_groups else {
                                   "success": True, "status": "no_routable_groups",
                                   "layout_feedback": _empty_layout_feedback(),
                                   "overflow_resource_feedback": {},
                               })
    feedback = plan.get("layout_feedback") or _empty_layout_feedback()
    graph = read_pcb_graph(board)
    footprints, poses, relationships, outline, _ = _placement_context(
        graph, placement_constraints, clearance_mm,
    )
    layout_score = placement_constraint_score(graph, poses, clearance_mm, relationships, outline)
    routing_score = _feedback_score(feedback)
    return {"feedback": feedback, "score": _combined_score(routing_score, layout_score),
            "routing_score": routing_score, "layout_score": layout_score,
            "combined_score": _combined_score(routing_score, layout_score),
            "overflow": plan.get("overflow_resource_feedback") or {},
            "global_status": plan.get("status"), "routable": bool(plan.get("success"))}


def _pose_signature(poses: dict[str, dict[str, float]]) -> tuple[tuple[str, float, float, float], ...]:
    """A hashable identity for one whole placement, used to detect a cycle.

    Two rounds that produce the same placement mean the loop is oscillating: the
    next round would replay the one before it, so there is nothing left to learn
    by continuing.
    """
    return tuple((object_id, round(pose["x_mm"], 6), round(pose["y_mm"], 6),
                  round(pose["rotation_deg"], 6))
                 for object_id, pose in sorted(poses.items()))


def _cluster_footprints(graph: dict[str, Any], feedback: dict[str, Any],
                        limit: int, semantic_ids: set[str] | None = None) -> list[str]:
    """Footprints the feedback blames, ordered by how much evidence points at them."""
    pads = {item["object_id"]: item for item in graph["objects"]["pads"]}
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    weight: dict[str, int] = {}
    for object_id in semantic_ids or set():
        if object_id in footprints and not footprints[object_id]["locked"]:
            weight[object_id] = max(weight.get(object_id, 0), 2)
    for item in feedback.get("pad_escape_deficits", []):
        pad = pads.get(item.get("pad_id"))
        if pad:
            weight[pad["footprint_id"]] = weight.get(pad["footprint_id"], 0) + \
                int(item.get("deficit", 0)) * 10 + 1
    for cluster in feedback.get("blocking_clusters", []) or []:
        for object_id in cluster.get("footprint_ids", []):
            if object_id in footprints:
                weight[object_id] = weight.get(object_id, 0) + \
                    int(cluster.get("overflow", 0)) * 10 + 1
    movable = [object_id for object_id in weight
               if object_id in footprints and not footprints[object_id]["locked"]
               and not footprints[object_id].get("layout_anchor")]
    movable.sort(key=lambda object_id: (-weight[object_id], object_id))
    return movable[:limit]


def _final_operations(original: dict[str, Any], final_poses: dict[str, dict[str, float]],
                      moved: list[str]) -> tuple[list[dict[str, Any]], list[int]]:
    """Rebase the loop's net effect onto the caller's original board."""
    footprints = {item["object_id"]: item for item in original["objects"]["footprints"]}
    removals: dict[str, dict[str, Any]] = {}
    nets: set[int] = set()
    for object_id in moved:
        incident_nets, incident_removals = _incident_closure(original, object_id)
        nets.update(incident_nets)
        removals.update({item["target"]["object_id"]: item for item in incident_removals})
    operations: list[dict[str, Any]] = list(removals.values())
    for object_id in moved:
        footprint = footprints[object_id]
        pose, before = final_poses[object_id], footprint["position"]
        if not footprint.get("kicad_uuid"):
            raise ValueError(f"placement repair footprint lacks an exact UUID: {object_id}")
        target = {"object_id": object_id, "kicad_uuid": footprint["kicad_uuid"]}
        if (round(pose["x_mm"], 6) != round(before["x_mm"], 6) or
                round(pose["y_mm"], 6) != round(before["y_mm"], 6)):
            operations.append({"op": "move_footprint", "target": target,
                               "arguments": {"position": [pose["x_mm"], pose["y_mm"]]}})
        if round(pose["rotation_deg"], 6) != round(footprint["rotation_deg"], 6):
            operations.append({"op": "rotate_footprint", "target": target,
                               "arguments": {"rotation_deg": pose["rotation_deg"]}})
    if moved and _needs_zone_refill(original):
        operations.append({"op": "fill_zones"})
    return operations, sorted(nets)


def _affected_groups(original: dict[str, Any], net_pad_groups: list[list[str]],
                     incident_nets: list[int]) -> list[list[str]]:
    """The caller's groups whose net lost copper and therefore needs rerouting."""
    if not incident_nets:
        return []
    nets = set(incident_nets)
    pads = {item["object_id"]: item for item in original["objects"]["pads"]}
    return [group for group in net_pad_groups
            if any(pads[pad]["net"] in nets for pad in group if pad in pads)]


def plan_placement_repair_loop(
    board: Path, net_pad_groups: list[list[str]], rules: RoutingRules,
    grid_mm: float = 0.5, coarse_grid_mm: float = 1.0, trust_region_mm: float = 2.0,
    max_rounds: int = 3, no_improvement_rounds: int = 1, max_candidates: int = 64,
    placement_constraints: list[dict[str, Any]] | None = None, allow_vias: bool = True,
    style_profile: dict[str, Any] | None = None,
    joint_cluster_size: int = 2, rotation_candidates_deg: list[float] | None = None,
    allow_position_swap: bool = False,
) -> dict[str, Any]:
    """Iterate bounded displacement against routability feedback and keep the best board.

    Routability is the coarse global plan under ``rules``.

    The input board is never modified.  ``operations`` describe the best snapshot
    found, expressed against the input board; an empty list means no round beat
    the starting placement.
    """
    if max_rounds < 1 or no_improvement_rounds < 1:
        raise ValueError("round budgets must be positive")
    if trust_region_mm <= 0 or grid_mm <= 0 or coarse_grid_mm <= 0:
        raise ValueError("trust region and grids must be positive")
    if joint_cluster_size < 2:
        raise ValueError("joint_cluster_size must be at least two footprints")
    blast_radius_mm = None
    if style_profile is not None:
        blast_radius_mm = float(style_profile["repair_strategy"]["max_local_blast_radius_mm"])
        trust_region_mm = min(trust_region_mm, blast_radius_mm) if blast_radius_mm > 0 \
            else trust_region_mm
    clearance_mm = rules.clearance_mm
    original = read_pcb_graph(board)
    original_poses = _poses(original)

    with tempfile.TemporaryDirectory(prefix="kicad-auto-placement-loop-") as temp_dir:
        root = Path(temp_dir)
        working = root / f"working-{board.name}"
        best_snapshot = root / f"best-{board.name}"
        # The copies keep the project rules: the coarse plans resolve hole rules and fine-via
        # nets from the files beside the board they plan on.
        copy_board_with_rules(board, working)
        copy_board_with_rules(board, best_snapshot)
        # Memory the loop carries between rounds.  Without it round N re-derives
        # congestion from scratch and can undo round N-1, which is how a repair
        # sequence ends up pushing one problem around the board forever.
        congestion: Counter[str] = Counter()
        visited_placements: set[tuple[Any, ...]] = set()
        abandoned: list[str] = []
        start = _feedback_of(working, net_pad_groups, rules, coarse_grid_mm, allow_vias,
                             placement_constraints, semantic_board=board)
        congestion.update(start["overflow"])
        visited_placements.add(_pose_signature(original_poses))
        best_score = start["score"]
        best_round = 0
        best_routable = start["routable"]
        best_routing_score = start["routing_score"]
        best_layout_score = start["layout_score"]
        rounds: list[dict[str, Any]] = []
        stagnant = 0
        stop_reason = "round_budget_exhausted"
        if best_score == 0 and start["routable"]:
            stop_reason = "already_routable"
        else:
            for index in range(1, max_rounds + 1):
                graph = read_pcb_graph(working)
                working_rules = rebind_routing_rules(rules, original, graph)
                current = _feedback_of(working, net_pad_groups, working_rules, coarse_grid_mm,
                                       allow_vias, placement_constraints, dict(congestion),
                                       semantic_board=board)
                _, _, relationships, _, semantic_ids = _placement_context(
                    graph, placement_constraints, clearance_mm,
                )
                plan = plan_local_displacement(
                    working, current["feedback"], net_pad_groups, working_rules, grid_mm,
                    coarse_grid_mm, trust_region_mm, max_candidates, None,
                    placement_constraints, allow_vias, style_profile, dict(congestion),
                    list(abandoned),
                )
                escalated = False
                if not plan.get("success"):
                    # A single footprint stopped helping: escalate to the blocking
                    # cluster before declaring the round a failure.
                    cluster = [item for item in _cluster_footprints(
                        graph, current["feedback"], joint_cluster_size, semantic_ids,
                    ) if item not in set(abandoned)]
                    if len(cluster) >= 2:
                        escalated = True
                        plan = plan_joint_displacement(
                            working, cluster, net_pad_groups, working_rules, grid_mm,
                            coarse_grid_mm, trust_region_mm, max_candidates,
                            placement_constraints, rotation_candidates_deg,
                            allow_position_swap, allow_vias, style_profile,
                            dict(congestion),
                        )
                if not plan.get("success"):
                    rounds.append({"round": index, "action": "joint" if escalated else "local",
                                   "status": plan.get("status", "blocked"),
                                   "reason": plan.get("reason"),
                                   "input_score": current["score"], "score": current["score"],
                                   "improved": False, "moved_footprint_ids": []})
                    stop_reason = "no_improving_candidate"
                    break
                write_board_operations(working, plan["operations"])
                after_rules = rebind_routing_rules(rules, original, read_pcb_graph(working))
                after = _feedback_of(working, net_pad_groups, after_rules, coarse_grid_mm,
                                     allow_vias, placement_constraints, dict(congestion),
                                     semantic_board=board)
                congestion.update(after["overflow"])
                moved = sorted(plan["blast_radius"]["footprint_ids"])
                improved = (after["score"], not after["routable"]) < (best_score, not best_routable)
                signature = _pose_signature(_poses(read_pcb_graph(working)))
                cycled = signature in visited_placements
                visited_placements.add(signature)
                if improved:
                    shutil.copy2(working, best_snapshot)
                    best_score, best_round, best_routable = after["score"], index, after["routable"]
                    best_routing_score, best_layout_score = after["routing_score"], after["layout_score"]
                    stagnant = 0
                else:
                    # This footprint set has now been tried and did not help.  Taking
                    # it out of later rounds is the "this locality is not the problem"
                    # record, and it is what stops the next round re-proposing it.
                    abandoned.extend(item for item in moved if item not in set(abandoned))
                    stagnant += 1
                rounds.append({
                    "round": index, "action": "joint" if escalated else "local",
                    "status": "applied", "input_score": current["score"],
                    "score": after["score"], "improved": improved,
                    "routable": after["routable"], "moved_footprint_ids": moved,
                    "displacement_mm": plan.get("selected", {}).get("displacement_mm"),
                    "candidate_count": plan.get("candidate_count"),
                    "cycled": cycled,
                    "congestion_resource_count": len(congestion),
                    "abandoned_footprint_ids": list(abandoned),
                })
                if after["score"] == 0 and after["routable"]:
                    stop_reason = "routable"
                    break
                if cycled:
                    # The loop has produced this exact placement before, so the next
                    # round would replay the previous one.
                    stop_reason = "cycle_detected"
                    break
                if stagnant >= no_improvement_rounds:
                    stop_reason = "no_improvement"
                    break
        best_graph = read_pcb_graph(best_snapshot)
        final_poses = _poses(best_graph)

    moved = sorted(object_id for object_id, pose in final_poses.items()
                   if object_id in original_poses and (
                       round(pose["x_mm"], 6) != round(original_poses[object_id]["x_mm"], 6) or
                       round(pose["y_mm"], 6) != round(original_poses[object_id]["y_mm"], 6) or
                       round(pose["rotation_deg"], 6) !=
                       round(original_poses[object_id]["rotation_deg"], 6)))
    operations, incident_nets = _final_operations(original, final_poses, moved)
    improvement = start["score"] - best_score
    return {
        "success": bool(moved) and improvement > 0,
        "schema_version": SCHEMA, "planner": "congestion_driven_placement_loop.v1",
        "status": "improved" if moved and improvement > 0 else "no_improvement",
        "board_hash": original["source"]["sha256"],
        "stop_reason": stop_reason,
        "initial": {"score": start["score"], "routing_score": start["routing_score"],
                    "layout_score": start["layout_score"], "combined_score": start["combined_score"],
                    "routable": start["routable"], "global_status": start["global_status"]},
        "best": {"round": best_round, "score": best_score, "routable": best_routable,
                 "routing_score": best_routing_score, "layout_score": best_layout_score,
                 "combined_score": best_score, "score_improvement": improvement},
        "rounds": rounds,
        "memory": {
            "congestion_resource_count": len(congestion),
            "abandoned_footprint_ids": abandoned,
            "visited_placement_count": len(visited_placements),
        },
        "rolled_back_rounds": [item["round"] for item in rounds
                               if item["status"] == "applied" and item["round"] > best_round],
        "moved_footprint_ids": moved,
        "operations": operations,
        "blast_radius": {"footprint_ids": moved, "incident_nets": incident_nets,
                         "removed_copper_count": sum(
                             1 for item in operations
                             if item["op"] in REMOVAL_OPERATIONS)},
        "constraints": {"trust_region_mm": trust_region_mm,
                        "max_local_blast_radius_mm": blast_radius_mm,
                        "hard_locked_and_anchored_frozen": True,
                        "max_rounds": max_rounds,
                        "no_improvement_rounds": no_improvement_rounds},
        "affected_net_pad_groups": _affected_groups(original, net_pad_groups, incident_nets),
        "limitations": [
            "Rounds are scored by coarse global routability feedback, not by a detailed routed candidate or DRC.",
            "Operations describe the best snapshot only; the caller still reroutes the incident nets and runs the workspace round-trip.",
        ],
    }
