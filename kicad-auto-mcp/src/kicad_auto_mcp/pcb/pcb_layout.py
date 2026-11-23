from __future__ import annotations

import math
import random
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from .pcb_board import read_pcb_graph
from ..core.errors import KicadAutoError
from ..core.operation_control import OperationCanceled
from ..core.geometry import box_overlap_area, polygons_bbox, segments_cross
from ..core.hash_utils import digest_hex
from .pcb_placement_constraints import (_angle_error, _apply_edge_anchors, _compile_relationships,
                                        _constraint_error, _constraint_results, _pad_position,
                                        _pads_for_group, _relation_polygons)
from .pcb_placement_geometry import (_axis_movable, _axis_offsets, _candidate_offsets,
                                     _constraint_polygons,
                                     _board_keepout_collision, _embedded_keepout_collision,
                                     _envelope_polygons, _envelopes_collide, _fixed,
                                     _footprint_keepout_polygon, _footprints_collide,
                                     _keepout_applies, _line_outline_polygon,
                                     _placement_inside_board, _preboard_layout_bbox, _rect,
                                     _role_polygons, _rotation_candidates, _snap)
from ..core.net_names import is_ground_net_name, is_rail_net_name
from .pcb_semantic_constraints import compile_semantic_placement_constraints, footprint_pad_counts
from .pcb_placement_corridors import (WARNING_CORRIDOR_COST_MM, corridor_collision,
                                      corridor_warning_cost, routing_corridors_for_board)


ROUTING_CROSSING_WEIGHT = 5.0
SERVICE_ORIENTATION_WEIGHT = 6.0
DEFAULT_ANNEAL_ITERATIONS = 300
DEFAULT_CANDIDATE_COUNT = 4
MAX_CANDIDATE_COUNT = 8
AUTO_CORRIDOR_MARGIN_MM = 1.5
BOARD_OUTLINE_SOURCES = {
    "existing_saved_edge_cuts", "project_mechanical_spec", "imported_enclosure_constraint",
    "user_confirmed_dimensions",
}


def _two_terminal(graph: dict[str, Any], object_id: str) -> bool:
    """Generic placement's only part distinction: two pads or fewer.  It never guesses what a
    part is; connectors and other roles reach placement as constraints from role records."""
    return footprint_pad_counts(graph).get(str(object_id), 0) <= 2


def _footprint_area(pose: dict[str, float], footprint: dict[str, Any]) -> float:
    rect = _rect(pose, footprint, 0.0)
    return max(0.0, (rect[2] - rect[0]) * (rect[3] - rect[1]))


def _net_degree(graph: dict[str, Any]) -> dict[str, int]:
    """Return non-plane connectivity degree for generic macro ranking."""
    names = {item["code"]: str(item.get("name", ""))
             for item in graph.get("objects", {}).get("nets", [])}
    degree: dict[str, set[int]] = {}
    for pad in graph.get("objects", {}).get("pads", []):
        net = int(pad.get("net", 0) or 0)
        if net <= 0:
            continue
        if is_rail_net_name(names.get(net, "") or pad.get("net_name", "")):
            continue
        degree.setdefault(str(pad["footprint_id"]), set()).add(net)
    return {object_id: len(nets) for object_id, nets in degree.items()}


def _placement_priority(graph: dict[str, Any], pose: dict[str, float],
                        footprint: dict[str, Any]) -> tuple[int, float, int, str]:
    """Return a stable macro priority; larger tuple values are placed earlier."""
    degree = _net_degree(graph).get(str(footprint.get("object_id")), 0)
    return (1 if _two_terminal(graph, str(footprint.get("object_id"))) else 4,
            _footprint_area(pose, footprint), degree, str(footprint.get("reference", "")))


def _service_target_point(graph: dict[str, Any], relation: dict[str, Any],
                          poses: dict[str, dict[str, float]],
                          footprints: dict[str, dict[str, Any]]) -> tuple[float, float]:
    if relation["kind"] == "served_pad_proximity":
        pads = _pads_for_group(graph, relation["target"], relation["served_pad_group"])
        if pads:
            return _pad_position(pads[0], poses[relation["target"]])
    return poses[relation["target"]]["x_mm"], poses[relation["target"]]["y_mm"]


def _served_pad_orientation_error(graph: dict[str, Any], relation: dict[str, Any],
                                  poses: dict[str, dict[str, float]]) -> float:
    """Return a normalized penalty for a source service pad facing away from its target."""
    if relation["kind"] != "served_pad_proximity":
        return 0.0
    source_pads = _pads_for_group(graph, relation["source"], relation.get("source_pad_group", []))
    target_pads = _pads_for_group(graph, relation["target"], relation.get("served_pad_group", []))
    if not source_pads or not target_pads:
        return 0.0
    source_point = _pad_position(source_pads[0], poses[relation["source"]])
    source_center = (poses[relation["source"]]["x_mm"], poses[relation["source"]]["y_mm"])
    source_vector = (source_point[0] - source_center[0], source_point[1] - source_center[1])
    if math.hypot(*source_vector) < 0.25:
        return 0.0
    target_point = (
        sum(_pad_position(pad, poses[relation["target"]])[0] for pad in target_pads) / len(target_pads),
        sum(_pad_position(pad, poses[relation["target"]])[1] for pad in target_pads) / len(target_pads),
    )
    target_vector = (target_point[0] - source_center[0], target_point[1] - source_center[1])
    if math.hypot(*target_vector) < 0.25:
        return 0.0
    source_angle = math.degrees(math.atan2(source_vector[1], source_vector[0]))
    target_angle = math.degrees(math.atan2(target_vector[1], target_vector[0]))
    # Normalize 0..180 degrees to 0..2 so a 180-degree back-facing service pad is meaningfully
    # worse than a quarter-turn side-facing pad, while retaining a bounded objective scale.
    return _angle_error(source_angle, target_angle) / 90.0


def _served_pad_orientation_penalty(graph: dict[str, Any], relationships: list[dict[str, Any]],
                                    poses: dict[str, dict[str, float]], object_id: str | None = None
                                    ) -> float:
    return sum(relation["weight"] * SERVICE_ORIENTATION_WEIGHT *
               _served_pad_orientation_error(graph, relation, poses) ** 2
               for relation in relationships
               if relation["kind"] == "served_pad_proximity" and
               (object_id is None or object_id in {relation.get("source"), relation.get("target")}))


def _seed_service_orientations(graph: dict[str, Any], footprints: dict[str, dict[str, Any]],
                               poses: dict[str, dict[str, float]],
                               relationships: list[dict[str, Any]]) -> dict[str, float]:
    """Seed a service provider's rotation from its signal pad toward its served target.

    This is only an initial discrete hint.  Collision checks and the later objective/legalization
    passes remain authoritative, but a control pad no longer starts every run at 0° merely because
    the stochastic refinement did not sample the useful quarter-turn.
    """
    seeded: dict[str, float] = {}
    for object_id in sorted(poses):
        if _fixed(footprints[object_id]):
            continue
        relations = [relation for relation in relationships
                      if relation["kind"] == "served_pad_proximity" and
                      relation.get("source") == object_id]
        if not relations:
            continue
        candidates = _rotation_candidates(footprints[object_id], poses[object_id])
        scores = {
            rotation: sum(relation["weight"] *
                          _served_pad_orientation_error(
                              graph, relation,
                              {**poses, object_id: {**poses[object_id],
                                                    "rotation_deg": rotation}}) ** 2
                          for relation in relations)
            for rotation in candidates
        }
        chosen = min(candidates, key=lambda rotation: (scores[rotation], rotation))
        current = poses[object_id]["rotation_deg"] % 360.0
        if chosen != current and scores[chosen] < scores.get(current, math.inf) - 1e-9:
            poses[object_id]["rotation_deg"] = chosen
            seeded[object_id] = chosen
    return seeded


def _service_side(graph: dict[str, Any], relation: dict[str, Any],
                  poses: dict[str, dict[str, float]],
                  footprints: dict[str, dict[str, Any]]) -> tuple[str, tuple[float, float],
                                                                    tuple[float, float, float, float]]:
    target_point = _service_target_point(graph, relation, poses, footprints)
    target_reference = (_role_polygons(poses[relation["target"]], footprints[relation["target"]],
                                       "land_pattern") or
                        _role_polygons(poses[relation["target"]], footprints[relation["target"]],
                                       "assembly_body"))
    target_bbox = (polygons_bbox(target_reference) if target_reference else
                   polygons_bbox(_relation_polygons(poses[relation["target"]],
                                                     footprints[relation["target"]])))
    distances = {"left": abs(target_point[0] - target_bbox[0]),
                 "right": abs(target_bbox[2] - target_point[0]),
                 "top": abs(target_point[1] - target_bbox[1]),
                 "bottom": abs(target_bbox[3] - target_point[1])}
    return min(distances, key=lambda item: (distances[item], item)), target_point, target_bbox


def _seed_service_corridors(graph: dict[str, Any], footprints: dict[str, dict[str, Any]],
                            poses: dict[str, dict[str, float]],
                            relationships: list[dict[str, Any]], clearance: float,
                            grid: float) -> dict[str, Any]:
    """Seed service providers into deterministic, capacity-aware radial corridors.

    Providers with smaller effective envelopes are placed closer to the served target, while
    larger controls/connectors are placed farther out.  This leaves a usable service corridor
    instead of placing every provider at the same target edge and letting legalization displace
    the last object arbitrarily.
    """
    # A passive can participate in several nets and therefore produce several semantic
    # relations.  Seed it only once; otherwise a later relation silently overwrites the
    # position chosen by an earlier corridor and the result is order-dependent.
    selected_by_source: dict[str, dict[str, Any]] = {}
    for relation in relationships:
        if relation["kind"] not in {"served_pad_proximity", "proximity"}:
            continue
        source, target = relation.get("source"), relation.get("target")
        if source not in footprints or target not in footprints:
            continue
        source_fp = footprints[source]
        if source_fp.get("locked") or source_fp.get("layout_anchor"):
            continue
        if relation.get("strength") == "hard":
            continue
        current = selected_by_source.get(source)
        rank = (float(relation.get("weight", 1.0)),
                1 if relation["kind"] == "served_pad_proximity" else 0,
                -float(relation.get("maximum_distance_mm", relation.get("target_distance_mm", 0.0))),
                str(target))
        current_rank = ((float(current.get("weight", 1.0)),
                         1 if current["kind"] == "served_pad_proximity" else 0,
                         -float(current.get("maximum_distance_mm", current.get("target_distance_mm", 0.0))),
                         str(current.get("target", ""))) if current else None)
        if current is None or rank > current_rank:
            selected_by_source[source] = relation

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for relation in selected_by_source.values():
        side, _, _ = _service_side(graph, relation, poses, footprints)
        grouped.setdefault((relation["target"], side), []).append(relation)

    seeded = 0
    corridor_count = 0
    corridor_widths: dict[str, float] = {}
    for (target, side), items in sorted(grouped.items()):
        _, target_point, target_bbox = _service_side(graph, items[0], poses, footprints)
        ordered = sorted(
            items,
            key=lambda relation: (
                0 if _two_terminal(graph, relation["source"]) else 1,
                _footprint_area(poses[relation["source"]], footprints[relation["source"]]),
                _net_degree(graph).get(relation["source"], 0),
                str(footprints[relation["source"]].get("reference", relation["source"])),
            ),
        )
        # Reserve room for the smaller providers near the target.  The largest provider is
        # deliberately placed last/outside the corridor, which is the generic form of
        # "large anchors first, passives in between".
        widths = []
        heights = []
        for relation in ordered:
            source = relation["source"]
            source_bbox = polygons_bbox(_relation_polygons(poses[source], footprints[source]))
            widths.append(source_bbox[2] - source_bbox[0])
            heights.append(source_bbox[3] - source_bbox[1])
        if side in {"left", "right"}:
            required = sum(widths) + clearance * (len(widths) + 1) + AUTO_CORRIDOR_MARGIN_MM
        else:
            required = sum(heights) + clearance * (len(heights) + 1) + AUTO_CORRIDOR_MARGIN_MM
        corridor_count += 1
        corridor_widths[f"{target}:{side}"] = round(required, 6)

        cursor = target_bbox[0] - clearance if side == "left" else \
            target_bbox[2] + clearance if side == "right" else \
            target_bbox[1] - clearance if side == "top" else target_bbox[3] + clearance
        lane_index = 0
        for relation in ordered:
            source = relation["source"]
            source_bbox = polygons_bbox(_relation_polygons(poses[source], footprints[source]))
            half_width = (source_bbox[2] - source_bbox[0]) / 2
            half_height = (source_bbox[3] - source_bbox[1]) / 2
            lane_offset = (lane_index // 2 + 1) * (1 if lane_index % 2 == 0 else -1) * 1.5 \
                if lane_index else 0.0
            if side == "left":
                poses[source]["x_mm"] = _snap(cursor - half_width, grid)
                poses[source]["y_mm"] = _snap(target_point[1] + lane_offset, grid)
                cursor = poses[source]["x_mm"] - half_width - clearance
            elif side == "right":
                poses[source]["x_mm"] = _snap(cursor + half_width, grid)
                poses[source]["y_mm"] = _snap(target_point[1] + lane_offset, grid)
                cursor = poses[source]["x_mm"] + half_width + clearance
            elif side == "top":
                poses[source]["x_mm"] = _snap(target_point[0] + lane_offset, grid)
                poses[source]["y_mm"] = _snap(cursor - half_height, grid)
                cursor = poses[source]["y_mm"] - half_height - clearance
            else:
                poses[source]["x_mm"] = _snap(target_point[0] + lane_offset, grid)
                poses[source]["y_mm"] = _snap(cursor + half_height, grid)
                cursor = poses[source]["y_mm"] + half_height + clearance
            lane_index += 1
            seeded += 1
    return {"seeded_provider_count": seeded, "corridor_count": corridor_count,
            "corridor_widths_mm": corridor_widths}


def _seed_macro_layout(graph: dict[str, Any], footprints: dict[str, dict[str, Any]],
                       poses: dict[str, dict[str, float]], relationships: list[dict[str, Any]],
                       board: dict[str, float], clearance: float, grid: float,
                       variant: int) -> dict[str, Any]:
    """Create a provisional macro skeleton for one deterministic search variant.

    The skeleton is intentionally provisional: hard anchors and hard relative relations remain
    authoritative, while movable macro objects are placed around the graph's most central active
    object.  Rotation/mirror variants let the later candidate search resolve the otherwise
    underdetermined board orientation without pretending that a netlist contains absolute left/right
    intent.
    """
    movable = [item for item in poses if not _fixed(footprints[item])]
    if len(movable) < 2:
        return {"variant": variant, "macro_count": 0, "central_object_id": None,
                "macro_objects": []}
    degrees = _net_degree(graph)
    center = ((board["min_x_mm"] + board["max_x_mm"]) / 2,
              (board["min_y_mm"] + board["max_y_mm"]) / 2)
    active = [item for item in movable if not _two_terminal(graph, item)]
    central_pool = active or movable
    central = max(
        central_pool,
        key=lambda item: (degrees.get(item, 0),
                          _placement_priority(graph, poses[item], footprints[item])[1],
                          -ord(str(footprints[item].get("reference", " "))[:1] or " ")),
    )
    if _axis_movable(footprints[central], "x"):
        poses[central]["x_mm"] = _snap(center[0], grid)
    if _axis_movable(footprints[central], "y"):
        poses[central]["y_mm"] = _snap(center[1], grid)
    central_box = polygons_bbox(_relation_polygons(poses[central], footprints[central]))

    passive_width = passive_height = 0.0
    passive_count = 0
    for relation in relationships:
        if relation.get("target") != central or relation.get("kind") not in {"proximity", "served_pad_proximity"}:
            continue
        source = relation.get("source")
        if source not in footprints or not _two_terminal(graph, source):
            continue
        source_box = polygons_bbox(_relation_polygons(poses[source], footprints[source]))
        passive_width += source_box[2] - source_box[0]
        passive_height += source_box[3] - source_box[1]
        passive_count += 1
    corridor_x = passive_width + clearance * (passive_count + 1) + AUTO_CORRIDOR_MARGIN_MM
    corridor_y = passive_height + clearance * (passive_count + 1) + AUTO_CORRIDOR_MARGIN_MM

    remaining = sorted([item for item in movable if item != central],
                       key=lambda item: _placement_priority(graph, poses[item], footprints[item]),
                       reverse=True)
    # Four rotations of the same relative skeleton provide deterministic mirror/rotation
    # hypotheses.  The candidate evaluator, not this heuristic, selects the winner.
    side_order = ["left", "right", "bottom", "top"]
    shift = variant % len(side_order)
    side_order = side_order[shift:] + side_order[:shift]
    side_assignments = [(item, side_order[index % len(side_order)])
                        for index, item in enumerate(remaining[:6])]

    for object_id, side in side_assignments:
        if _fixed(footprints[object_id]):
            continue
        source_box = polygons_bbox(_relation_polygons(poses[object_id], footprints[object_id]))
        half_width = (source_box[2] - source_box[0]) / 2
        half_height = (source_box[3] - source_box[1]) / 2
        if side == "left":
            x = central_box[0] - clearance - half_width - corridor_x
            y = center[1]
        elif side == "right":
            x = central_box[2] + clearance + half_width + corridor_x
            y = center[1]
        elif side == "top":
            x = center[0]
            y = central_box[1] - clearance - half_height - corridor_y
        else:
            x = center[0]
            y = central_box[3] + clearance + half_height + corridor_y
        poses[object_id]["x_mm"] = _snap(x, grid)
        poses[object_id]["y_mm"] = _snap(y, grid)

    macro_objects = [central] + [item for item, _ in side_assignments]
    return {"variant": variant, "macro_count": len(macro_objects),
            "central_object_id": central, "macro_objects": sorted(set(macro_objects)),
            "reserved_corridor_x_mm": round(corridor_x, 6),
            "reserved_corridor_y_mm": round(corridor_y, 6)}


def _net_mst_segments(pads: list[dict[str, Any]], poses: dict[str, dict[str, float]]) -> list[
        tuple[tuple[float, float], tuple[float, float]]]:
    if len(pads) < 2:
        return []
    points = {pad["object_id"]: _pad_position(pad, poses[pad["footprint_id"]]) for pad in pads}
    parents = {object_id: object_id for object_id in points}

    def root(object_id: str) -> str:
        while parents[object_id] != object_id:
            parents[object_id] = parents[parents[object_id]]
            object_id = parents[object_id]
        return object_id

    edges = []
    ids = sorted(points)
    for index, left in enumerate(ids):
        for right in ids[index + 1:]:
            dx = points[left][0] - points[right][0]
            dy = points[left][1] - points[right][1]
            edges.append((dx * dx + dy * dy, left, right))
    result = []
    for _, left, right in sorted(edges):
        left_root, right_root = root(left), root(right)
        if left_root == right_root:
            continue
        parents[right_root] = left_root
        result.append((points[left], points[right]))
        if len(result) == len(points) - 1:
            break
    return result


def _estimated_connection_crossings(pads_by_net: dict[int, list[dict[str, Any]]],
                                    poses: dict[str, dict[str, float]]) -> tuple[int, int]:
    segments = [(net, start, end) for net, pads in sorted(pads_by_net.items())
                for start, end in _net_mst_segments(pads, poses)]
    crossings = sum(1 for index, (net, start, end) in enumerate(segments)
                    for other_net, other_start, other_end in segments[index + 1:]
                    if net != other_net and segments_cross(start, end, other_start, other_end))
    return crossings, len(segments)


def _net_category(name: str, fanout: int) -> str:
    if is_ground_net_name(name):
        return "plane"
    normalized = name.upper().replace("/", "_").strip("_")
    if any(token in normalized for token in ("RF", "ANT", "CLK", "XTAL")) or normalized.endswith(("_P", "_N")):
        return "special"
    if is_rail_net_name(name):
        return "power"
    if fanout >= 8:
        return "high_fanout"
    return "ordinary"


def _metrics(graph: dict[str, Any], poses: dict[str, dict[str, float]], clearance: float,
             relationships: list[dict[str, Any]],
             board_outline: list[tuple[float, float]] | None = None) -> dict[str, Any]:
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    pads_by_net: dict[int, list[dict[str, Any]]] = {}
    for pad in graph["objects"]["pads"]:
        if pad["net"] > 0:
            pads_by_net.setdefault(pad["net"], []).append(pad)
    names = {item["code"]: item["name"] for item in graph["objects"]["nets"]}
    contributions = {"ordinary": 0.0, "power": 0.0, "plane": 0.0, "high_fanout": 0.0,
                     "special_excluded": 0.0}
    raw_hpwl = 0.0
    for net, pads in pads_by_net.items():
        points = [_pad_position(pad, poses[pad["footprint_id"]]) for pad in pads]
        length = (max(x for x, _ in points) - min(x for x, _ in points) +
                  max(y for _, y in points) - min(y for _, y in points))
        raw_hpwl += length
        category = _net_category(names.get(net, "") or pads[0].get("net_name", ""), len(pads))
        weight = {"ordinary": 1.0, "power": 0.2 / max(1, len(pads) - 1), "plane": 0.0,
                  "high_fanout": 1.0 / max(1, len(pads) - 1), "special": 0.0}[category]
        key = "special_excluded" if category == "special" else category
        contributions[key] += length * weight
    hpwl = sum(contributions.values())
    ids = sorted(poses)
    envelopes = {item: _envelope_polygons(poses[item], footprints[item]) for item in ids}
    overlap_area = 0.0
    for i in range(len(ids)):
        first = envelopes[ids[i]]
        for j in range(i + 1, len(ids)):
            second = envelopes[ids[j]]
            if _footprints_collide(footprints[ids[i]], poses[ids[i]], first,
                                   footprints[ids[j]], poses[ids[j]], second, 2 * clearance):
                # Preserve the existing objective scale, but only after the exact narrow phase accepts collision.
                overlap_area += box_overlap_area(polygons_bbox(first, clearance),
                                         polygons_bbox(second, clearance))
    # Bodies in warning routing corridors (fine-pitch escape fans, wide power trunks): a soft cost.
    corridor_penalty = sum(corridor_warning_cost(graph.get("routing_corridors"), footprints, poses,
                                                 item, envelopes[item], clearance)
                           for item in ids)
    proximity_penalty = 0.0
    block_penalty = 0.0
    alignment_error = 0.0
    semantic_penalty = served_pad_penalty = served_pad_orientation_penalty = accessibility_penalty = 0.0
    hard_violations = 0
    constraint_errors = _constraint_results(graph, relationships, poses, footprints, board_outline)
    by_id = {item["constraint_id"]: item for item in constraint_errors}
    for relation in relationships:
        error = by_id.get(relation["constraint_id"], {}).get("error", 0.0)
        if relation["strength"] == "hard" and error > 1e-6:
            hard_violations += 1
        if relation["kind"] == "proximity":
            proximity_penalty += relation["weight"] * error * error
        elif relation["kind"] == "functional_block":
            members = [poses[item] for item in relation["members"]]
            cx = sum(item["x_mm"] for item in members) / len(members)
            cy = sum(item["y_mm"] for item in members) / len(members)
            block_penalty += relation["weight"] * sum(math.hypot(item["x_mm"] - cx, item["y_mm"] - cy)
                                                       for item in members)
            if relation["alignment"] == "row":
                alignment_error += sum(abs(item["y_mm"] - cy) for item in members)
            elif relation["alignment"] == "column":
                alignment_error += sum(abs(item["x_mm"] - cx) for item in members)
        else:
            if relation["kind"] == "served_pad_proximity":
                served_pad_penalty += relation["weight"] * error * error
                served_pad_orientation_penalty += relation["weight"] * SERVICE_ORIENTATION_WEIGHT * \
                    _served_pad_orientation_error(graph, relation, poses) ** 2
            elif relation["kind"] == "edge_access":
                accessibility_penalty += relation["weight"] * error * error
            else:
                semantic_penalty += relation["weight"] * error * error
    keepout_penalty = 0.0
    for object_id, footprint in footprints.items():
        anchor = footprint.get("layout_anchor") or {}
        keepout = _constraint_polygons(anchor.get("keepout"), poses[object_id]) if anchor else []
        if keepout:
            keepout_penalty += sum(1.0 for other in poses if other != object_id and
                                   _envelopes_collide(keepout, _envelope_polygons(poses[other], footprints[other]),
                                                      clearance))
        for embedded in footprint.get("footprint_keepouts", []):
            if not embedded.get("forbid", {}).get("footprints"):
                continue
            polygon = _footprint_keepout_polygon(embedded, poses[object_id])
            if not polygon:
                continue
            keepout_penalty += sum(1.0 for other in poses if other != object_id and
                                   _keepout_applies(embedded, footprints[other]) and
                                   _envelopes_collide([polygon],
                                                      _envelope_polygons(poses[other], footprints[other]),
                                                      clearance))
    constraint_penalty = (proximity_penalty + block_penalty + alignment_error * 2.0 + semantic_penalty +
                          served_pad_penalty + accessibility_penalty + keepout_penalty * 1000.0 +
                          served_pad_orientation_penalty +
                          hard_violations * 1_000_000.0)
    estimated_crossings, estimated_connections = _estimated_connection_crossings(pads_by_net, poses)
    routing_crossing_penalty = estimated_crossings * ROUTING_CROSSING_WEIGHT
    board = graph["board"].get("outline_bbox")
    if board:
        board_area = max(1e-9, (board["max_x_mm"] - board["min_x_mm"]) *
                         (board["max_y_mm"] - board["min_y_mm"]))
    else:
        # Pre-board displacement has no mechanical area to normalize against.  Use the current
        # occupied placement envelope as a stable diagnostic denominator, never as containment.
        occupied = [_rect(poses[item], footprints[item], 0.0) for item in poses]
        if occupied:
            min_x = min(item[0] for item in occupied)
            min_y = min(item[1] for item in occupied)
            max_x = max(item[2] for item in occupied)
            max_y = max(item[3] for item in occupied)
            board_area = max(1e-9, (max_x - min_x) * (max_y - min_y))
        else:
            board_area = 1.0
    envelope_area = sum(max(0.0, (_rect(poses[item], footprints[item], 0)[2] -
                                      _rect(poses[item], footprints[item], 0)[0]) *
                                 (_rect(poses[item], footprints[item], 0)[3] -
                                  _rect(poses[item], footprints[item], 0)[1])) for item in poses)
    return {"hpwl_mm": round(raw_hpwl, 6), "weighted_wirelength_mm": round(hpwl, 6),
            "weighted_ordinary_signal_wirelength": round(contributions["ordinary"], 6),
            "power_plane_contribution": round(contributions["power"] + contributions["plane"] +
                                               contributions["high_fanout"], 6),
            "net_objective_contributions": {key: round(value, 6) for key, value in contributions.items()},
            "overlap_area_mm2": round(overlap_area, 6),
            "proximity_penalty": round(proximity_penalty, 6), "block_penalty": round(block_penalty, 6),
            "alignment_error_mm": round(alignment_error, 6), "constraint_penalty": round(constraint_penalty, 6),
            "hard_constraint_violations": hard_violations,
            "soft_semantic_penalties": round(semantic_penalty, 6),
            "served_pad_proximity_penalty": round(served_pad_penalty, 6),
            "served_pad_orientation_penalty": round(served_pad_orientation_penalty, 6),
            "accessibility_penalty": round(accessibility_penalty, 6),
            "keepout_penalty": round(keepout_penalty, 6),
            "constraint_results": constraint_errors,
            "estimated_connection_count": estimated_connections,
            "estimated_connection_crossings": estimated_crossings,
            "routing_crossing_penalty": round(routing_crossing_penalty, 6),
            "routing_corridor_penalty": round(corridor_penalty, 6),
            "congestion_utilization_proxy": round(envelope_area / board_area, 6),
            "objective": round(hpwl + overlap_area * 1000.0 + constraint_penalty +
                               routing_crossing_penalty + corridor_penalty, 6)}


def placement_constraint_score(graph: dict[str, Any], poses: dict[str, dict[str, float]],
                               clearance: float, relationships: list[dict[str, Any]],
                               board_outline: list[tuple[float, float]] | None) -> int:
    """Return a deterministic non-negative score for semantic placement quality.

    This deliberately excludes HPWL and coarse routing crossings.  The displacement controller
    combines this value with routing feedback so a routable board can still improve a persisted
    service relationship, while a semantic-only move never masquerades as a routing improvement.
    """
    metrics = _metrics(graph, poses, clearance, relationships, board_outline)
    value = float(metrics.get("constraint_penalty", 0.0))
    if not math.isfinite(value):
        return 2_000_000_000
    return max(0, int(round(value)))


def _align_functional_blocks(footprints: dict[str, dict[str, Any]], poses: dict[str, dict[str, float]],
                             relationships: list[dict[str, Any]], grid: float) -> None:
    for relation in relationships:
        alignment = relation.get("alignment")
        if relation["kind"] != "functional_block" or alignment is None:
            continue
        members = relation["members"]
        fixed = [item for item in members if _fixed(footprints[item])]
        if alignment == "row":
            axis = poses[fixed[0]]["y_mm"] if fixed else _snap(sum(poses[item]["y_mm"] for item in members) / len(members), grid)
            for item in members:
                if not _fixed(footprints[item]):
                    poses[item]["y_mm"] = axis
            if not fixed:
                ordered = sorted(members, key=lambda item: (poses[item]["x_mm"], item))
                widths = {item: _rect(poses[item], footprints[item], 0.0)[2] - _rect(poses[item], footprints[item], 0.0)[0]
                          for item in ordered}
                total = sum(widths.values()) + relation["spacing_mm"] * (len(ordered) - 1)
                cursor = _snap(sum(poses[item]["x_mm"] for item in ordered) / len(ordered), grid) - total / 2
                for item in ordered:
                    poses[item]["x_mm"] = cursor + widths[item] / 2
                    cursor += widths[item] + relation["spacing_mm"]
        else:
            axis = poses[fixed[0]]["x_mm"] if fixed else _snap(sum(poses[item]["x_mm"] for item in members) / len(members), grid)
            for item in members:
                if not _fixed(footprints[item]):
                    poses[item]["x_mm"] = axis
            if not fixed:
                ordered = sorted(members, key=lambda item: (poses[item]["y_mm"], item))
                heights = {item: _rect(poses[item], footprints[item], 0.0)[3] - _rect(poses[item], footprints[item], 0.0)[1]
                           for item in ordered}
                total = sum(heights.values()) + relation["spacing_mm"] * (len(ordered) - 1)
                cursor = _snap(sum(poses[item]["y_mm"] for item in ordered) / len(ordered), grid) - total / 2
                for item in ordered:
                    poses[item]["y_mm"] = cursor + heights[item] / 2
                    cursor += heights[item] + relation["spacing_mm"]


def _legalize(graph: dict[str, Any], poses: dict[str, dict[str, float]], clearance: float, grid: float,
              board_outline: list[tuple[float, float]] | None,
              relationships: list[dict[str, Any]] | None = None,
              board_bbox: dict[str, float] | None = None,
              search_rotations: bool = False) -> list[dict[str, Any]]:
    board = board_bbox or graph["board"].get("outline_bbox")
    if not board:
        raise ValueError("placement legalization requires a board or pre-board search window")
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    keepouts = graph["objects"]["keepouts"]
    placed: list[tuple[str, list[list[tuple[float, float]]]]] = []
    # Each placed body's envelope box, grown by the clearance: a candidate whose grown box misses
    # it cannot collide with it, which spares the side-aware polygon pairs for almost every one.
    placed_boxes: dict[str, tuple[float, float, float, float]] = {}
    violations: list[dict[str, Any]] = []
    relationships = relationships or []
    degree = {item: 0 for item in poses}
    for relation in relationships:
        for key in ("source", "target"):
            if relation.get(key) in degree and relation.get("strength") == "hard":
                degree[relation[key]] += 1
        for item in relation.get("members", []):
            if item in degree and relation.get("strength") == "hard":
                degree[item] += 1
    def order_key(item: str) -> tuple[Any, ...]:
        fp = footprints[item]
        rect = _rect(poses[item], fp, 0.0)
        area = (rect[2] - rect[0]) * (rect[3] - rect[1])
        role_rank = _placement_priority(graph, poses[item], fp)[0]
        return (0 if fp.get("layout_anchor") or fp["locked"] else 1, -role_rank, -area,
                -degree[item], fp["reference"], item)
    order = sorted(poses, key=order_key)
    max_radius = int(max(board["max_x_mm"] - board["min_x_mm"], board["max_y_mm"] - board["min_y_mm"]) / grid) + 2
    for object_id in order:
        footprint, pose = footprints[object_id], poses[object_id]
        original = (pose["x_mm"], pose["y_mm"])
        original_rotation = pose["rotation_deg"]
        placed_ids = {item for item, _ in placed}
        free = [axis for axis in ("x", "y") if _axis_movable(footprint, axis)]
        accepted: tuple[float, list[list[tuple[float, float]]], float, float, float] | None = None
        checked = 0
        # A part that cannot move is judged at its one pose; what refuses it is reported.
        pinned = not _axis_movable(footprint, "x") and not _axis_movable(footprint, "y")
        blocked_by: list[str] = []
        rotations = _rotation_candidates(footprint, pose) if search_rotations else (original_rotation,)
        candidate_budget = 256 if search_rotations else 64
        for rotation in rotations:
            pose["rotation_deg"] = rotation
            orientation_checked = 0
            # A part free along one axis (an edge-anchored connector) has one pose per offset on
            # that axis; walking the 2-D rings repeated each of them once per ring.
            for dx, dy in (((0, 0),) if not free else
                           _candidate_offsets(max_radius) if len(free) == 2 else
                           _axis_offsets(max_radius, free[0])):
                checked += 1
                orientation_checked += 1
                pose["x_mm"] = (_snap(original[0] + dx * grid, grid)
                                if _axis_movable(footprint, "x") else original[0])
                pose["y_mm"] = (_snap(original[1] + dy * grid, grid)
                                if _axis_movable(footprint, "y") else original[1])
                polygons = _envelope_polygons(pose, footprint)
                keepout_collision = _board_keepout_collision(keepouts, footprint, polygons, clearance)
                embedded_keepout_collision = _embedded_keepout_collision(
                    footprints, poses, object_id, polygons, clearance, placed_ids) or \
                    corridor_collision(graph.get("routing_corridors"), footprints, poses,
                                       object_id, polygons, clearance, placed_ids)
                antenna_keepout_collision = any(
                    other_id != object_id and (footprints[other_id].get("layout_anchor") or {}).get("keepout") and
                    _envelopes_collide(polygons, _constraint_polygons(
                        footprints[other_id]["layout_anchor"]["keepout"], poses[other_id]), clearance)
                    for other_id in poses)
                hard_errors = []
                for relation in relationships:
                    participants = ({value for value in (relation.get("source"), relation.get("target")) if value} |
                                    set(relation.get("members", [])))
                    if (relation.get("strength") != "hard" or object_id not in participants or
                            any(other not in placed_ids and not _fixed(footprints[other])
                                for other in participants - {object_id})):
                        continue
                    hard_errors.append(_constraint_error(graph, relation, poses, footprints, board_outline))
                inside = _placement_inside_board(footprint, pose, board, board_outline, clearance)
                box = polygons_bbox(polygons, clearance)
                near = [(other_id, other) for other_id, other in placed
                        if box_overlap_area(box, placed_boxes[other_id]) > 0]
                hard_broken = any(error > 1e-6 for error in hard_errors)
                legal = (inside and not keepout_collision and not embedded_keepout_collision and
                         not antenna_keepout_collision and not hard_broken)
                if pinned:
                    colliding = [footprints[other_id]["reference"] for other_id, other in near
                                 if _footprints_collide(footprint, pose, polygons, footprints[other_id],
                                                        poses[other_id], other, 2 * clearance)]
                    blocked_by = ([] if inside else ["outside_board_outline"]) + \
                        (["board_keepout"] if keepout_collision else []) + \
                        (["footprint_keepout_or_corridor"] if embedded_keepout_collision else []) + \
                        (["antenna_keepout"] if antenna_keepout_collision else []) + \
                        (["hard_constraint"] if hard_broken else []) + \
                        [f"overlaps:{reference}" for reference in colliding]
                    legal = legal and not colliding
                else:
                    legal = legal and not any(
                        _footprints_collide(footprint, pose, polygons, footprints[other_id],
                                            poses[other_id], other, 2 * clearance)
                        for other_id, other in near)
                if legal:
                    soft = sum(relation.get("weight", 1.0) * _constraint_error(
                        graph, relation, poses, footprints, board_outline) ** 2
                               for relation in relationships if relation.get("strength") == "soft" and
                               object_id in {relation.get("source"), relation.get("target")})
                    soft += _served_pad_orientation_penalty(graph, relationships, poses, object_id)
                    soft += corridor_warning_cost(graph.get("routing_corridors"), footprints,
                                                  poses, object_id, polygons, clearance,
                                                  placed_ids)
                    future_hard = sum(_constraint_error(graph, relation, poses, footprints,
                                                        board_outline) ** 2 * 1000.0
                                      for relation in relationships if relation.get("strength") == "hard" and
                                      object_id in ({value for value in (relation.get("source"),
                                                                         relation.get("target")) if value} |
                                                    set(relation.get("members", []))))
                    score = (math.hypot(pose["x_mm"] - original[0], pose["y_mm"] - original[1]) +
                             soft + future_hard)
                    candidate = (score, polygons, pose["x_mm"], pose["y_mm"], pose["rotation_deg"])
                    if accepted is None or candidate[0] < accepted[0] - 1e-9:
                        accepted = candidate
                if orientation_checked >= candidate_budget and accepted is not None:
                    # Keep a bounded deterministic neighborhood per orientation while still testing
                    # all four rotations.  The old implementation stopped after the first orientation
                    # and therefore could never discover a rotate-then-translate pose.
                    break
        if accepted is None:
            pose["x_mm"], pose["y_mm"] = original
            pose["rotation_deg"] = original_rotation
            violations.append({"kind": "placement_unresolved", "object_id": object_id,
                               "reference": footprint["reference"], "checked_candidates": checked,
                               **({"reason": "locked" if footprint["locked"] else "layout_anchor",
                                   "blocked_by": blocked_by} if pinned else {})})
            accepted_polygons = _envelope_polygons(pose, footprint)
        else:
            _, accepted_polygons, pose["x_mm"], pose["y_mm"], pose["rotation_deg"] = accepted
        placed.append((object_id, accepted_polygons))
        placed_boxes[object_id] = polygons_bbox(accepted_polygons, clearance)
    results = _constraint_results(graph, relationships, poses, footprints, board_outline)
    violations.extend({"kind": "hard_constraint_violation", **item} for item in results
                      if item["strength"] == "hard" and not item["satisfied"])
    return violations


def _local_move_feasible(graph: dict[str, Any], poses: dict[str, dict[str, float]], object_id: str,
                         clearance: float, board_outline: list[tuple[float, float]] | None,
                         relationships: list[dict[str, Any]]) -> bool:
    board = graph["board"].get("outline_bbox")
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    footprint, pose = footprints[object_id], poses[object_id]
    polygons = _envelope_polygons(pose, footprint)
    if not _placement_inside_board(footprint, pose, board, board_outline, clearance):
        return False
    if _board_keepout_collision(graph["objects"]["keepouts"], footprint, polygons, clearance):
        return False
    if _embedded_keepout_collision(footprints, poses, object_id, polygons, clearance) or \
            corridor_collision(graph.get("routing_corridors"), footprints, poses, object_id,
                               polygons, clearance):
        return False
    if any(other != object_id and _footprints_collide(
            footprint, pose, polygons, footprints[other], poses[other],
            _envelope_polygons(poses[other], footprints[other]), 2 * clearance)
           for other in poses):
        return False
    if any(other != object_id and (footprints[other].get("layout_anchor") or {}).get("keepout") and
           _envelopes_collide(polygons, _constraint_polygons(
               footprints[other]["layout_anchor"]["keepout"], poses[other]), clearance)
           for other in poses):
        return False
    return not any(item["strength"] == "hard" and not item["satisfied"]
                   for item in _constraint_results(graph, relationships, poses, footprints, board_outline))


def _seed_hard_directional_relations(footprints: dict[str, dict[str, Any]],
                                     poses: dict[str, dict[str, float]],
                                     relationships: list[dict[str, Any]], grid: float) -> None:
    """Give hard side relations a feasible deterministic starting pose.

    Legalization can preserve a relation once both participants are placed, but a pure force seed
    has no reason to discover a hard side from an arbitrary existing board.  A short fixed-point
    pass makes the relation explicit before force/anneal without moving locked or anchored objects.
    """
    directional = {"left_of", "right_of", "above", "below"}
    for _ in range(max(1, len(relationships))):
        changed = False
        for relation in relationships:
            if relation.get("strength") != "hard" or relation.get("kind") not in directional:
                continue
            source_id, target_id = relation.get("source"), relation.get("target")
            if source_id not in poses or target_id not in poses:
                continue
            if not (_axis_movable(footprints[source_id], "x") or
                    _axis_movable(footprints[source_id], "y")):
                continue
            source_box = polygons_bbox(_relation_polygons(poses[source_id], footprints[source_id]))
            target_box = polygons_bbox(_relation_polygons(poses[target_id], footprints[target_id]))
            source_cx = (source_box[0] + source_box[2]) / 2
            source_cy = (source_box[1] + source_box[3]) / 2
            target_cx = (target_box[0] + target_box[2]) / 2
            target_cy = (target_box[1] + target_box[3]) / 2
            gap = relation.get("minimum_gap_mm", 0.0)
            desired_x, desired_y = poses[source_id]["x_mm"], poses[source_id]["y_mm"]
            if relation["kind"] == "left_of":
                desired_x += target_box[0] - gap - source_box[2]
                desired_y += target_cy - source_cy
            elif relation["kind"] == "right_of":
                desired_x += target_box[2] + gap - source_box[0]
                desired_y += target_cy - source_cy
            elif relation["kind"] == "above":
                desired_x += target_cx - source_cx
                desired_y += target_box[1] - gap - source_box[3]
            else:
                desired_x += target_cx - source_cx
                desired_y += target_box[3] + gap - source_box[1]
            if _axis_movable(footprints[source_id], "x"):
                desired_x = _snap(desired_x, grid)
            else:
                desired_x = poses[source_id]["x_mm"]
            if _axis_movable(footprints[source_id], "y"):
                desired_y = _snap(desired_y, grid)
            else:
                desired_y = poses[source_id]["y_mm"]
            if (desired_x, desired_y) != (poses[source_id]["x_mm"], poses[source_id]["y_mm"]):
                poses[source_id]["x_mm"], poses[source_id]["y_mm"] = desired_x, desired_y
                changed = True
        if not changed:
            break


def _plan_pcb_layout_single(board: Path, clearance_mm: float = 0.25, grid_mm: float = 0.5, seed: int = 0,
                            force_iterations: int = 30, anneal_iterations: int | None = None,
                            placement_constraints: list[dict[str, Any]] | None = None,
                            board_outline_source: str | None = None,
                            preboard: bool = False,
                            clearance_source: str = "explicit",
                            operation_guard: Callable[[str, float | None], None] | None = None,
                            layout_variant: int = 0,
                            generation_input: dict[str, Any] | None = None) -> dict[str, Any]:
    check_operation = operation_guard or (lambda _stage, _progress=None: None)
    started = time.perf_counter()
    check_operation("graph_preparation", 0.01)
    requested_anneal = anneal_iterations
    anneal_iterations = DEFAULT_ANNEAL_ITERATIONS if anneal_iterations is None else anneal_iterations
    if clearance_mm < 0 or grid_mm <= 0 or force_iterations < 0 or anneal_iterations < 0:
        raise ValueError("layout parameters must be non-negative and grid_mm positive")
    graph = deepcopy(read_pcb_graph(board))
    # Predicted pair corridors are keep-outs for every body that does not own them, warning
    # corridors a soft cost; the gate checks the same corridors.
    graph["routing_corridors"], _ = routing_corridors_for_board(board, graph, clearance_mm)
    graph_ready = time.perf_counter()
    bbox = graph["board"].get("outline_bbox")
    if not bbox:
        # Separate "no Edge.Cuts at all" from "edges exist but form no usable contour", so the
        # caller learns whether to draw an outline or to close the one already there.  The
        # explicit pre-board mode uses a virtual search window only; it never becomes containment
        # geometry or a release outline.
        if graph["objects"].get("board_edges"):
            raise ValueError("layout requires one closed non-branching board outline")
        if not preboard:
            raise ValueError("layout requires a line-defined board outline")
        if board_outline_source is not None:
            raise ValueError("pre-board layout must omit board_outline_source")
        bbox = _preboard_layout_bbox(graph)
        board_outline = None
        board_outline_source = "preboard_search_window"
    else:
        if preboard and board_outline_source is not None:
            raise ValueError("pre-board layout must omit board_outline_source")
        board_outline = _line_outline_polygon(graph)
        if board_outline_source not in BOARD_OUTLINE_SOURCES:
            raise KicadAutoError(
                "board_outline_source_missing",
                "board_outline_source is required and must be one of: "
                + ", ".join(sorted(BOARD_OUTLINE_SOURCES)),
                expected=sorted(BOARD_OUTLINE_SOURCES), received=board_outline_source)
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    if not footprints:
        raise ValueError("layout requires at least one footprint")
    input_components = {
        str(item.get("component_id")): item
        for item in (generation_input or {}).get("component_blocks", [])
        if isinstance(item, dict) and item.get("component_id")
    }
    for object_id, footprint in footprints.items():
        component = input_components.get(object_id)
        allowed = component.get("allowed_rotation_codes") if component else None
        if isinstance(allowed, list) and allowed:
            footprint["allowed_rotation_codes"] = list(allowed)
    # A curved courtyard (circle, arc) is polygonized within a stated tolerance and placed like
    # any polygon, as the placement gate does; only one without readable geometry is refused.
    unsupported = [item for item in footprints.values()
                   if (item.get("placement_envelope") or {}).get("source") == "courtyard" and
                   not (item["placement_envelope"].get("geometry") or {}).get("polygons")]
    if unsupported:
        details = ", ".join(f"{item['reference']}:{'/'.join(item['placement_envelope']['reason_codes'])}"
                            for item in unsupported)
        raise ValueError(f"layout unsupported courtyard geometry: {details}")
    poses = {object_id: {"x_mm": item["position"]["x_mm"], "y_mm": item["position"]["y_mm"],
                         "rotation_deg": item["rotation_deg"]} for object_id, item in footprints.items()}
    initial = deepcopy(poses)
    automatic_inference_count = 0
    if placement_constraints is None:
        # Direct callers of the low-level planner do not necessarily pass through the workspace
        # semantic compiler.  Give them the same deterministic netlist fallback as the workspace
        # path, while keeping an explicitly supplied empty list an intentional opt-out.
        inferred = compile_semantic_placement_constraints(graph)
        constraints = list(inferred.get("constraints", []))
        automatic_inference_count = int(inferred.get("inferred_constraint_count", 0) or 0)
    else:
        constraints = list(placement_constraints)
    _apply_edge_anchors(graph, footprints, poses, constraints, clearance_mm)
    relationships = _compile_relationships(footprints, constraints)
    macro_seed: dict[str, Any] = {}
    corridor_seed: dict[str, Any] = {}
    inside_count = sum(_placement_inside_board(footprints[item], poses[item], bbox, board_outline, 0.0)
                       for item in poses)
    normalization_applied = inside_count < max(1, math.ceil(len(poses) / 2))
    if normalization_applied:
        movable = [item for item in sorted(poses) if not footprints[item]["locked"] and
                   not footprints[item].get("layout_anchor")]
        columns = max(1, math.ceil(math.sqrt(len(movable))))
        spacing_x = max(grid_mm, (bbox["max_x_mm"] - bbox["min_x_mm"]) / (columns + 1))
        rows = max(1, math.ceil(len(movable) / columns))
        spacing_y = max(grid_mm, (bbox["max_y_mm"] - bbox["min_y_mm"]) / (rows + 1))
        for index, item in enumerate(movable):
            poses[item]["x_mm"] = _snap(bbox["min_x_mm"] + (index % columns + 1) * spacing_x, grid_mm)
            poses[item]["y_mm"] = _snap(bbox["min_y_mm"] + (index // columns + 1) * spacing_y, grid_mm)
    macro_seed = _seed_macro_layout(graph, footprints, poses, relationships, bbox,
                                    clearance_mm, grid_mm, layout_variant)
    _seed_hard_directional_relations(footprints, poses, relationships, grid_mm)
    corridor_seed = _seed_service_corridors(graph, footprints, poses, relationships,
                                             clearance_mm, grid_mm)
    orientation_seed = _seed_service_orientations(graph, footprints, poses, relationships)
    initialization_ready = time.perf_counter()
    pads_by_net: dict[int, list[dict[str, Any]]] = {}
    for pad in graph["objects"]["pads"]:
        if pad["net"] > 0:
            pads_by_net.setdefault(pad["net"], []).append(pad)
    macro_objects = set(macro_seed.get("macro_objects", []))

    # Deterministic force seed: connected component centroids attract; close bodies repel.
    for force_iteration in range(force_iterations):
        check_operation("force_legalization", 0.10 + 0.25 * (force_iteration / max(1, force_iterations)))
        delta = {object_id: [0.0, 0.0] for object_id in poses}
        net_names = {item["code"]: item["name"] for item in graph["objects"]["nets"]}
        for net, pads in pads_by_net.items():
            members = sorted({pad["footprint_id"] for pad in pads})
            if len(members) < 2:
                continue
            category = _net_category(net_names.get(net, "") or pads[0].get("net_name", ""), len(pads))
            attraction = {"ordinary": 0.04, "power": 0.008 / max(1, len(pads) - 1),
                          "plane": 0.0, "high_fanout": 0.04 / max(1, len(pads) - 1),
                          "special": 0.0}[category]
            if attraction == 0:
                continue
            cx = sum(poses[item]["x_mm"] for item in members) / len(members)
            cy = sum(poses[item]["y_mm"] for item in members) / len(members)
            for item in members:
                delta[item][0] += (cx - poses[item]["x_mm"]) * attraction
                delta[item][1] += (cy - poses[item]["y_mm"]) * attraction
        for relation in relationships:
            if relation["kind"] in {"proximity", "served_pad_proximity"}:
                left, right = relation["source"], relation["target"]
                factor = min(0.2, 0.02 * relation["weight"])
                dx = (poses[right]["x_mm"] - poses[left]["x_mm"]) * factor
                dy = (poses[right]["y_mm"] - poses[left]["y_mm"]) * factor
                delta[left][0] += dx; delta[left][1] += dy
                delta[right][0] -= dx; delta[right][1] -= dy
            elif relation["kind"] == "functional_block":
                members = relation["members"]
                cx = sum(poses[item]["x_mm"] for item in members) / len(members)
                cy = sum(poses[item]["y_mm"] for item in members) / len(members)
                factor = min(0.15, 0.015 * relation["weight"])
                for item in members:
                    delta[item][0] += (cx - poses[item]["x_mm"]) * factor
                    delta[item][1] += (cy - poses[item]["y_mm"]) * factor
        ids = sorted(poses)
        for index, left in enumerate(ids):
            for right in ids[index + 1:]:
                dx, dy = poses[left]["x_mm"] - poses[right]["x_mm"], poses[left]["y_mm"] - poses[right]["y_mm"]
                distance2 = max(dx * dx + dy * dy, 0.01)
                strength = min(0.3, 0.15 / distance2)
                delta[left][0] += dx * strength
                delta[left][1] += dy * strength
                delta[right][0] -= dx * strength
                delta[right][1] -= dy * strength
        for object_id, pose in poses.items():
            damping = 0.35 if object_id in macro_objects else 1.0
            if _axis_movable(footprints[object_id], "x"):
                pose["x_mm"] += delta[object_id][0] * damping
            if _axis_movable(footprints[object_id], "y"):
                pose["y_mm"] += delta[object_id][1] * damping
    # One legalization after the force seed (below, with rotations), not one per force step: the
    # per-step legalization was 30 of the run's 33 full legalizations.
    check_operation("force_legalization_complete", 0.38)

    force_ready = time.perf_counter()
    rng = random.Random(seed)
    _legalize(graph, poses, clearance_mm, grid_mm, board_outline, relationships, bbox,
              search_rotations=True)
    legalize_ready = time.perf_counter()
    best, best_metrics = deepcopy(poses), _metrics(graph, poses, clearance_mm, relationships, board_outline)
    current, current_score = deepcopy(poses), best_metrics["objective"]
    objective_ready = time.perf_counter()
    movable = [item for item in sorted(poses) if _axis_movable(footprints[item], "x") or
               _axis_movable(footprints[item], "y")]
    accepted_moves = rejected_infeasible = 0
    attempted = 0
    initial_refinement_score = current_score
    for iteration in range(anneal_iterations):
        check_operation("legalization_refinement", 0.40 + 0.35 * (iteration / max(1, anneal_iterations)))
        if not movable:
            break
        candidate = deepcopy(current)
        object_id = movable[rng.randrange(len(movable))]
        attempted += 1
        anchor = footprints[object_id].get("layout_anchor") or {}
        if rng.random() < 0.2 and not anchor:
            rotation_candidates = _rotation_candidates(footprints[object_id], candidate[object_id])
            current_rotation = candidate[object_id]["rotation_deg"] % 360.0
            alternatives = [rotation for rotation in rotation_candidates
                            if abs(rotation - current_rotation) > 1e-9]
            if alternatives:
                candidate[object_id]["rotation_deg"] = rng.choice(alternatives)
            else:
                if _axis_movable(footprints[object_id], "x"):
                    candidate[object_id]["x_mm"] += rng.choice([-grid_mm, grid_mm])
                if _axis_movable(footprints[object_id], "y"):
                    candidate[object_id]["y_mm"] += rng.choice([-grid_mm, grid_mm])
        else:
            if _axis_movable(footprints[object_id], "x"):
                candidate[object_id]["x_mm"] += rng.choice([-grid_mm, grid_mm])
            if _axis_movable(footprints[object_id], "y"):
                candidate[object_id]["y_mm"] += rng.choice([-grid_mm, grid_mm])
        if not _local_move_feasible(graph, candidate, object_id, clearance_mm, board_outline, relationships):
            rejected_infeasible += 1
            continue
        score = _metrics(graph, candidate, clearance_mm, relationships, board_outline)["objective"]
        temperature = max(0.01, 5.0 * (1.0 - iteration / max(1, anneal_iterations)))
        if score <= current_score or rng.random() < math.exp((current_score - score) / temperature):
            accepted_moves += 1
            current, current_score = candidate, score
            if score < best_metrics["objective"]:
                best, best_metrics = deepcopy(candidate), _metrics(
                    graph, candidate, clearance_mm, relationships, board_outline)

    anneal_ready = time.perf_counter()
    check_operation("final_legalization", 0.80)
    _align_functional_blocks(footprints, best, relationships, grid_mm)
    violations = _legalize(graph, best, clearance_mm, grid_mm, board_outline, relationships, bbox,
                           search_rotations=True)
    best_metrics = _metrics(graph, best, clearance_mm, relationships, board_outline)
    conflict_items = [item for item in best_metrics["constraint_results"]
                      if item["strength"] == "hard" and not item["satisfied"]]
    operations: list[dict[str, Any]] = []
    for object_id in sorted(best):
        before, after = initial[object_id], best[object_id]
        target = {"object_id": object_id, "kicad_uuid": footprints[object_id]["kicad_uuid"]}
        if [before["x_mm"], before["y_mm"]] != [after["x_mm"], after["y_mm"]]:
            operations.append({"op": "move_footprint", "target": target,
                               "arguments": {"position": [after["x_mm"], after["y_mm"]]}})
        if before["rotation_deg"] % 360 != after["rotation_deg"] % 360:
            operations.append({"op": "rotate_footprint", "target": target,
                               "arguments": {"rotation_deg": after["rotation_deg"]}})
    board_hash = graph["source"]["sha256"]
    candidate = {
        "schema_version": "placement_candidate.v1",
        "candidate_id": f"placement:{digest_hex(board_hash)[:16]}:{seed}",
        "base_snapshot_id": f"board:{board_hash}",
        "base_board_hash": board_hash,
        "poses": [{"footprint": {"object_ref_id": item, "kind": "footprint",
                                   "kicad_uuid": footprints[item]["kicad_uuid"] or None,
                                   "parent_ref_id": None, "fallback_key": footprints[item]["reference"],
                                   "fingerprint": None},
                   "x_mm": best[item]["x_mm"], "y_mm": best[item]["y_mm"],
                   "rotation_deg": best[item]["rotation_deg"], "layer": footprints[item]["layer"],
                   "lock_state": "locked" if footprints[item]["locked"] else
                                 "soft_locked" if footprints[item].get("layout_anchor") else "movable"}
                  for item in sorted(best)],
        "legalization": {"status": "pass" if not violations else "fail", "hard_violations": violations,
                          "conflict_set": conflict_items},
        "metrics": {**best_metrics, "initial": _metrics(graph, initial, clearance_mm, relationships,
                                                          board_outline),
                    "constraint_count": len(constraints)},
        "constraint_results": best_metrics["constraint_results"],
        "refinement": {"status": "refinement_disabled" if requested_anneal == 0 else "completed",
                       "reason": "explicit_zero_iterations" if requested_anneal == 0 else None,
                       "attempted_iterations": attempted, "accepted_moves": accepted_moves,
                       "rejected_infeasible_moves": rejected_infeasible,
                       "best_improvement": round(initial_refinement_score - best_metrics["objective"], 6),
                       "termination_reason": ("explicit_zero_iterations" if requested_anneal == 0 else
                                              "no_movable_footprints" if not movable else
                                              "iteration_budget_exhausted")},
        "acceptance_report": {"board_outline_source": board_outline_source,
                              "containment_mode": ("deferred_until_board_outline"
                                                   if board_outline is None else "authoritative_outline"),
                              "footprint_board_bound_legality": (board_outline is not None and
                                                                  not any(
                                  item["kind"] == "placement_unresolved" for item in violations)),
                              "preboard_relative_geometry_legality": (board_outline is None and
                                                                        not any(
                                                                            item["kind"] ==
                                                                            "placement_unresolved"
                                                                            for item in violations)),
                              "exact_polygon_overlap": best_metrics["overlap_area_mm2"],
                              "hard_constraint_satisfaction": not conflict_items,
                              "soft_constraint_errors": [item for item in best_metrics["constraint_results"]
                                                         if item["strength"] == "soft"],
                              "antenna_edge_rule": next((item.get("layout_anchor") for item in footprints.values()
                                                         if (item.get("layout_anchor") or {}).get("kind") ==
                                                         "antenna_edge_anchor"), None),
                              "antenna_keepout_clearance": best_metrics["keepout_penalty"] == 0,
                              "button_accessibility": [item for item in best_metrics["constraint_results"]
                                                       if item["kind"] == "edge_access"],
                              "served_pad_distance": [item for item in best_metrics["constraint_results"]
                                                      if item["kind"] == "served_pad_proximity"],
                              "unresolved_semantic_coverage": conflict_items,
                              "tracks_vias_zones_unchanged": True},
        "render_refs": [],
        "seed": seed,
        "algorithm": {"name": "force_legalize_anneal", "version": "0.5.0",
                     "parameters": {"force_iterations": force_iterations,
                                     "anneal_iterations": anneal_iterations, "grid_mm": grid_mm,
                                     "clearance_mm": clearance_mm,
                                     "clearance_source": clearance_source,
                                     "routing_crossing_weight": ROUTING_CROSSING_WEIGHT,
                                     "warning_corridor_cost_mm": WARNING_CORRIDOR_COST_MM,
                                     "orientation_search": "deterministic_quarter_turn_legalization",
                                     "service_orientation_weight": SERVICE_ORIENTATION_WEIGHT,
                                     "service_orientation_seed": orientation_seed,
                                     "placement_constraint_count": len(constraints),
                                     "automatic_inference_count": automatic_inference_count,
                                     "layout_variant": layout_variant,
                                     "macro_seed": macro_seed,
                                     "service_corridor_seed": corridor_seed,
                                     "board_outline_source": board_outline_source,
                                     "preboard": preboard,
                                     "search_window_bbox": bbox,
                                     "board_normalization_applied": normalization_applied,
                                     "placement_constraints": constraints}},
    }
    validation = {
        "validation_scope": "preboard_placement" if preboard else "board_aware_placement",
        "required_checks": ["placement_legalization", "footprint_collision", "locked_state",
                            "footprint_keepouts", "blocking_routing_corridors",
                            "semantic_relative_constraints"] +
                           ([] if preboard else ["board_containment", "drc"]),
        "deferred_checks": (["board_containment", "edge_access", "antenna_edge_proof",
                             "drc", "connectivity"] if preboard else []),
        "not_applicable_checks": ["copper_connectivity", "filled_zone_membership"],
    }
    candidate["acceptance_report"].update(validation)
    check_operation("completed", 1.0)
    finished = time.perf_counter()
    profiling = {"graph_preparation_ms": round((graph_ready - started) * 1000, 3),
                 "initialization_ms": round((initialization_ready - graph_ready) * 1000, 3),
                 "force_iterations_ms": round((force_ready - initialization_ready) * 1000, 3),
                 "legalization_ms": round((legalize_ready - force_ready) * 1000, 3),
                 "objective_metrics_ms": round((objective_ready - legalize_ready) * 1000, 3),
                 "annealing_ms": round((anneal_ready - objective_ready) * 1000, 3),
                 "final_verification_ms": round((finished - anneal_ready) * 1000, 3),
                 "total_ms": round((finished - started) * 1000, 3)}
    return {"success": not violations, "status": "legalized" if not violations else "blocked",
            "candidate": candidate, "operations": operations, "profiling": profiling,
            "limitations": ["Closed straight courtyard polygons use bbox broad-phase plus exact polygon narrow-phase; unsupported courtyard arcs/open contours fail closed. Functional-block alignment is soft and may be displaced by legalization; the straight-line MST crossing metric is only a lightweight routability estimate; curved outlines, board cutouts and holes are not yet evaluated.",
                            "Pre-board placement uses a virtual search window only; board containment, edge access and antenna-edge proof remain deferred until an authoritative outline is present."]}


def plan_pcb_layout(board: Path, clearance_mm: float = 0.25, grid_mm: float = 0.5, seed: int = 0,
                    force_iterations: int = 30, anneal_iterations: int | None = None,
                    placement_constraints: list[dict[str, Any]] | None = None,
                    board_outline_source: str | None = None,
                    preboard: bool = False,
                    clearance_source: str = "explicit",
                    operation_guard: Callable[[str, float | None], None] | None = None,
                    candidate_count: int = DEFAULT_CANDIDATE_COUNT,
                    generation_input: dict[str, Any] | None = None) -> dict[str, Any]:
    """Plan generic placement with deterministic macro variants and best-candidate selection."""
    if isinstance(candidate_count, bool) or not isinstance(candidate_count, int) or candidate_count < 1:
        raise ValueError("candidate_count must be a positive integer")
    candidate_count = min(candidate_count, MAX_CANDIDATE_COUNT)

    def objective_value(metrics: dict[str, Any]) -> float:
        raw = metrics.get("objective", math.inf)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return math.inf
        return value if math.isfinite(value) else math.inf

    if candidate_count == 1:
        started = time.perf_counter()
        selected = _plan_pcb_layout_single(
            board, clearance_mm, grid_mm, seed, force_iterations, anneal_iterations,
            placement_constraints, board_outline_source, preboard, clearance_source,
            operation_guard, 0, generation_input,
        )
        candidate = selected["candidate"]
        metrics = candidate.get("metrics") or {}
        score = {"candidate_index": 0, "seed": seed, "success": bool(selected.get("success")),
                 "objective": metrics.get("objective"),
                 "hard_constraint_violations": metrics.get("hard_constraint_violations", 0),
                 "overlap_area_mm2": metrics.get("overlap_area_mm2", 0),
                 "served_pad_proximity_penalty": metrics.get("served_pad_proximity_penalty", 0),
                 "served_pad_orientation_penalty": metrics.get("served_pad_orientation_penalty", 0),
                 "routing_crossing_penalty": metrics.get("routing_crossing_penalty", 0),
                 "congestion_utilization_proxy": metrics.get("congestion_utilization_proxy", 0)}
        candidate["algorithm"]["name"] = "macro_corridor_multistart"
        candidate["algorithm"]["version"] = "0.5.0"
        candidate["algorithm"]["parameters"].update(
            {"candidate_count": 1, "selected_candidate_index": 0,
             "candidate_scores": [score], "candidate_failures": []}
        )
        selected["profiling"]["candidate_search_ms"] = round((time.perf_counter() - started) * 1000, 3)
        selected["candidate_search"] = {"candidate_count": 1, "selected_candidate_index": 0,
                                         "selected_seed": seed, "candidate_scores": [score],
                                         "failures": []}
        return selected

    started = time.perf_counter()
    results: list[tuple[int, int, dict[str, Any]]] = []
    failures: list[dict[str, Any]] = []

    def rank(item: dict[str, Any]) -> tuple[Any, ...]:
        candidate = item.get("candidate") or {}
        metrics = candidate.get("metrics") or {}
        legalization = candidate.get("legalization") or {}
        hard = int(metrics.get("hard_constraint_violations", 0) or 0)
        hard += len(legalization.get("hard_violations", []))
        return (0 if item.get("success") else 1, hard,
                float(metrics.get("overlap_area_mm2", 0.0) or 0.0),
                objective_value(metrics),
                int(candidate.get("seed", 0) or 0))

    for index in range(candidate_count):
        variant_seed = int(seed) + index * 104729

        def candidate_guard(stage: str, progress: float | None, *, _index: int = index) -> None:
            if operation_guard is None:
                return
            mapped = None if progress is None else (_index + max(0.0, min(1.0, progress))) / candidate_count
            operation_guard(f"candidate_{_index}_{stage}", mapped)

        try:
            result = _plan_pcb_layout_single(
                board, clearance_mm, grid_mm, variant_seed, force_iterations,
                anneal_iterations, placement_constraints, board_outline_source, preboard,
                clearance_source, candidate_guard, index, generation_input,
            )
            results.append((index, variant_seed, result))
        except OperationCanceled:
            raise
        except Exception as exc:
            failures.append({"candidate_index": index, "seed": variant_seed,
                             "error": str(exc), "type": type(exc).__name__})
            if not results:
                raise

    if not results:
        raise RuntimeError("candidate search produced no layout")
    selected_index, selected_seed, selected = min(results, key=lambda item: rank(item[2]))
    scores = []
    for index, candidate_seed, result in results:
        candidate = result.get("candidate") or {}
        metrics = candidate.get("metrics") or {}
        scores.append({"candidate_index": index, "seed": candidate_seed,
                       "success": bool(result.get("success")),
                       "objective": metrics.get("objective"),
                       "hard_constraint_violations": metrics.get("hard_constraint_violations", 0),
                       "overlap_area_mm2": metrics.get("overlap_area_mm2", 0),
                       "served_pad_proximity_penalty": metrics.get("served_pad_proximity_penalty", 0),
                       "served_pad_orientation_penalty": metrics.get("served_pad_orientation_penalty", 0),
                       "routing_crossing_penalty": metrics.get("routing_crossing_penalty", 0),
                       "congestion_utilization_proxy": metrics.get("congestion_utilization_proxy", 0)})
    candidate = selected["candidate"]
    parameters = candidate.get("algorithm", {}).get("parameters", {})
    parameters.update({"candidate_count": candidate_count,
                       "selected_candidate_index": selected_index,
                       "candidate_scores": scores,
                       "candidate_failures": failures})
    candidate["algorithm"]["name"] = "macro_corridor_multistart"
    candidate["algorithm"]["version"] = "0.5.0"
    selected["profiling"]["candidate_search_ms"] = round((time.perf_counter() - started) * 1000, 3)
    selected["candidate_search"] = {"candidate_count": candidate_count,
                                     "selected_candidate_index": selected_index,
                                     "selected_seed": selected_seed,
                                     "candidate_scores": scores,
                                     "failures": failures}
    return selected
