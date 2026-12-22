"""The placed footprints, poses, relationships and outline a displacement or placement check reads."""

from __future__ import annotations

from typing import Any

from .pcb_placement_constraints import _apply_edge_anchors, _compile_relationships
from .pcb_placement_geometry import _optional_line_outline_polygon


def _relationship_footprint_ids(relationships: list[dict[str, Any]]) -> set[str]:
    result: set[str] = set()
    for relation in relationships:
        for key in ("source", "target"):
            value = relation.get(key)
            if isinstance(value, str):
                result.add(value)
        result.update(item for item in relation.get("members", []) if isinstance(item, str))
    return result


def placement_context(graph: dict[str, Any], placement_constraints: list[dict[str, Any]] | None,
                       clearance_mm: float, apply_pose: bool = False,
                       anchor_mismatches: list[dict[str, Any]] | None = None) -> tuple[
                           dict[str, dict[str, Any]], dict[str, dict[str, float]],
                           list[dict[str, Any]], list[tuple[float, float]] | None, set[str]]:
    """Bind persisted anchors before anything inspects movable objects.

    ``read_pcb_graph`` intentionally returns a neutral graph.  A mover must reconstruct the same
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
