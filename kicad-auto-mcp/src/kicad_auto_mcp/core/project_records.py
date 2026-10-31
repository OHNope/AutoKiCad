from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any
from .hash_utils import file_sha256
from .fileio import write_json_atomic


PERSISTENT_DESIGN_DATA = {
    "confirmations", "waivers", "sources", "profiles", "design-data",
}
EPHEMERAL_DIRS = {
    "staging", "review-staging", "pcb-review-staging", "workspaces",
    "presentation-plans", "pcb-generation-workspaces",
}
PUBLISHED_DIRS = {"generations", "reviews", "pcb-reviews", "pcb-generations"}
SEMANTIC_ARTIFACT_KINDS = {
    "project_spec", "semantic_manifest", "constraint_set", "source_refs",
    "footprint_assignment", "parameter_results", "confidence_annotations", "object_refs",
}


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def _size(path: Path) -> int:
    if path.is_symlink() or path.is_file():
        return path.lstat().st_size
    return sum(item.lstat().st_size for item in path.rglob("*") if item.is_file() or item.is_symlink())


def _relative(path: Path, root: Path) -> str:
    return str(path.relative_to(root))


def _protected_paths(root: Path) -> tuple[set[Path], list[str]]:
    control = root / ".kicad-auto"
    state = _load_json(control / "state.json")
    protected = {control / name for name in PERSISTENT_DESIGN_DATA if (control / name).exists()}
    reasons: list[str] = []
    active = state.get("active_generation")
    if isinstance(active, dict):
        handoff = active.get("handoff_path")
        if isinstance(handoff, str) and handoff:
            resolved = (root / handoff).resolve()
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise ValueError("active generation handoff escapes project root") from exc
            protected.add(resolved.parent)
            generation_id = active.get("generation_id")
            matching_reviews: list[tuple[str, str, Path]] = []
            for review in (control / "reviews").glob("*/sch_review.json"):
                report = _load_json(review)
                project = report.get("project", {})
                if project.get("generation_id") == generation_id:
                    matching_reviews.append((str(project.get("reviewed_at", "")),
                                             str(review.parent), review.parent))
            if matching_reviews:
                protected.add(max(matching_reviews)[2])
            reasons.append("active generation and its latest published schematic review")
    for key in ("active_review", "active_pcb_generation", "active_pcb_review"):
        entry = state.get(key)
        if not isinstance(entry, dict):
            continue
        for field in ("path", "manifest_path", "review_path", "bundle_path"):
            value = entry.get(field)
            if isinstance(value, str) and value:
                resolved = (root / value).resolve()
                try:
                    resolved.relative_to(root)
                except ValueError as exc:
                    raise ValueError(f"{key}.{field} escapes project root") from exc
                protected.add(resolved if resolved.is_dir() else resolved.parent)
    active_workflows = _active_generation_workflows(root)
    for workflow in active_workflows:
        protected.add(Path(workflow["state_path"]))
        for artifact_path in workflow["artifact_paths"]:
            artifact = Path(artifact_path)
            protected.add(artifact.parent)
    if active_workflows:
        reasons.append("active unpublished schematic generation workflow and its artifact closure")
    return protected, reasons


def _active_generation_workflows(root: Path) -> list[dict[str, Any]]:
    workflow_root = root / ".kicad-auto" / "generation-workflows"
    active: list[dict[str, Any]] = []
    if not workflow_root.is_dir():
        return active
    for state_path in sorted(workflow_root.glob("*.json")):
        state = _load_json(state_path)
        if state.get("status") not in {"active", "diagnosis_required"}:
            continue
        artifact_paths: set[str] = set()
        snapshots: list[Any] = [state.get("phase_input")]
        for receipt in state.get("receipts", []):
            if isinstance(receipt, dict):
                snapshots.extend((receipt.get("input_snapshot"), receipt.get("output_snapshot")))
        for snapshot in snapshots:
            if not isinstance(snapshot, dict):
                continue
            for artifact in snapshot.get("artifacts", []):
                if not isinstance(artifact, dict) or not isinstance(artifact.get("path"), str):
                    continue
                resolved = Path(artifact["path"]).expanduser().resolve()
                if not resolved.is_relative_to(root / ".kicad-auto"):
                    raise ValueError("active generation workflow artifact escapes .kicad-auto")
                artifact_paths.add(str(resolved))
        active.append({
            "workflow_id": state.get("workflow_id"),
            "generation_id": state.get("generation_id"),
            "schematic_path": state.get("schematic_path"),
            "phase": state.get("phase"),
            "status": state.get("status"),
            "state_path": str(state_path.resolve()),
            "artifact_paths": sorted(artifact_paths),
        })
    return active


def inspect_project_records(project_root: Path) -> dict[str, Any]:
    root = project_root.expanduser().resolve()
    control = root / ".kicad-auto"
    protected, reasons = _protected_paths(root)
    records: list[dict[str, Any]] = []
    if control.is_dir():
        for category in sorted(EPHEMERAL_DIRS | PUBLISHED_DIRS):
            base = control / category
            if not base.is_dir():
                continue
            for item in sorted(base.iterdir()):
                is_protected = any(item == candidate or candidate.is_relative_to(item)
                                   or item.is_relative_to(candidate) for candidate in protected)
                records.append({
                    "path": _relative(item, root),
                    "category": "ephemeral" if category in EPHEMERAL_DIRS else "published_history",
                    "bytes": _size(item),
                    "protected": is_protected,
                })
    return {
        "success": True,
        "schema_version": "kicad_auto_record_inventory.v1",
        "project_root": str(root),
        "state_present": (control / "state.json").is_file(),
        "records": records,
        "preserved_design_data": sorted(
            _relative(control / name, root) for name in PERSISTENT_DESIGN_DATA
            if (control / name).exists()
        ),
        "protection_reasons": reasons,
    }


def clean_project_records(project_root: Path, include_published_history: bool = False,
                          dry_run: bool = True) -> dict[str, Any]:
    inventory = inspect_project_records(project_root)
    root = Path(inventory["project_root"])
    allowed = {"ephemeral"} | ({"published_history"} if include_published_history else set())
    selected = [item for item in inventory["records"]
                if item["category"] in allowed and not item["protected"]]
    if not dry_run:
        for item in selected:
            target = (root / item["path"]).resolve()
            if not target.is_relative_to(root / ".kicad-auto"):
                raise ValueError("cleanup target escapes .kicad-auto")
            if target.is_symlink() or target.is_file():
                target.unlink(missing_ok=True)
            elif target.is_dir():
                shutil.rmtree(target)
        audit_dir = root / ".kicad-auto" / "cleanup-audit"
        audit_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(audit_dir / "latest.json", {
            "schema_version": "kicad_auto_cleanup_result.v1",
            "deleted": selected, "include_published_history": include_published_history})
    return {
        "success": True,
        "schema_version": "kicad_auto_cleanup_result.v1",
        "dry_run": dry_run,
        "include_published_history": include_published_history,
        "selected": selected,
        "selected_bytes": sum(item["bytes"] for item in selected),
        "preserved_design_data": inventory["preserved_design_data"],
        "protected": [item for item in inventory["records"] if item["protected"]],
    }


def reset_project_history(project_root: Path, dry_run: bool = True) -> dict[str, Any]:
    """Detach active run history after retaining its non-reconstructable schematic semantics."""
    root = project_root.expanduser().resolve()
    control = root / ".kicad-auto"
    state_path = control / "state.json"
    state = _load_json(state_path)
    active = state.get("active_generation")
    retained: list[dict[str, Any]] = []
    generation_id: str | None = None
    destination: Path | None = None
    if isinstance(active, dict) and active.get("handoff_path"):
        handoff_path = (root / str(active["handoff_path"])).resolve()
        if not handoff_path.is_relative_to(control) or not handoff_path.is_file():
            raise ValueError("active generation handoff is missing or outside .kicad-auto")
        handoff = _load_json(handoff_path)
        generation_id = str(active.get("generation_id") or handoff.get("generation_id") or "unknown")
        destination = control / "design-data" / f"detached-{generation_id}"
        for artifact in handoff.get("artifacts", []):
            if not isinstance(artifact, dict) or artifact.get("kind") not in SEMANTIC_ARTIFACT_KINDS:
                continue
            source = (handoff_path.parent / str(artifact.get("path", ""))).resolve()
            if not source.is_relative_to(handoff_path.parent) or not source.is_file():
                raise ValueError(f"semantic artifact is missing or escapes generation bundle: {source}")
            actual_hash = file_sha256(source)
            expected_hash = artifact.get("sha256")
            if expected_hash and expected_hash != actual_hash:
                raise ValueError(f"semantic artifact hash mismatch: {source}")
            retained.append({"kind": artifact["kind"], "source": str(source),
                             "destination": str(destination / source.name),
                             "sha256": actual_hash})
        if not retained:
            raise ValueError("active generation has no retainable schematic semantic artifacts")
    active_keys = [key for key in ("active_generation", "active_review", "active_pcb_generation",
                                    "active_pcb_review") if key in state]
    active_workflows = _active_generation_workflows(root)
    plan = {
        "schema_version": "kicad_auto_history_reset.v1",
        "dry_run": dry_run,
        "active_keys_to_clear": active_keys,
        "retained_generation_id": generation_id,
        "retained_artifacts": retained,
        "retained_destination": str(destination) if destination else None,
        "active_generation_workflows": active_workflows,
    }
    if dry_run:
        return {"success": True, **plan,
                "cleanup_preview": clean_project_records(root, include_published_history=True,
                                                           dry_run=True),
                "note": "cleanup preview still protects current active closure until reset is applied"}

    if active_workflows:
        raise ValueError(
            "active unpublished schematic generation workflow exists; reopen or explicitly abandon "
            "that workflow before resetting project history"
        )

    if destination:
        if destination.exists():
            raise FileExistsError(f"retained design-data snapshot already exists: {destination}")
        temp = destination.with_name(f".{destination.name}.tmp")
        temp.mkdir(parents=True, exist_ok=False)
        try:
            for artifact in retained:
                shutil.copy2(artifact["source"], temp / Path(artifact["destination"]).name)
            write_json_atomic(temp / "retained_manifest.json", {
                "schema_version": "retained_schematic_design_data.v1",
                "source_generation_id": generation_id,
                "artifacts": [{"kind": item["kind"], "path": Path(item["destination"]).name,
                               "sha256": item["sha256"]} for item in retained],
            })
            os.replace(temp, destination)
        except Exception:
            shutil.rmtree(temp, ignore_errors=True)
            raise
    for key in active_keys:
        state.pop(key, None)
    if destination:
        state["retained_design_data"] = {
            "source_generation_id": generation_id,
            "path": str(destination.relative_to(root)),
        }
    write_json_atomic(state_path, state)
    cleanup = clean_project_records(root, include_published_history=True, dry_run=False)
    return {"success": True, **plan, "cleanup": cleanup}
