"""Finalization helpers for generation bundles.

This module owns receipt validation, semantic compatibility normalization, and
project/global source-path policy so the bundle lifecycle entry point stays focused
on orchestration and publication.
"""

from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    global_library_root,
    read_json_object as load, file_sha256 as sha256, is_within as under,
)


def nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def valid_persisted_source_path(root: Path, relative: object) -> Path | None:
    if not nonempty_string(relative):
        return None
    value = Path(str(relative))
    # Project files are recorded relative to the project; only global-library files are absolute.
    global_root = global_library_root()
    local = (value if value.is_absolute() else root / value).resolve()
    # A relative project path may be a symlink into the global library; it resolves there.
    if not under(local, global_root) and (value.is_absolute() or not under(local, root)):
        return None
    return local if local.is_file() else None


def validate_verification_receipt(receipt: dict, schematic_hash: str,
                                  topology_fingerprint: str,
                                  semantic_handoff_sha256: str,
                                  required_checks: set[str]) -> list[str]:
    errors: list[str] = []
    if receipt.get("schema_version") != "verification_receipt.v1":
        errors.append("unsupported verification receipt schema")
    if receipt.get("status") != "passed":
        errors.append("verification receipt did not pass")
    if receipt.get("schematic_sha256") != schematic_hash:
        errors.append("verification receipt is stale for the schematic snapshot")
    if receipt.get("topology_fingerprint") != topology_fingerprint:
        errors.append("verification receipt topology fingerprint mismatch")
    if receipt.get("semantic_handoff_sha256") != semantic_handoff_sha256:
        errors.append("verification receipt semantic handoff hash mismatch")
    checks = receipt.get("generation_checks")
    if not isinstance(checks, dict):
        errors.append("verification receipt generation_checks are required")
    else:
        for key in sorted(required_checks):
            if checks.get(key) is not True:
                errors.append(f"verification receipt does not prove generation check: {key}")
    evidence = receipt.get("verification_evidence")
    if not isinstance(evidence, dict):
        errors.append("verification receipt verification_evidence is required")
    elif evidence.get("disk_snapshot_sha256") != schematic_hash:
        errors.append("verification receipt evidence is stale for the schematic snapshot")
    return errors


def semantic_documents(handoff_path: Path, handoff: dict,
                        allowed_kinds: set[str]) -> dict[str, dict]:
    documents: dict[str, dict] = {}
    for reference in handoff.get("artifacts", []):
        if not isinstance(reference, dict):
            continue
        kind = reference.get("kind")
        if kind not in allowed_kinds:
            continue
        path = (handoff_path.parent / str(reference.get("path") or "")).resolve()
        if not under(path, handoff_path.parent) or not path.is_file():
            raise ValueError(f"semantic artifact is missing or unsafe: {kind}")
        if sha256(path) != reference.get("sha256"):
            raise ValueError(f"semantic artifact hash mismatch: {kind}")
        documents[str(kind)] = load(path)
    return documents


def _project_relative_source(item: dict, project_root: Path | None) -> dict:
    """Record project files relative to the project, as the persisted-source policy requires.

    The check is lexical so a project-relative symlink into the global library keeps its
    project spelling; paths outside the project are left for the policy check to judge.
    """
    raw = item.get("local_path")
    if project_root is None or not nonempty_string(raw):
        return item
    value = Path(str(raw)).expanduser()
    if not value.is_absolute():
        return item
    try:
        relative = value.relative_to(project_root)
    except ValueError:
        try:
            relative = value.relative_to(project_root.resolve())
        except ValueError:
            return item
    return {**item, "local_path": relative.as_posix()}


def _persisted_user_confirmation(item: dict, project_root: Path | None) -> dict | None:
    """Accept a user decision recorded after generation when its own file proves it.

    Semantic analysis may persist user confirmations (for example connector cable entry)
    after generation sources were frozen. Such a source is evidence only when it is a
    project-local file whose current hash matches the semantic record.
    """
    if project_root is None or item.get("kind") != "user_confirmation":
        return None
    raw = item.get("local_path")
    expected = item.get("sha256")
    if not nonempty_string(raw) or not nonempty_string(expected):
        return None
    local = Path(str(raw)).expanduser()
    local = (local if local.is_absolute() else project_root / local).resolve()
    root = project_root.resolve()
    if not under(local, root) or not local.is_file() or sha256(local) != expected:
        return None
    return {**item, "local_path": local.relative_to(root).as_posix()}


def merged_object_refs(generation_objects: dict[str, dict], semantic: dict[str, dict],
                       binding_receipt: dict) -> list[dict]:
    """Merge the semantic object inventory over the generation's, as finalize persists it.

    Semantic objects come first in their own order, overlaid by the generation item and the final
    binding; a semantic footprint target is a symbol. Generation-only objects follow.
    """
    footprint_ids = {
        item.get("object_ref_id")
        for item in semantic.get("footprint_assignment", {}).get("items", [])
        if isinstance(item, dict) and nonempty_string(item.get("object_ref_id"))
    }
    bindings = {
        item.get("object_ref_id"): item for item in binding_receipt.get("bindings", [])
        if isinstance(item, dict) and nonempty_string(item.get("object_ref_id"))
    }
    object_items: list[dict] = []
    seen_objects: set[str] = set()
    for semantic_item in semantic.get("object_refs", {}).get("items", []):
        if not isinstance(semantic_item, dict) or not nonempty_string(
            semantic_item.get("object_ref_id")
        ):
            raise ValueError("semantic object_refs contains an invalid item")
        object_id = semantic_item["object_ref_id"]
        item = {**semantic_item, **generation_objects.get(object_id, {}),
                **bindings.get(object_id, {})}
        item["object_ref_id"] = object_id
        if object_id in footprint_ids:
            if item.get("kind") not in {None, "symbol"}:
                raise ValueError(f"semantic footprint target is not a symbol: {object_id}")
            item["kind"] = "symbol"
        object_items.append(item)
        seen_objects.add(object_id)
    object_items.extend(item for identifier, item in generation_objects.items()
                        if identifier not in seen_objects)
    return object_items


def normalize_semantic_compatibility(
    staging: Path, handoff_path: Path, handoff: dict, binding_receipt: dict,
    artifact_versions: dict[str, str], semantic_artifact_kinds: set[str],
    project_root: Path | None = None,
) -> dict[str, dict]:
    """Build generation-owned views without weakening generation artifact contracts."""
    generation_id = staging.name
    semantic = semantic_documents(
        handoff_path, handoff, semantic_artifact_kinds
    )
    normalized: dict[str, dict] = {}
    for kind in ("semantic_manifest", "constraint_set", "confidence_annotations"):
        source = semantic.get(kind)
        if source is None:
            raise ValueError(f"semantic handoff is missing compatibility artifact: {kind}")
        normalized[kind] = {
            **source, "schema_version": artifact_versions[kind],
            "generation_id": generation_id, "items": source.get("items", []),
        }

    def generation_items(kind: str, key: str) -> dict[str, dict]:
        document = load(staging / f"{kind}.json")
        return {
            item[key]: item for item in document.get("items", [])
            if isinstance(item, dict) and nonempty_string(item.get(key))
        }

    semantic_footprints = semantic.get("footprint_assignment", {}).get("items", [])
    object_items = merged_object_refs(
        generation_items("object_refs", "object_ref_id"), semantic, binding_receipt,
    )
    normalized["object_refs"] = {
        "schema_version": artifact_versions["object_refs"],
        "generation_id": generation_id, "items": object_items,
    }

    sources_by_id = generation_items("source_refs", "source_id")
    source_items: list[dict] = []
    seen_sources: set[str] = set()
    for semantic_item in semantic.get("source_refs", {}).get("items", []):
        if not isinstance(semantic_item, dict) or not nonempty_string(
            semantic_item.get("source_id")
        ):
            raise ValueError("semantic source_refs contains an invalid item")
        source_id = semantic_item["source_id"]
        generation_item = sources_by_id.get(source_id)
        if generation_item is None:
            generation_item = _persisted_user_confirmation(semantic_item, project_root)
        if generation_item is None:
            raise ValueError(
                f"generation source_refs lacks persisted-source evidence for semantic source: {source_id}"
            )
        for key in ("sha256", "revision", "mpn"):
            if semantic_item.get(key) and generation_item.get(key) not in {
                None, semantic_item.get(key)
            }:
                raise ValueError(f"semantic/generation source conflict for {source_id}: {key}")
        source_items.append(_project_relative_source(
            {**semantic_item, **generation_item}, project_root
        ))
        seen_sources.add(source_id)
    source_items.extend(_project_relative_source(item, project_root)
                        for identifier, item in sources_by_id.items()
                        if identifier not in seen_sources)
    normalized["source_refs"] = {
        "schema_version": artifact_versions["source_refs"],
        "generation_id": generation_id, "items": source_items,
    }

    # footprint_assignment.json is the library_contract receipt the workflow bound by hash, so it
    # is only checked against the semantic selections here, never rewritten: a normalized copy
    # left every published workflow classified corrupt.
    footprints_by_id = generation_items("footprint_assignment", "object_ref_id")
    for semantic_item in semantic_footprints:
        if not isinstance(semantic_item, dict) or not nonempty_string(
            semantic_item.get("object_ref_id")
        ):
            raise ValueError("semantic footprint_assignment contains an invalid item")
        object_id = semantic_item["object_ref_id"]
        generation_item = footprints_by_id.get(object_id)
        if generation_item is None:
            raise ValueError(
                f"generation footprint_assignment lacks resolution evidence for: {object_id}"
            )
        selected = semantic_item.get("selected_footprint")
        if selected and generation_item.get("selected_footprint") != selected:
            raise ValueError(f"semantic/generation footprint selection conflict for: {object_id}")
    return normalized
