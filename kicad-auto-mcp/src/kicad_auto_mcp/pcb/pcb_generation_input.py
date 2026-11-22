"""Build the explicit, hash-bound input packet consumed by PCB placement.

``pcb_graph.v1`` remains the provider-neutral board fact source.  This module adds the
placement-facing projection that is otherwise awkward for an agent or solver to reconstruct:
component-local pad geometry, the source pose, an explicit netlist adjacency, rotation choices,
safe-center hints, and the previous checker context.  Hints are deliberately labelled as hints;
they never replace an authoritative board outline or a hard placement constraint.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .pcb_displacement import build_pad_bridge_groups, build_pad_distance_report
from .pcb_footprint_envelope import envelope_area_mm2
from ..sch.power_tree import validate_power_tree
from ..core.errors import KicadAutoError
from ..core.fileio import write_json_atomic
from ..core.geometry import place_point, polygons_bbox
from ..core.hash_utils import canonical_json_bytes, canonical_json_sha256, digest_hex, file_sha256
from .pcb_board import read_pcb_graph


INPUT_SCHEMA = "pcb_generation_input.v2"
ROTATION_CODES = (0.0, 90.0, 180.0, 270.0)
PREBOARD_PADDING_MM = 10.0



def _artifact_ref(root: Path, path: Path, schema_version: str | None = None) -> dict[str, Any]:
    resolved = path.expanduser().resolve()
    relative = resolved.relative_to(root.resolve()).as_posix()
    return {
        "artifact_id": f"artifact:{relative}",
        "path": relative,
        "workspace_relative_path": relative,
        "sha256": file_sha256(resolved),
        "schema_version": schema_version,
    }


def _point(value: Any) -> dict[str, float] | None:
    if not isinstance(value, dict):
        return None
    x, y = value.get("x_mm"), value.get("y_mm")
    if not all(isinstance(item, (int, float)) and not isinstance(item, bool) and
               math.isfinite(float(item)) for item in (x, y)):
        return None
    return {"x_mm": float(x), "y_mm": float(y)}


def _bbox(value: Any) -> dict[str, float] | None:
    if not isinstance(value, dict):
        return None
    keys = ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm")
    if not all(isinstance(value.get(key), (int, float)) and not isinstance(value.get(key), bool)
               and math.isfinite(float(value[key])) for key in keys):
        return None
    return {key: float(value[key]) for key in keys}


def _normalize_rotation(value: Any) -> float:
    try:
        rotation = float(value)
    except (TypeError, ValueError):
        return 0.0
    return rotation % 360.0


def _semantic_maps(documents: dict[str, dict[str, Any]] | None) -> tuple[
        dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, set[str]]]:
    object_map: dict[str, dict[str, Any]] = {}
    assignment_map: dict[str, dict[str, Any]] = {}
    block_map: dict[str, set[str]] = {}
    documents = documents or {}
    reference_by_object: dict[str, str] = {}
    for item in documents.get("object_refs", {}).get("items", []):
        if isinstance(item, dict) and isinstance(item.get("reference"), str):
            object_map[item["reference"]] = item
            reference_by_object[str(item.get("object_ref_id"))] = item["reference"]
    for item in documents.get("footprint_assignment", {}).get("items", []):
        if isinstance(item, dict) and isinstance(item.get("reference"), str):
            assignment_map[item["reference"]] = item
    for item in documents.get("semantic_manifest", {}).get("items", []):
        if not isinstance(item, dict):
            continue
        block_id = str(item.get("block_id") or "")
        if not block_id:
            continue
        for member in item.get("member_object_refs", []):
            reference = reference_by_object.get(member)
            if reference:
                block_map.setdefault(reference, set()).add(block_id)
    return object_map, assignment_map, block_map


def _local_envelope_points(footprint: dict[str, Any]) -> list[dict[str, float]]:
    envelope = footprint.get("placement_envelope") or {}
    geometry = envelope.get("geometry") if isinstance(envelope, dict) else None
    polygons = geometry.get("polygons") if isinstance(geometry, dict) else None
    points = [_point(point) for polygon in (polygons or []) for point in polygon]
    points = [point for point in points if point is not None]
    if points:
        return points
    local = _bbox(envelope.get("local_bbox") if isinstance(envelope, dict) else None)
    if local:
        return [
            {"x_mm": local["min_x_mm"], "y_mm": local["min_y_mm"]},
            {"x_mm": local["max_x_mm"], "y_mm": local["min_y_mm"]},
            {"x_mm": local["max_x_mm"], "y_mm": local["max_y_mm"]},
            {"x_mm": local["min_x_mm"], "y_mm": local["max_y_mm"]},
        ]
    pads = footprint.get("_input_pads", [])
    fallback: list[dict[str, float]] = []
    for pad in pads:
        center = _point(pad.get("local_position"))
        size = _point(pad.get("size"))
        if center and size:
            for dx, dy in ((-size["x_mm"] / 2, -size["y_mm"] / 2),
                           (size["x_mm"] / 2, -size["y_mm"] / 2),
                           (size["x_mm"] / 2, size["y_mm"] / 2),
                           (-size["x_mm"] / 2, size["y_mm"] / 2)):
                fallback.append({"x_mm": center["x_mm"] + dx,
                                 "y_mm": center["y_mm"] + dy})
    return fallback or [{"x_mm": -0.5, "y_mm": -0.5}, {"x_mm": 0.5, "y_mm": -0.5},
                        {"x_mm": 0.5, "y_mm": 0.5}, {"x_mm": -0.5, "y_mm": 0.5}]


def _is_convex(polygon: list[Any]) -> bool:
    points = [point for point in (_point(item) for item in polygon) if point is not None]
    if len(points) < 4:
        return True
    signs = set()
    for index in range(len(points)):
        first, second, third = (points[index], points[(index + 1) % len(points)],
                                points[(index + 2) % len(points)])
        cross = ((second["x_mm"] - first["x_mm"]) * (third["y_mm"] - second["y_mm"]) -
                 (second["y_mm"] - first["y_mm"]) * (third["x_mm"] - second["x_mm"]))
        if abs(cross) > 1e-9:
            signs.add(cross > 0)
    return len(signs) <= 1


def _envelope_shape(polygons: list[Any] | None, area: float, bbox_area: float) -> str:
    """Classify how badly the bounding box overstates the real envelope."""
    if not polygons:
        return "bbox_only"
    if len(polygons) > 1:
        return "multipolygon"
    if not _is_convex(polygons[0]):
        return "non_convex_polygon"
    if bbox_area > 0 and abs(area - bbox_area) <= 1e-6 * max(1.0, bbox_area):
        return "rectangle"
    return "convex_polygon"


def _rotated_bbox(points: list[dict[str, float]], rotation_deg: float) -> dict[str, float]:
    min_x, min_y, max_x, max_y = polygons_bbox(
        [[place_point(point["x_mm"], point["y_mm"], (0.0, 0.0), rotation_deg) for point in points]])
    return {"min_x_mm": min_x, "min_y_mm": min_y, "max_x_mm": max_x, "max_y_mm": max_y}


def _dimensions(envelope: Any, local_bbox: dict[str, float]) -> dict[str, Any]:
    """Describe the local envelope as a bounding box that says how much it overstates.

    ``width_mm``/``length_mm`` have always been a bounding box, and for a T-shaped module
    courtyard that box claims area the part does not occupy.  ``bbox_fill_ratio`` is the one
    number that makes that visible without a second call: well under 1.0 means the envelope is
    not a rectangle and the exact polygons have to be read before trusting the extent.
    """
    envelope = envelope if isinstance(envelope, dict) else {}
    geometry = envelope.get("geometry") if isinstance(envelope.get("geometry"), dict) else {}
    polygons = geometry.get("polygons") if isinstance(geometry.get("polygons"), list) else None
    width = local_bbox["max_x_mm"] - local_bbox["min_x_mm"]
    length = local_bbox["max_y_mm"] - local_bbox["min_y_mm"]
    bbox_area = max(0.0, width) * max(0.0, length)
    # A pad that overlaps the courtyard it protrudes from must not be counted twice.
    area = (envelope_area_mm2(envelope) or 0.0) if polygons else 0.0
    status = envelope.get("status", "degraded")
    return {
        "width_mm": width,
        "length_mm": length,
        "coordinate_system": "footprint_local",
        "measure": "axis_aligned_bounding_box",
        "source": envelope.get("source", "pad_envelope"),
        "bbox_status": status,
        # Retained under the original key so an existing consumer of ``dimensions.status`` keeps
        # working; ``bbox_status`` is the name that says what the value describes.
        "status": status,
        "envelope_shape": _envelope_shape(polygons, area, bbox_area),
        "envelope_area_mm2": round(area, 6) if polygons else None,
        "bbox_fill_ratio": round(area / bbox_area, 6) if polygons and bbox_area > 0 else None,
        "geometry_available_via":
            "read_pcb_generation_graph_slice(projection='placement_envelope_compact')",
    }


def _preboard_search_window(graph: dict[str, Any], padding_mm: float = PREBOARD_PADDING_MM
                            ) -> dict[str, float]:
    points: list[tuple[float, float]] = []

    def add(value: Any) -> None:
        point = _point(value)
        if point:
            points.append((point["x_mm"], point["y_mm"]))

    for footprint in graph.get("objects", {}).get("footprints", []):
        placed = _bbox(footprint.get("bbox"))
        if placed:
            add({"x_mm": placed["min_x_mm"], "y_mm": placed["min_y_mm"]})
            add({"x_mm": placed["max_x_mm"], "y_mm": placed["max_y_mm"]})
        else:
            add(footprint.get("position"))
    for pad in graph.get("objects", {}).get("pads", []):
        add(pad.get("position"))
    for kind in ("tracks", "arcs", "vias"):
        for item in graph.get("objects", {}).get(kind, []):
            for key in ("start", "mid", "end", "position", "at"):
                add(item.get(key))
    for keepout in graph.get("objects", {}).get("keepouts", []):
        for point in keepout.get("outline", []):
            add(point)
    for footprint in graph.get("objects", {}).get("footprints", []):
        for keepout in footprint.get("footprint_keepouts", []):
            for point in keepout.get("placed_outline", []):
                add(point)
    if not points:
        # Workspace creation is allowed to stage an empty/partially imported board.  Layout
        # itself will fail later with its existing "at least one footprint" gate; the input
        # artifact should still be inspectable and should not make workspace creation fail.
        return {"min_x_mm": 0.0, "min_y_mm": 0.0, "max_x_mm": 0.0, "max_y_mm": 0.0}
    return {
        "min_x_mm": min(x for x, _ in points) - padding_mm,
        "min_y_mm": min(y for _, y in points) - padding_mm,
        "max_x_mm": max(x for x, _ in points) + padding_mm,
        "max_y_mm": max(y for _, y in points) + padding_mm,
    }


def _board_boundary(graph: dict[str, Any]) -> dict[str, Any]:
    # No DXF boundary is ever bound yet; the schema keeps the slot.
    outline = graph.get("board", {}).get("outline_geometry") or {}
    outer = outline.get("outer")
    cutouts = outline.get("cutouts") or []
    if isinstance(outer, list) and len(outer) >= 3:
        return {
            "status": "exact",
            "source": "edge_cuts",
            "exact": True,
            "outline": {"outer": outer, "cutouts": cutouts},
            "bbox": _bbox(graph.get("board", {}).get("outline_bbox")),
            "limitations": [],
        }
    return {
        "status": "missing",
        "source": "none",
        "exact": False,
        "outline": None,
        "bbox": None,
        "limitations": ["No authoritative DXF or closed Edge.Cuts outline is bound to this input."],
    }


def _allowed_rotations(footprint: dict[str, Any], constraints: list[dict[str, Any]],
                      guidance_items: list[dict[str, Any]]) -> tuple[float, ...]:
    current = _normalize_rotation(footprint.get("rotation_deg"))
    if footprint.get("locked"):
        return (current,)
    object_id = footprint.get("object_id")
    constrained: list[float] = []
    for item in constraints:
        if not isinstance(item, dict):
            continue
        if item.get("object_id") == object_id or item.get("source_object_id") == object_id:
            if isinstance(item.get("rotation_deg"), (int, float)):
                constrained.append(_normalize_rotation(item["rotation_deg"]))
    if constrained:
        return tuple(dict.fromkeys(constrained))
    for item in guidance_items:
        if not isinstance(item, dict):
            continue
        binding = item.get("binding")
        if not isinstance(binding, dict) or binding.get("reference") != footprint.get("reference"):
            continue
        values = item.get("allowed_rotations_deg")
        if isinstance(values, list) and values:
            normalized = tuple(dict.fromkeys(_normalize_rotation(value) for value in values))
            if normalized:
                return normalized
    return ROTATION_CODES


def _component_pad(pad: dict[str, Any], bridge: dict[str, dict[str, Any]] | None = None
                   ) -> dict[str, Any]:
    size = _point(pad.get("size")) or {"x_mm": 0.0, "y_mm": 0.0}
    layers = [str(layer) for layer in pad.get("layers", [])]
    drill = pad.get("drill")
    return {
        "pad_id": pad.get("object_id"),
        "number": str(pad.get("number", "")),
        "kind": pad.get("pad_type"),
        "shape": pad.get("shape"),
        "position_relative_to_center_mm": _point(pad.get("local_position")),
        "width_mm": float(size["x_mm"]),
        "length_mm": float(size["y_mm"]),
        "layer": layers[0] if len(layers) == 1 else None,
        "layers": layers,
        "hole": drill if isinstance(drill, dict) else None,
        "rotation_deg": _normalize_rotation(pad.get("local_rotation_deg")),
        "net": pad.get("net"),
        "net_name": pad.get("net_name", ""),
        **_pad_bridge_fields(pad, bridge),
    }


def _pad_bridge_fields(pad: dict[str, Any],
                       bridge: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """Mark a pad as its terminal's representative or as an on-footprint duplicate of one.

    A USB-C receptacle carries ``USB_5V`` on A4 and A9 and ``usb_p`` on A6 and B6; a push button
    repeats both of its terminals.  Those are one terminal each as far as placement is concerned,
    so the packet names a single representative and labels the rest ``bridged_duplicate``.  The
    router still owes the short on-footprint trace, which is why the duplicates stay visible here
    instead of being deleted.
    """
    group = (bridge or {}).get(str(pad.get("object_id")))
    if group is None:
        return {"bridge_group_id": None, "bridge_representative": True, "bridged_with": []}
    representative = group["representative_pad_id"] == pad.get("object_id")
    return {
        "bridge_group_id": group["group_id"],
        "bridge_representative": representative,
        "bridge_role": "representative" if representative else "bridged_duplicate",
        "bridged_with": [number for number, pad_id
                         in zip(group["member_pad_numbers"], group["member_pad_ids"])
                         if pad_id != pad.get("object_id")],
        "bridge_layers": group["bridge_layers"],
    }


PAD_DISTANCE_PRIORITY_LIMIT = 40


def _pad_distance_priority(graph: dict[str, Any]) -> dict[str, Any]:
    """Project the longest required pad-to-pad connections into the placement packet.

    Placement attention should go where distance is, so the packet leads with the connections most
    likely to be wrong instead of leaving an agent to derive them from the raw netlist.  The full
    ranking stays available through ``report_pcb_pad_connection_distances``.
    """
    report = build_pad_distance_report(graph, max_connections=PAD_DISTANCE_PRIORITY_LIMIT)
    return {
        "schema_version": report["schema_version"],
        "ordering": report["ordering"],
        "topology": report["topology"],
        "summary": report["summary"],
        "truncated": report["truncated"],
        "full_report_tool": "report_pcb_pad_connection_distances",
        "connections": report["connections"],
    }


def _previous_context(root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    context: dict[str, Any] = {"status": "none", "latest_checker": None,
                               "latest_plan": None, "latest_patch": None,
                               "latest_checkpoint": None}
    acceptance = root / "placement-acceptance-report.json"
    if acceptance.is_file():
        report = json.loads(acceptance.read_text(encoding="utf-8"))
        context["status"] = "available"
        context["latest_checker"] = {
            "kind": "placement_acceptance",
            "artifact_ref": _artifact_ref(root, acceptance, "placement_acceptance_report.v1"),
            "summary": {key: report.get(key) for key in (
                "validation_scope", "containment_mode", "hard_constraint_satisfaction",
                "exact_polygon_overlap", "tracks_vias_zones_unchanged", "deferred_checks",
                "required_checks", "drc",
            ) if key in report},
        }
    patches = manifest.get("patches") or []
    if patches:
        patch = patches[-1]
        if isinstance(patch, dict):
            artifact = patch.get("artifact")
            path = artifact.get("workspace_relative_path") or artifact.get("path") \
                if isinstance(artifact, dict) else None
            if isinstance(path, str) and (root / path).is_file():
                if artifact.get("schema_version") != "patch_receipt.v3":
                    raise ValueError("latest patch requires a patch_receipt.v3 artifact")
                context["latest_patch"] = _artifact_ref(root, root / path, artifact["schema_version"])
                context["status"] = "available"
    checkpoints = manifest.get("checkpoints") or []
    if checkpoints:
        checkpoint = checkpoints[-1]
        if isinstance(checkpoint, dict):
            path = checkpoint.get("path")
            if isinstance(path, str) and (root / path).is_file():
                context["latest_checkpoint"] = _artifact_ref(root, root / path, "board_snapshot.v1")
                context["status"] = "available"
    return context


def build_pcb_generation_input(
    graph: dict[str, Any], *,
    entry_kind: str = "existing_board",
    artifacts: list[dict[str, Any]] | None = None,
    constraints: list[dict[str, Any]] | None = None,
    object_refs: list[dict[str, Any]] | None = None,
    semantic_documents: dict[str, dict[str, Any]] | None = None,
    previous_context: dict[str, Any] | None = None,
    solver_parameters: dict[str, Any] | None = None,
    max_candidates: int = 4,
    random_seed: int | None = None,
    max_wall_time_minutes: float | None = None,
    scope_type: str | None = None,
    workspace_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a complete placement-facing ``pcb_generation_input.v2`` document."""
    constraints = [item for item in (constraints or []) if isinstance(item, dict)]
    solver_parameters = dict(solver_parameters or {})
    object_map, assignment_map, block_map = _semantic_maps(semantic_documents)
    semantic_documents = semantic_documents or {}
    guidance_document = semantic_documents.get("pcb_guidance", {})
    if not isinstance(guidance_document, dict):
        guidance_document = {}
    guidance_items = [item for item in guidance_document.get("items", [])
                      if isinstance(item, dict)]
    power_tree = None
    for document in (semantic_documents.get("semantic_manifest"), guidance_document,
                     semantic_documents.get("power_tree")):
        if isinstance(document, dict) and document.get("power_tree") is not None:
            power_tree = document["power_tree"]
            break
    if power_tree is not None:
        findings = validate_power_tree(power_tree)
        if findings:
            first = findings[0]
            raise ValueError(
                f"power_tree is not consumable: {first.get('code')}: {first.get('message')}"
            )
    bridge_document = build_pad_bridge_groups(graph)
    bridge_by_pad = {pad_id: group for group in bridge_document["groups"]
                     for pad_id in group["member_pad_ids"] if group["bridged"]}
    footprints = [item for item in graph.get("objects", {}).get("footprints", [])
                  if isinstance(item, dict)]
    pads_by_footprint: dict[str, list[dict[str, Any]]] = {}
    for pad in graph.get("objects", {}).get("pads", []):
        if isinstance(pad, dict):
            pads_by_footprint.setdefault(str(pad.get("footprint_id")), []).append(pad)
    for footprint in footprints:
        footprint["_input_pads"] = pads_by_footprint.get(str(footprint.get("object_id")), [])

    required_components: list[dict[str, Any]] = []
    component_blocks: list[dict[str, Any]] = []
    source_rotation_operations: list[dict[str, Any]] = []
    allowed_by_component: dict[str, tuple[float, ...]] = {}
    for footprint in sorted(footprints, key=lambda item: (str(item.get("reference", "")),
                                                            str(item.get("object_id", "")))):
        reference = str(footprint.get("reference", ""))
        object_id = str(footprint.get("object_id", ""))
        semantic = object_map.get(reference, {})
        assignment = assignment_map.get(reference, {})
        allowed = _allowed_rotations(footprint, constraints, guidance_items)
        allowed_by_component[object_id] = allowed
        envelope = footprint.get("placement_envelope") or {}
        local_bbox = _bbox(envelope.get("local_bbox")) if isinstance(envelope, dict) else None
        if local_bbox is None:
            local_bbox = _rotated_bbox(_local_envelope_points(footprint), 0.0)
        required_components.append({
            "component_id": object_id,
            "kicad_uuid": footprint.get("kicad_uuid"),
            "reference": reference,
            "value": footprint.get("value") or semantic.get("value"),
            "library_id": footprint.get("library_id") or semantic.get("footprint"),
            "required": True,
            "source": "schematic_board_correspondence" if semantic else "pcb_graph",
            "binding_status": semantic.get("binding_status", "not_available"),
            "footprint_assignment": assignment.get("selected_footprint", footprint.get("library_id")),
        })
        component_blocks.append({
            "component_id": object_id,
            "kicad_uuid": footprint.get("kicad_uuid"),
            "reference": reference,
            "value": footprint.get("value"),
            "layer": footprint.get("layer"),
            "center_mm": _point(footprint.get("position")),
            "source_rotation_deg": _normalize_rotation(footprint.get("rotation_deg")),
            "locked": bool(footprint.get("locked")),
            "functional_block_ids": sorted(block_map.get(reference, set())),
            "dimensions": _dimensions(envelope, local_bbox),
            "pads": [_component_pad(pad, bridge_by_pad)
                     for pad in pads_by_footprint.get(object_id, [])],
            "allowed_rotation_codes": list(allowed),
        })
        source_rotation_operations.append({
            "component_id": object_id,
            "reference": reference,
            "operation": "preserve_source_pose",
            "source_center_mm": _point(footprint.get("position")),
            "source_rotation_deg": _normalize_rotation(footprint.get("rotation_deg")),
            "mutable": not bool(footprint.get("locked")),
            "allowed_rotation_codes": list(allowed),
            "source": "pcb_graph",
        })

    board = graph.get("board", {})
    board_bbox = _bbox(board.get("outline_bbox"))
    domain = board_bbox or _preboard_search_window(graph)
    boundary = _board_boundary(graph)
    safe_center_range_hints: list[dict[str, Any]] = []
    clearance = float(solver_parameters.get("clearance_mm", 0.25))
    for component in component_blocks:
        footprint = next(item for item in footprints if item.get("object_id") == component["component_id"])
        points = _local_envelope_points(footprint)
        for rotation in allowed_by_component[component["component_id"]]:
            rotated = _rotated_bbox(points, rotation)
            x_min = domain["min_x_mm"] - rotated["min_x_mm"] + clearance
            x_max = domain["max_x_mm"] - rotated["max_x_mm"] - clearance
            y_min = domain["min_y_mm"] - rotated["min_y_mm"] + clearance
            y_max = domain["max_y_mm"] - rotated["max_y_mm"] - clearance
            safe_center_range_hints.append({
                "component_id": component["component_id"],
                "reference": component["reference"],
                "rotation_deg": rotation,
                "center_range_mm": {
                    "x": {"min": round(x_min, 6), "max": round(x_max, 6)},
                    "y": {"min": round(y_min, 6), "max": round(y_max, 6)},
                },
                "source": "edge_cuts_bbox" if board_bbox else "preboard_search_window",
                "status": "hint_only" if not board_bbox else "bbox_hint",
                "exact": False,
                "clearance_mm": clearance,
            })

    net_by_code = {int(item.get("code")): item for item in graph.get("objects", {}).get("nets", [])
                   if isinstance(item, dict) and isinstance(item.get("code"), int)}
    net_nodes: dict[int, list[dict[str, Any]]] = {}
    bridged_nodes: dict[int, list[dict[str, Any]]] = {}
    unconnected_pads: list[dict[str, Any]] = []
    for pad in graph.get("objects", {}).get("pads", []):
        if not isinstance(pad, dict):
            continue
        code = int(pad.get("net", -1) or -1)
        node = {"component_id": pad.get("footprint_id"), "reference": pad.get("reference"),
                "pad": str(pad.get("number", "")), "pad_id": pad.get("object_id")}
        if code <= 0:
            unconnected_pads.append(node)
            continue
        group = bridge_by_pad.get(str(pad.get("object_id")))
        if group is None or group["representative_pad_id"] == pad.get("object_id"):
            if group is not None:
                node = {**node, "bridge_group_id": group["group_id"],
                        "bridged_with": [number for number, pad_id
                                         in zip(group["member_pad_numbers"],
                                                group["member_pad_ids"])
                                         if pad_id != pad.get("object_id")]}
            net_nodes.setdefault(code, []).append(node)
        else:
            # Kept out of ``nodes`` on purpose: a second same-net pad on the same footprint is the
            # same terminal, and listing it makes the net look like it has a connection problem
            # that on-footprint copper already solves.
            bridged_nodes.setdefault(code, []).append(
                {**node, "bridge_group_id": group["group_id"],
                 "represented_by_pad_id": group["representative_pad_id"],
                 "represented_by_pad": group["representative_pad_number"]})
    netlist = []
    node_order = lambda item: (str(item.get("reference", "")), str(item.get("pad", "")))
    for code in sorted(set(net_nodes) | set(bridged_nodes)):
        net = net_by_code.get(code, {})
        netlist.append({"net_id": f"net:{code}", "code": code,
                        "name": net.get("name", ""),
                        "nodes": sorted(net_nodes.get(code, []), key=node_order),
                        "bridged_nodes": sorted(bridged_nodes.get(code, []), key=node_order)})

    input_document: dict[str, Any] = {
        "schema_version": INPUT_SCHEMA,
        "input_id": "pending",
        "project_root": ".",
        "entry_kind": entry_kind,
        "scope_type": str(scope_type or
                           ("preboard" if entry_kind.startswith("preboard") else "board")),
        "workspace_binding": workspace_binding,
        "artifacts": artifacts or [],
        "pcb_graph": next((item for item in (artifacts or [])
                            if item.get("schema_version") == "pcb_graph.v1"), None),
        "object_refs": object_refs or [
            {"object_ref_id": item["component_id"], "kind": "footprint",
             "kicad_uuid": item.get("kicad_uuid"), "parent_ref_id": None,
             "fallback_key": item.get("reference"), "fingerprint": None}
            for item in required_components
        ],
        "constraints": [item for item in (artifacts or [])
                        if item.get("schema_version") == "placement_constraints.v1"],
        # Keep the hash-bound artifact authoritative, but expose the resolved intent inline so
        # an agent does not have to reconstruct the objective from a second read.
        "placement_constraints": constraints,
        "netclass_profile": None,
        "power_tree": power_tree,
        "power_tree_status": (power_tree.get("status") if isinstance(power_tree, dict)
                               else "missing"),
        "open_confirmations": [],
        "budget": {"max_wall_time_minutes": max_wall_time_minutes,
                   "max_candidates": int(max_candidates), "max_agent_rounds": 0,
                   "random_seed": random_seed},
        "action_policy": {"allowed_operations": ["place_footprint", "move_footprint",
                                                 "rotate_footprint"],
                          "confirmation_required_operations": []},
        "board_boundary": boundary,
        "required_components": required_components,
        "component_blocks": component_blocks,
        "source_rotation_operations": source_rotation_operations,
        "netlist": netlist,
        "pad_bridging": {
            "policy": bridge_document["policy"],
            "bridged_group_count": bridge_document["bridged_group_count"],
            "collapsed_pad_count": bridge_document["collapsed_pad_count"],
            "owed_bridge_connections": bridge_document["owed_bridge_connections"],
            "note": ("netlist.nodes lists one terminal per bridge group; netlist.bridged_nodes "
                     "records the same-footprint duplicates the router bridges on copper."),
        },
        "pad_distance_priority": _pad_distance_priority(graph),
        "unconnected_pads": unconnected_pads,
        "safe_center_range_hints": {"domain": domain, "items": safe_center_range_hints,
                                    "clearance_mm": clearance,
                                    "containment_authority": "authoritative_outline" if board_bbox
                                    else "deferred_until_board_outline"},
        "allowed_rotation_codes": {"unit": "deg", "values": list(ROTATION_CODES),
                                    "per_component_override": True},
        "previous_context": previous_context or {"status": "none"},
        "solver_parameters": solver_parameters,
        "functional_blocks": [item for item in constraints if item.get("kind") == "functional_block"],
    }
    digest_document = dict(input_document)
    digest_document.pop("input_id", None)
    input_document["input_id"] = "pcb-input:" + digest_hex(canonical_json_sha256(digest_document))[:24]
    return input_document


def persist_pcb_generation_input(
    root: Path, manifest: dict[str, Any], *,
    constraints: dict[str, Any] | None = None,
    semantic_documents: dict[str, dict[str, Any]] | None = None,
    solver_parameters: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Persist one immutable input packet and update the workspace's latest pointer."""
    root = root.expanduser().resolve()
    bound = manifest.get("generation_input")
    if isinstance(bound, dict) and bound.get("schema_version") != INPUT_SCHEMA:
        raise KicadAutoError("artifact_format_outdated",
                             f"the workspace binds a {bound.get('schema_version')} generation input; "
                             f"only {INPUT_SCHEMA} is read -- re-enter the workspace",
                             path=str(bound.get("path")))
    candidate = (root / str((manifest.get("candidate_board") or {}).get("path", "candidate.kicad_pcb"))).resolve()
    graph = read_pcb_graph(candidate)
    graph_path = root / "pcb_graph.json"
    write_json_atomic(graph_path, graph)
    artifacts = [_artifact_ref(root, graph_path, "pcb_graph.v1")]
    closure_path = root / "input_closure.json"
    if closure_path.is_file():
        artifacts.append(_artifact_ref(root, closure_path))
    constraint_ref = None
    if isinstance(constraints, dict):
        path = root / "placement-constraints.json"
        if path.is_file():
            constraint_ref = _artifact_ref(root, path, "placement_constraints.v1")
            artifacts.append(constraint_ref)
    entry_kind = str((json.loads(closure_path.read_text(encoding="utf-8")) if closure_path.is_file() else
                      {}).get("entry_kind", "existing_board"))
    parameters = dict(solver_parameters or {})
    document = build_pcb_generation_input(
        graph,
        entry_kind=entry_kind,
        artifacts=artifacts,
        constraints=(constraints or {}).get("constraints", []) if isinstance(constraints, dict) else [],
        semantic_documents=semantic_documents,
        previous_context=_previous_context(root, manifest),
        solver_parameters=parameters,
        max_candidates=int(parameters.get("candidate_count", 4)),
        random_seed=parameters.get("seed"),
        max_wall_time_minutes=parameters.get("max_wall_time_minutes"),
        scope_type=str((manifest.get("workspace_binding") or {}).get("scope_type") or
                       ("preboard" if entry_kind.startswith("preboard") else "board")),
        workspace_binding=manifest.get("workspace_binding"),
    )
    digest = document["input_id"].split(":", 1)[-1]
    path = root / "inputs" / f"pcb-generation-input-{digest}.json"
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if canonical_json_bytes(existing) != canonical_json_bytes(document):
            raise ValueError("generation input artifact already exists with different content")
    else:
        write_json_atomic(path, document)
    reference = _artifact_ref(root, path, INPUT_SCHEMA)
    manifest["generation_input"] = reference
    history = manifest.setdefault("generation_inputs", [])
    if not any(isinstance(item, dict) and item.get("artifact_id") == reference["artifact_id"]
               for item in history):
        history.append(reference)
    write_json_atomic(root / "workspace.json", manifest)
    return document, reference, manifest


__all__ = ["INPUT_SCHEMA", "build_pcb_generation_input", "persist_pcb_generation_input"]
