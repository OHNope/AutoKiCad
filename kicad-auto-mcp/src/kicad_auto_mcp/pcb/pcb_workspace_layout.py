"""Hash-bound planning and transactional application of PCB workspace layout."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.operation_control import (OperationCanceled, OperationHandle, canceled_result,
                                      start_operation)
from .pcb_board import read_pcb_graph
from .pcb_generation_input import persist_pcb_generation_input
from .pcb_layout import DEFAULT_ANNEAL_ITERATIONS, DEFAULT_CANDIDATE_COUNT, plan_pcb_layout
from .pcb_generation import _write_immutable_json, resolve_layout_clearance
from .pcb_workspace_manifest import open_workspace
from .pcb_workspace_tx import StagedApply
from .pcb_semantic_inputs import (
    _constraint_artifact_path,
    _persist_workspace_placement_constraints,
    _placement_resolution_failure,
    _resolve_workspace_placement_constraints,
    _workspace_semantic_documents,
)
from ..core.fileio import json_text, write_json_atomic
from ..core.hash_utils import canonical_json_bytes, canonical_json_sha256, file_sha256


def _layout_plan_path(root: Path, plan_id: str) -> Path:
    if not isinstance(plan_id, str) or not plan_id or "/" in plan_id or "\\" in plan_id or ".." in plan_id:
        raise ValueError("plan_id must be a workspace-local opaque identifier")
    path = (root / "plans" / f"{plan_id}.json").resolve()
    if path.parent != (root / "plans").resolve():
        raise ValueError("plan_id must resolve inside workspace/plans")
    return path


def _read_layout_plan(root: Path, plan_id: str) -> dict[str, Any]:
    path = _layout_plan_path(root, plan_id)
    if not path.is_file():
        raise ValueError(f"layout plan was not found: {plan_id}")
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("schema_version") != "pcb_layout_plan.v1":
        raise ValueError("unsupported layout plan artifact")
    if document.get("plan_id") != plan_id:
        raise ValueError("layout plan id does not match its artifact")
    document["artifact"] = {
        "artifact_id": f"artifact:plans/{path.name}",
        "schema_version": document["schema_version"],
        "path": str(Path("plans") / path.name),
        "workspace_relative_path": str(Path("plans") / path.name),
        "sha256": file_sha256(path),
    }
    return document


def _validate_layout_plan(root: Path, plan: dict[str, Any], current_board_hash: str) -> None:
    """The plan still describes this board: base hash, generation input and operation digest.

    The constraints artifact is re-hashed by ``_current_layout_constraints_hash``.
    """
    if str(plan.get("base_board_sha256", "")) != current_board_hash:
        raise KicadAutoError("plan_stale", "layout plan base board hash is stale",
                             planner="plan_pcb_initial_layout")
    generation_input = plan.get("generation_input_artifact_ref")
    if isinstance(generation_input, dict):
        relative_text = generation_input.get("workspace_relative_path") or generation_input.get("path")
        if not isinstance(relative_text, str):
            raise ValueError("layout plan generation input artifact reference is invalid")
        relative = Path(relative_text)
        path = (root / relative).resolve()
        if relative.is_absolute() or ".." in relative.parts or root not in path.parents or not path.is_file():
            raise KicadAutoError("stale_snapshot", "layout plan generation input artifact is missing")
        if generation_input.get("sha256") != file_sha256(path):
            raise KicadAutoError("stale_snapshot", "generation input artifact hash is stale")
    operations = plan.get("operations")
    expected_operations_hash = str(plan.get("operations_sha256") or "")
    actual_operations_hash = canonical_json_sha256(operations)
    if not isinstance(operations, list) or not expected_operations_hash or \
            expected_operations_hash != actual_operations_hash:
        raise ValueError("layout plan operation digest is invalid")


def _current_layout_constraints_hash(root: Path, plan: dict[str, Any]) -> str:
    reference = plan.get("constraints_artifact_ref")
    if not isinstance(reference, dict):
        reference = {"artifact_id": "artifact:placement-constraints.json",
                     "path": "placement-constraints.json"}
    path = _constraint_artifact_path(root, reference)
    if not path.is_file():
        raise KicadAutoError("stale_snapshot", "layout plan constraints artifact is missing")
    actual = file_sha256(path)
    planned = str(plan.get("constraints_sha256") or "")
    if not planned or actual != planned:
        raise KicadAutoError("stale_snapshot", "layout plan constraints artifact is stale")
    return actual


def _persist_layout_plan(root: Path, plan_id: str, plan: dict[str, Any], *,
                         base_board_sha256: str, constraints: dict[str, Any],
                         parameters: dict[str, Any],
                         generation_input_artifact_ref: dict[str, Any] | None = None) -> dict[str, Any]:
    path = _layout_plan_path(root, plan_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "schema_version": "pcb_layout_plan.v1",
        "plan_id": plan_id,
        "candidate_id": plan["candidate"]["candidate_id"],
        "workspace_id": root.name,
        "base_snapshot_id": plan["candidate"].get("base_snapshot_id"),
        "base_board_sha256": base_board_sha256,
        "constraints_sha256": constraints.get("constraints_sha256"),
        "constraints_artifact_ref": constraints.get("constraints_artifact_ref"),
        "constraints_source": constraints.get("constraints_source", "none"),
        "generation_input_artifact_ref": generation_input_artifact_ref,
        "parameters": parameters,
        "candidate": plan["candidate"],
        "operations": plan["operations"],
        "operations_sha256": canonical_json_sha256(plan["operations"]),
        "profiling": plan.get("profiling", {}),
        "validation": plan["candidate"].get("acceptance_report", {}),
        "limitations": plan.get("limitations", []),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "planned",
    }
    _write_immutable_json(path, record)
    record["artifact"] = {
        "artifact_id": f"artifact:plans/{path.name}",
        "schema_version": record["schema_version"],
        "path": str(Path("plans") / path.name),
        "workspace_relative_path": str(Path("plans") / path.name),
        "sha256": file_sha256(path),
    }
    return record


def _bind_layout_plan(root: Path, manifest: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """Bind an immutable layout plan artifact to the workspace manifest."""
    artifact = plan.get("artifact")
    if not isinstance(artifact, dict):
        raise ValueError("layout plan is missing its artifact reference")
    binding = {
        "plan_id": plan["plan_id"],
        "candidate_id": plan["candidate_id"],
        "artifact_id": artifact["artifact_id"],
        "schema_version": artifact["schema_version"],
        "path": artifact["path"],
        "workspace_relative_path": artifact["workspace_relative_path"],
        "sha256": artifact["sha256"],
        "base_board_sha256": plan["base_board_sha256"],
        "constraints_sha256": plan.get("constraints_sha256"),
    }
    bindings = manifest.setdefault("layout_plans", [])
    if not isinstance(bindings, list):
        raise ValueError("workspace layout_plans binding is invalid")
    existing = next((item for item in bindings
                     if isinstance(item, dict) and item.get("plan_id") == plan["plan_id"]), None)
    if existing is not None:
        if canonical_json_bytes(existing) != canonical_json_bytes(binding):
            raise ValueError("immutable layout plan binding already exists with different content")
    else:
        bindings.append(binding)
    write_json_atomic(root / "workspace.json", manifest)
    return manifest


def _verify_layout_plan_binding(root: Path, manifest: dict[str, Any], plan: dict[str, Any]) -> None:
    """Reject replay when the manifest-bound plan artifact has been replaced or edited."""
    bindings = manifest.get("layout_plans")
    binding = next((item for item in bindings or []
                    if isinstance(item, dict) and item.get("plan_id") == plan.get("plan_id")), None)
    if not isinstance(binding, dict):
        raise KicadAutoError("stale_snapshot", "layout plan binding is missing")
    path = _layout_plan_path(root, str(plan["plan_id"]))
    expected = str(binding.get("sha256") or "")
    actual = file_sha256(path) if path.is_file() else ""
    if not expected or actual != expected:
        raise KicadAutoError("stale_snapshot", "layout plan artifact is stale")
    artifact = plan.get("artifact") if isinstance(plan.get("artifact"), dict) else {}
    if (artifact.get("sha256") != expected or
            binding.get("artifact_id") != artifact.get("artifact_id") or
            binding.get("workspace_relative_path") != artifact.get("workspace_relative_path") or
            binding.get("base_board_sha256") != plan.get("base_board_sha256") or
            binding.get("constraints_sha256") != plan.get("constraints_sha256")):
        raise KicadAutoError("stale_snapshot", "layout plan binding does not match its artifact")


def _plan_layout_impl(workspace: Path, clearance_mm: float | None = None,
                     grid_mm: float | None = None, seed: int | None = None,
                     force_iterations: int | None = None,
                     anneal_iterations: int | None = None,
                     placement_constraints: list[dict[str, Any]] | None = None,
                     board_outline_source: str | None = None,
                     preboard: bool | None = None,
                     clearance_source: str | None = None,
                     constraints_artifact_ref: dict[str, Any] | str | None = None,
                     max_runtime_ms: float | None = None,
                     operation: OperationHandle | None = None) -> dict[str, Any]:
    root, manifest, candidate = open_workspace(workspace)
    active = Path(manifest["active_board"]["path"])
    active_before = file_sha256(active)
    candidate_before = file_sha256(candidate)
    graph_before = read_pcb_graph(candidate)
    counts_before = graph_before["board"]["counts"]
    if operation:
        operation.checkpoint("workspace_preflight", 0.04)
    grid_mm = 0.5 if grid_mm is None else grid_mm
    seed = 0 if seed is None else seed
    force_iterations = 30 if force_iterations is None else force_iterations
    preboard = False if preboard is None else preboard
    if not isinstance(grid_mm, (int, float)) or grid_mm <= 0:
        raise ValueError("grid_mm must be positive")
    if not isinstance(force_iterations, int) or isinstance(force_iterations, bool) or force_iterations < 0:
        raise ValueError("force_iterations must be a non-negative integer")
    clearance_mm, clearance_source = resolve_layout_clearance(root, clearance_mm, clearance_source)
    if preboard and board_outline_source is not None:
        return {"success": False, "status": "needs_user", "reason": "preboard_outline_source_forbidden",
                "message": "pre-board layout must omit board_outline_source",
                "workspace": str(root), "active_board_path": str(active),
                "active_board_hash_before": active_before, "active_board_hash_after": file_sha256(active),
                "active_unchanged": file_sha256(active) == active_before,
                "candidate_board_path": str(candidate), "candidate_board_hash_before": candidate_before,
                "candidate_board_hash_after": file_sha256(candidate), "candidate_modified": False,
                "footprint_move_count": 0, "footprint_rotation_count": 0,
                "track_count_before": counts_before["tracks"], "track_count_after": counts_before["tracks"],
                "via_count_before": counts_before["vias"], "via_count_after": counts_before["vias"],
                "zone_count_before": counts_before["zones"], "zone_count_after": counts_before["zones"],
                "no_routing_performed": True, "recommended_file_to_open": str(candidate)}
    if not preboard and board_outline_source is None:
        return {"success": False, "status": "needs_user", "reason": "board_outline_source_missing",
                "message": "board_outline_source must explicitly identify the authoritative source",
                "workspace": str(root), "active_board_path": str(active),
                "active_board_hash_before": active_before, "active_board_hash_after": file_sha256(active),
                "active_unchanged": file_sha256(active) == active_before,
                "candidate_board_path": str(candidate), "candidate_board_hash_before": candidate_before,
                "candidate_board_hash_after": file_sha256(candidate), "candidate_modified": False,
                "footprint_move_count": 0, "footprint_rotation_count": 0,
                "track_count_before": counts_before["tracks"], "track_count_after": counts_before["tracks"],
                "via_count_before": counts_before["vias"], "via_count_after": counts_before["vias"],
                "zone_count_before": counts_before["zones"], "zone_count_after": counts_before["zones"],
                "no_routing_performed": True, "recommended_file_to_open": str(candidate)}
    if not preboard and (not graph_before["board"].get("outline_bbox") or not counts_before["board_edges"]):
        return {"success": False, "status": "needs_user", "reason": "board_outline_source_missing",
                "workspace": str(root), "active_board_path": str(active),
                "active_board_hash_before": active_before, "active_board_hash_after": file_sha256(active),
                "active_unchanged": file_sha256(active) == active_before,
                "candidate_board_path": str(candidate), "candidate_board_hash_before": candidate_before,
                "candidate_board_hash_after": file_sha256(candidate), "candidate_modified": False,
                "footprint_move_count": 0, "footprint_rotation_count": 0,
                "track_count_before": counts_before["tracks"], "track_count_after": counts_before["tracks"],
                "via_count_before": counts_before["vias"], "via_count_after": counts_before["vias"],
                "zone_count_before": counts_before["zones"], "zone_count_after": counts_before["zones"],
                "no_routing_performed": True, "recommended_file_to_open": str(candidate)}
    resolved_constraints = _resolve_workspace_placement_constraints(
        root, manifest, graph_before, placement_constraints, constraints_artifact_ref,
    )
    if resolved_constraints["semantic_required"] and not resolved_constraints["constraints"]:
        return _placement_resolution_failure(
            root, manifest, resolved_constraints, "placement_constraints_missing",
        )
    if resolved_constraints["semantic_required"] and resolved_constraints["critical_diagnostics"]:
        return _placement_resolution_failure(
            root, manifest, resolved_constraints, "placement_constraints_diagnostic",
        )
    manifest = _persist_workspace_placement_constraints(root, manifest, resolved_constraints)
    effective_anneal = (DEFAULT_ANNEAL_ITERATIONS if anneal_iterations is None
                        else int(anneal_iterations))
    generation_input_parameters = {
        "algorithm": "macro_corridor_multistart",
        "algorithm_version": "0.5.0",
        "clearance_mm": float(clearance_mm),
        "clearance_source": clearance_source,
        "grid_mm": float(grid_mm),
        "seed": int(seed),
        "force_iterations": int(force_iterations),
        "anneal_iterations": effective_anneal,
        "preboard": bool(preboard),
        "board_outline_source": board_outline_source,
        "candidate_count": DEFAULT_CANDIDATE_COUNT,
        "max_wall_time_minutes": (float(max_runtime_ms) / 60000.0
                                   if max_runtime_ms is not None else None),
    }
    generation_input, generation_input_artifact_ref, manifest = persist_pcb_generation_input(
        root, manifest, constraints=resolved_constraints,
        semantic_documents=_workspace_semantic_documents(root, manifest)[0],
        solver_parameters=generation_input_parameters,
    )
    if operation:
        operation.checkpoint("placement_planning", 0.08)
    plan = plan_pcb_layout(
        candidate, float(clearance_mm), float(grid_mm), int(seed), int(force_iterations),
        anneal_iterations, resolved_constraints["constraints"], board_outline_source, bool(preboard),
        clearance_source or "explicit",
        operation.checkpoint if operation else None,
        generation_input=generation_input,
    )
    plan["candidate"]["algorithm"]["parameters"]["automatic_inference_count"] = int(
        resolved_constraints.get("inferred_constraint_count", 0) or 0
    )
    plan["candidate"]["constraints_source"] = resolved_constraints.get("constraints_source", "none")
    plan["candidate"]["constraints_artifact_ref"] = resolved_constraints.get("constraints_artifact_ref")
    plan["candidate"]["constraints_sha256"] = resolved_constraints.get("constraints_sha256")
    plan["candidate"]["generation_input_artifact_ref"] = generation_input_artifact_ref
    plan_id = f"plan-{uuid.uuid4().hex}"
    plan_parameters = {
        "clearance_mm": float(clearance_mm), "clearance_source": clearance_source,
        "grid_mm": float(grid_mm), "seed": int(seed),
        "force_iterations": int(force_iterations), "anneal_iterations": int(effective_anneal),
        "board_outline_source": board_outline_source, "preboard": bool(preboard),
        "automatic_inference_count": int(resolved_constraints.get("inferred_constraint_count", 0) or 0),
        "placement_constraints": resolved_constraints["constraints"],
    }
    plan_record = _persist_layout_plan(
        root, plan_id, plan, base_board_sha256=candidate_before,
        constraints=resolved_constraints, parameters=plan_parameters,
        generation_input_artifact_ref=generation_input_artifact_ref,
    )
    manifest = _bind_layout_plan(root, manifest, plan_record)
    write_json_atomic(root / "placement-candidate.json", plan["candidate"])
    if not plan["success"]:
        return {"success": False, "status": "blocked", "workspace": str(root), "plan": plan,
                "plan_id": plan_id, "candidate_id": plan["candidate"].get("candidate_id"),
                "plan_artifact": plan_record.get("artifact"),
                "active_board_path": str(active), "active_board_hash_before": active_before,
                "active_board_hash_after": file_sha256(active), "active_unchanged": file_sha256(active) == active_before,
                "candidate_board_path": str(candidate), "candidate_board_hash_before": candidate_before,
                "candidate_board_hash_after": file_sha256(candidate), "candidate_modified": False,
                "footprint_move_count": 0, "footprint_rotation_count": 0,
                "track_count_before": counts_before["tracks"], "track_count_after": counts_before["tracks"],
                "via_count_before": counts_before["vias"], "via_count_after": counts_before["vias"],
                "zone_count_before": counts_before["zones"], "zone_count_after": counts_before["zones"],
                "no_routing_performed": True, "recommended_file_to_open": str(candidate)}
    audit = {
        "active_board_path": str(active), "active_board_hash_before": active_before,
        "candidate_board_path": str(candidate), "candidate_board_hash_before": candidate_before,
        "footprint_move_count": sum(item["op"] == "move_footprint" for item in plan["operations"]),
        "footprint_rotation_count": sum(item["op"] == "rotate_footprint" for item in plan["operations"]),
        "track_count_before": counts_before["tracks"], "via_count_before": counts_before["vias"],
        "zone_count_before": counts_before["zones"], "no_routing_performed": True,
        "containment_mode": ("deferred_until_board_outline"
                             if graph_before["board"].get("outline_bbox") is None
                             else "authoritative_outline"),
        "preboard": preboard,
        "recommended_file_to_open": str(candidate),
    }
    acceptance = plan["candidate"]["acceptance_report"]
    acceptance["tracks_vias_zones_unchanged"] = True
    acceptance["drc_gate"] = "deferred" if preboard else "required"
    audit.update({"active_board_hash_after": file_sha256(active),
                  "active_unchanged": file_sha256(active) == active_before,
                  "candidate_board_hash_after": file_sha256(candidate), "candidate_modified": False,
                  "track_count_after": counts_before["tracks"], "via_count_after": counts_before["vias"],
                  "zone_count_after": counts_before["zones"]})
    return {"success": True, "dry_run": True, "workspace": str(root), "plan": plan,
            "plan_id": plan_id, "candidate_id": plan["candidate"]["candidate_id"],
            "plan_artifact": plan_record.get("artifact"),
            "base_board_sha256": candidate_before,
            "constraints_sha256": resolved_constraints.get("constraints_sha256"),
            "constraints_source": resolved_constraints.get("constraints_source", "none"),
            "clearance_mm": float(clearance_mm), "clearance_source": clearance_source,
            "placement_acceptance_report": acceptance, **audit}


#: The only operations a layout plan may carry: it never touches routing objects.
_LAYOUT_OPS = frozenset({"move_footprint", "rotate_footprint", "place_footprint"})


def prepare_layout(plan_id: str):
    """A bound ``pcb_layout_plan.v1`` replayed as one staged patch, never re-legalized."""
    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        plan_record = _read_layout_plan(root, plan_id)
        _verify_layout_plan_binding(root, manifest, plan_record)
        _validate_layout_plan(root, plan_record, file_sha256(candidate))
        _current_layout_constraints_hash(root, plan_record)
        operations = list(plan_record["operations"])
        if any(operation.get("op") not in _LAYOUT_OPS for operation in operations):
            raise ValueError("a layout plan may only move, rotate or place footprints")
        acceptance = dict(plan_record["candidate"]["acceptance_report"])
        preboard = bool(plan_record["parameters"].get("preboard", False))
        acceptance.update({"tracks_vias_zones_unchanged": True,
                           "drc_gate": "deferred" if preboard else "required"})

        def attach(_patch_id: str, evidence: dict[str, Any], _staged: Path,
                   _graph: dict[str, Any]) -> tuple[dict[str, bytes], dict[str, Any]]:
            drc = evidence.get("drc")
            report = {**acceptance,
                      "drc": ({"status": drc.status, "counts": drc.counts} if drc is not None
                              else {"status": "not_requested"})}
            return ({"placement-acceptance-report.json": json_text(report).encode("utf-8")},
                    {"layout_plan": {"plan_id": plan_id,
                                     "candidate_id": plan_record["candidate"]["candidate_id"]}})

        return StagedApply(
            operations=operations, plan_id=plan_id,
            plan_digest=plan_record["artifact"]["sha256"], planner="plan_pcb_initial_layout",
            attach=attach,
            detail=lambda _staged, _graph: {
                "candidate_id": plan_record["candidate"]["candidate_id"],
                "footprint_moves": sum(item["op"] == "move_footprint" for item in operations),
                "footprint_rotations": sum(item["op"] == "rotate_footprint" for item in operations),
                "placement_acceptance_report": acceptance})
    return prepare


def plan_workspace_layout(workspace: Path, clearance_mm: float | None = None,
                          grid_mm: float | None = None, seed: int | None = None,
                          force_iterations: int | None = None,
                          anneal_iterations: int | None = None,
                          placement_constraints: list[dict[str, Any]] | None = None,
                          board_outline_source: str | None = None,
                          preboard: bool | None = None,
                          clearance_source: str | None = None,
                          operation_id: str | None = None,
                          max_runtime_ms: float | None = None,
                          constraints_artifact_ref: dict[str, Any] | str | None = None
                          ) -> dict[str, Any]:
    """Plan placement under a durable cooperative operation receipt.

    Creates an immutable ``pcb_layout_plan.v1`` artifact bound to the workspace; the candidate
    board is never written here (``prepare_layout`` replays the plan).
    """
    root = workspace.expanduser().resolve()
    operation = start_operation(root, "plan_pcb_initial_layout", operation_id, max_runtime_ms)
    try:
        operation.checkpoint("started", 0.01, force_persist=True)
        result = _plan_layout_impl(
            root, clearance_mm, grid_mm, seed, force_iterations, anneal_iterations,
            placement_constraints, board_outline_source, preboard, clearance_source,
            constraints_artifact_ref, max_runtime_ms, operation,
        )
        operation.checkpoint("finalizing", 1.0, force_persist=True)
        operation_record = operation.finish("completed")
        result.setdefault("operation_id", operation.operation_id)
        result.setdefault("operation_receipt", {
            "artifact_id": f"operation:{operation.operation_id}",
            "path": operation_record["receipt_path"],
            "schema_version": operation_record["schema_version"],
            "sha256": file_sha256(operation.receipt_path),
        })
        return result
    except OperationCanceled as exc:
        return canceled_result(operation, exc, workspace=root)
    except Exception as exc:
        operation.finish("failed", reason=type(exc).__name__)
        raise
