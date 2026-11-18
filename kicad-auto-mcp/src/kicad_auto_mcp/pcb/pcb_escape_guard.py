"""Pad-escape guard for the legal shortening pass.

The shortening pass pulls footprints toward the pads they connect to.  Envelope-legal is not
enough: a row of pull-ups packed against an MCU's pins keeps every courtyard apart and still seals
the pads between them (Stamp-P4 demo, 2026-10-20: R1-R7 at 1.5 mm pitch under U1 sealed five
pads, and R7/R8 cut each other's rail escape below its demand).  The agent's placement is the
baseline, so the pass may not trade any pad's escape for a shorter wire.

The guard judges escapes with the two evaluators that already do, never a third model:

* the placement gate's fan-out precheck (:func:`pcb_placement_fanout.fanout_feasibility`), at the
  same netclass widths and project floors ``validate_pcb_placement`` resolves; and
* the coarse planner's per-pad escape capacity (``layout_feedback.pad_escape_deficits``), the
  evidence the gate folds in as ``neighbor_envelope`` findings.  Ground nets are left out: they
  close through the plane, which the coarse lane count does not model.

Both run on an in-memory projection of the planned poses; nothing is written.  A pad (or pin
field) worse than at baseline names the moved footprints near it, which the pass then keeps at the
agent's pose.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.geometry import pad_world_bbox, polygons_bbox
from ..core.net_names import is_ground_net_name
from .pcb_board import footprint_local_to_board
from .pcb_placement_corridors import project_access_rules
from .pcb_placement_fanout import fanout_feasibility, pin_clearances
from .pcb_placement_geometry import _envelope_polygons
from .pcb_placement_validation import gate_track_widths
from .pcb_routing_engine import engine_rules, max_time_budget_ms, routing_timeout_s
from .pcb_routing_engine import plan_global_routes as plan_global_routes_engine
from .pcb_routing_rules import resolve_routing_rules


#: A moved footprint whose envelope comes this close to a regressed pad is held responsible.  Wider
#: than either evaluator's reach (fan-out looks 2 mm ahead, a coarse lane one pad plus two pitches),
#: so attribution errs toward keeping the agent's pose.
ATTRIBUTION_MARGIN_MM = 3.0

Box = tuple[float, float, float, float]


def graph_at_poses(graph: dict[str, Any], poses: dict[str, dict[str, float]],
                   moved: set[str]) -> dict[str, Any]:
    """``graph`` with the ``moved`` footprints, their pads, envelopes and keep-outs at ``poses``."""
    if not moved:
        return graph
    footprints: list[dict[str, Any]] = []
    for footprint in graph["objects"]["footprints"]:
        object_id = footprint["object_id"]
        if object_id not in moved:
            footprints.append(footprint)
            continue
        pose = poses[object_id]
        origin = {"x_mm": pose["x_mm"], "y_mm": pose["y_mm"]}
        rotation = pose["rotation_deg"]
        envelope = dict(footprint.get("placement_envelope") or {})
        local = (envelope.get("geometry") or {}).get("polygons")
        if local and envelope.get("placed_geometry"):
            envelope["placed_geometry"] = {
                **envelope["placed_geometry"],
                "polygons": [[footprint_local_to_board(point, origin, rotation) for point in polygon]
                             for polygon in local]}
        footprints.append({
            **footprint, "position": origin, "rotation_deg": rotation,
            "placement_envelope": envelope,
            "footprint_keepouts": [
                {**keepout, "placed_outline": [footprint_local_to_board(point, origin, rotation)
                                               for point in keepout.get("outline") or []]}
                for keepout in footprint.get("footprint_keepouts", [])],
        })
    pads = []
    for pad in graph["objects"]["pads"]:
        pose = poses.get(pad["footprint_id"]) if pad["footprint_id"] in moved else None
        if pose is None:
            pads.append(pad)
            continue
        pads.append({**pad,
                     "position": footprint_local_to_board(pad["local_position"], pose, pose["rotation_deg"]),
                     "rotation_deg": float(pad.get("local_rotation_deg") or 0.0)
                     + pose["rotation_deg"]})
    # Planner-private keys (the corridor reservation) never reach the engine.
    projected = {key: value for key, value in graph.items() if key != "routing_corridors"}
    projected["objects"] = {**graph["objects"], "footprints": footprints, "pads": pads}
    return projected


def _fanout_levels(board: Path, graph: dict[str, Any], clearance_mm: float
                   ) -> dict[str, tuple[int, str, str]]:
    """``{key: (severity, label, footprint_id)}`` for every gate fan-out finding: 1 informative,
    2 blocking.  A pad is keyed by its id, a pin-field verdict by footprint, kind and row axis."""
    track_width, _, net_widths, _, _ = gate_track_widths(board, graph, clearance_mm, None, None)
    fanout = fanout_feasibility(graph, track_width_mm=track_width,
                                clearance=pin_clearances(board, graph, resolve_routing_rules(
                                    board, graph, clearance_mm=clearance_mm)),
                                net_track_widths_mm=net_widths,
                                access_rules=project_access_rules(board))
    levels = {item["pad_id"]: (2 if item["blocking"] else 1, item["pad_alias"],
                               item["footprint_id"])
              for item in fanout["findings"]}
    for item in fanout["field_findings"]:
        key = f"field:{item['footprint_id']}:{item['kind']}:{item.get('row_axis', '')}"
        levels[key] = (2 if item["blocking"] else 1, f"{item['reference']} {item['kind']}",
                       item["footprint_id"])
    return levels


def _coarse_deficits(board: Path, graph: dict[str, Any], clearance_mm: float,
                     net_codes: set[int]) -> dict[str, tuple[int, str]]:
    """``{pad_id: (deficit, alias)}`` from the coarse planner's pad escapes over ``net_codes``."""
    groups: dict[int, list[str]] = {}
    for pad in graph["objects"]["pads"]:
        net = int(pad.get("net", 0) or 0)
        if net in net_codes:
            groups.setdefault(net, []).append(pad["object_id"])
    net_pad_groups = [groups[net] for net in sorted(groups) if len(groups[net]) >= 2]
    if not net_pad_groups:
        return {}
    rules = resolve_routing_rules(board, graph, clearance_mm=clearance_mm)
    # Planner-private keys (the corridor reservation, with its per-pose shape cache) never reach
    # the engine; the baseline graph still carries them.
    engine_graph = {key: value for key, value in graph.items() if key != "routing_corridors"}
    # One round is enough: the escapes are measured before any routing round runs.
    plan = plan_global_routes_engine(
        engine_graph, net_pad_groups, rules=engine_rules(rules, board, graph), layers=None,
        allow_vias=True, coarse_grid_mm=0.0, max_iterations=1,
        deadline_ms=max_time_budget_ms(), timeout_s=routing_timeout_s())
    deficits = (plan.get("layout_feedback") or {}).get("pad_escape_deficits") or []
    return {item["pad_id"]: (int(item.get("deficit") or 0),
                             f"{item.get('reference', '')}.{item.get('pad_number', '')}")
            for item in deficits if isinstance(item, dict) and item.get("pad_id")}


def _footprint_box(footprint: dict[str, Any], pose: dict[str, float]) -> Box:
    return polygons_bbox(_envelope_polygons(pose, footprint), 0.0)


def _near(first: Box, second: Box, margin: float) -> bool:
    return (first[0] - margin <= second[2] and second[0] - margin <= first[2] and
            first[1] - margin <= second[3] and second[1] - margin <= first[3])


def escape_regressions(board: Path, graph: dict[str, Any], clearance_mm: float,
                       footprints: dict[str, dict[str, Any]],
                       baseline_poses: dict[str, dict[str, float]],
                       final_poses: dict[str, dict[str, float]],
                       baseline_fanout: dict[str, tuple[int, str, str]] | None = None,
                       ) -> tuple[list[dict[str, Any]], dict[str, tuple[int, str, str]]]:
    """Every pad whose escape is worse at ``final_poses`` than at ``baseline_poses``.

    ``graph`` is the board at its baseline.  Returns the regressions, each naming the moved
    footprints held responsible (``footprint_ids``), and the baseline fan-out levels so a caller
    re-checking the same baseline can pass them back in.
    """
    moved = {object_id for object_id, pose in final_poses.items()
             if pose != baseline_poses[object_id]}
    if baseline_fanout is None:
        baseline_fanout = _fanout_levels(board, graph, clearance_mm)
    if not moved:
        return [], baseline_fanout
    final_graph = graph_at_poses(graph, final_poses, moved)
    moved_boxes = {object_id: [_footprint_box(footprints[object_id], baseline_poses[object_id]),
                               _footprint_box(footprints[object_id], final_poses[object_id])]
                   for object_id in moved}
    final_pads = {pad["object_id"]: pad for pad in final_graph["objects"]["pads"]}

    def nearby(box: Box, own: str | None) -> list[str]:
        return sorted(object_id for object_id in moved
                      if object_id == own or _near(box, moved_boxes[object_id][1],
                                                   ATTRIBUTION_MARGIN_MM))

    def responsible(key: str, footprint_id: str | None) -> list[str]:
        pad = final_pads.get(key)
        if pad is not None:
            found = nearby(pad_world_bbox(pad), pad["footprint_id"])
            if not found:
                # Nothing moved near it: the net's tree changed, so its moved pads answer.
                net = int(pad.get("net", 0) or 0)
                found = sorted({item["footprint_id"] for item in final_pads.values()
                                if net and int(item.get("net", 0) or 0) == net} & moved)
        else:
            owner = footprint_id or ""
            found = nearby(_footprint_box(footprints[owner], final_poses[owner]), owner) \
                if owner in footprints else []
        return found or sorted(moved)

    regressions: list[dict[str, Any]] = []
    final_fanout = _fanout_levels(board, final_graph, clearance_mm)
    for key, (level, label, footprint_id) in sorted(final_fanout.items()):
        before = baseline_fanout.get(key, (0, label, footprint_id))[0]
        if level > before:
            regressions.append({"evaluator": "fanout_feasibility", "pad": label,
                                "before": before, "after": level,
                                "footprint_ids": responsible(key, footprint_id)})

    # The coarse escapes only change near a move, so only the nets with a pad there are planned.
    regions = [box for boxes in moved_boxes.values() for box in boxes]
    net_codes = {int(pad.get("net", 0) or 0)
                 for pads in (graph["objects"]["pads"], final_graph["objects"]["pads"])
                 for pad in pads
                 if int(pad.get("net", 0) or 0) > 0 and
                 not is_ground_net_name(str(pad.get("net_name") or "")) and
                 any(_near(pad_world_bbox(pad), box, ATTRIBUTION_MARGIN_MM) for box in regions)}
    before_deficits = _coarse_deficits(board, graph, clearance_mm, net_codes)
    after_deficits = _coarse_deficits(board, final_graph, clearance_mm, net_codes)
    for pad_id, (deficit, label) in sorted(after_deficits.items()):
        before = before_deficits.get(pad_id, (0, label))[0]
        if deficit > before:
            regressions.append({"evaluator": "coarse_pad_escape", "pad": label,
                                "before": before, "after": deficit,
                                "footprint_ids": responsible(pad_id, None)})
    return regressions, baseline_fanout


__all__ = ["ATTRIBUTION_MARGIN_MM", "escape_regressions", "graph_at_poses"]
