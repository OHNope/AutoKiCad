"""Placement constraints: edge anchors, compiled relative relationships, and the per-constraint
error each candidate pose is scored against."""

from __future__ import annotations

import math
from typing import Any
from ..core.geometry import point_in_polygon, polygons_bbox
from .connector_access import DEFAULT_MAX_EDGE_GAP_MM
from .pcb_placement_geometry import (_constraint_polygons, _envelope_polygons, _envelopes_collide,
                                     _footprint_sides, _local_to_board, _rect, _resolve_footprint,
                                     _role_polygons)


SUPPORTED_RELATIVE_KINDS = {
    "left_of", "right_of", "above", "below", "preferred_side_of", "align_x", "align_y",
    "edge_access", "orientation_toward", "served_pad_proximity", "ordered_group", "proximity",
}


class EdgeAnchorMismatch(ValueError):
    """A persisted pose that does not sit where its edge anchor puts it."""


def _apply_edge_anchors(graph: dict[str, Any], footprints: dict[str, dict[str, Any]],
                        poses: dict[str, dict[str, float]], constraints: list[dict[str, Any]],
                        clearance: float, apply_pose: bool = True,
                        mismatches: list[dict[str, Any]] | None = None) -> None:
    """Bind each edge anchor to its footprint: place it (``apply_pose``), else check the
    persisted pose.  A pose that misses its anchor raises, or with ``mismatches`` is reported
    there as a hard constraint violation (a placement finding, e.g. an unplaced sch2pcb part)."""
    board = graph["board"].get("outline_bbox")
    by_reference: dict[str, list[str]] = {}
    for item in footprints.values():
        by_reference.setdefault(item["reference"], []).append(item["object_id"])
    for constraint in constraints:
        try:
            _apply_edge_anchor(board, footprints, by_reference, poses, constraint, clearance,
                               apply_pose)
        except EdgeAnchorMismatch as exc:
            if mismatches is None:
                raise
            reference = constraint.get("reference") or (
                footprints.get(str(constraint.get("object_id")), {}).get("reference")
                or constraint.get("object_id"))
            mismatches.append({
                "constraint_id": str(constraint.get("constraint_id") or
                                     f"{constraint.get('kind')}:{reference}"),
                "kind": str(constraint.get("kind")), "strength": "hard", "satisfied": False,
                "reference": str(reference), "detail": str(exc)})


def _apply_edge_anchor(board: dict[str, float] | None, footprints: dict[str, dict[str, Any]],
                       by_reference: dict[str, list[str]], poses: dict[str, dict[str, float]],
                       constraint: dict[str, Any], clearance: float, apply_pose: bool) -> None:
    kind = constraint.get("kind")
    if kind not in {"edge_anchor", "antenna_edge_anchor"}:
        return
    if board is None:
        raise ValueError(f"{kind} requires a board outline during pre-board displacement")
    if kind == "antenna_edge_anchor":
        if not constraint.get("object_id"):
            raise ValueError("antenna_edge_anchor requires UUID-backed object_id binding")
        evidence = constraint.get("evidence_refs")
        if not isinstance(evidence, list) or not evidence:
            raise ValueError("antenna_edge_anchor controlled overhang requires evidence_refs")
        if constraint.get("strength", "hard") != "hard":
            raise ValueError("antenna_edge_anchor must be hard")
    object_id = _resolve_footprint(footprints, by_reference, constraint.get("object_id"),
                                   constraint.get("reference"), kind)
    footprint, pose = footprints[object_id], poses[object_id]
    if "rotation_deg" in constraint:
        rotation = float(constraint["rotation_deg"])
        if not math.isfinite(rotation) or abs(rotation / 90.0 - round(rotation / 90.0)) > 1e-9:
            raise ValueError("edge_anchor rotation_deg must be a multiple of 90")
        normalized_rotation = rotation % 360.0
        if apply_pose:
            pose["rotation_deg"] = normalized_rotation
        elif abs((pose["rotation_deg"] - normalized_rotation + 180.0) % 360.0 - 180.0) > 1e-6:
            raise EdgeAnchorMismatch("persisted edge anchor rotation does not match the candidate board")
    side = str(constraint.get("board_side") if kind == "antenna_edge_anchor" else
               constraint.get("side") or "")
    if side not in {"left", "right", "top", "bottom"}:
        raise ValueError("edge_anchor side must be left, right, top or bottom")
    margin = float(constraint.get("margin_mm", 0.0))
    if margin < 0:
        raise ValueError("edge_anchor margin_mm must be non-negative")
    if kind == "antenna_edge_anchor":
        feature = constraint.get("anchor_feature")
        if not isinstance(feature, dict) or feature.get("type") != "local_line":
            raise ValueError("antenna_edge_anchor requires anchor_feature.type=local_line")
        axis = feature.get("axis")
        if axis not in {"x", "y"}:
            raise ValueError("antenna_edge_anchor anchor_feature.axis must be x or y")
        offset = float(feature.get("offset_mm"))
        if not math.isfinite(offset):
            raise ValueError("antenna_edge_anchor offset_mm must be finite")
        if not constraint.get("body_inside_board", False) or not constraint.get("pads_inside_board", False):
            raise ValueError("antenna_edge_anchor must require body_inside_board and pads_inside_board")
        if constraint.get("antenna_region_relation") != "outside_board":
            raise ValueError("antenna_edge_anchor requires antenna_region_relation=outside_board")
        free_axis = constraint.get("free_axis")
        expected_free = "x" if side in {"top", "bottom"} else "y"
        if free_axis != expected_free:
            raise ValueError(f"antenna_edge_anchor free_axis must be {expected_free} for {side}")
        radians = math.radians(-pose["rotation_deg"])
        local = (offset, 0.0) if axis == "x" else (0.0, offset)
        # Same local-to-board convention as the pads and courtyard: a positive rotation here
        # would anchor the antenna edge on the wrong side of a 90/270-degree rotated module.
        transformed = (local[0] * math.cos(radians) - local[1] * math.sin(radians),
                       local[0] * math.sin(radians) + local[1] * math.cos(radians))
        edge_coordinate = (board["min_y_mm"] if side == "top" else board["max_y_mm"]
                           if side == "bottom" else board["min_x_mm"] if side == "left"
                           else board["max_x_mm"])
        if side in {"top", "bottom"}:
            if abs((math.cos(radians) if axis == "y" else math.sin(radians))) < 1 - 1e-9:
                raise ValueError("antenna anchor line is not parallel to selected board edge")
            if apply_pose:
                pose["y_mm"] = edge_coordinate - transformed[1]
            elif abs(pose["y_mm"] + transformed[1] - edge_coordinate) > 1e-6:
                raise EdgeAnchorMismatch("persisted antenna anchor position does not match the candidate board")
        else:
            if abs((math.cos(radians) if axis == "x" else math.sin(radians))) < 1 - 1e-9:
                raise ValueError("antenna anchor line is not parallel to selected board edge")
            if apply_pose:
                pose["x_mm"] = edge_coordinate - transformed[0]
            elif abs(pose["x_mm"] + transformed[0] - edge_coordinate) > 1e-6:
                raise EdgeAnchorMismatch("persisted antenna anchor position does not match the candidate board")
        keepout = constraint.get("antenna_keepout")
        if keepout is None:
            semantic = [item for item in (footprint.get("envelopes") or {}).get("semantic_keepouts", [])
                        if item.get("role") == "antenna_keepout" and item.get("status") == "exact"]
            keepout = semantic[0] if len(semantic) == 1 else None
        if keepout is None or not _constraint_polygons(keepout, pose):
            raise ValueError("antenna_edge_anchor requires one exact source-backed antenna keepout envelope")
        footprint["layout_anchor"] = {
            "kind": kind, "side": side, "free_axis": free_axis, "anchor_feature": feature,
            "evidence_refs": evidence, "keepout": keepout,
            "antenna_region": constraint.get("antenna_region"),
            "body_envelope": constraint.get("body_envelope"),
        }
        return
    if "along_mm" in constraint and apply_pose:
        if side in {"left", "right"}:
            pose["y_mm"] = float(constraint["along_mm"])
        else:
            pose["x_mm"] = float(constraint["along_mm"])
    if apply_pose:
        rect = _rect(pose, footprint, 0.0)
        if side == "left":
            pose["x_mm"] += board["min_x_mm"] + margin + clearance - rect[0]
        elif side == "right":
            pose["x_mm"] += board["max_x_mm"] - margin - clearance - rect[2]
        elif side == "top":
            pose["y_mm"] += board["min_y_mm"] + margin + clearance - rect[1]
        else:
            pose["y_mm"] += board["max_y_mm"] - margin - clearance - rect[3]
    else:
        if "along_mm" in constraint:
            axis_value = pose["y_mm"] if side in {"left", "right"} else pose["x_mm"]
            if abs(axis_value - float(constraint["along_mm"])) > 1e-6:
                raise EdgeAnchorMismatch("persisted edge anchor along position does not match the candidate board")
        rect = _rect(pose, footprint, 0.0)
        expected = {
            "left": board["min_x_mm"] + margin + clearance,
            "right": board["max_x_mm"] - margin - clearance,
            "top": board["min_y_mm"] + margin + clearance,
            "bottom": board["max_y_mm"] - margin - clearance,
        }[side]
        actual = rect[0] if side == "left" else rect[2] if side == "right" else \
            rect[1] if side == "top" else rect[3]
        # How far inside the anchored position the part sits; negative is past the edge.
        inset = actual - expected if side in {"left", "top"} else expected - actual
        # A connector-access anchor keeps the opening on its edge, not flush to the planner's
        # clearance: the agent may set it anywhere up to the intent's maximum edge gap.
        access = constraint.get("connector_access")
        tolerance = (float(access.get("max_edge_gap_mm", DEFAULT_MAX_EDGE_GAP_MM)) - clearance
                     if isinstance(access, dict) else 0.0)
        if not -1e-6 <= inset <= max(tolerance, 0.0) + 1e-6:
            raise EdgeAnchorMismatch(
                f"persisted edge anchor position does not match the candidate board: "
                f"{footprint.get('reference', object_id)} sits {inset:.3f} mm inside its "
                f"{side} anchor (allowed 0 to {max(tolerance, 0.0):.3f} mm)")
    anchor = {"kind": "edge_anchor", "side": side, "margin_mm": margin,
              "along_mm": constraint.get("along_mm")}
    # An edge anchor without along_mm may declare the along-edge axis free: the part keeps its
    # edge and rotation while the placer may still slide it along the edge.
    free_axis = constraint.get("free_axis")
    if free_axis is not None:
        expected_free = "x" if side in {"top", "bottom"} else "y"
        if free_axis != expected_free or "along_mm" in constraint:
            raise ValueError(f"edge_anchor free_axis must be {expected_free} for {side} "
                             "and cannot be combined with along_mm")
        anchor["free_axis"] = free_axis
    footprint["layout_anchor"] = anchor



def _compile_relationships(footprints: dict[str, dict[str, Any]],
                           constraints: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_reference: dict[str, list[str]] = {}
    for item in footprints.values():
        by_reference.setdefault(item["reference"], []).append(item["object_id"])
    relationships: list[dict[str, Any]] = []
    for constraint in constraints:
        kind = constraint.get("kind")
        if kind in {"edge_anchor", "antenna_edge_anchor"}:
            continue
        if kind == "relative_placement":
            kind = constraint.get("relation")
        if kind in SUPPORTED_RELATIVE_KINDS and kind != "proximity":
            if not constraint.get("source_object_id"):
                raise ValueError(f"{kind} requires UUID-backed source_object_id")
            source = _resolve_footprint(footprints, by_reference, constraint.get("source_object_id"),
                                        label=f"{kind} source")
            target = None
            if kind not in {"edge_access", "ordered_group"} or constraint.get("target_object_id"):
                if not constraint.get("target_object_id"):
                    raise ValueError(f"{kind} requires UUID-backed target_object_id")
                target = _resolve_footprint(footprints, by_reference, constraint.get("target_object_id"),
                                            label=f"{kind} target")
                if source == target:
                    raise ValueError(f"{kind} source and target must differ")
            evidence = constraint.get("evidence_refs")
            if not isinstance(evidence, list) or not evidence:
                raise ValueError(f"{kind} requires evidence_refs")
            strength = constraint.get("strength", "soft")
            if strength not in {"hard", "soft"}:
                raise ValueError(f"{kind} strength must be hard or soft")
            minimum_gap = float(constraint.get("minimum_gap_mm", 0.0))
            target_distance = float(constraint.get("target_distance_mm",
                                                   constraint.get("max_distance_mm", 0.0)))
            minimum_distance = constraint.get("minimum_distance_mm")
            minimum_distance = float(minimum_distance) if isinstance(minimum_distance, (int, float)) else None
            maximum_distance = constraint.get("max_distance_mm")
            maximum_distance = float(maximum_distance) if isinstance(maximum_distance, (int, float)) else target_distance
            weight = float(constraint.get("weight", 1.0))
            if (min(minimum_gap, target_distance, minimum_distance or 0.0, maximum_distance) < 0 or
                    weight <= 0 or not all(math.isfinite(value) for value in
                                           (minimum_gap, target_distance, maximum_distance, weight)) or
                    (minimum_distance is not None and not math.isfinite(minimum_distance)) or
                    (minimum_distance is not None and minimum_distance > maximum_distance)):
                raise ValueError(f"{kind} distances must be non-negative and weight positive")
            relation = {"constraint_id": str(constraint.get("constraint_id") or
                                               f"constraint:{len(relationships)}"),
                        "kind": kind, "source": source, "target": target,
                        "strength": strength, "minimum_gap_mm": minimum_gap,
                        "target_distance_mm": target_distance, "weight": weight,
                        "minimum_distance_mm": minimum_distance,
                        "maximum_distance_mm": maximum_distance,
                        "preferred_region": constraint.get("preferred_region"),
                        "served_pad_group": constraint.get("served_pad_group"),
                        "evidence_refs": evidence}
            if kind == "preferred_side_of":
                side = constraint.get("preferred_side")
                if side not in {"left", "right", "above", "below"}:
                    raise ValueError("preferred_side_of requires preferred_side")
                relation["preferred_side"] = side
            if kind == "edge_access":
                side = constraint.get("access_side")
                if side not in {"left", "right", "top", "bottom"}:
                    raise ValueError("edge_access requires access_side")
                relation.update({"access_side": side,
                                 "clearance_depth_mm": float(constraint.get("clearance_depth_mm", 2.0)),
                                 "clearance_width_mm": float(constraint.get("clearance_width_mm", 2.0))})
            if kind == "orientation_toward":
                relation["local_facing_deg"] = float(constraint.get("local_facing_deg", 0.0))
                relation["tolerance_deg"] = float(constraint.get("tolerance_deg", 45.0))
            if kind == "served_pad_proximity":
                group = constraint.get("served_pad_group")
                if not isinstance(group, list) or not group:
                    raise ValueError("served_pad_proximity requires served_pad_group")
                relation["served_pad_group"] = [str(value) for value in group]
                relation["source_pad_group"] = [str(value) for value in
                                                constraint.get("source_pad_group", [])]
            if kind == "ordered_group":
                members = constraint.get("members")
                if not isinstance(members, list) or len(members) < 2 or any(
                        not isinstance(item, str) or item not in footprints for item in members):
                    raise ValueError("ordered_group members must be UUID-backed footprint object_ids")
                relation["members"] = members
                relation["axis"] = constraint.get("axis", "x")
                if relation["axis"] not in {"x", "y"}:
                    raise ValueError("ordered_group axis must be x or y")
            relationships.append(relation)
            continue
        if kind == "proximity":
            source = _resolve_footprint(footprints, by_reference, constraint.get("source_object_id"),
                                        constraint.get("source_reference"), "proximity source")
            target = _resolve_footprint(footprints, by_reference, constraint.get("target_object_id"),
                                        constraint.get("target_reference"), "proximity target")
            if source == target:
                raise ValueError("proximity source and target must differ")
            target_distance = float(constraint.get("target_distance_mm", 0.0))
            minimum_distance = constraint.get("minimum_distance_mm")
            minimum_distance = float(minimum_distance) if isinstance(minimum_distance, (int, float)) else None
            maximum_distance = constraint.get("max_distance_mm", target_distance)
            maximum_distance = float(maximum_distance) if isinstance(maximum_distance, (int, float)) else target_distance
            weight = float(constraint.get("weight", 1.0))
            strength = constraint.get("strength", "soft")
            if (target_distance < 0 or maximum_distance < 0 or
                    (minimum_distance is not None and minimum_distance < 0) or
                    (minimum_distance is not None and minimum_distance > maximum_distance) or
                    weight <= 0 or strength not in {"hard", "soft"} or
                    not all(math.isfinite(value) for value in
                            (target_distance, maximum_distance, weight)) or
                    (minimum_distance is not None and not math.isfinite(minimum_distance))):
                raise ValueError("proximity distances must be non-negative, ordered, and weight positive")
            relationships.append({"constraint_id": str(constraint.get("constraint_id") or
                                                         f"constraint:{len(relationships)}"),
                                  "kind": kind, "source": source, "target": target,
                                  "strength": strength,
                                  "minimum_gap_mm": 0.0,
                                  "target_distance_mm": target_distance,
                                  "minimum_distance_mm": minimum_distance,
                                  "maximum_distance_mm": maximum_distance,
                                  "weight": weight,
                                  "evidence_refs": constraint.get("evidence_refs", [])})
            continue
        if kind == "mirror_pair":
            source = _resolve_footprint(footprints, by_reference, constraint.get("source_object_id"),
                                        constraint.get("source_reference"), "mirror_pair source")
            target = _resolve_footprint(footprints, by_reference, constraint.get("target_object_id"),
                                        constraint.get("target_reference"), "mirror_pair target")
            if source == target:
                raise ValueError("mirror_pair source and target must differ")
            axis = constraint.get("axis")
            if axis not in {"vertical", "horizontal"}:
                raise ValueError("mirror_pair axis must be vertical or horizontal")
            rotation_rule = constraint.get("rotation_rule", "mirror")
            if rotation_rule not in {"mirror", "same", "opposed", "free"}:
                raise ValueError("mirror_pair rotation_rule must be mirror, same, opposed or free")
            axis_position = constraint.get("axis_position_mm")
            if axis_position is not None:
                if not isinstance(axis_position, (int, float)) or isinstance(axis_position, bool) \
                        or not math.isfinite(float(axis_position)):
                    raise ValueError("mirror_pair axis_position_mm must be a finite number")
                axis_position = float(axis_position)
            tolerance = float(constraint.get("tolerance_mm", 0.0))
            rotation_tolerance = float(constraint.get("rotation_tolerance_deg", 0.0))
            weight = float(constraint.get("weight", 1.0))
            strength = constraint.get("strength", "soft")
            if (tolerance < 0 or rotation_tolerance < 0 or weight <= 0 or
                    strength not in {"hard", "soft"} or
                    not all(math.isfinite(value) for value in
                            (tolerance, rotation_tolerance, weight))):
                raise ValueError("mirror_pair tolerances must be non-negative and weight positive")
            relationships.append({"constraint_id": str(constraint.get("constraint_id") or
                                                         f"constraint:{len(relationships)}"),
                                  "kind": kind, "source": source, "target": target,
                                  "strength": strength, "weight": weight,
                                  "axis": axis, "axis_position_mm": axis_position,
                                  "rotation_rule": rotation_rule,
                                  "tolerance_mm": tolerance,
                                  "rotation_tolerance_deg": rotation_tolerance,
                                  "minimum_gap_mm": 0.0,
                                  "evidence_refs": constraint.get("evidence_refs", [])})
            continue
        if kind == "functional_block":
            raw_members = constraint.get("members")
            if not isinstance(raw_members, list) or len(raw_members) < 2:
                raise ValueError("functional_block members must contain at least two footprints")
            members = []
            for member in raw_members:
                if isinstance(member, str) and member in footprints:
                    members.append(member)
                else:
                    members.append(_resolve_footprint(footprints, by_reference, reference=member,
                                                      label="functional_block member"))
            if len(set(members)) != len(members):
                raise ValueError("functional_block members must be unique")
            alignment = constraint.get("alignment")
            if alignment not in (None, "row", "column"):
                raise ValueError("functional_block alignment must be row, column or omitted")
            weight = float(constraint.get("weight", 1.0))
            spacing = float(constraint.get("spacing_mm", 0.5))
            if weight <= 0 or spacing < 0 or not math.isfinite(weight + spacing):
                raise ValueError("functional_block weight must be positive and spacing_mm non-negative")
            anchor_object_id = constraint.get("anchor_object_id")
            if anchor_object_id is not None:
                anchor_object_id = _resolve_footprint(
                    footprints, by_reference, anchor_object_id, label="functional_block anchor"
                )
                if anchor_object_id not in members:
                    raise ValueError("functional_block anchor_object_id must be one of members")
            relationships.append({"constraint_id": str(constraint.get("constraint_id") or
                                                         f"constraint:{len(relationships)}"),
                                  "kind": kind, "block_id": str(constraint.get("block_id") or "block"),
                                  "members": members, "anchor_object_id": anchor_object_id,
                                  "alignment": alignment, "weight": weight,
                                  "spacing_mm": spacing, "strength": "soft"})
            continue
        raise ValueError(f"unsupported placement constraint: {kind}")
    return relationships


def _pad_position(pad: dict[str, Any], pose: dict[str, float]) -> tuple[float, float]:
    local = pad["local_position"]
    return _local_to_board(local["x_mm"], local["y_mm"], pose)


def _pads_for_group(graph: dict[str, Any], footprint_id: str, numbers: list[str]
                    ) -> list[dict[str, Any]]:
    return [pad for pad in graph["objects"]["pads"]
            if pad["footprint_id"] == footprint_id and (not numbers or pad["number"] in numbers)]


def _angle_error(value: float, target: float) -> float:
    return abs((value - target + 180.0) % 360.0 - 180.0)


def _access_polygon(relation: dict[str, Any], poses: dict[str, dict[str, float]],
                    footprints: dict[str, dict[str, Any]]) -> list[tuple[float, float]]:
    bbox = polygons_bbox(_envelope_polygons(poses[relation["source"]], footprints[relation["source"]]))
    depth, width = relation["clearance_depth_mm"], relation["clearance_width_mm"]
    cx, cy = poses[relation["source"]]["x_mm"], poses[relation["source"]]["y_mm"]
    side = relation["access_side"]
    if side == "left":
        return [(bbox[0] - depth, cy - width / 2), (bbox[0], cy - width / 2),
                (bbox[0], cy + width / 2), (bbox[0] - depth, cy + width / 2)]
    if side == "right":
        return [(bbox[2], cy - width / 2), (bbox[2] + depth, cy - width / 2),
                (bbox[2] + depth, cy + width / 2), (bbox[2], cy + width / 2)]
    if side == "top":
        return [(cx - width / 2, bbox[1] - depth), (cx + width / 2, bbox[1] - depth),
                (cx + width / 2, bbox[1]), (cx - width / 2, bbox[1])]
    return [(cx - width / 2, bbox[3]), (cx + width / 2, bbox[3]),
            (cx + width / 2, bbox[3] + depth), (cx - width / 2, bbox[3] + depth)]


def _relation_polygons(pose: dict[str, float], footprint: dict[str, Any]
                       ) -> list[list[tuple[float, float]]]:
    anchor = footprint.get("layout_anchor") or {}
    if anchor.get("kind") == "antenna_edge_anchor":
        return (_constraint_polygons(anchor.get("body_envelope"), pose) or
                _role_polygons(pose, footprint, "assembly_body"))
    return _envelope_polygons(pose, footprint)


def _mirror_pair_error(relation: dict[str, Any], source: dict[str, float],
                       target: dict[str, float]) -> float:
    """Score a pair placed symmetrically about a board axis.

    This constrains *poses*, not land patterns.  A reflection is not a rotation, so for a footprint
    that is not itself symmetric about the mirror axis the ``mirror`` rotation rule reproduces the
    mirrored pose only when the two parts also sit on opposite board sides.  ``opposed`` (the two
    connectors on facing edges) and ``same`` (a differential pair side by side) are the rules that
    hold for same-side placement, and are the common case.

    With ``axis_position_mm`` omitted the axis is free: only the coordinate that must be *equal*
    across the mirror is constrained, and the pair may sit anywhere along the axis together.
    """
    along, across = ("y_mm", "x_mm") if relation["axis"] == "vertical" else ("x_mm", "y_mm")
    error = abs(target[along] - source[along])
    axis_position = relation.get("axis_position_mm")
    if axis_position is not None:
        error += abs((source[across] + target[across]) / 2 - axis_position)
    error = max(0.0, error - relation["tolerance_mm"])
    rule = relation["rotation_rule"]
    if rule == "free":
        return error
    expected = {"mirror": -source["rotation_deg"], "same": source["rotation_deg"],
                "opposed": source["rotation_deg"] + 180.0}[rule]
    rotation_error = _angle_error(target["rotation_deg"], expected)
    return error + max(0.0, rotation_error - relation["rotation_tolerance_deg"])


def _constraint_error(graph: dict[str, Any], relation: dict[str, Any],
                      poses: dict[str, dict[str, float]],
                      footprints: dict[str, dict[str, Any]],
                      board_outline: list[tuple[float, float]] | None = None) -> float:
    kind = relation["kind"]
    if kind == "functional_block":
        return 0.0
    if kind == "ordered_group":
        axis = "x_mm" if relation["axis"] == "x" else "y_mm"
        values = [poses[item][axis] for item in relation["members"]]
        return sum(max(0.0, values[index] + relation["minimum_gap_mm"] - values[index + 1])
                   for index in range(len(values) - 1))
    source = poses[relation["source"]]
    target = poses.get(relation.get("target"))
    if kind == "mirror_pair":
        return _mirror_pair_error(relation, source, target)
    gap = relation.get("minimum_gap_mm", 0.0)
    source_bbox = polygons_bbox(_relation_polygons(source, footprints[relation["source"]]))
    target_bbox = (polygons_bbox(_relation_polygons(target, footprints[relation["target"]]))
                   if target else None)
    actual_kind = relation.get("preferred_side", kind) if kind == "preferred_side_of" else kind
    if actual_kind == "left_of":
        return max(0.0, source_bbox[2] + gap - target_bbox[0])
    if actual_kind == "right_of":
        return max(0.0, target_bbox[2] + gap - source_bbox[0])
    if actual_kind == "above":
        return max(0.0, source_bbox[3] + gap - target_bbox[1])
    if actual_kind == "below":
        return max(0.0, target_bbox[3] + gap - source_bbox[1])
    if kind == "align_x":
        return abs(source["x_mm"] - target["x_mm"])
    if kind == "align_y":
        return abs(source["y_mm"] - target["y_mm"])
    if kind in {"proximity", "served_pad_proximity"}:
        if kind == "served_pad_proximity":
            target_pads = _pads_for_group(graph, relation["target"], relation["served_pad_group"])
            source_pads = _pads_for_group(graph, relation["source"], relation.get("source_pad_group", []))
            if not target_pads or not source_pads:
                return math.inf
            distance = min(math.dist(_pad_position(left, poses[relation["source"]]),
                                     _pad_position(right, poses[relation["target"]]))
                           for left in source_pads for right in target_pads)
        else:
            distance = math.hypot(source["x_mm"] - target["x_mm"], source["y_mm"] - target["y_mm"])
        lower = relation.get("minimum_distance_mm")
        upper = relation.get("maximum_distance_mm", relation["target_distance_mm"])
        if isinstance(lower, (int, float)) and distance < float(lower):
            return float(lower) - distance
        return max(0.0, distance - float(upper))
    if kind == "orientation_toward":
        direction = math.degrees(math.atan2(target["y_mm"] - source["y_mm"],
                                            target["x_mm"] - source["x_mm"]))
        # atan2 measures the board's y-down frame, so the local facing direction has to be
        # negated exactly like _local_to_board does; otherwise a rotated connector is scored as
        # facing the mirror image of where it actually points.
        facing = -(source["rotation_deg"] + relation["local_facing_deg"])
        return max(0.0, _angle_error(facing, direction) - relation["tolerance_deg"])
    if kind == "edge_access":
        access = _access_polygon(relation, poses, footprints)
        # The access corridor is the mating side of the source; only parts on that side block it.
        sides = _footprint_sides(footprints[relation["source"]])
        collision = any(item != relation["source"] and _footprint_sides(footprints[item]) & sides and
                        _envelopes_collide([access], _envelope_polygons(poses[item], footprints[item]))
                        for item in poses)
        antenna_collision = any(item != relation["source"] and
                                (footprints[item].get("layout_anchor") or {}).get("keepout") and
                                _envelopes_collide([access], _constraint_polygons(
                                    footprints[item]["layout_anchor"]["keepout"], poses[item]))
                                for item in poses)
        outside = bool(board_outline and not all(point_in_polygon(point, board_outline, include_boundary=True) for point in access))
        return 1.0 if collision or antenna_collision or outside else 0.0
    return 0.0


def _constraint_results(graph: dict[str, Any], relationships: list[dict[str, Any]],
                        poses: dict[str, dict[str, float]], footprints: dict[str, dict[str, Any]],
                        board_outline: list[tuple[float, float]] | None) -> list[dict[str, Any]]:
    results = []
    for relation in relationships:
        if relation["kind"] == "functional_block":
            continue
        error = _constraint_error(graph, relation, poses, footprints, board_outline)
        results.append({"constraint_id": relation["constraint_id"], "kind": relation["kind"],
                        "strength": relation["strength"], "error": round(error, 6),
                        "satisfied": error <= 1e-6, "source_object_id": relation.get("source"),
                        "target_object_id": relation.get("target")})
    return results
