"""Board-level routing constraints -- outline, keepouts, edge clearance and placement bindings --
compiled from a workspace's board and bound to route plans by hash."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.fileio import is_within, json_text, write_bytes_atomic
from ..core.hash_utils import canonical_json_bytes, canonical_json_sha256, file_sha256, sha256_ref
from .pcb_design_rules import board_design_rules, design_rules_fingerprint, project_sibling


BOARD_CONSTRAINTS_SCHEMA = "pcb_board_constraints.v1"


# A board edge is a mechanical boundary, not an ordinary copper obstacle.  Keep
# a non-zero default even when the project does not carry a separate mechanical
# rule; callers may request a stricter value, never a weaker one.
DEFAULT_BOARD_EDGE_CLEARANCE_MM = 0.2


def _constraint_geometry(item: dict[str, Any]) -> dict[str, Any]:
    """Keep only stable geometry/role fields for the routing constraint fingerprint."""
    result: dict[str, Any] = {}
    for key in ("object_id", "kicad_uuid", "role", "layers", "kind", "status"):
        if key in item:
            result[key] = item[key]
    for key in ("outline", "placed_outline", "geometry", "placed_geometry",
                "polygons", "placed_polygons", "circular_cutouts"):
        value = item.get(key)
        if value is not None:
            result[key] = value
    return result


def _routing_placement_constraints(items: Any) -> list[dict[str, Any]]:
    """Project only placement constraints that can affect board routing geometry."""
    projected: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind != "antenna_edge_anchor" and not any(
                key in item for key in ("antenna_keepout", "antenna_region", "keepout")
        ):
            continue
        projected.append({key: item[key] for key in (
            "constraint_id", "kind", "object_id", "board_side", "free_axis",
            "antenna_region_relation", "strength", "antenna_keepout",
            "antenna_region", "keepout", "body_envelope",
        ) if key in item})
    projected.sort(key=lambda item: canonical_json_bytes(item))
    return projected


def board_routing_constraints(graph: dict[str, Any],
                              placement_constraints: Any = None) -> dict[str, Any]:
    """Derive the immutable board-side routing constraints from one PCB graph.

    This is deliberately structural: copper tracks/vias are excluded, while the
    closed Edge.Cuts geometry and every explicit/semantic keepout are included.
    The resulting fingerprint therefore survives ordinary copper mutations but
    changes when the mechanical boundary or keepout geometry changes.
    """
    board = graph.get("board") or {}
    outline = board.get("outline_geometry") or {}
    outer = outline.get("outer")
    outline_status = "exact" if isinstance(outer, list) and len(outer) >= 3 else "missing"
    keepouts: list[dict[str, Any]] = []
    for keepout in (graph.get("objects", {}).get("keepouts") or []):
        if isinstance(keepout, dict):
            keepouts.append(_constraint_geometry(keepout))
    for footprint in (graph.get("objects", {}).get("footprints") or []):
        if not isinstance(footprint, dict):
            continue
        for keepout in (footprint.get("footprint_keepouts") or []):
            if isinstance(keepout, dict):
                keepouts.append(_constraint_geometry(keepout))
        envelopes = footprint.get("envelopes") or {}
        for keepout in (envelopes.get("semantic_keepouts") or []):
            if isinstance(keepout, dict) and keepout.get("status") == "exact":
                keepouts.append(_constraint_geometry(keepout))
    keepouts.sort(key=lambda item: canonical_json_bytes(item))
    placement_bindings = _routing_placement_constraints(placement_constraints)
    footprint_by_id = {
        item.get("object_id"): item for item in (graph.get("objects", {}).get("footprints") or [])
        if isinstance(item, dict) and isinstance(item.get("object_id"), str)
    }
    for binding in placement_bindings:
        footprint = footprint_by_id.get(binding.get("object_id"))
        if isinstance(footprint, dict):
            binding["bound_footprint_pose"] = {
                "position": footprint.get("position"),
                "rotation_deg": footprint.get("rotation_deg"),
            }
    payload = {
        "schema_version": BOARD_CONSTRAINTS_SCHEMA,
        "outline_status": outline_status,
        "outline": {
            "outer": outer if outline_status == "exact" else None,
            "cutouts": outline.get("cutouts") or [],
            "circular_cutouts": outline.get("circular_cutouts") or [],
        },
        "keepouts": keepouts,
        "placement_constraints": placement_bindings,
        "edge_clearance_default_mm": DEFAULT_BOARD_EDGE_CLEARANCE_MM,
    }
    digest = canonical_json_sha256(payload)
    return {**payload, "sha256": digest}


def project_edge_clearance_floor(board: Path | None) -> tuple[float, str]:
    """The board-edge margin KiCad DRC will enforce, and where it came from.

    KiCad checks copper-to-Edge.Cuts against Board Setup ``min_copper_edge_clearance``
    in the board's sibling ``.kicad_pro``.  Routing against anything smaller produces
    copper the router calls legal and DRC rejects, so the floor is the larger of that
    project rule and the tool's own mechanical default.
    """
    if board is None:
        return DEFAULT_BOARD_EDGE_CLEARANCE_MM, "builtin_default"

    value = board_design_rules(project_sibling(Path(board), ".kicad_pro")).get("min_copper_edge_clearance")
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and float(value) > DEFAULT_BOARD_EDGE_CLEARANCE_MM):
        return float(value), "project_board_setup"
    return DEFAULT_BOARD_EDGE_CLEARANCE_MM, "builtin_default"


def resolve_board_routing_constraints(
    graph: dict[str, Any], requested_edge_clearance_mm: float | None = None,
    placement_constraints: Any = None, *, board: Path | None = None,
) -> tuple[dict[str, Any], float]:
    """Resolve the routing constraint binding and its non-relaxable edge margin.

    ``board`` locates the project Board Setup; its ``min_copper_edge_clearance`` raises
    the floor (see :func:`project_edge_clearance_floor`).  A caller value may only
    tighten that floor.

    A missing outline is valid during pre-board routing.  The routing geometry
    compiler supplies a bounded ``preboard_search_window`` in that case; the
    outline remains a post-routing mechanical artifact.
    """
    constraints = board_routing_constraints(graph, placement_constraints)
    floor, source = project_edge_clearance_floor(board)
    if requested_edge_clearance_mm is None:
        return constraints, floor
    if (isinstance(requested_edge_clearance_mm, bool) or
            not isinstance(requested_edge_clearance_mm, (int, float)) or
            requested_edge_clearance_mm < 0):
        raise ValueError("edge_clearance_mm must be a non-negative number or null")
    requested = float(requested_edge_clearance_mm)
    if requested + 1e-9 < floor:
        origin = ("project Board Setup min_copper_edge_clearance"
                  if source == "project_board_setup" else "workspace minimum")
        raise ValueError(
            f"edge_clearance_mm={requested:g} would relax the {origin} {floor:g} mm"
        )
    return constraints, requested


def board_routing_constraints_record(root: Path, manifest: dict[str, Any],
                                     graph: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """The ``board_constraints.json`` bytes for ``graph`` and the manifest entry binding them."""
    placement_constraints = _workspace_routing_placement_constraints(root, manifest)
    constraints = board_routing_constraints(graph, placement_constraints)
    data = json_text(constraints).encode("utf-8")
    return data, {
        "path": "board_constraints.json",
        "sha256": sha256_ref(data),
        "constraints_sha256": constraints["sha256"],
        "schema_version": BOARD_CONSTRAINTS_SCHEMA,
        "outline_status": constraints["outline_status"],
    }


def _persist_board_routing_constraints(root: Path, manifest: dict[str, Any],
                                       graph: dict[str, Any]) -> dict[str, Any]:
    data, entry = board_routing_constraints_record(root, manifest, graph)
    write_bytes_atomic(root / "board_constraints.json", data)
    manifest["board_constraints"] = entry
    return manifest


def _workspace_routing_placement_constraints(root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    binding = manifest.get("placement_constraints")
    if not isinstance(binding, dict):
        return []
    document, _ = _read_bound_json(binding, "placement_constraints", root)
    if not isinstance(document, dict):
        raise ValueError("workspace placement constraints artifact must be an object")
    constraints = document.get("constraints")
    if constraints is None:
        return []
    if not isinstance(constraints, list):
        raise ValueError("workspace placement constraints artifact has invalid constraints")
    return [item for item in constraints if isinstance(item, dict)]


def resolve_workspace_board_routing_constraints(
    root: Path, manifest: dict[str, Any], graph: dict[str, Any],
    requested_edge_clearance_mm: float | None = None, *, verify_binding: bool = True,
) -> tuple[dict[str, Any], float]:
    """Verify the workspace-bound mechanical constraint artifact before routing.

    ``verify_binding=False`` resolves the constraints of a projected ``graph`` (a placement
    preview or a staged apply): its poses differ from the bound candidate's, so the binding
    cannot match and only a plan stamped on the candidate is checked against it.
    """
    placement_constraints = _workspace_routing_placement_constraints(root, manifest)
    candidate = root / str((manifest.get("candidate_board") or {}).get("path", ""))
    constraints, edge_clearance = resolve_board_routing_constraints(
        graph, requested_edge_clearance_mm, placement_constraints,
        board=candidate if candidate.is_file() else None,
    )
    if not verify_binding:
        return constraints, edge_clearance
    binding = manifest.get("board_constraints")
    if not isinstance(binding, dict):
        raise ValueError(
            "board_constraints_binding_missing: recreate or resume the workspace "
            "with the current PCB-generation implementation"
        )
    path = (root / str(binding.get("path", ""))).resolve()
    if (not path.is_file() or path.parent != root or
            file_sha256(path) != binding.get("sha256")):
        raise ValueError("board_constraints artifact changed; workspace is stale")
    if binding.get("constraints_sha256") != constraints["sha256"]:
        raise ValueError(
            "board routing constraints changed; recreate the route plan against the "
            "current outline, keepouts, or placement bindings"
        )
    return constraints, edge_clearance


def stamp_board_routing_constraints(plan: dict[str, Any], constraints: dict[str, Any],
                                    edge_clearance_mm: float, *, board: Path) -> dict[str, Any]:
    """Bind the mechanical constraints, resolved edge margin and design rules to a route plan."""
    context = plan.setdefault("context", {})
    if not isinstance(context, dict):
        context = {}
        plan["context"] = context
    context["board_constraints_sha256"] = constraints["sha256"]
    context["edge_clearance_mm"] = float(edge_clearance_mm)
    context["board_outline_status"] = constraints["outline_status"]
    context["design_rules_sha256"] = design_rules_fingerprint(board)
    return plan


def verify_plan_board_routing_constraints(plan: dict[str, Any],
                                          constraints: dict[str, Any],
                                          edge_clearance_mm: float, *, board: Path) -> None:
    """Reject a replay plan solved without the current board constraints or design rules.

    A replay applies the plan's copper without re-solving, so a netclass width, clearance or
    via class changed since planning would otherwise be applied at the old values.
    """
    context = plan.get("context") if isinstance(plan, dict) else None
    if not isinstance(context, dict):
        raise ValueError("routing plan is missing board constraint binding")
    if context.get("board_constraints_sha256") != constraints["sha256"]:
        raise ValueError("routing plan board constraints do not match the workspace")
    if context.get("design_rules_sha256") != design_rules_fingerprint(board):
        raise ValueError("routing plan was solved under different project design rules; "
                         "plan again against the current rules")
    planned_edge = context.get("edge_clearance_mm")
    if not isinstance(planned_edge, (int, float)) or planned_edge + 1e-9 < edge_clearance_mm:
        raise ValueError("routing plan does not satisfy the workspace edge-clearance constraint")


def _read_bound_json(entry: Any, label: str, base: Path | None = None
                     ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read one immutable semantic artifact and verify the handoff's content hash."""
    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
        return None, None
    raw_path = Path(entry["path"]).expanduser()
    path = (base / raw_path if base is not None and not raw_path.is_absolute() else raw_path).resolve()
    if base is not None and not raw_path.is_absolute() and not is_within(path, base):
        raise ValueError(f"semantic placement artifact path escapes workspace: {label}")
    expected = entry.get("sha256")
    if not path.is_file() or not isinstance(expected, str) or expected != file_sha256(path):
        raise ValueError(f"semantic placement artifact is stale or missing: {label}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"semantic placement artifact is not valid JSON: {label}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"semantic placement artifact must be an object: {label}")
    return document, {"path": str(path), "sha256": file_sha256(path),
                      "schema_version": entry.get("schema_version", document.get("schema_version"))}
