#!/usr/bin/env python3
"""Validate the compact, deduplicated result contract for schematic preflight agents."""

from __future__ import annotations

import json
import re
from typing import Any


SCHEMA_VERSION = "preflight_result.v1"
WORKER_STATUSES = {"complete", "partial", "blocked", "failed"}
ASSESSMENTS = {"pass", "fail", "needs_user", "unknown"}
SCOPE_KINDS = {
    "datasheet_mpn_evidence",
    "symbol_footprint_contract",
    "semantic_review",
    "presentation_provider_consistency",
    "generic_preflight",
}
SCOPE_STATUSES = ASSESSMENTS
FINDING_LEVELS = {"must", "should", "prefer", "avoid"}
FINDING_STATUSES = {"pass", "fail", "unknown"}
HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
SOURCE_REQUIRED_FIELDS = {"sha256", "local_path", "kind", "components"}
SOURCE_OPTIONAL_FIELDS = {
    "source_ref", "title", "manufacturer", "mpn", "status", "cache_key", "cache_status",
}
OBJECT_OPTIONAL_FIELDS = {"reference", "kind"}


def _bounded(value: object, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _safe_artifact_id(value: object, limit: int) -> bool:
    return (
        _bounded(value, limit)
        and "/" not in value
        and "\\" not in value
        and value not in {".", ".."}
    )


def _ids(value: object, label: str, known: set[str]) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        return [f"{label} must be an array of strings"]
    errors: list[str] = []
    if len(value) != len(set(value)):
        errors.append(f"{label} must not contain duplicate IDs")
    missing = sorted(set(value) - known)
    if missing:
        errors.append(f"{label} references unknown IDs: {missing}")
    return errors


def _source_registry(value: object) -> dict[str, Any]:
    """The ID-keyed source registry; malformed entries are kept for the validator to reject."""
    if not isinstance(value, dict):
        return {}
    return {source_id: metadata for source_id, metadata in value.items()
            if isinstance(source_id, str)}


def _object_registry(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {object_id: metadata for object_id, metadata in value.items()
            if isinstance(object_id, str)}


def normalize_result(result: dict[str, Any]) -> dict[str, Any]:
    """Copy a result with object-keyed registries and list-valued evidence IDs."""
    normalized = dict(result)
    # A non-object registry is left as is so validation rejects it instead of emptying it.
    for key, keyed in (("source_registry", _source_registry), ("object_registry", _object_registry)):
        if isinstance(result.get(key), dict):
            normalized[key] = keyed(result[key])
    raw_scopes = result.get("scopes") if isinstance(result.get("scopes"), list) else []
    raw_findings = result.get("findings") if isinstance(result.get("findings"), list) else []
    normalized["scopes"] = [
        {**scope, "evidence_ids": list(scope.get("evidence_ids", []))}
        if isinstance(scope, dict) else scope
        for scope in raw_scopes
    ]
    normalized["findings"] = [
        {**finding, "evidence_ids": list(finding.get("evidence_ids", []))}
        if isinstance(finding, dict) else finding
        for finding in raw_findings
    ]
    return normalized


def validate_result(
    result: object,
    *,
    packet_sha256: str | None = None,
    snapshot_sha256: str | None = None,
    max_bytes: int | None = None,
) -> list[str]:
    """Validate a preflight result and enforce registry-only source/object references."""
    if not isinstance(result, dict):
        return ["preflight result must be an object"]
    required = {
        "schema_version", "result_id", "packet_sha256", "snapshot_sha256", "scope_kind",
        "worker_status", "assessment", "source_registry", "object_registry", "scopes",
        "findings", "evidence", "failures",
    }
    allowed = required | {"dispatch_sha256", "metrics"}
    errors = [f"unknown preflight result fields: {sorted(set(result) - allowed)}"] if set(result) - allowed else []
    errors.extend(f"missing preflight result field: {key}" for key in sorted(required - set(result)))
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append("unsupported preflight result schema_version")
    if not _safe_artifact_id(result.get("result_id"), 200):
        errors.append("result_id must be a safe non-empty string of at most 200 characters")
    for key in ("packet_sha256", "snapshot_sha256"):
        if not isinstance(result.get(key), str) or not HASH.fullmatch(result.get(key, "")):
            errors.append(f"{key} must be a SHA-256")
    if packet_sha256 and result.get("packet_sha256") != packet_sha256:
        errors.append("preflight result is not bound to its input packet")
    if snapshot_sha256 and result.get("snapshot_sha256") != snapshot_sha256:
        errors.append("preflight result is stale for the current schematic snapshot")
    if result.get("dispatch_sha256") is not None and not HASH.fullmatch(str(result.get("dispatch_sha256"))):
        errors.append("dispatch_sha256 must be a SHA-256 when supplied")
    if result.get("scope_kind") not in SCOPE_KINDS:
        errors.append("scope_kind is unsupported")
    if result.get("worker_status") not in WORKER_STATUSES:
        errors.append("worker_status is invalid")
    if result.get("assessment") not in ASSESSMENTS:
        errors.append("assessment is invalid")

    source_registry = _source_registry(result.get("source_registry"))
    if not isinstance(result.get("source_registry"), dict):
        errors.append("source_registry must be an object keyed by source ID")
    else:
        for source_id, metadata in result["source_registry"].items():
            if not isinstance(source_id, str) or not isinstance(metadata, dict):
                errors.append("source_registry entries must map source IDs to objects")
    source_ids = set(source_registry)
    source_refs: set[str] = set()
    for source_id, metadata in source_registry.items():
        label = f"source_registry[{source_id!r}]"
        if not _bounded(source_id, 160):
            errors.append(f"{label} has an invalid source ID")
        if not isinstance(metadata, dict):
            errors.append(f"{label} must be an object")
            continue
        allowed_source_fields = SOURCE_REQUIRED_FIELDS | SOURCE_OPTIONAL_FIELDS
        if set(metadata) - allowed_source_fields:
            errors.append(f"{label} has unknown fields")
        missing = SOURCE_REQUIRED_FIELDS - set(metadata)
        if missing:
            errors.append(f"{label} misses required fields: {sorted(missing)}")
        source_hash = metadata.get("sha256")
        if source_hash is not None and (not isinstance(source_hash, str) or not HASH.fullmatch(source_hash)):
            errors.append(f"{label}.sha256 is invalid")
        local_path = metadata.get("local_path")
        if local_path is not None and not _bounded(local_path, 1000):
            errors.append(f"{label}.local_path is invalid")
        if not _bounded(metadata.get("kind"), 160):
            errors.append(f"{label}.kind is invalid")
        components = metadata.get("components")
        if not isinstance(components, list) or any(not _bounded(item, 80) for item in components):
            errors.append(f"{label}.components must be an array of bounded strings")
        source_ref = metadata.get("source_ref")
        if source_ref is not None:
            if not _bounded(source_ref, 480) or source_ref in source_refs:
                errors.append(f"{label}.source_ref is invalid or duplicated")
            else:
                source_refs.add(source_ref)
        mpn = metadata.get("mpn")
        if mpn is not None and not _bounded(mpn, 160):
            errors.append(f"{label}.mpn is invalid")
        cache_key = metadata.get("cache_key")
        if cache_key is not None and not _bounded(cache_key, 240):
            errors.append(f"{label}.cache_key is invalid")
        cache_status = metadata.get("cache_status")
        if cache_status is not None and cache_status not in {
                "hit", "miss", "stale", "invalid", "unknown"}:
            errors.append(f"{label}.cache_status is invalid")

    object_registry = _object_registry(result.get("object_registry"))
    if not isinstance(result.get("object_registry"), dict):
        errors.append("object_registry must be an object keyed by object ID")
    else:
        for object_id, metadata in result["object_registry"].items():
            if not isinstance(object_id, str) or not isinstance(metadata, dict):
                errors.append("object_registry entries must map object IDs to objects")
    object_ids = set(object_registry)
    mcp_refs: set[str] = set()
    for object_id, metadata in object_registry.items():
        label = f"object_registry[{object_id!r}]"
        if not _bounded(object_id, 160) or not isinstance(metadata, dict):
            errors.append(f"{label} is invalid")
            continue
        if set(metadata) - ({"mcp_ref"} | OBJECT_OPTIONAL_FIELDS):
            errors.append(f"{label} has unknown fields")
        mcp_ref = metadata.get("mcp_ref")
        if not _bounded(mcp_ref, 480) or mcp_ref in mcp_refs:
            errors.append(f"{label}.mcp_ref is invalid or duplicated")
        if isinstance(mcp_ref, str):
            mcp_refs.add(mcp_ref)

    evidence = result.get("evidence")
    evidence_ids: set[str] = set()
    if not isinstance(evidence, list):
        errors.append("evidence must be an array")
        evidence = []
    for index, item in enumerate(evidence):
        label = f"evidence[{index}]"
        if not isinstance(item, dict) or set(item) != {"evidence_id", "ref", "locator"}:
            errors.append(f"{label} must contain only evidence_id, ref, and locator")
            continue
        evidence_id = item.get("evidence_id")
        if not _bounded(evidence_id, 160) or evidence_id in evidence_ids:
            errors.append(f"{label}.evidence_id is invalid or duplicated")
        if isinstance(evidence_id, str):
            evidence_ids.add(evidence_id)
        if not _bounded(item.get("ref"), 480) or not _bounded(item.get("locator"), 240):
            errors.append(f"{label} has invalid ref or locator")

    scopes = result.get("scopes")
    scope_ids: set[str] = set()
    if not isinstance(scopes, list) or not scopes:
        errors.append("scopes must be a non-empty array")
        scopes = []
    for index, scope in enumerate(scopes):
        label = f"scopes[{index}]"
        if not isinstance(scope, dict):
            errors.append(f"{label} must be an object")
            continue
        allowed_scope = {"scope_id", "status", "source_ids", "object_ids", "evidence_ids", "input_dependencies"}
        required_scope = {"scope_id", "status", "source_ids", "object_ids", "evidence_ids"}
        if not required_scope.issubset(scope):
            errors.append(f"{label} misses required fields")
        if set(scope) - allowed_scope:
            errors.append(f"{label} has unknown fields")
        scope_id = scope.get("scope_id")
        if not _bounded(scope_id, 200) or scope_id in scope_ids:
            errors.append(f"{label}.scope_id is invalid or duplicated")
        if isinstance(scope_id, str):
            scope_ids.add(scope_id)
        if scope.get("status") not in SCOPE_STATUSES:
            errors.append(f"{label}.status is invalid")
        errors.extend(_ids(scope.get("source_ids"), f"{label}.source_ids", source_ids))
        errors.extend(_ids(scope.get("object_ids"), f"{label}.object_ids", object_ids))
        errors.extend(_ids(scope.get("evidence_ids", []), f"{label}.evidence_ids", evidence_ids))
        dependencies = scope.get("input_dependencies")
        if dependencies is not None and not isinstance(dependencies, dict):
            errors.append(f"{label}.input_dependencies must be an object")
        if scope.get("status") == "pass" and not scope.get("source_ids"):
            errors.append(f"{label} passing scope must cite source_ids")

    findings = result.get("findings")
    if not isinstance(findings, list):
        errors.append("findings must be an array")
        findings = []
    finding_ids: set[str] = set()
    for index, finding in enumerate(findings):
        label = f"findings[{index}]"
        if not isinstance(finding, dict):
            errors.append(f"{label} must be an object")
            continue
        required_finding = {"finding_id", "rule_id", "status", "level", "category", "message", "source_ids", "object_ids", "evidence_ids"}
        if not required_finding.issubset(finding):
            errors.append(f"{label} misses required fields")
        if set(finding) - (required_finding | {"evidence_ids", "schematic_closable", "source_evidence_confidence", "suggested_action"}):
            errors.append(f"{label} has unknown fields")
        finding_id = finding.get("finding_id")
        if not _bounded(finding_id, 200) or finding_id in finding_ids:
            errors.append(f"{label}.finding_id is invalid or duplicated")
        if isinstance(finding_id, str):
            finding_ids.add(finding_id)
        for key in ("rule_id", "category", "message"):
            if not _bounded(finding.get(key), 480):
                errors.append(f"{label}.{key} is invalid")
        if finding.get("status") not in FINDING_STATUSES:
            errors.append(f"{label}.status is invalid")
        if finding.get("level") not in FINDING_LEVELS:
            errors.append(f"{label}.level is invalid")
        errors.extend(_ids(finding.get("source_ids"), f"{label}.source_ids", source_ids))
        errors.extend(_ids(finding.get("object_ids"), f"{label}.object_ids", object_ids))
        errors.extend(_ids(finding.get("evidence_ids"), f"{label}.evidence_ids", evidence_ids))
        if finding.get("level") == "must" and finding.get("status") == "fail" and not finding.get("source_ids"):
            errors.append(f"{label} failed must finding must cite source_ids")

    failures = result.get("failures")
    if not isinstance(failures, list):
        errors.append("failures must be an array")
    else:
        for index, item in enumerate(failures):
            if (not isinstance(item, dict)
                    or set(item) != {"failure_id", "code", "reason"}
                    or not _bounded(item.get("failure_id"), 160)
                    or not _bounded(item.get("code"), 160)
                    or not _bounded(item.get("reason"), 480)):
                errors.append(f"failures[{index}] is invalid")
    if max_bytes is not None and len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > max_bytes:
        errors.append(f"preflight result exceeds max_result_bytes: {max_bytes}")
    return errors
