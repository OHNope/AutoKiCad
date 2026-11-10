"""Connector access and onboard-antenna checks against AI-authored component role records.

No program decides which parts are connectors or carry an antenna: the ``component_roles.v1``
records the AI wrote per reference say so, and a connector record carries its footprint-local
mating face and access intent.  This module owns

* the board-frame opening direction of a placed footprint: ``top``/``bottom``/``left``/``right``
  in the board plane, or ``up``/``down`` out of the top/bottom side for a perpendicular mating
  face (a library ``up`` face mounted on the back side opens ``down``);
* the placement anchor a connector record compiles to, and the patch guard that keeps anchored
  connectors on their edge;
* the pcb-review role check: every board footprint has a record, every open ``needs_user``
  question is collected into one batched question, connectors open the way their record says,
  and an onboard antenna faces and reaches its nearest board edge.

Coordinates follow KiCad: +x right, +y down, positive rotation counter-clockwise on screen.
Mating faces and antenna sides are in the library (front-side) footprint frame, where ``up``
means out of the mounting face.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from ..sch.component_roles import (IN_PLANE_FACES, PERPENDICULAR_DIRECTIONS, SIDE_EDGES,
                                   connector_access_errors, role_records)
from .pcb_board import read_pcb_graph


REVIEW_SCHEMA = "component_role_review.v1"
_SIDE_LAYER = {"up": "F.Cu", "down": "B.Cu"}
DEFAULT_CABLE_KEEPOUT_MM = 5.0
DEFAULT_MAX_EDGE_GAP_MM = 2.0
#: How far inside its edge an onboard antenna's end may sit; past the edge (overhang) is fine.
DEFAULT_ANTENNA_MAX_EDGE_GAP_MM = 1.0

_FACE_VECTORS = {"+x": (1.0, 0.0), "-x": (-1.0, 0.0), "+y": (0.0, 1.0), "-y": (0.0, -1.0)}
_BOARD_DIRECTIONS = {"top": (0.0, -1.0), "bottom": (0.0, 1.0), "left": (-1.0, 0.0),
                     "right": (1.0, 0.0)}
_OPPOSITE = {"top": "bottom", "bottom": "top", "left": "right", "right": "left"}


def board_direction(face: str, rotation_deg: float, layer: str = "F.Cu") -> str | None:
    """Board-frame opening direction of a library-frame face.

    ``top``/``bottom``/``left``/``right`` in the board plane, ``up``/``down`` out of the top or
    bottom side.  A library ``up`` face opens out of the mounting face, so on the back side it
    opens ``down``.
    """
    back = str(layer or "").startswith("B.")
    if face == "up":
        return "down" if back else "up"
    vector = _FACE_VECTORS.get(face)
    if vector is None:
        return None
    x, y = vector
    if back:
        y = -y
    theta = math.radians(float(rotation_deg))
    board = (x * math.cos(theta) + y * math.sin(theta), -x * math.sin(theta) + y * math.cos(theta))
    for name, (bx, by) in _BOARD_DIRECTIONS.items():
        if abs(board[0] - bx) < 1e-6 and abs(board[1] - by) < 1e-6:
            return name
    return None


def required_rotation(face: str, desired: str, layer: str = "F.Cu") -> float | None:
    for rotation in (0.0, 90.0, 180.0, 270.0):
        if board_direction(face, rotation, layer) == desired:
            return rotation
    return None


def nearest_edge(outline_bbox: dict[str, float], box: dict[str, float]) -> str:
    cx = (box["min_x_mm"] + box["max_x_mm"]) / 2.0
    cy = (box["min_y_mm"] + box["max_y_mm"]) / 2.0
    distances = {"top": cy - outline_bbox["min_y_mm"], "bottom": outline_bbox["max_y_mm"] - cy,
                 "left": cx - outline_bbox["min_x_mm"], "right": outline_bbox["max_x_mm"] - cx}
    return min(SIDE_EDGES, key=lambda side: (distances[side], SIDE_EDGES.index(side)))


def expected_opening(access_edge: str, opening: str) -> str | None:
    """Board direction the opening must face; None when any horizontal direction is allowed."""
    if opening in PERPENDICULAR_DIRECTIONS:
        return opening
    if access_edge in SIDE_EDGES:
        return access_edge if opening == "outward" else _OPPOSITE[access_edge]
    return None


# --- placement --------------------------------------------------------------------------------

def compile_connector_anchor(record: dict[str, Any], footprint: dict[str, Any],
                             outline_bbox: dict[str, float] | None,
                             evidence_refs: list[dict[str, Any]], constraint_id: str,
                             ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compile one connector role record into planner constraints plus diagnostics.

    A side edge (or ``nearest``) becomes a hard ``edge_anchor`` with exactly one rotation, so the
    connector is placed first and every later planner treats it as frozen.  Only sliding along
    the edge stays free.
    """
    access = record.get("connector") or {}
    reference = str(footprint.get("reference", "?"))
    if connector_access_errors(access):
        return [], [{"reason": "connector_record_invalid", "reference": reference}]
    if access.get("edge_access") == "not_required":
        return [], []
    face = access["mating_face"]
    edge, opening = access["access_edge"], access["opening_direction"]
    metadata = {"reference": reference, "access_edge": edge, "opening_direction": opening,
                "mating_face": face,
                "max_edge_gap_mm": float(access.get("max_edge_gap_mm", DEFAULT_MAX_EDGE_GAP_MM))}
    if opening in PERPENDICULAR_DIRECTIONS:
        layer = str(footprint.get("layer", "F.Cu"))
        if board_direction("up", 0.0, layer) != opening:
            # Not fatal here: placement may still move it with set_footprint_side; review blocks.
            return [], [{"reason": "connector_side_conflicts_intent", "reference": reference,
                         "severity": "warning",
                         "detail": f"intent opens {opening}, so the footprint belongs on "
                                   f"{_SIDE_LAYER[opening]}, not {layer}"}]
        return [], []
    if edge not in (*SIDE_EDGES, "nearest"):
        return [], [{"reason": "connector_internal_access_unanchored", "reference": reference,
                     "severity": "warning"}]
    if edge == "nearest":
        box = footprint.get("bbox")
        if not outline_bbox or not isinstance(box, dict):
            return [], [{"reason": "connector_edge_unresolved", "reference": reference,
                         "detail": "nearest edge needs a board outline and a placed footprint"}]
        edge = nearest_edge(outline_bbox, box)
    desired = expected_opening(edge, opening)
    rotation = required_rotation(face, desired, str(footprint.get("layer", "F.Cu")))
    if rotation is None:
        return [], [{"reason": "connector_rotation_unresolved", "reference": reference}]
    anchor: dict[str, Any] = {
        "kind": "edge_anchor", "constraint_id": constraint_id,
        "object_id": footprint["object_id"], "side": edge, "rotation_deg": rotation,
        "margin_mm": float(access.get("edge_margin_mm", 0.0)), "strength": "hard",
        "evidence_refs": evidence_refs,
        "connector_access": {**metadata, "resolved_edge": edge, "opening_board_direction": desired},
    }
    if isinstance(access.get("along_mm"), (int, float)):
        anchor["along_mm"] = float(access["along_mm"])
    else:
        anchor["free_axis"] = "x" if edge in {"top", "bottom"} else "y"
    constraints = [anchor]
    if opening == "inward":
        constraints.append({
            "kind": "relative_placement", "constraint_id": f"{constraint_id}.insertion_zone",
            "relation": "edge_access", "source_object_id": footprint["object_id"],
            "strength": "hard", "access_side": desired,
            "clearance_depth_mm": float(access.get("cable_keepout_mm", DEFAULT_CABLE_KEEPOUT_MM)),
            "clearance_width_mm": 0.0, "weight": 4.0, "evidence_refs": evidence_refs,
        })
    return constraints, []


def connector_anchor_constraints(constraints: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    return {str(item["object_id"]): item for item in constraints or []
            if isinstance(item, dict) and item.get("kind") == "edge_anchor"
            and isinstance(item.get("connector_access"), dict) and item.get("object_id")}


def connector_anchor_patch_violations(constraints: list[dict[str, Any]] | None,
                                      graph: dict[str, Any],
                                      operations: list[dict[str, Any]]) -> list[str]:
    """Placement ops that would rotate an anchored connector or move it off its edge."""
    anchors = connector_anchor_constraints(constraints)
    if not anchors:
        return []
    footprints = {str(item.get("kicad_uuid")): item
                  for item in graph.get("objects", {}).get("footprints", [])}
    board = (graph.get("board") or {}).get("outline_bbox")
    violations: list[str] = []
    for operation in operations:
        op = operation.get("op")
        if op not in {"move_footprint", "rotate_footprint", "place_footprint", "set_footprint_side"}:
            continue
        uuid = str((operation.get("target") or {}).get("kicad_uuid", ""))
        anchor = anchors.get(f"footprint:{uuid}")
        footprint = footprints.get(uuid)
        if anchor is None or footprint is None:
            continue
        reference = footprint.get("reference", uuid)
        arguments = operation.get("arguments") or {}
        rotation = arguments.get("rotation_deg")
        if rotation is not None and abs((float(rotation) - float(anchor["rotation_deg"]) + 180.0)
                                        % 360.0 - 180.0) > 1e-6:
            violations.append(f"{reference}: connector access anchor fixes rotation at "
                              f"{anchor['rotation_deg']:g} deg ({anchor['constraint_id']})")
        position = arguments.get("position")
        if position is not None:
            current = footprint["position"]
            if rotation is not None:
                footprint = _rotated_to(footprint, float(rotation))
            free_axis = anchor.get("free_axis")
            for index, axis in enumerate(("x", "y")):
                delta = float(position[index]) - current[f"{axis}_mm"]
                if axis == free_axis or abs(delta) <= 1e-6:
                    continue
                normal = "x" if anchor.get("side") in {"left", "right"} else "y"
                gap = _anchored_edge_gap(anchor, footprint, board, delta) if axis == normal else None
                limit = float(anchor["connector_access"].get("max_edge_gap_mm",
                                                             DEFAULT_MAX_EDGE_GAP_MM))
                if gap is None or not -1e-6 <= gap <= limit + 1e-6:
                    violations.append(f"{reference}: connector access anchor keeps it on the "
                                      f"{anchor['side']} edge; only the {free_axis or 'no'} axis "
                                      f"may move, or the edge axis within 0-{limit:g} mm of the "
                                      "edge")
                    break
    return violations


def _rotated_to(footprint: dict[str, Any], rotation_deg: float) -> dict[str, Any]:
    """The footprint with its bbox turned about its origin to ``rotation_deg`` (same position).

    A ``place_footprint`` that rotates and moves in one operation is judged at its new
    orientation, not with the old bbox shifted by the move.
    """
    bbox = footprint.get("bbox")
    if not isinstance(bbox, dict):
        return footprint
    turn = math.radians(rotation_deg - float(footprint.get("rotation_deg") or 0.0))
    cos, sin = math.cos(turn), math.sin(turn)
    px, py = footprint["position"]["x_mm"], footprint["position"]["y_mm"]
    corners = [(x - px, y - py) for x in (bbox["min_x_mm"], bbox["max_x_mm"])
               for y in (bbox["min_y_mm"], bbox["max_y_mm"])]
    xs = [px + dx * cos + dy * sin for dx, dy in corners]
    ys = [py - dx * sin + dy * cos for dx, dy in corners]
    return {**footprint, "bbox": {"min_x_mm": min(xs), "min_y_mm": min(ys),
                                  "max_x_mm": max(xs), "max_y_mm": max(ys)}}


def _anchored_edge_gap(anchor: dict[str, Any], footprint: dict[str, Any],
                       board: dict[str, float] | None, delta: float) -> float | None:
    """Gap from the anchored board edge to the footprint's outer side after an edge-axis move."""
    bbox = footprint.get("bbox")
    if not isinstance(board, dict) or not isinstance(bbox, dict):
        return None
    side = anchor.get("side")
    if side == "left":
        return bbox["min_x_mm"] + delta - board["min_x_mm"]
    if side == "right":
        return board["max_x_mm"] - (bbox["max_x_mm"] + delta)
    if side == "top":
        return bbox["min_y_mm"] + delta - board["min_y_mm"]
    if side == "bottom":
        return board["max_y_mm"] - (bbox["max_y_mm"] + delta)
    return None


def enforce_workspace_connector_anchors(workspace_path: str,
                                        operations: list[dict[str, Any]]) -> None:
    """Refuse a workspace patch that rotates an anchored connector or moves it off its edge."""
    root = Path(workspace_path).expanduser().resolve()
    path = root / "placement-constraints.json"
    if not path.is_file() or not any(
            item.get("op") in {"move_footprint", "rotate_footprint", "place_footprint",
                                "set_footprint_side"}
            for item in operations):
        return
    document = json.loads(path.read_text(encoding="utf-8"))
    constraints = document.get("constraints") if isinstance(document, dict) else None
    if not connector_anchor_constraints(constraints):
        return
    manifest = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    graph = read_pcb_graph(root / manifest["candidate_board"]["path"])
    violations = connector_anchor_patch_violations(constraints, graph, operations)
    if violations:
        raise ValueError("connector access anchor violated: " + "; ".join(violations))


# --- review -----------------------------------------------------------------------------------

def _body_box(footprint: dict[str, Any]) -> dict[str, float] | None:
    body = ((footprint.get("envelopes") or {}).get("assembly_body") or {}).get("bbox")
    return body if isinstance(body, dict) else footprint.get("bbox")


def _overlaps(first: dict[str, float], second: dict[str, float]) -> bool:
    return (min(first["max_x_mm"], second["max_x_mm"]) - max(first["min_x_mm"], second["min_x_mm"]) > 1e-6
            and min(first["max_y_mm"], second["max_y_mm"]) - max(first["min_y_mm"], second["min_y_mm"]) > 1e-6)


def _front_and_zone(body: dict[str, float], direction: str, depth: float
                    ) -> tuple[float, dict[str, float] | None]:
    """Front coordinate of the body in ``direction`` and the zone ``depth`` beyond it."""
    if direction == "top":
        front = body["min_y_mm"]
        zone = {**body, "min_y_mm": front - depth, "max_y_mm": front}
    elif direction == "bottom":
        front = body["max_y_mm"]
        zone = {**body, "min_y_mm": front, "max_y_mm": front + depth}
    elif direction == "left":
        front = body["min_x_mm"]
        zone = {**body, "min_x_mm": front - depth, "max_x_mm": front}
    else:
        front = body["max_x_mm"]
        zone = {**body, "min_x_mm": front, "max_x_mm": front + depth}
    return front, (zone if depth > 1e-6 else None)


def _edge_gap(outline: dict[str, float], direction: str, front: float) -> float:
    return {"top": front - outline["min_y_mm"], "bottom": outline["max_y_mm"] - front,
            "left": front - outline["min_x_mm"], "right": outline["max_x_mm"] - front}[direction]


def _board_reference(reference: str) -> bool:
    """A footprint that stands for a component; ``REF**``/``?`` graphics and logos do not."""
    return bool(reference) and reference != "?" and "*" not in reference \
        and not reference.startswith("#")


def batched_user_question(questions: list[dict[str, Any]]) -> str | None:
    """The one question that carries every open ``needs_user`` record, or None."""
    if not questions:
        return None
    return "Please answer for each part:\n" + "\n".join(
        f"- {item['reference']}: {item['question']}" for item in questions)


def review_component_roles(graph: dict[str, Any],
                           component_roles: dict[str, Any] | None) -> dict[str, Any]:
    """Check a board against its ``component_roles.v1`` records.  Read-only.

    ``graph`` is a ``pcb_graph.v1`` document (``read_pcb_graph``).  Every finding blocks release:
    a footprint without a record, a record waiting for the user (collected into one
    ``user_question``), a connector whose opening does not face what its record says, a connector
    off its edge or with an obstructed insertion zone, and an onboard antenna that does not face
    or reach its nearest board edge.  The records' roles are taken as written.
    """
    objects = graph.get("objects", {})
    footprints = [item for item in objects.get("footprints", []) if isinstance(item, dict)]
    outline = graph.get("board", {}).get("outline_bbox")
    cutouts = (graph.get("board", {}).get("outline_geometry") or {}).get("cutouts") or []
    cutout_boxes = [{"min_x_mm": min(p["x_mm"] for p in poly), "max_x_mm": max(p["x_mm"] for p in poly),
                     "min_y_mm": min(p["y_mm"] for p in poly), "max_y_mm": max(p["y_mm"] for p in poly)}
                    for poly in cutouts if isinstance(poly, list) and poly]
    records = role_records(component_roles)
    connectors: list[dict[str, Any]] = []
    antennas: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    questions: list[dict[str, Any]] = []

    def finding(footprint: dict[str, Any], code: str, message: str, action: str,
                **evidence: Any) -> None:
        findings.append({"code": code, "reference": footprint.get("reference"),
                         "object_id": footprint.get("object_id"), "level": "must",
                         "blocking": True, "message": message, "suggested_action": action,
                         "evidence": evidence})

    if component_roles is None:
        findings.append({"code": "component_roles_not_supplied", "reference": None,
                         "object_id": None, "level": "must", "blocking": True,
                         "message": "No component_roles.v1 records were supplied, so connector "
                                    "access and antennas cannot be checked.",
                         "suggested_action": "Pass the semantic handoff's component_roles.json.",
                         "evidence": {}})
    for footprint in sorted(footprints, key=lambda item: str(item.get("reference"))):
        reference = str(footprint.get("reference", ""))
        if component_roles is None or not _board_reference(reference):
            continue
        record = records.get(reference)
        if record is None:
            finding(footprint, "component_role_missing",
                    f"{reference} has no component role record.",
                    "Classify the part and add its record to component_roles.json.")
            continue
        if isinstance(record.get("needs_user"), str) and record["needs_user"].strip():
            questions.append({"reference": reference, "question": record["needs_user"]})
            finding(footprint, "component_role_needs_user",
                    f"{reference} waits for the user: {record['needs_user']}",
                    "Ask the batched user_question, record the answer, re-derive the handoff.")
        if record.get("role") == "connector":
            connectors.append(_review_connector(footprint, record, outline, footprints,
                                                cutout_boxes, finding))
        if record.get("onboard_antenna") is True:
            antennas.append(_review_antenna(footprint, record, outline, finding))
    return {"schema_version": REVIEW_SCHEMA,
            "status": "fail" if any(item["blocking"] for item in findings) else "pass",
            "connectors": connectors, "antennas": antennas, "findings": findings,
            "user_question": batched_user_question(questions),
            "limitations": ["Board edges are the outline bounding box; a non-rectangular outline "
                            "is approximated.",
                            "Insertion zones are checked against other footprints' courtyard "
                            "boxes and outline cutouts, not component heights.",
                            "Copper under an antenna is left to the footprint's own keepout "
                            "zones and DRC."]}


def _review_connector(footprint: dict[str, Any], record: dict[str, Any],
                      outline: dict[str, float] | None, footprints: list[dict[str, Any]],
                      cutout_boxes: list[dict[str, float]], finding) -> dict[str, Any]:
    reference = str(footprint.get("reference"))
    access = record.get("connector") or {}
    summary: dict[str, Any] = {
        "reference": reference, "object_id": footprint.get("object_id"),
        "library_id": footprint.get("library_id"), "rotation_deg": footprint.get("rotation_deg"),
        "layer": footprint.get("layer"),
        "record": {key: access.get(key) for key in ("mounting", "mating_face", "edge_access",
                                                     "access_edge", "opening_direction")},
        "status": "pass"}
    errors = connector_access_errors(access)
    if errors:
        finding(footprint, "connector_record_invalid",
                f"{reference} connector record is invalid: " + "; ".join(errors),
                "Fix the connector object of its component role record.")
        summary["status"] = "fail"
        return summary
    if access["edge_access"] == "not_required":
        summary["status"] = "not_required"
        return summary
    if not _review_geometry(footprint, access, outline, footprints, cutout_boxes, summary,
                            finding):
        summary["status"] = "fail"
    return summary


def _review_antenna(footprint: dict[str, Any], record: dict[str, Any],
                    outline: dict[str, float] | None, finding) -> dict[str, Any]:
    """An onboard antenna must face its nearest board edge and reach it (overhang is fine)."""
    reference = str(footprint.get("reference"))
    side = record.get("antenna_side")
    summary: dict[str, Any] = {"reference": reference, "object_id": footprint.get("object_id"),
                               "antenna_side": side, "status": "pass"}
    body = _body_box(footprint)
    if side not in IN_PLANE_FACES or outline is None or body is None:
        finding(footprint, "antenna_unchecked",
                f"{reference}: the antenna needs antenna_side, a board outline and a placed "
                "footprint to be checked.", "Complete the record or draw the board outline.")
        summary["status"] = "fail"
        return summary
    actual = board_direction(side, float(footprint.get("rotation_deg") or 0.0),
                             str(footprint.get("layer", "F.Cu")))
    summary["antenna_board_direction"] = actual
    if actual is None:
        finding(footprint, "antenna_rotation_not_orthogonal",
                f"{reference} rotation {footprint.get('rotation_deg')} deg is not a multiple of 90.",
                "Rotate the module to a multiple of 90 degrees.")
        summary["status"] = "fail"
        return summary
    edge = nearest_edge(outline, body)
    summary["nearest_edge"] = edge
    front, _ = _front_and_zone(body, actual, 0.0)
    gap = _edge_gap(outline, actual, front)
    summary["edge_gap_mm"] = round(gap, 4)
    if actual != edge:
        finding(footprint, "antenna_not_facing_edge",
                f"{reference} antenna faces {actual}, but its nearest board edge is {edge}.",
                f"Rotate {reference} so the antenna end faces the {edge} edge, or move it to the "
                f"{actual} edge.", actual=actual, nearest_edge=edge)
        summary["status"] = "fail"
    elif gap > DEFAULT_ANTENNA_MAX_EDGE_GAP_MM + 1e-6:
        finding(footprint, "antenna_not_at_edge",
                f"{reference} antenna end is {gap:.2f} mm inside the {edge} edge (limit "
                f"{DEFAULT_ANTENNA_MAX_EDGE_GAP_MM:g} mm).",
                f"Move {reference} to the {edge} edge.", edge_gap_mm=gap)
        summary["status"] = "fail"
    return summary


def _review_geometry(footprint: dict[str, Any], access: dict[str, Any],
                     outline: dict[str, float] | None, footprints: list[dict[str, Any]],
                     cutout_boxes: list[dict[str, float]], record: dict[str, Any],
                     finding) -> bool:
    """Opening direction, edge gap and insertion zone of one connector; False on a finding."""
    reference = str(footprint.get("reference"))
    face = access["mating_face"]
    actual = board_direction(face, float(footprint.get("rotation_deg") or 0.0),
                             str(footprint.get("layer", "F.Cu")))
    record["opening_board_direction"] = actual
    edge, opening = access["access_edge"], access["opening_direction"]
    body = _body_box(footprint)
    if edge == "nearest":
        if outline is None or body is None:
            finding(footprint, "connector_edge_unresolved",
                    f"{reference}: nearest edge needs a board outline.", "Draw the board outline.")
            return False
        edge = nearest_edge(outline, body)
    record["resolved_edge"] = edge
    expected = expected_opening(edge, opening)
    record["expected_board_direction"] = expected
    if actual is None:
        finding(footprint, "connector_rotation_not_orthogonal",
                f"{reference} rotation {footprint.get('rotation_deg')} deg is not a multiple of 90.",
                "Rotate the connector to a multiple of 90 degrees.")
        return False
    # No expected direction means any direction in the board plane, never out of a side.
    misoriented = actual != expected if expected is not None \
        else actual in PERPENDICULAR_DIRECTIONS
    if misoriented:
        if expected in SIDE_EDGES and actual == _OPPOSITE[expected]:
            where = "the board interior"
        elif actual in PERPENDICULAR_DIRECTIONS:
            where = f"out of the {'top' if actual == 'up' else 'bottom'} side"
        else:
            where = actual
        if expected in PERPENDICULAR_DIRECTIONS and actual in PERPENDICULAR_DIRECTIONS:
            action = (f"Put {reference} on {_SIDE_LAYER[expected]} (set_footprint_side) so its "
                      f"opening faces {expected}, or correct the record.")
        else:
            action = (f"Rotate {reference} so its opening faces {expected} and re-anchor it on "
                      f"the {edge} edge.")
        finding(footprint, "connector_opening_misoriented",
                f"{reference} opening faces {where} ({actual}); its record says {opening} at the "
                f"{edge} edge, so it must face {expected or 'the board plane'}.",
                action, actual=actual, expected=expected, mating_face=face)
        return False
    if body is None:
        return True
    # The mating part arrives on the side the opening faces: the mounting side for an in-plane
    # opening, the top or bottom side for a perpendicular one.
    layer = _SIDE_LAYER.get(actual, footprint.get("layer"))
    record["insertion_layer"] = layer
    passed = True
    if actual in PERPENDICULAR_DIRECTIONS:
        # The mating part lands on the body outline.
        zone: dict[str, float] | None = dict(body)
    elif opening == "outward" and edge in SIDE_EDGES and outline is not None:
        front, _ = _front_and_zone(body, actual, 0.0)
        gap = _edge_gap(outline, actual, front)
        record["edge_gap_mm"] = round(gap, 4)
        limit = float(access.get("max_edge_gap_mm", DEFAULT_MAX_EDGE_GAP_MM))
        if gap > limit + 1e-6:
            finding(footprint, "connector_not_at_edge",
                    f"{reference} opening is {gap:.2f} mm inside the {edge} edge (limit {limit:g} mm).",
                    f"Move {reference} to the {edge} edge.", edge_gap_mm=gap)
            passed = False
        _, zone = _front_and_zone(body, actual, max(gap, 0.0))
    else:
        depth = float(access.get("cable_keepout_mm", DEFAULT_CABLE_KEEPOUT_MM))
        _, zone = _front_and_zone(body, actual, depth)
    record["insertion_zone"] = zone
    if zone is None:
        return passed
    blockers = sorted({str(item.get("reference")) for item in footprints
                       if item is not footprint and isinstance(item.get("bbox"), dict)
                       and item.get("layer") == layer
                       and _overlaps(zone, item["bbox"])})
    if blockers or any(_overlaps(zone, box) for box in cutout_boxes):
        finding(footprint, "connector_insertion_zone_blocked",
                f"{reference} cable insertion zone is obstructed by "
                + (", ".join(blockers) if blockers else "an outline cutout") + ".",
                "Move the obstructing parts out of the zone in front of the opening.",
                zone=zone, blockers=blockers)
        passed = False
    return passed
