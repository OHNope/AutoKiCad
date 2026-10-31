"""Immutable semantic handoff rebinding for schematic changes that leave the circuit alone."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from typing import Any
import uuid

from .. import __version__
from ..runtime.generation_workflow import WorkflowGateError
from ..core.hash_utils import file_sha256, sha256_ref
from ..sch.object_binding import (
    canonical_binding_receipt, collect_object_ids, enrich_bindings_from_schematic,
    normalize_binding_document, object_binding_receipt, snapshot_object_refs,
)
from ..pcb.pcb_semantic_inputs import inspect_semantic_analysis_handoff
from ..core.fileio import write_bytes_atomic, write_json_atomic
from ..sch.schematic_projection import PROJECTION_FILE, projection_bytes, schematic_projection

# The rebound bundle's own binding receipt; finalize-and-publish takes it as --binding-receipt.
BINDING_RECEIPT_FILE = "object_binding_receipt.json"
# Artifacts whose object IDs a binding receipt must cover (the same set bind-final collects).
_REFERENCING_KINDS = {"semantic_manifest", "constraint_set", "footprint_assignment", "pcb_guidance"}


def _rebind_allowed(classification: dict[str, Any]) -> bool:
    """Same circuit, and either the handoff needs it or rebinding adds something.

    A handoff fresh by ``electrical_projection`` can be re-bound to the current bytes; one on its
    exact snapshot has nothing to gain.
    """
    kind = classification.get("classification")
    if kind == "rebind_needed":
        return True
    return kind == "fresh" and classification.get("freshness_basis") not in {
        None, "semantic_core_snapshot"}


def create_rebound_semantic_handoff(
    previous: Path, schematic: Path, refs_path: Path | None, classification: dict[str, Any],
) -> dict[str, Any]:
    """Create and validate a new staging bundle without modifying the previous handoff.

    Without ``refs_path`` the objects are bound from the current snapshot, as bind-final does.
    """
    if not _rebind_allowed(classification):
        raise WorkflowGateError(
            f"semantic handoff requires {classification.get('classification')}, not rebind"
        )
    if refs_path is None:
        final_rows = snapshot_object_refs(schematic)
    else:
        if not refs_path.is_file():
            raise ValueError("final_object_refs must name an existing JSON artifact")
        refs_document = json.loads(refs_path.read_text(encoding="utf-8"))
        final_rows = normalize_binding_document(refs_document, label="final_object_refs")
        final_rows = enrich_bindings_from_schematic(schematic, final_rows)
    final_by_id = {str(item["object_ref_id"]): item for item in final_rows}
    source = json.loads(previous.read_text(encoding="utf-8"))
    if not isinstance(source, dict):
        raise ValueError("previous_handoff root must be an object")
    analysis_id = str(source.get("analysis_id") or "")
    if not analysis_id:
        raise ValueError("previous_handoff analysis_id is missing")
    next_analysis_id = f"{analysis_id}-rebind-{uuid.uuid4().hex[:8]}"
    project_root = next(
        (parent.parent for parent in previous.parents if parent.name == ".kicad-auto"),
        schematic.parent,
    )
    try:
        schematic_relative = schematic.relative_to(project_root)
        if refs_path is not None:
            refs_path.relative_to(project_root)
    except ValueError as exc:
        raise ValueError(
            "current_schematic and final_object_refs must belong to the previous handoff project"
        ) from exc
    staging_root = project_root / ".kicad-auto" / "semantic-staging"
    destination = staging_root / next_analysis_id
    temporary = staging_root / f".{next_analysis_id}.tmp"
    if destination.exists() or temporary.exists():
        raise FileExistsError("semantic rebind staging destination already exists")
    temporary.mkdir(parents=True)
    try:
        rebound = json.loads(json.dumps(source))
        rebound["analysis_id"] = next_analysis_id
        project = rebound.get("project")
        if not isinstance(project, dict):
            raise ValueError("previous_handoff project binding is missing")
        schematic_hash = file_sha256(schematic)
        project.update({
            "schematic_path": str(schematic_relative),
            "schematic_sha256": schematic_hash,
            "semantic_core_schematic_sha256": schematic_hash,
        })
        # The classification proved this circuit equals the analysed one; the new projection
        # differs from the old only in presentation.
        current = schematic_projection(schematic)
        electrical_fingerprint = current["fingerprints"]["electrical"]
        projection = projection_bytes(current)
        write_bytes_atomic(temporary / PROJECTION_FILE, projection)
        project["schematic_projection_sha256"] = sha256_ref(projection)
        rebound["created_at"] = datetime.now(timezone.utc).isoformat()
        rebound["producer"] = {"name": "kicad-auto-mcp", "version": __version__}
        rebound["rebind_provenance"] = {
            "schema_version": "semantic_handoff_rebind_receipt.v1",
            "previous_analysis_id": analysis_id,
            "previous_handoff_path": str(previous),
            "previous_handoff_sha256": file_sha256(previous),
            "final_object_refs_path": str(refs_path) if refs_path else None,
            "final_object_refs_sha256": file_sha256(refs_path) if refs_path else None,
            "final_object_refs_basis": ("supplied" if refs_path
                                        else "derived_from_schematic_snapshot"),
            "preserved_electrical_fingerprint": electrical_fingerprint,
            "binding_contract": "object_binding_receipt.v1.bindings-array",
        }
        confirmation = classification.get("confirmation_state")
        if isinstance(confirmation, dict) and confirmation.get("status") == "stale":
            rebound["confirmation_state_sha256"] = confirmation.get("current_sha256")
            if isinstance(confirmation.get("projection"), dict):
                rebound["confirmation_state_projection"] = confirmation["projection"]
            if isinstance(confirmation.get("dependencies_current"), dict):
                rebound["confirmation_partition_dependencies"] = confirmation[
                    "dependencies_current"
                ]
        artifacts = rebound.get("artifacts")
        if not isinstance(artifacts, list):
            raise ValueError("previous_handoff artifacts must be an array")
        rebound_artifacts = []
        required_ids: set[str] = set()
        for artifact in artifacts:
            if not isinstance(artifact, dict) or not isinstance(artifact.get("path"), str):
                raise ValueError("previous_handoff contains an invalid artifact binding")
            relative = Path(artifact["path"])
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("previous_handoff artifact path is unsafe")
            source_artifact = (previous.parent / relative).resolve()
            try:
                source_artifact.relative_to(previous.parent.resolve())
            except ValueError as exc:
                raise ValueError("previous_handoff artifact escapes its bundle") from exc
            if not source_artifact.is_file():
                raise ValueError(f"previous semantic artifact is missing: {artifact.get('kind')}")
            document = json.loads(source_artifact.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError(f"semantic artifact must be an object: {artifact.get('kind')}")
            document["analysis_id"] = next_analysis_id
            if artifact.get("kind") in _REFERENCING_KINDS:
                collect_object_ids(document, required_ids)
            if artifact.get("kind") == "object_refs":
                items = document.get("items")
                if not isinstance(items, list):
                    raise ValueError("semantic object_refs artifact must contain items")
                missing_bindings = []
                for item in items:
                    if not isinstance(item, dict) or not item.get("object_ref_id"):
                        continue
                    object_id = str(item["object_ref_id"])
                    required_ids.add(object_id)
                    current = final_by_id.get(object_id)
                    if (not current or current.get("binding_status") != "unique"
                            or not (current.get("mcp_ref") or current.get("uuid"))):
                        missing_bindings.append(object_id)
                        continue
                    for key in (
                        "binding_status", "mcp_ref", "uuid", "reference", "fingerprint",
                        "position",
                    ):
                        if key in current:
                            item[key] = current[key]
                if missing_bindings:
                    raise ValueError(
                        "final_object_refs lacks unique bindings for: "
                        + ", ".join(sorted(missing_bindings))
                    )
            target_artifact = temporary / relative
            target_artifact.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(target_artifact, document)
            rebound_artifacts.append({
                **artifact,
                "sha256": file_sha256(target_artifact),
            })
        rebound["artifacts"] = rebound_artifacts
        handoff_path = temporary / "handoff.json"
        write_json_atomic(handoff_path, rebound)
        inspect_semantic_analysis_handoff(schematic, handoff_path)
        missing = sorted(required_ids - set(final_by_id))
        if missing:
            raise ValueError(
                "final_object_refs lacks bindings for objects the semantic artifacts name: "
                + ", ".join(missing)
                + ". Object IDs are object.<reference>; regenerate an artifact that uses another "
                "spelling instead of adding alias rows."
            )
        # The handoff file is final here, and moving the directory keeps its hash, so this receipt
        # binds exactly the rebound handoff that finalize-and-publish will be given.
        receipt = object_binding_receipt(
            analysis_id=next_analysis_id, handoff_path=handoff_path, schematic=schematic,
            rows=final_rows, required_ids=required_ids,
        )
        write_json_atomic(temporary / BINDING_RECEIPT_FILE, receipt)
        os.replace(temporary, destination)
        final_handoff = destination / "handoff.json"
        validated = inspect_semantic_analysis_handoff(schematic, final_handoff)
        receipt_path = destination / BINDING_RECEIPT_FILE
        return {
            "success": True,
            "classification": "rebound",
            "previous_analysis_id": analysis_id,
            "analysis_id": next_analysis_id,
            "semantic_handoff_path": str(final_handoff),
            "semantic_handoff_sha256": (
                file_sha256(final_handoff)
            ),
            "electrical_fingerprint": electrical_fingerprint,
            "schematic_sha256": schematic_hash,
            "bindings": canonical_binding_receipt(final_rows),
            "object_binding_receipt_path": str(receipt_path),
            "object_binding_receipt_sha256": file_sha256(receipt_path),
            "rebind_receipt": {
                "schema_version": "semantic_handoff_rebind_receipt.v1",
                "before_snapshot": (
                    classification.get("handoff", {}).get("schematic_sha256")
                    or source.get("project", {}).get("schematic_sha256")
                ),
                "after_snapshot": schematic_hash,
                "electrical_fingerprint": electrical_fingerprint,
                "changed_refs": canonical_binding_receipt(final_rows),
            },
            "handoff": validated,
        }
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
