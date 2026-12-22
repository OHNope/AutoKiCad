#!/usr/bin/env python3
"""Run deterministic schematic review providers and assemble review_inputs.json."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
LAUNCHER = SCRIPT_DIR / "sch_review.py"
sys.path.insert(0, str(SCRIPT_DIR))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)

# The directory holding the package: the checkout's src, or an installed site-packages.
PACKAGE_ROOT = str(Path(importlib.util.find_spec("kicad_auto_mcp").origin).resolve().parents[1])

from kicad_auto_mcp.api import (  # noqa: E402
    schematic_snapshot_sha256,
    SEMANTIC_CONFIRMATION_PARTITIONS, confirmation_queue_path, confirmation_decision_view,
    load_confirmation_queue, FOOTPRINT_PAD_ROLE_CODES, global_library_root, cached_review_evidence,
    find_extraction, load_global_component_preferences, load_project_component_preferences,
    same_mpn, schematic_components,
)

from worker_metrics import budget_usage, count_tokens, require_ingest_counts, semantic_worker_budget

BUNDLE_SPEC = importlib.util.spec_from_file_location("review_bundle", SCRIPT_DIR / "review_bundle.py")
review_bundle = importlib.util.module_from_spec(BUNDLE_SPEC)
assert BUNDLE_SPEC.loader is not None
BUNDLE_SPEC.loader.exec_module(review_bundle)
PREFLIGHT_SPEC = importlib.util.spec_from_file_location(
    "sch_review_preflight_result", SCRIPT_DIR / "preflight_result.py"
)
preflight_result = importlib.util.module_from_spec(PREFLIGHT_SPEC)
assert PREFLIGHT_SPEC.loader is not None
PREFLIGHT_SPEC.loader.exec_module(preflight_result)
FACTS_SPEC = importlib.util.spec_from_file_location(
    "sch_review_generation_facts", SCRIPT_DIR / "generation_facts.py"
)
generation_facts = importlib.util.module_from_spec(FACTS_SPEC)
assert FACTS_SPEC.loader is not None
FACTS_SPEC.loader.exec_module(generation_facts)

CORE_CHECK_IDS = {"erc.gate_resolved", "netlist.compiles", "schematic.static_integrity",
                  "schematic.library_resolution", "schematic.footprint_contracts",
                  "schematic.grid_integrity", "schematic.required_pin_nc_integrity",
                  "schematic.presentation_hard_constraints", "schematic.design_rules",
                  "gui.state_not_conflicting",
                  "semantic.design_intent"}
FINAL_SEMANTIC_PREREQUISITE_CHECK_IDS = CORE_CHECK_IDS - {"semantic.design_intent"}
PREFLIGHT_SCOPE_TRIGGERS = {
    "datasheet_mpn_evidence": {"missing_mpn_evidence", "source_evidence_conflict"},
    "symbol_footprint_contract": {
        "unresolved_symbol_library", "unresolved_footprint_link", "invalid_symbol_lib_name",
        "invalid_footprint_contract",
    },
    "presentation_provider_consistency": {
        "gui_state_conflict", "editor_reload_unverified", "presentation_provider_conflict",
    },
}
SEMANTIC_RESULT_MAX_BYTES = 65536
SEMANTIC_RECEIPT_MAX_BYTES = 512
PREFLIGHT_RESULT_MAX_BYTES = 4096
PREFLIGHT_RESULT_SCHEMA = "preflight_result.v1"
PREFLIGHT_INPUT_PACKET_SCHEMA = "preflight_input_packet.v1"
RUNTIME_DEPENDENCIES = ("mcp",)
SCHEMATIC_MUST_RULES = {"schematic.flow_through.same_net", "esd.flow_through_side_separation"}
# Fields a source row needs in a packet; the worker copies cited rows into its result registry.
PACKET_SOURCE_FIELDS = ("sha256", "local_path", "kind", "components", "mpn", "cache_status",
                        "source_ref", "title", "manufacturer", "status")
WORKER_POLICY = {
    "deterministic": {"provider": "non_llm", "reasoning_effort": "none"},
    "preflight_low_reasoning": {"provider": "llm", "reasoning_effort": "low"},
    "semantic": {"provider": "llm", "reasoning_effort": "high"},
}


def review_evidence_summary(evidence: dict[str, Any]) -> dict[str, Any]:
    from kicad_auto_mcp.api import review_evidence_summary as summarize
    try:
        return summarize(evidence)
    except (KeyError, TypeError, ValueError):
        # Unit-level packet construction may use a deliberately tiny evidence stub. The live
        # runner always supplies the full MCP snapshot, while tests and recovery diagnostics need
        # only a bounded structural placeholder here.
        return {
            "graph": evidence.get("graph", {}),
            "netlist": evidence.get("netlist", {}),
            "mapped_erc": evidence.get("mapped_erc", {}),
        }


def append_profile(project_root: Path, entry: dict[str, Any]) -> None:
    from kicad_auto_mcp.api import append_profile as append
    append(project_root, entry)


def runtime_doctor() -> dict[str, Any]:
    missing = [
        dependency for dependency in RUNTIME_DEPENDENCIES
        if importlib.util.find_spec(dependency) is None
    ]
    checks = {
        "python": {
            "status": "pass" if sys.version_info >= (3, 11) else "fail",
            "executable": sys.executable,
            "version": ".".join(map(str, sys.version_info[:3])),
            "minimum_version": "3.11",
        },
        "package": {"status": "pass", "location": PACKAGE_ROOT},
        "dependencies": {
            "status": "pass" if not missing else "fail",
            "required": list(RUNTIME_DEPENDENCIES),
            "missing": missing,
        },
    }
    failed = [name for name, result in checks.items() if result["status"] != "pass"]
    result: dict[str, Any] = {
        "ok": not failed,
        "schema_version": "sch_review_runtime_doctor.v1",
        "status": "pass" if not failed else "fail",
        "checks": checks,
        "recommended_launcher": f"python3 {LAUNCHER}",
    }
    if missing:
        result["error"] = {
            "code": "missing_runtime_dependency",
            "dependencies": missing,
            "message": f"Run through python3 {LAUNCHER}, which re-runs under the kicad-auto-mcp environment.",
        }
    elif failed:
        result["error"] = {
            "code": "invalid_review_runtime",
            "checks": failed,
        }
    return result


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


RUNNER_SESSION_ID = uuid.uuid4().hex
RUNNER_STARTED_AT = utc_now()


def artifact_hash(path: Path) -> str:
    return review_bundle.sha256(path)


def source_cache_key(mpn: str | None, kind: str | None, revision: str | None = "") -> str | None:
    """Mirror the global-library source lookup identity for review packet closure."""
    if not isinstance(mpn, str) or not mpn.strip() or not isinstance(kind, str) or not kind.strip():
        return None
    payload = {
        "mpn": mpn.strip().casefold(),
        "kind": kind.strip().casefold(),
        "revision": str(revision or "").strip(),
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"source-cache.v1:{digest}"


def _resolve_artifact_path(path_value: object, *, root: Path, base: Path | None = None) -> Path | None:
    if not isinstance(path_value, str) or not path_value.strip():
        return None
    candidate = Path(path_value).expanduser()
    candidates = [candidate] if candidate.is_absolute() else [
        (base / candidate) if base else root / candidate,
        root / candidate,
    ]
    for item in candidates:
        resolved = item.resolve()
        if resolved.is_file() and review_bundle.under(resolved, root):
            return resolved
    return None


def _compact_artifact(path: Path, *, kind: str, declared_sha256: str | None = None,
                      root: Path | None = None) -> dict[str, Any]:
    """Return bounded artifact inventory metadata, never the artifact payload."""
    payload: Any = None
    try:
        payload = review_bundle.load(path)
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    keys = sorted(payload) if isinstance(payload, dict) else []
    counts: dict[str, int] = {}
    selected: dict[str, Any] = {}
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, (list, dict)):
                counts[key] = len(value)
        for key in ("schema_version", "artifact_id", "status", "state", "analysis_id",
                    "generation_id", "scope_kind", "topology_fingerprint"):
            value = payload.get(key)
            if isinstance(value, (str, int, float, bool)) or value is None:
                if key in payload:
                    selected[key] = value
    return {
        "kind": kind,
        "path": str(path.relative_to(root)) if root and review_bundle.under(path, root) else str(path),
        "sha256": declared_sha256 or artifact_hash(path),
        "status": selected.get("status", "unknown"),
        "keys": keys,
        "counts": counts,
        "selected": selected,
    }


def _compact_semantic_binding(value: object, *, artifacts: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep semantic handoff binding metadata without embedding its manifest payload."""
    if not isinstance(value, dict):
        return {"artifacts": artifacts}
    allowed = (
        "analysis_id", "state", "handoff_path", "handoff_sha256", "schematic_sha256",
        "schematic_projection_sha256", "confirmation_state_sha256",
        "confirmation_partition_dependencies",
    )
    compact = {key: value[key] for key in allowed if key in value}
    compact["artifacts"] = artifacts
    return compact


def _source_components(item: dict[str, Any]) -> list[str]:
    values = item.get("components")
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(value.strip() for value in values
                              if isinstance(value, str) and value.strip()))


def _global_source_records() -> dict[str, dict[str, Any]]:
    """Read source metadata from the configured global library when available."""
    try:
        manifest = json.loads((global_library_root() / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    sources = manifest.get("sources") if isinstance(manifest, dict) else None
    if not isinstance(sources, dict):
        return {}
    return {str(source_id): metadata for source_id, metadata in sources.items()
            if isinstance(source_id, str) and isinstance(metadata, dict)}


def _merge_source_registry_entry(
    registry: dict[str, dict[str, Any]], source_id: str, metadata: dict[str, Any],
    *, root: Path, base: Path | None,
) -> None:
    """Normalize one source row and merge it without discarding richer provenance."""
    local_path = metadata.get("local_path")
    if not local_path and metadata.get("global_blob") and metadata.get("global_library_root"):
        local_path = str(Path(str(metadata["global_library_root"])) / str(metadata["global_blob"]))
    local_file = _resolve_artifact_path(local_path, root=root, base=base)
    declared_hash = metadata.get("sha256")
    actual_hash = artifact_hash(local_file) if local_file else None
    source_hash = declared_hash or actual_hash
    mpn_value = metadata.get("mpn")
    kind = metadata.get("kind") or (
        "manufacturer_datasheet" if "datasheet" in str(local_path).lower()
        else "source_artifact"
    )
    expected_cache_key = source_cache_key(
        mpn_value if isinstance(mpn_value, str) else None,
        str(kind), metadata.get("revision"),
    )
    supplied_cache_key = metadata.get("cache_key")
    explicit_cache_status = str(metadata.get("cache_status") or "").strip()
    if (supplied_cache_key and expected_cache_key
            and supplied_cache_key != expected_cache_key):
        cache_status = "invalid"
    elif explicit_cache_status in {"hit", "miss", "stale", "invalid", "unknown"}:
        cache_status = (
            "invalid"
            if explicit_cache_status != "invalid"
            and local_file
            and source_hash
            and actual_hash != source_hash
            else explicit_cache_status
        )
    elif local_file and source_hash and actual_hash == source_hash:
        cache_status = "hit"
    elif local_file and source_hash:
        cache_status = "invalid"
    elif source_hash:
        cache_status = "unknown"
    else:
        # A source reference discovered from a semantic artifact may only carry
        # an ID.  That is incomplete provenance, not a cache-integrity failure;
        # reserve ``invalid`` for an explicit key mismatch or a verified hash
        # mismatch.
        cache_status = "unknown"
    normalized = {
        "sha256": source_hash,
        "local_path": str(local_path) if isinstance(local_path, str) else None,
        "kind": str(kind),
        "components": _source_components(metadata),
        "mpn": str(mpn_value).strip() if isinstance(mpn_value, str) else None,
        "cache_key": expected_cache_key or supplied_cache_key,
        "cache_status": cache_status,
    }
    for key in ("source_ref", "title", "manufacturer", "status"):
        if key in metadata:
            normalized[key] = metadata[key]
    existing = registry.get(source_id)
    if not existing:
        registry[source_id] = normalized
        return
    merged = dict(existing)
    for key, value in normalized.items():
        if key == "components":
            merged[key] = list(dict.fromkeys([
                *(existing.get(key) or []), *(value or []),
            ]))
        elif key == "kind" and existing.get("kind") not in {None, "source_artifact"}:
            continue
        elif value is not None and value != "":
            if key != "cache_status" or existing.get(key) in {None, "unknown"}:
                merged[key] = value
    registry[source_id] = merged


def _walk_source_items(value: Any):
    if isinstance(value, dict):
        source_id = value.get("source_id")
        if isinstance(source_id, str) and source_id.strip():
            yield source_id.strip(), value
        for child in value.values():
            yield from _walk_source_items(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_source_items(child)


def build_source_registry(handoff: dict[str, Any], *, root: Path,
                          handoff_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Build one ID-keyed, metadata-only source registry for agent packets."""
    registry: dict[str, dict[str, Any]] = {}
    embedded = handoff.get("source_registry")
    if not isinstance(embedded, (dict, list)):
        semantic = handoff.get("semantic_analysis")
        embedded = semantic.get("source_registry") if isinstance(semantic, dict) else None
    if isinstance(embedded, dict):
        embedded_items = [(key, value) for key, value in embedded.items()]
    elif isinstance(embedded, list):
        embedded_items = [(item.get("source_id"), item) for item in embedded
                          if isinstance(item, dict)]
    else:
        embedded_items = []
    base = handoff_path.parent if handoff_path else None
    for source_id, value in embedded_items:
        if isinstance(source_id, str) and source_id.strip():
            metadata = value if isinstance(value, dict) else {"source_ref": value}
            _merge_source_registry_entry(registry, source_id, metadata, root=root, base=base)

    for artifact in handoff.get("artifacts", []):
        if not isinstance(artifact, dict):
            continue
        source_path = _resolve_artifact_path(
            artifact.get("path"), root=root, base=handoff_path.parent if handoff_path else None,
        )
        if not source_path:
            continue
        try:
            document = review_bundle.load(source_path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        items: Any = document.get("items") if isinstance(document, dict) else None
        if not isinstance(items, (list, dict)):
            items = document.get("sources") if isinstance(document, dict) else None
        if not isinstance(items, (list, dict)):
            items = document.get("source_refs") if isinstance(document, dict) else None
        if isinstance(items, dict):
            items = [{"source_id": source_id, **metadata}
                     for source_id, metadata in items.items()
                     if isinstance(source_id, str) and isinstance(metadata, dict)]
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            source_id = item.get("source_id")
            if not isinstance(source_id, str) or not source_id.strip():
                continue
            _merge_source_registry_entry(
                registry, source_id, item, root=root, base=source_path.parent,
            )
        for source_id, item in _walk_source_items(document):
            _merge_source_registry_entry(
                registry, source_id, item, root=root, base=source_path.parent,
            )
    global_sources = _global_source_records()
    for source_id in list(registry):
        metadata = global_sources.get(source_id)
        if isinstance(metadata, dict):
            _merge_source_registry_entry(registry, source_id, metadata, root=root, base=base)
    return registry


def _evidence_registry(core_artifact: Path, *, staging: Path) -> dict[str, dict[str, Any]]:
    """Packet-level evidence: the frozen core artifact.  Sources are cited through
    ``source_registry`` and reused facts as ``ev.fact.<fact_id>``, so neither is repeated here."""
    return {
        "ev.review.core": {
            "ref": str(core_artifact.relative_to(staging)),
            "sha256": artifact_hash(core_artifact),
            "locator": "structuredContent.summary",
        }
    }


def dump(path: Path, value: object) -> None:
    review_bundle.write_json_atomic(path, value)


def load_context(
    staging: Path, *, verify_snapshot: bool = True,
) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
    config = review_bundle.load(staging / "review_config.json")
    inputs = review_bundle.load(staging / "review_inputs.json")
    root = (staging / config["project_root"]).resolve()
    schematic = review_bundle.resolve_in_root(root, config["schematic_path"], "schematic")
    handoff_path = review_bundle.resolve_in_root(root, config["handoff_path"], "handoff")
    handoff = review_bundle.load(handoff_path)
    expected = handoff.get("project", {}).get("schematic_sha256")
    if verify_snapshot:
        # A handoff stays current through a presentation-only edit: the semantic handoff's
        # projection (a generation handoff's, through the one it publishes) proves the circuit.
        basis, reason = (review_bundle.handoff_snapshot_basis(root, schematic, handoff_path, handoff)
                         if expected else (None, "handoff binds no schematic_sha256"))
        if basis is None:
            raise ValueError(f"immutable snapshot hash mismatch: expected={expected!r} "
                             f"actual={schematic_snapshot_sha256(schematic)!r}: {reason}")
    if handoff.get("schema_version") == "sch_semantic_analysis_handoff.v1":
        if config.get("handoff_id") != handoff.get("analysis_id"):
            raise ValueError("analysis_id does not match semantic handoff")
    elif config.get("generation_id") != handoff.get("generation_id"):
        raise ValueError("generation_id does not match handoff")
    return root, schematic, handoff, inputs


def _preflight_input_packet(
    snapshot_sha256: str,
    scope: dict[str, Any],
    inputs: dict[str, Any],
    deterministic_findings: list[str],
    *,
    source_registry: dict[str, dict[str, Any]] | None = None,
    artifact_inventory: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a bounded, reference-only input for a suspicious preflight scope."""
    provider_artifacts = []
    for item in inputs.get("provider_results", []):
        if not isinstance(item, dict):
            continue
        artifact_ref = item.get("artifact_ref")
        artifact_digest = item.get("artifact_hash")
        if isinstance(artifact_ref, str) and isinstance(artifact_digest, str):
            provider_artifacts.append({
                "provider": str(item.get("provider") or "unknown"),
                "artifact_ref": artifact_ref,
                "artifact_sha256": artifact_digest,
                "snapshot_sha256": item.get("snapshot_sha256"),
            })
    deterministic_checks = []
    for item in inputs.get("check_results", []):
        if not isinstance(item, dict) or not isinstance(item.get("check_id"), str):
            continue
        finding_codes = sorted({
            str(code) for code in item.get("findings", [])
            if isinstance(code, str) and code
        })
        deterministic_checks.append({
            "check_id": item["check_id"],
            "status": str(item.get("status") or "unknown"),
            "finding_codes": finding_codes,
        })
    return {
        "schema_version": PREFLIGHT_INPUT_PACKET_SCHEMA,
        "packet_id": str(scope["scope_id"]),
        "snapshot_sha256": snapshot_sha256,
        "scope_id": str(scope["scope_id"]),
        "scope_kind": str(scope["scope_kind"]),
        "trigger": str(scope["trigger"]),
        "trigger_codes": list(scope.get("trigger_codes", [])),
        "deterministic_findings": deterministic_findings,
        "deterministic_checks": deterministic_checks,
        "provider_artifacts": provider_artifacts,
        "source_registry": source_registry or {},
        "artifact_inventory": artifact_inventory or [],
        "snapshot_freshness": {
            "status": "passed",
            "message": "snapshot freshness already passed",
            "snapshot_sha256": snapshot_sha256,
            "checked_by": "review_runner",
        },
        "execution_contract": {
            "worker_kind": "preflight_low_reasoning",
            "provider": WORKER_POLICY["preflight_low_reasoning"]["provider"],
            "reasoning_effort": WORKER_POLICY["preflight_low_reasoning"]["reasoning_effort"],
            "max_result_bytes": PREFLIGHT_RESULT_MAX_BYTES,
            "result_schema": PREFLIGHT_RESULT_SCHEMA,
        },
    }


def build_preflight_plan(staging: Path, schematic: Path, inputs: dict[str, Any],
                         handoff: dict[str, Any] | None = None) -> Path:
    """Persist the deterministic-first, on-demand worker plan for this frozen snapshot."""
    findings: set[str] = set()
    for result in inputs.get("check_results", []):
        if not isinstance(result, dict):
            continue
        for finding in result.get("findings", []):
            if isinstance(finding, str):
                findings.add(finding)
    for item in inputs.get("review_items", []):
        if isinstance(item, dict):
            findings.add(str(item.get("rule_id") or item.get("message") or ""))
    statuses = {
        item.get("check_id"): item.get("status")
        for item in inputs.get("check_results", []) if isinstance(item, dict)
    }
    if statuses.get("gui.state_not_conflicting") != "pass":
        findings.add("gui_state_conflict")
    if statuses.get("schematic.presentation_hard_constraints") != "pass":
        findings.add("presentation_provider_conflict")
    scopes: list[dict[str, Any]] = []
    blocked_scopes: list[dict[str, Any]] = []
    semantic_ready = all(
        statuses.get(check_id) == "pass" for check_id in FINAL_SEMANTIC_PREREQUISITE_CHECK_IDS
    )
    if semantic_ready and "semantic.design_intent" in set(inputs.get("required_checks", [])):
        scopes.append({
            "scope_id": "semantic.design_intent", "scope_kind": "semantic_review",
            "required": True, "trigger": "required_semantic_judgment", "trigger_codes": [],
            "worker_kind": "semantic", "reasoning_effort": "high",
        })
    elif "semantic.design_intent" in set(inputs.get("required_checks", [])):
        blocked_scopes.append({
            "scope_id": "semantic.design_intent", "scope_kind": "semantic_review",
            "reason": "deterministic core checks are not closed",
        })
    for scope_kind, trigger_codes in PREFLIGHT_SCOPE_TRIGGERS.items():
        matched = sorted(code for code in findings if code in trigger_codes)
        if matched:
            scopes.append({
                "scope_id": f"preflight.{scope_kind}", "scope_kind": scope_kind,
                "required": True, "trigger": "deterministic_suspicion", "trigger_codes": matched,
                "worker_kind": "preflight_low_reasoning", "reasoning_effort": "low",
            })
    snapshot_sha256 = schematic_snapshot_sha256(schematic)
    root = staging
    handoff_path: Path | None = None
    try:
        config = review_bundle.load(staging / "review_config.json")
        root = (staging / config["project_root"]).resolve()
        handoff_path = review_bundle.resolve_in_root(root, config["handoff_path"], "handoff")
    except (OSError, KeyError, ValueError, json.JSONDecodeError):
        pass
    source_registry = build_source_registry(
        handoff or {}, root=root, handoff_path=handoff_path,
    )
    artifact_inventory = []
    for item in inputs.get("provider_results", []):
        if not isinstance(item, dict):
            continue
        ref = item.get("artifact_ref")
        path = _resolve_artifact_path(ref, root=staging, base=staging)
        if path:
            artifact_inventory.append(_compact_artifact(
                path, kind=str(item.get("provider") or "provider_result"),
                declared_sha256=item.get("artifact_hash"), root=staging,
            ))
    plan = {
        "schema_version": "preflight_plan.v1",
        "snapshot_sha256": snapshot_sha256,
        "policy": "deterministic_first_on_demand",
        "required_scopes": scopes,
        "blocked_scopes": blocked_scopes,
        "deterministic_findings": sorted(code for code in findings if code),
        "deterministic_worker": WORKER_POLICY["deterministic"],
        "source_registry": source_registry,
    }
    packet_dir = staging / "preflight_packets"
    for scope in plan["required_scopes"]:
        # The semantic scope has a richer, frozen packet emitted after core collection. Other
        # scopes use this compact reference-only packet, so an on-demand worker has a concrete
        # hash-bound input without receiving a copy of the complete schematic graph.
        if scope["scope_kind"] == "semantic_review":
            continue
        packet_path = packet_dir / f"{scope['scope_kind']}.json"
        dump(packet_path, _preflight_input_packet(
            snapshot_sha256, scope, inputs, plan["deterministic_findings"],
            source_registry=source_registry, artifact_inventory=artifact_inventory,
        ))
        scope["packet_path"] = str(packet_path.relative_to(staging))
        scope["packet_sha256"] = artifact_hash(packet_path)
    path = staging / "preflight_plan.json"
    dump(path, plan)
    inputs["preflight_plan_path"] = str(path.relative_to(staging))
    inputs["preflight_plan_hash"] = artifact_hash(path)
    return path


def save_envelope(path: Path, provider: str, provider_mode: str, tool: str,
                  request: dict[str, Any], input_schema: dict[str, Any], raw_result: object,
                  version: str, snapshot: Path, before_hash: str,
                  started_at: str, error: str | None = None) -> None:
    after_hash = schematic_snapshot_sha256(snapshot)
    dump(path, {
        "schema_version": "review_provider_call.v1",
        "provider": provider,
        "provider_mode": provider_mode,
        "provider_version": version,
        "tool": tool,
        "input": request,
        "input_schema": input_schema,
        "started_at": started_at,
        "ended_at": utc_now(),
        "snapshot_path": str(snapshot),
        "snapshot_sha256_before": before_hash,
        "snapshot_sha256_after": after_hash,
        "snapshot_unchanged": before_hash == after_hash,
        "error": error,
        "raw_result": raw_result,
    })
    if before_hash != after_hash:
        raise RuntimeError(f"provider mutated immutable snapshot: {provider}.{tool}")


def static_review_item(finding: dict[str, Any], evidence_ref: str) -> dict[str, Any]:
    raw = json.dumps(finding, ensure_ascii=False, sort_keys=True).encode()
    digest = hashlib.sha256(raw).hexdigest()[:12]
    refs = finding.get("object_refs", [])
    positions = finding.get("positions") or ([finding["position"]] if finding.get("position") else [])
    code = str(finding.get("code", "static_violation"))
    label = f" {finding.get('text')}" if finding.get("text") else ""
    blocking = finding.get("blocking", True)
    return {
        "review_id": f"sch.static.{code}.{digest}",
        "source": "custom_rule",
        "level": finding.get("level") or ("must" if blocking else "should"),
        "severity": 1.0 if blocking else 0.5,
        "score_delta": 0,
        "object_scope": refs[0].get("kind", "schematic") if refs else "schematic",
        "objects": refs,
        "category": finding.get("category") or (
            "footprint" if code in FOOTPRINT_PAD_ROLE_CODES else "connectivity"),
        "message": f"{code}{label}",
        "reason": finding.get("reason") or "Deterministic schematic check failed.",
        "evidence": {"locations": positions, "mcp_refs": refs, "raw_refs": [evidence_ref],
                     "render_refs": [], "source_refs": [], "confidence": 1.0},
        "blocking_level": "blocks_sch2pcb" if blocking else "non_blocking",
        "waiver_allowed": False,
        "suggested_fix_kind": "manual_review",
        "suggested_action": finding.get("suggested_action") or
                            "Inspect the exact objects and rerun affected checks before editing.",
    }


def design_rule_review_item(item: dict[str, Any], section: str, erc: list[dict[str, Any]],
                            evidence_ref: str) -> dict[str, Any]:
    """A violated design rule.  An ERC violation on one of its pins is named beside it, but each
    is closed on its own: a waived ERC violation does not except the rule."""
    blocking = section == "violations"
    pins = item.get("pins", {})
    on_pins = sorted({str(row["erc_code"]) for row in erc for ref in row["object_refs"]
                      if ref["kind"] == "pin" and "{reference}.{pin_number}".format(**ref["locator"]) in pins})
    reason = item["says"]
    if on_pins:
        reason += f" ERC reports the same pins: {', '.join(on_pins)}."
    if section == "excepted":
        reason += f" Excepted by the user: {item['statement']}"
    return {
        "review_id": f"sch.{item['item_id']}", "source": "design_rule",
        "level": "must" if item["strength"] == "must" else "should",
        "severity": 1.0 if blocking else 0.5, "score_delta": 0,
        "object_scope": "component" if item["component"] else "schematic",
        "objects": [{"reference": item["reference"], "pins": pins}] if item["component"] else [],
        "category": "design_rule",
        "message": f"{item['file']}/{item['rule']} {item['reference']}".strip(), "reason": reason,
        "evidence": {"locations": [], "mcp_refs": [], "raw_refs": [evidence_ref], "render_refs": [],
                     "source_refs": [], "confidence": 1.0},
        "blocking_level": "blocks_sch2pcb" if blocking else "non_blocking",
        "waiver_allowed": False, "suggested_fix_kind": "manual_review",
        "suggested_action": "Fix the drawing, or record the user's exception as "
                            "references/design-rules.md says." if blocking else "Consider it; it does not block.",
    }


def design_rule_confirmation(question: dict[str, Any], evidence_ref: str) -> dict[str, Any]:
    """A designer mode nobody answered, on which a ``must`` rule that does not hold depends."""
    references = [part["reference"] for part in question["components"].values()]
    return {
        "confirmation_id": f"conf.{question['item_id']}", "type": "unsatisfied_requirement",
        "status": "open", "blocking_level": "blocks_sch2pcb", "risk_level": "high",
        "source_module": "design_rules", "objects": references,
        "summary": f"{', '.join(references)}: {question['question']} If yes: "
                   + " ".join(dict.fromkeys(row["says"] for row in question["if_yes"])),
        "evidence": {"raw_refs": [evidence_ref]}, "options": [], "recommended_option_id": None,
        "default_if_unanswered": "defer", "decision": None,
    }


def presentation_review_item(finding: dict[str, Any], evidence_ref: str) -> dict[str, Any]:
    raw = json.dumps(finding, ensure_ascii=False, sort_keys=True).encode()
    digest = hashlib.sha256(raw).hexdigest()[:12]
    refs = finding.get("object_refs", [])
    code = str(finding.get("code", "presentation_violation"))
    blocking = bool(finding.get("blocking", False))
    return {
        "review_id": f"sch.presentation.{code}.{digest}",
        "source": "custom_rule",
        "level": "must" if blocking else "prefer",
        "severity": 1.0 if blocking else 0.25,
        "score_delta": 0,
        "object_scope": refs[0].get("kind", "schematic") if refs else "schematic",
        "objects": refs,
        "category": "presentation",
        "message": code,
        "reason": "Deterministic presentation lint finding; consult confidence and limitations.",
        "evidence": {"locations": [], "mcp_refs": refs, "raw_refs": [evidence_ref],
                     "render_refs": [], "source_refs": [],
                     "confidence": 1.0 if finding.get("confidence") == "high" else 0.7},
        "blocking_level": "blocks_sch2pcb" if blocking else "non_blocking",
        "waiver_allowed": False,
        "suggested_fix_kind": "presentation_recompile",
        "suggested_action": "Adjust bounded presentation constraints, recompile, and rerun topology and presentation checks.",
    }


def check_result(check_id: str, status: str, provider: str, mode: str, version: str,
                 evidence_level: str, ref: str, digest: str, findings: list[Any] | None = None,
                 assumptions: list[str] | None = None) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": status,
        "scope": [],
        "provider": provider,
        "provider_mode": mode,
        "provider_version": version,
        "rule_version": "hierarchy-v1",
        "evidence_level": evidence_level,
        "artifact_hash": digest,
        "config_hash": "",
        "coverage_claims": [check_id] if mode == "qualified" else [],
        "findings": findings or [],
        "evidence_refs": [ref],
        "assumptions": assumptions or [],
    }


def semantic_review_item(
    finding: dict[str, Any], evidence_ref: str,
    source_registry: dict[str, Any] | None = None,
    object_registry: dict[str, Any] | None = None,
    review_prefix: str = "sch.semantic",
) -> dict[str, Any]:
    """Normalize a bounded isolated-agent finding into the normal review-item shape."""
    raw = json.dumps(finding, ensure_ascii=False, sort_keys=True).encode()
    digest = hashlib.sha256(raw).hexdigest()[:12]
    evidence = finding.get("evidence") if isinstance(finding.get("evidence"), dict) else {}
    source_ids = finding.get("source_ids", []) if isinstance(finding.get("source_ids"), list) else []
    source_refs = []
    if source_registry:
        source_refs = [source_registry[source_id] for source_id in source_ids
                       if source_id in source_registry]
    if not source_refs:
        source_refs = list(evidence.get("source_refs", [])) or list(source_ids)
    object_ids = finding.get("object_ids", []) if isinstance(finding.get("object_ids"), list) else []
    mcp_refs: list[Any] = []
    if object_registry:
        for object_id in object_ids:
            metadata = object_registry.get(object_id)
            if isinstance(metadata, dict) and metadata.get("mcp_ref"):
                mcp_refs.append(metadata["mcp_ref"])
            elif isinstance(metadata, str):
                mcp_refs.append(metadata)
    if not mcp_refs:
        mcp_refs = list(evidence.get("mcp_refs", []))
    evidence_ids = finding.get("evidence_ids", []) if isinstance(finding.get("evidence_ids"), list) else []
    level = finding.get("level", "should")
    schematic_must = (
        finding.get("rule_id") in SCHEMATIC_MUST_RULES
        and finding.get("status") == "fail"
        and finding.get("schematic_closable") is True
        and finding.get("source_evidence_confidence") == "high"
        and bool(source_refs)
    )
    if schematic_must:
        level = "must"
    blocking = level == "must" and finding.get("status") == "fail"
    return {
        "review_id": f"{review_prefix}.{finding.get('rule_id', 'finding')}.{digest}",
        "source": finding.get("source", "ai_semantic"), "level": level,
        "severity": float(finding.get("severity", 0.7)), "score_delta": 0,
        "object_scope": finding.get("object_scope", "schematic"),
        "objects": finding.get("objects", mcp_refs),
        "category": finding.get("category", "datasheet"),
        "message": finding.get("message", finding.get("rule_id", "semantic finding")),
        "reason": finding.get(
            "reason",
            "High-confidence source-backed schematic constraint failed."
            if schematic_must else "Isolated semantic review finding.",
        ),
        "evidence": {
            "locations": evidence.get("locations", []), "mcp_refs": mcp_refs,
            "raw_refs": [evidence_ref, *evidence.get("raw_refs", [])],
            "render_refs": evidence.get("render_refs", []), "source_refs": source_refs,
            "evidence_ids": evidence_ids,
            "confidence": float(evidence.get("confidence", 0.0)),
        },
        "blocking_level": "blocks_sch2pcb" if blocking else "non_blocking",
        "waiver_allowed": False, "suggested_fix_kind": "manual_review",
        "suggested_action": finding.get("suggested_action", "Inspect evidence and revise the schematic manually."),
    }


def _drop_empty(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _drop_empty(item) for key, item in value.items()
                if item not in (None, "", [], {})}
    if isinstance(value, list):
        return [_drop_empty(item) for item in value]
    return value


def _confirmation_decisions(schematic: Path) -> dict[str, Any]:
    """Active decisions with superseded items redirected, for the semantic reviewer."""
    try:
        queue = load_confirmation_queue(confirmation_queue_path(schematic.resolve()))
        if queue is None:
            return {"status": "absent"}
        return {"status": "present", **_drop_empty(confirmation_decision_view(queue))}
    except ValueError as exc:
        return {"status": "invalid", "error": str(exc)}


def _packet_source_registry(registry: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Source rows without derivable or empty optional fields (cache keys, nulls)."""
    compact: dict[str, dict[str, Any]] = {}
    for source_id, metadata in registry.items():
        row = {key: metadata.get(key) for key in ("sha256", "local_path", "kind", "components")}
        row.update({key: metadata[key] for key in PACKET_SOURCE_FIELDS[4:]
                    if metadata.get(key) not in (None, "", [])})
        if row.get("cache_status") == "hit":
            # A verified cache hit is the expected state; only deviations are worth tokens.
            del row["cache_status"]
        compact[source_id] = row
    return compact


def _inventory_entry(key: str, path: Path | None, artifact: dict[str, Any],
                     root: Path) -> dict[str, Any]:
    """One artifact row (``art.<kind>`` key, path, hash, item count), never the payload."""
    entry: dict[str, Any] = {"key": key}
    if path is None:
        entry.update({"path": artifact.get("path"), "sha256": artifact.get("sha256"),
                      "status": "missing"})
        return entry
    compact = _compact_artifact(path, kind=str(artifact.get("kind") or "artifact"),
                                declared_sha256=artifact.get("sha256"), root=root)
    entry.update({"path": compact["path"], "sha256": compact["sha256"]})
    if "items" in compact["counts"]:
        entry["items"] = compact["counts"]["items"]
    if compact["status"] != "unknown":
        entry["status"] = compact["status"]
    return entry


EVIDENCE_REUSE_RULES = [
    "Facts without an open reason were verified by generation against the cited pages; the "
    "runner re-checked their artifact and source hashes. Never reopen their PDFs.",
    "Cite a reused fact as evidence {evidence_id: 'ev.fact.<fact_id>', ref: <artifact path>, "
    "locator: 'fact:<fact_id>'} plus its source_ids on the partition scope; never emit a pass "
    "finding that only restates it.",
    "Spend tool calls on open_items, the partition's confirmation dependencies, and judgments "
    "no fact covers (protocol roles, strap defaults, requirement trace gaps).",
    "Slice only a partition's objects/nets; read only the pages an open item needs.",
]


# Where the worker's rule excerpts come from: each marked block of these documents, so the
# packet quotes the skill instead of keeping a second copy of its rules.
WORKER_RULE_SOURCES = (
    SCRIPT_DIR.parent / "SKILL.md",
    SCRIPT_DIR.parents[1] / "sch-semantic-analysis" / "references" / "artifact-contract.md",
)
WORKER_RULE_BEGIN = "<!-- semantic-worker-rules -->"
WORKER_RULE_END = "<!-- /semantic-worker-rules -->"
PREFLIGHT_RESULT_SCHEMA_PATH = SCRIPT_DIR.parent / "references" / "schemas" / "preflight_result.v1.schema.json"
# Datasheet pin facts a semantic partition judges: supply, ground, control and strap pins, and any
# pin the datasheet says needs an external part.
DATASHEET_PIN_FIELDS = ("number", "name", "function", "type", "power_role", "required_external",
                        "voltage_operating_min", "voltage_operating_max",
                        "has_internal_pullup", "has_internal_pulldown")
DATASHEET_PIN_FUNCTIONS = {"VIN", "VOUT", "EN", "PG", "FB", "GND", "CLK", "RESET"}
DATASHEET_MAX_PINS = 64


def worker_rule_excerpts() -> list[dict[str, str]]:
    """Every marked rule block of :data:`WORKER_RULE_SOURCES`; a source with none fails."""
    excerpts: list[dict[str, str]] = []
    for path in WORKER_RULE_SOURCES:
        text = path.read_text(encoding="utf-8")
        blocks = [block.split(WORKER_RULE_END, 1)[0].strip()
                  for block in text.split(WORKER_RULE_BEGIN)[1:]]
        if not blocks or any(not block for block in blocks):
            raise ValueError(f"{path.name} has no {WORKER_RULE_BEGIN} block for the semantic worker")
        excerpts.extend({"source": path.relative_to(SCRIPT_DIR.parents[1]).as_posix(), "text": block}
                        for block in blocks)
    return excerpts


def _schema_shape(schema: dict[str, Any], depth: int) -> Any:
    """The type, enum and required fields of a JSON schema node, nested ``depth`` levels."""
    if "enum" in schema or "const" in schema:
        return {"enum": schema.get("enum", [schema.get("const")])}
    shape: dict[str, Any] = {"type": schema.get("type")}
    if schema.get("type") == "array" and isinstance(schema.get("items"), dict) and depth:
        shape["items"] = _schema_shape(schema["items"], depth - 1)
    elif isinstance(schema.get("properties"), dict) and depth:
        shape["required"] = schema.get("required", [])
        shape["fields"] = {name: _schema_shape(value, depth - 1)
                           for name, value in schema["properties"].items()}
    return shape


def result_schema_summary() -> dict[str, Any]:
    """Fields, types, enums and required keys of ``preflight_result.v1``, three levels deep."""
    schema = json.loads(PREFLIGHT_RESULT_SCHEMA_PATH.read_text(encoding="utf-8"))
    return {"schema_version": PREFLIGHT_RESULT_SCHEMA, **_schema_shape(schema, 3)}


def preference_results(project_root: Path, components: list[dict[str, Any]]) -> dict[str, Any]:
    """Component preference entries that bear on the schematic's parts.

    Every project entry, and each global entry one of whose parts names a placed MPN, with the
    references that use it.  Nothing is seeded or written; a missing table lists nothing.
    """
    tables: dict[str, Any] = {}
    project, project_sha = load_project_component_preferences(project_root)
    tables["project"] = {"snapshot_sha256": project_sha, "table": project}
    global_table, global_sha, warnings = load_global_component_preferences()
    tables["global"] = {"snapshot_sha256": global_sha, "table": global_table}
    entries = []
    for tier, item in tables.items():
        for entry in (item.pop("table") or {}).get("entries", []):
            mpns = [part.get("mpn") for part in entry.get("parts", []) if part.get("mpn")]
            used_by = sorted(row["reference"] for row in components
                             if row["exact_mpn"] and any(same_mpn(row["exact_mpn"], mpn)
                                                         for mpn in mpns))
            if tier == "project" or used_by:
                entries.append({"tier": tier, "entry": entry, "used_by": used_by})
    return {"tables": tables, "entries": entries, "warnings": warnings}


def datasheet_fact_slices(components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per exact MPN on the schematic, the extraction's supply, control and strap pin facts.

    A part with no extraction is listed with ``extraction: null`` so the worker knows the facts
    are missing rather than silent.
    """
    slices = []
    for mpn in sorted({row["exact_mpn"] for row in components if row["exact_mpn"]}):
        references = sorted(row["reference"] for row in components if row["exact_mpn"] == mpn)
        path = find_extraction(mpn)
        if path is None:
            slices.append({"mpn": mpn, "references": references, "extraction": None})
            continue
        extraction = json.loads(path.read_text(encoding="utf-8"))
        pins = [{field: pin[field] for field in DATASHEET_PIN_FIELDS if pin.get(field) is not None}
                for pin in extraction.get("pins") or [] if isinstance(pin, dict)
                and (pin.get("type") in {"power", "ground"} or pin.get("required_external")
                     or pin.get("function") in DATASHEET_PIN_FUNCTIONS)]
        slices.append({
            "mpn": mpn, "references": references,
            "extraction": {"path": str(path), "sha256": artifact_hash(path)},
            "category": extraction.get("category"),
            "recommended_operating_conditions": extraction.get("recommended_operating_conditions"),
            "pins": pins[:DATASHEET_MAX_PINS], "pins_truncated": len(pins) > DATASHEET_MAX_PINS,
        })
    return slices


def build_semantic_agent_packet(staging: Path, schematic: Path, handoff: dict[str, Any],
                                core_artifact: Path, evidence: dict[str, Any], *,
                                max_tool_calls: int | None = None,
                                max_total_tokens: int | None = None) -> Path:
    """Write the only input an isolated semantic agent is allowed to consume.

    It intentionally gives stable artifact references, an index of already-verified generation
    facts and per-partition object/net slices rather than placing the complete graph/netlist or
    whole artifact payloads in the worker's context.
    """
    packet = staging / "semantic_agent_packet.json"
    root = staging
    handoff_path: Path | None = None
    try:
        config = review_bundle.load(staging / "review_config.json")
        root = (staging / config["project_root"]).resolve()
        handoff_path = review_bundle.resolve_in_root(root, config["handoff_path"], "handoff")
    except (OSError, KeyError, ValueError, json.JSONDecodeError):
        pass
    source_registry = build_source_registry(handoff, root=root, handoff_path=handoff_path)

    def resolve(path_value: object) -> Path | None:
        return _resolve_artifact_path(
            path_value, root=root, base=handoff_path.parent if handoff_path else None,
        )

    artifact_inventory: list[dict[str, Any]] = []
    for artifact in handoff.get("artifacts", []):
        if isinstance(artifact, dict):
            kind = str(artifact.get("kind") or "artifact")
            artifact_inventory.append(_inventory_entry(
                f"art.{kind}", resolve(artifact.get("path")), artifact, root,
            ))
    if handoff.get("schema_version") == "sch_semantic_analysis_handoff.v1" and handoff_path:
        semantic = {
            "analysis_id": handoff.get("analysis_id"),
            "state": handoff.get("state"),
            "handoff_path": str(handoff_path.relative_to(root)),
            "handoff_sha256": artifact_hash(handoff_path),
            "schematic_sha256": handoff.get("project", {}).get("schematic_sha256"),
            "schematic_projection_sha256": handoff.get("project", {}).get(
                "schematic_projection_sha256"),
            "confirmation_state_sha256": handoff.get("confirmation_state_sha256"),
            "confirmation_partition_dependencies": handoff.get(
                "confirmation_partition_dependencies"
            ),
        }
    else:
        semantic = _compact_semantic_binding(handoff.get("semantic_analysis"), artifacts=[])
        semantic.pop("artifacts", None)
    dependencies = semantic.pop("confirmation_partition_dependencies", None)
    facts, partition_scopes = generation_facts.build_index(
        handoff, root=root, handoff_path=handoff_path, source_registry=source_registry,
        resolve_artifact=resolve, partitions=SEMANTIC_CONFIRMATION_PARTITIONS,
    )
    # Artifacts the facts index already identifies are not repeated in the inventory.
    artifact_inventory = [entry for entry in artifact_inventory
                          if entry["key"] not in facts["artifacts"]]
    budget = semantic_worker_budget(
        facts["counts"]["open"], max_tool_calls=max_tool_calls,
        max_total_tokens=max_total_tokens,
    )
    components = schematic_components(schematic)
    snapshot_sha256 = schematic_snapshot_sha256(schematic)
    dump(packet, {
        "schema_version": "sch_semantic_agent_packet.v1",
        "snapshot_sha256": snapshot_sha256,
        "snapshot_freshness": {
            "status": "passed",
            "message": "snapshot freshness already passed",
            "snapshot_sha256": snapshot_sha256,
            "checked_by": "review_runner",
        },
        "handoff_id": handoff.get("generation_id") or handoff.get("analysis_id"),
        "semantic_handoff": semantic,
        "source_registry": _packet_source_registry(source_registry),
        "evidence_registry": _evidence_registry(core_artifact, staging=staging),
        "artifact_inventory": artifact_inventory,
        "verified_generation_facts": facts,
        "partition_scopes": partition_scopes,
        "core_evidence": {"artifact_ref": str(core_artifact.relative_to(staging)),
                          "sha256": artifact_hash(core_artifact),
                          "summary": review_evidence_summary(evidence)},
        # Rules already judged on this snapshot: a passed one needs no second look, and each open
        # item needs one finding whose rule_id is the item_id.
        "design_rules": {section: evidence["design_rules"][section] for section in
                         ("coverage", "passed", "excepted", "recommendations", "open_items")},
        "review_scope": ["requirements", "datasheet_profile", "protocol_role", "power_decoupling",
                         "reset_boot", "parameter_completeness"],
        "required_semantic_partitions": list(SEMANTIC_CONFIRMATION_PARTITIONS),
        "confirmation_state_sha256": semantic.get("confirmation_state_sha256"),
        "confirmation_partition_dependencies": dependencies,
        "confirmation_decisions": _confirmation_decisions(schematic),
        # The material a worker would otherwise go and look up: what to return, the rules it
        # judges by, the user's part preferences and the datasheet facts its partitions need.
        "worker_materials": {
            "result_schema": result_schema_summary(),
            "rules": worker_rule_excerpts(),
            "component_preferences": preference_results(root, components),
            "datasheet_facts": datasheet_fact_slices(components),
        },
        "execution_contract": {
            "fork_mode": "none",
            "worker_kind": "semantic",
            "provider": WORKER_POLICY["semantic"]["provider"],
            "reasoning_effort": WORKER_POLICY["semantic"]["reasoning_effort"],
            "snapshot_freshness": "already_passed",
            "started_at": utc_now(),
            "result_schema": PREFLIGHT_RESULT_SCHEMA,
            "max_result_bytes": SEMANTIC_RESULT_MAX_BYTES,
            "receipt_schema": "worker_receipt.v1",
            "max_receipt_bytes": SEMANTIC_RECEIPT_MAX_BYTES,
            "run_record_name": "semantic_agent_run.json",
            "scope_kind": "semantic_review",
            "evidence_reuse": {
                "policy": "verify_deltas_and_open_items_only",
                "index": "verified_generation_facts",
                "partition_slices": "partition_scopes",
                "rules": EVIDENCE_REUSE_RULES,
            },
            "budget": budget,
        },
        "prohibited_assumptions": [
            "Do not promote chip-specific must rules without a hash-bound datasheet, reference design, organization profile, or user confirmation.",
            "Do not apply a superseded confirmation; use its effective_confirmation_id. Do not treat a table listed under unverified_transcriptions as user-confirmed data; check it against the cited source.",
            "Do not modify the schematic or request the complete raw schematic/graph unless a scoped evidence gap is recorded.",
        ],
    })
    return packet


def validate_semantic_agent_result(staging: Path, schematic: Path, result_path: str) -> tuple[
    Path, dict[str, Any], list[dict[str, Any]], set[str]
]:
    """Validate a semantic preflight result and return its normalized packet."""
    packet = staging / "semantic_agent_packet.json"
    result_file = Path(result_path).expanduser().resolve()
    packet_value = review_bundle.load(packet)
    execution = packet_value.get("execution_contract", {})
    max_bytes = execution.get("max_result_bytes", SEMANTIC_RESULT_MAX_BYTES)
    if result_file.stat().st_size > max_bytes:
        raise ValueError(
            f"semantic agent result exceeds max_result_bytes: "
            f"{result_file.stat().st_size} > {max_bytes}"
        )
    raw_result = review_bundle.load(result_file)
    packet_sha = artifact_hash(packet)
    snapshot_sha = schematic_snapshot_sha256(schematic)
    result = preflight_result.normalize_result(raw_result)
    errors = preflight_result.validate_result(
        result, packet_sha256=packet_sha, snapshot_sha256=snapshot_sha,
        max_bytes=max_bytes,
    )
    if errors:
        raise ValueError("; ".join(errors))
    if result.get("scope_kind") != "semantic_review":
        raise ValueError("semantic result scope_kind must be semantic_review")
    findings = result.get("findings", [])
    scopes = result.get("scopes", [])
    # The open rules are must rules: one passes only on evidence, and one that fails blocks.
    open_rules = {item["item_id"] for item in packet_value["design_rules"]["open_items"]}
    answers = [item for item in findings if item.get("rule_id") in open_rules]
    lowered = sorted(item["rule_id"] for item in answers
                     if item.get("status") == "fail" and item.get("level") != "must")
    if lowered:
        raise ValueError("a failed open design rule keeps level must: " + ", ".join(lowered))
    unsettled = sorted(open_rules - {item["rule_id"] for item in answers
                                     if item.get("status") == "pass" and item.get("evidence_ids")})
    if unsettled and result.get("assessment") == "pass":
        raise ValueError("semantic result cannot pass while an open design rule lacks a pass finding "
                         "with evidence_ids and rule_id equal to its item_id: " + ", ".join(unsettled))
    partition_by_id = {
        item.get("scope_id"): item for item in scopes
        if isinstance(item, dict) and item.get("scope_id") in SEMANTIC_CONFIRMATION_PARTITIONS
    }
    missing_partitions = sorted(set(SEMANTIC_CONFIRMATION_PARTITIONS) - set(partition_by_id))
    if missing_partitions:
        raise ValueError(
            "semantic result scopes must cover required partitions; "
            f"missing={missing_partitions}"
        )
    partition_statuses = set()
    packet_dependencies = packet_value.get("confirmation_partition_dependencies")
    if packet_dependencies is not None:
        if (not isinstance(packet_dependencies, dict)
                or not isinstance(packet_dependencies.get("partitions"), dict)):
            raise ValueError("semantic packet confirmation dependencies are invalid")
        missing_dependencies = sorted(
            set(SEMANTIC_CONFIRMATION_PARTITIONS) - set(packet_dependencies["partitions"])
        )
        if missing_dependencies:
            raise ValueError(
                "semantic packet confirmation dependencies are missing partitions: "
                + ", ".join(missing_dependencies)
            )
    for partition_id in SEMANTIC_CONFIRMATION_PARTITIONS:
        partition = partition_by_id[partition_id]
        status = partition.get("status")
        partition_statuses.add(status)
        if packet_dependencies is not None:
            dependencies = partition.get("input_dependencies")
            if not isinstance(dependencies, dict):
                raise ValueError(
                    f"semantic partition {partition_id} lacks input_dependencies"
                )
            ids = dependencies.get("confirmation_ids", [])
            hashes = dependencies.get("input_hashes", {})
            if (not isinstance(ids, list) or any(not isinstance(item, str) for item in ids)
                    or not isinstance(hashes, dict)
                    or any(item not in hashes for item in ids)):
                raise ValueError(
                    f"semantic partition {partition_id} has invalid confirmation dependencies"
                )
            expected_partition = (
                packet_dependencies.get("partitions", {}).get(partition_id)
                if isinstance(packet_dependencies, dict) else None
            )
            if isinstance(expected_partition, dict):
                expected_ids = expected_partition.get("confirmation_ids", [])
                expected_hashes = expected_partition.get("input_hashes", {})
                if ids != expected_ids or hashes != expected_hashes:
                    raise ValueError(
                        f"semantic partition {partition_id} confirmation dependencies do not match packet"
                    )
    status = result.get("assessment")
    if status == "pass" and partition_statuses != {"pass"}:
        raise ValueError("semantic result cannot pass while a required partition is unresolved")
    return result_file, result, findings, partition_statuses


def build_semantic_agent_receipt(
    staging: Path,
    schematic: Path,
    result_path: str,
    *,
    wall_time_ms: int | None = None,
    tool_call_count: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cached_tokens: int | None = None,
    total_tokens: int | None = None,
    counts_unavailable: str | None = None,
) -> dict[str, Any]:
    """Persist semantic worker telemetry and return only the five-field receipt."""
    result_file, result, findings, _ = validate_semantic_agent_result(
        staging, schematic, result_path
    )
    packet = review_bundle.load(staging / "semantic_agent_packet.json")
    execution = packet.get("execution_contract", {})
    for name, value in (
        ("wall_time_ms", wall_time_ms),
        ("tool_call_count", tool_call_count),
        ("input_tokens", input_tokens),
        ("output_tokens", output_tokens),
        ("cached_tokens", cached_tokens),
        ("total_tokens", total_tokens),
    ):
        if value is not None and (not isinstance(value, int) or value < 0):
            raise ValueError(f"{name} must be a non-negative integer when supplied")
    if wall_time_ms is None:
        started_at = dt.datetime.fromisoformat(execution["started_at"])
        wall_time_ms = max(0, int(
            (dt.datetime.now(dt.timezone.utc) - started_at).total_seconds() * 1000
        ))
    receipt = {
        "status": result["worker_status"],
        "packet_path": str(result_file),
        "packet_sha256": artifact_hash(result_file),
        "finding_count": len(findings),
        "blocking_count": (
            sum(item.get("level") == "must" and item.get("status") == "fail" for item in findings)
            + sum(item.get("status") != "pass" for item in result["scopes"]
                  if item.get("scope_id") in SEMANTIC_CONFIRMATION_PARTITIONS)
        ),
    }
    encoded = json.dumps(receipt, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > execution.get("max_receipt_bytes", SEMANTIC_RECEIPT_MAX_BYTES):
        raise ValueError("semantic agent receipt exceeds max_receipt_bytes")
    run_record = {
        "schema_version": "sch_semantic_agent_run.v2",
        **receipt,
        "input_packet_sha256": artifact_hash(staging / "semantic_agent_packet.json"),
        "snapshot_sha256": schematic_snapshot_sha256(schematic),
        "assessment": result["assessment"],
        "metrics": {
            "fork_mode": execution.get("fork_mode"),
            "wall_time_ms": wall_time_ms,
            "artifact_bytes": result_file.stat().st_size,
            "counts_unavailable": counts_unavailable,
            "tool_call_count": tool_call_count,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
            "total_tokens": count_tokens(total_tokens, input_tokens, output_tokens),
        },
        "budget": budget_usage(
            execution.get("budget"), tool_call_count=tool_call_count,
            total_tokens=count_tokens(total_tokens, input_tokens, output_tokens),
        ),
    }
    run_record_path = result_file.parent / execution.get(
        "run_record_name", "semantic_agent_run.json"
    )
    dump(run_record_path, run_record)
    return receipt


def ingest_semantic_agent_result(staging: Path, schematic: Path, inputs: dict[str, Any],
                                 result_path: str | None) -> None:
    """Accept only a packet-bound, evidence-backed result from the isolated semantic agent."""
    if not result_path:
        return
    result_file, result, findings, _ = validate_semantic_agent_result(staging, schematic, result_path)
    destination = staging / "preflight_results" / f"{result['result_id']}.json"
    dump(destination, result)
    ref, digest = str(destination.relative_to(staging)), artifact_hash(destination)
    status = result["assessment"]
    source_registry = {
        source_id: metadata.get("source_ref") or source_id
        for source_id, metadata in result.get("source_registry", {}).items()
        if isinstance(metadata, dict)
    }
    object_registry = {
        object_id: metadata["mcp_ref"]
        for object_id, metadata in result.get("object_registry", {}).items()
        if isinstance(metadata, dict) and isinstance(metadata.get("mcp_ref"), str)
    }
    inputs["check_results"] = [item for item in inputs.get("check_results", [])
                               if item.get("check_id") != "semantic.design_intent"]
    failure_reasons = [
        f"{item.get('code', 'worker_failure')}: {item.get('reason', '')}"
        for item in result.get("failures", []) if isinstance(item, dict)
    ]
    inputs["check_results"].append(check_result(
        "semantic.design_intent", "pass" if status == "pass" else "fail",
        "isolated_semantic_agent", "qualified", PREFLIGHT_RESULT_SCHEMA, "B", ref, digest,
        [item.get("rule_id") for item in findings if isinstance(item, dict)], failure_reasons,
    ))
    inputs["review_items"] = [item for item in inputs.get("review_items", [])
                              if not str(item.get("review_id", "")).startswith("sch.semantic.")
                              and str(item.get("review_id", "")) !=
                              f"sch.preflight.worker_failed.{result['result_id']}"]
    inputs["review_items"].extend(
        semantic_review_item(item, ref, source_registry, object_registry) for item in findings
    )
    if result.get("worker_status") != "complete" or status == "unknown":
        inputs["review_items"].append(_preflight_worker_failure_item(result, ref))
    if status == "needs_user":
        inputs.setdefault("open_confirmations", []).append({
            "confirmation_id": f"conf.semantic.{digest[:12]}", "type": "unsatisfied_requirement",
            "status": "open", "blocking_level": "blocks_sch2pcb", "risk_level": "high",
            "source_module": "isolated_semantic_agent", "objects": [],
            "summary": "Semantic review needs a user decision; see the preflight result artifact.",
            "evidence": {"raw_refs": [ref]}, "options": [], "recommended_option_id": None,
            "default_if_unanswered": "defer", "decision": None,
        })
    inputs.setdefault("provider_versions", {})["isolated_semantic_agent"] = PREFLIGHT_RESULT_SCHEMA
    # A real result supersedes an earlier user decline of the same scope.
    inputs["preflight_declines"] = [item for item in inputs.get("preflight_declines", [])
                                    if item.get("scope_kind") != "semantic_review"]
    inputs.setdefault("preflight_results", [])
    inputs["preflight_results"] = [
        item for item in inputs["preflight_results"]
        if item.get("result_id") != result.get("result_id")
    ]
    inputs["preflight_results"].append({
        "result_id": result["result_id"], "scope_kind": result["scope_kind"],
        "artifact_ref": ref, "artifact_hash": digest,
        "packet_sha256": result["packet_sha256"],
        "snapshot_sha256": schematic_snapshot_sha256(schematic), "worker_status": result["worker_status"],
        "assessment": status,
    })
    inputs["provider_results"] = [item for item in inputs.get("provider_results", [])
                                  if item.get("provider") != "isolated_semantic_agent"]
    inputs["provider_results"].append({
        "provider": "isolated_semantic_agent", "provider_mode": "qualified",
        "artifact_ref": ref, "artifact_hash": digest,
        "snapshot_sha256": schematic_snapshot_sha256(schematic), "result_schema": PREFLIGHT_RESULT_SCHEMA,
    })


def _planned_preflight_scope(staging: Path, scope_kind: str) -> dict[str, Any]:
    """Return one hash-bound plan scope for a delegated preflight result."""
    plan_ref = None
    inputs_path = staging / "review_inputs.json"
    if inputs_path.is_file():
        inputs = review_bundle.load(inputs_path)
        plan_ref = inputs.get("preflight_plan_path")
    plan_path = (staging / str(plan_ref)).resolve() if isinstance(plan_ref, str) else None
    if plan_path is None or not plan_path.is_file() or not review_bundle.under(plan_path, staging):
        raise ValueError("on-demand preflight result has no staged preflight plan")
    plan = review_bundle.load(plan_path)
    candidates = [item for item in plan.get("required_scopes", [])
                  if isinstance(item, dict) and item.get("scope_kind") == scope_kind]
    if len(candidates) != 1:
        raise ValueError(
            f"preflight scope is not uniquely planned: {scope_kind}"
        )
    candidate = candidates[0]
    packet_path = candidate.get("packet_path")
    expected = candidate.get("packet_sha256")
    if not isinstance(packet_path, str) or not isinstance(expected, str):
        raise ValueError("on-demand preflight scope lacks packet_path/packet_sha256 binding")
    packet = (staging / packet_path).resolve()
    if not review_bundle.under(packet, staging) or not packet.is_file():
        raise ValueError("preflight input packet is missing")
    actual = artifact_hash(packet)
    if actual != expected:
        raise ValueError("preflight input packet is stale for its plan binding")
    return candidate


def _generic_preflight_packet_hash(staging: Path, result: dict[str, Any]) -> str:
    """Resolve the packet binding declared by an on-demand preflight plan."""
    candidate = _planned_preflight_scope(staging, str(result.get("scope_kind")))
    expected = candidate["packet_sha256"]
    if result.get("packet_sha256") != expected:
        raise ValueError("on-demand preflight result is stale for its input packet")
    return expected


def create_preflight_failure_result(
    staging: Path,
    schematic: Path,
    scope_kind: str,
    *,
    reason: str,
    failure_code: str = "worker_failed",
    result_id: str | None = None,
) -> Path:
    """Create a packet-bound failed result when an isolated preflight cannot produce output."""
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 480:
        raise ValueError("preflight failure reason must be a non-empty string of at most 480 characters")
    if not isinstance(failure_code, str) or not failure_code.strip() or len(failure_code) > 160:
        raise ValueError("preflight failure_code must be a non-empty string of at most 160 characters")
    candidate = _planned_preflight_scope(staging, scope_kind)
    packet_sha256 = candidate["packet_sha256"]
    snapshot_sha256 = schematic_snapshot_sha256(schematic)
    if result_id is None:
        suffix = hashlib.sha256(f"{scope_kind}\n{failure_code}\n{reason}".encode()).hexdigest()[:12]
        result_id = f"preflight.{scope_kind}.failed-{suffix}"
    if not isinstance(result_id, str) or not result_id.strip() or len(result_id) > 200:
        raise ValueError("preflight result_id must be a non-empty string of at most 200 characters")
    scope_ids = (
        list(SEMANTIC_CONFIRMATION_PARTITIONS)
        if scope_kind == "semantic_review" else [scope_kind]
    )
    result = {
        "schema_version": PREFLIGHT_RESULT_SCHEMA,
        "result_id": result_id,
        "packet_sha256": packet_sha256,
        "snapshot_sha256": snapshot_sha256,
        "scope_kind": scope_kind,
        "worker_status": "failed",
        "assessment": "unknown",
        "source_registry": {},
        "object_registry": {},
        "scopes": [
            {"scope_id": scope_id, "status": "unknown", "source_ids": [],
             "object_ids": [], "evidence_ids": []}
            for scope_id in scope_ids
        ],
        "findings": [],
        "evidence": [],
        "failures": [{"failure_id": f"{result_id}.failure", "code": failure_code,
                       "reason": reason}],
    }
    errors = preflight_result.validate_result(
        result, packet_sha256=packet_sha256, snapshot_sha256=snapshot_sha256,
        max_bytes=SEMANTIC_RESULT_MAX_BYTES if scope_kind == "semantic_review"
        else PREFLIGHT_RESULT_MAX_BYTES,
    )
    if errors:
        raise ValueError("generated preflight failure result is invalid: " + "; ".join(errors))
    destination = staging / "preflight_results" / f"{result_id}.json"
    dump(destination, result)
    return destination


def decline_preflight(staging: Path, scope_kind: str, reason: str) -> dict[str, Any]:
    """Record the user's explicit decision to skip a declinable preflight scope, then finalize.

    The decline is not a worker result: no scope is reported as reviewed. The compiler keeps the
    scope blocking and records it as a residual risk; only ``confirm_sch_review_gate_override``
    can then admit the published review to PCB generation.
    """
    _, schematic, _, inputs = load_context(staging)
    _require_fresh_core_state(staging, schematic, inputs, already_checked=True)
    check_id = review_bundle.DECLINABLE_PREFLIGHT_SCOPES.get(scope_kind)
    if check_id is None:
        raise ValueError(
            f"preflight scope {scope_kind!r} is not user-declinable; only "
            f"{sorted(review_bundle.DECLINABLE_PREFLIGHT_SCOPES)} may be skipped"
        )
    if (not isinstance(reason, str) or not reason.strip()
            or len(reason) > review_bundle.USER_STATEMENT_MAX_CHARS):
        raise ValueError(
            "--reason must carry the user's verbatim instruction "
            f"(1-{review_bundle.USER_STATEMENT_MAX_CHARS} characters)"
        )
    candidate = _planned_preflight_scope(staging, scope_kind)
    existing = [item for item in inputs.get("preflight_results", [])
                if isinstance(item, dict) and item.get("scope_kind") == scope_kind]
    # A decline may stand in for a missing or incomplete result, never for a real verdict.
    concluded = [item.get("result_id") for item in existing if item.get("assessment") != "unknown"]
    if concluded:
        raise ValueError(
            f"{scope_kind} already has a concluded result ({', '.join(map(str, concluded))}); "
            "a decline cannot replace its findings"
        )
    if any(str(item.get("review_id", "")).startswith("sch.semantic.")
           and item.get("blocking_level") in review_bundle.BLOCKING
           for item in inputs.get("review_items", []) if isinstance(item, dict)):
        raise ValueError("semantic review findings already block sch2pcb; a decline cannot hide them")
    replaced = {str(item.get("result_id")) for item in existing}
    replaced_items = {f"sch.preflight.{code}.{result_id}" for result_id in replaced
                      for code in ("worker_failed", "preflight_unknown")}
    inputs["preflight_results"] = [item for item in inputs.get("preflight_results", [])
                                   if item not in existing]
    inputs["review_items"] = [item for item in inputs.get("review_items", [])
                              if item.get("review_id") not in replaced_items]
    inputs["provider_results"] = [item for item in inputs.get("provider_results", [])
                                  if item.get("provider") != "isolated_semantic_agent"]
    snapshot_sha256 = schematic_snapshot_sha256(schematic)
    suffix = hashlib.sha256(
        f"{scope_kind}\n{candidate['packet_sha256']}\n{reason}".encode()
    ).hexdigest()[:12]
    decline_id = f"preflight.{scope_kind}.user-declined-{suffix}"
    destination = staging / "preflight_declines" / f"{decline_id}.json"
    dump(destination, {
        "schema_version": review_bundle.PREFLIGHT_DECLINE_SCHEMA,
        "decline_id": decline_id, "scope_kind": scope_kind, "check_id": check_id,
        "packet_sha256": candidate["packet_sha256"], "snapshot_sha256": snapshot_sha256,
        "authority": {"kind": "explicit_user_instruction"},
        "user_statement": reason, "declined_at": utc_now(),
        "unreviewed_scope_ids": (list(SEMANTIC_CONFIRMATION_PARTITIONS)
                                 if scope_kind == "semantic_review" else [scope_kind]),
    })
    ref, digest = str(destination.relative_to(staging)), artifact_hash(destination)
    inputs["preflight_declines"] = [
        item for item in inputs.get("preflight_declines", [])
        if isinstance(item, dict) and item.get("scope_kind") != scope_kind
    ] + [{"decline_id": decline_id, "scope_kind": scope_kind,
          "artifact_ref": ref, "artifact_hash": digest}]
    inputs["check_results"] = [item for item in inputs.get("check_results", [])
                               if item.get("check_id") != check_id]
    inputs["check_results"].append(check_result(
        check_id, "declined", "user_decision", "qualified",
        review_bundle.PREFLIGHT_DECLINE_SCHEMA, "B", ref, digest, [],
        [f"user_declined: {reason}"],
    ))
    dump(staging / "review_inputs.json", inputs)
    finalized = finalize(staging, _freshness_checked=True)
    return {"stage": "decline-preflight",
            "decline": {"decline_id": decline_id, "path": str(destination), "sha256": digest},
            "gate_result": finalized["gate_result"],
            "snapshot_sha256": finalized["snapshot_sha256"]}


def _preflight_worker_failure_item(result: dict[str, Any], evidence_ref: str) -> dict[str, Any]:
    code = "worker_failed" if result.get("worker_status") != "complete" else "preflight_unknown"
    return {
        "review_id": f"sch.preflight.{code}.{result.get('result_id', 'unknown')}",
        "source": "custom_rule", "level": "must", "severity": 1.0, "score_delta": 0,
        "object_scope": "schematic", "objects": [], "category": "unsupported",
        "message": f"Preflight worker did not provide a complete result: {result.get('result_id', 'unknown')}",
        "reason": "; ".join(item.get("reason", "") for item in result.get("failures", [])
                             if isinstance(item, dict)) or "The required preflight result is incomplete.",
        "evidence": {"locations": [], "mcp_refs": [], "raw_refs": [evidence_ref],
                     "render_refs": [], "source_refs": [], "confidence": 1.0},
        "blocking_level": "blocks_sch2pcb", "waiver_allowed": False,
        "suggested_fix_kind": "manual_review",
        "suggested_action": "Recover the worker result or run this preflight scope serially.",
    }


def ingest_generic_preflight_result(
    staging: Path, schematic: Path, inputs: dict[str, Any], result_path: str,
) -> None:
    result_file = Path(result_path).expanduser().resolve()
    raw = preflight_result.normalize_result(review_bundle.load(result_file))
    expected_packet = _generic_preflight_packet_hash(staging, raw)
    errors = preflight_result.validate_result(
        raw, packet_sha256=expected_packet, snapshot_sha256=schematic_snapshot_sha256(schematic),
        max_bytes=PREFLIGHT_RESULT_MAX_BYTES,
    )
    if errors:
        raise ValueError("; ".join(errors))
    destination = staging / "preflight_results" / f"{raw['result_id']}.json"
    dump(destination, raw)
    ref, digest = str(destination.relative_to(staging)), artifact_hash(destination)
    source_registry = {
        source_id: metadata.get("source_ref") or source_id
        for source_id, metadata in raw.get("source_registry", {}).items()
        if isinstance(metadata, dict)
    }
    object_registry = {
        object_id: metadata["mcp_ref"]
        for object_id, metadata in raw.get("object_registry", {}).items()
        if isinstance(metadata, dict) and isinstance(metadata.get("mcp_ref"), str)
    }
    check_id = f"preflight.{raw['scope_kind']}"
    inputs["check_results"] = [item for item in inputs.get("check_results", [])
                               if item.get("check_id") != check_id]
    inputs["check_results"].append(check_result(
        check_id, "pass" if raw["assessment"] == "pass" else "fail",
        f"isolated_preflight.{raw['scope_kind']}", "qualified", PREFLIGHT_RESULT_SCHEMA, "B",
        ref, digest, [item.get("rule_id") for item in raw.get("findings", [])],
        [f"{item.get('code', 'worker_failure')}: {item.get('reason', '')}"
         for item in raw.get("failures", []) if isinstance(item, dict)],
    ))
    scope_prefix = f"sch.preflight.{raw['scope_kind']}."
    previous_result_ids = {
        item.get("result_id") for item in inputs.get("preflight_results", [])
        if isinstance(item, dict) and item.get("scope_kind") == raw["scope_kind"]
    }
    inputs["review_items"] = [item for item in inputs.get("review_items", [])
                              if not str(item.get("review_id", "")).startswith(scope_prefix)
                              and str(item.get("review_id", "")) not in {
                                  f"sch.preflight.worker_failed.{result_id}"
                                  for result_id in previous_result_ids
                              }]
    prefix = f"sch.preflight.{raw['scope_kind']}.{raw['result_id']}"
    inputs["review_items"].extend(
        semantic_review_item(item, ref, source_registry, object_registry, prefix)
        for item in raw.get("findings", [])
    )
    if raw.get("worker_status") != "complete" or raw.get("assessment") in {"unknown", "needs_user"}:
        inputs["review_items"].append(_preflight_worker_failure_item(raw, ref))
    inputs.setdefault("preflight_results", [])
    inputs["preflight_results"] = [
        item for item in inputs["preflight_results"]
        if item.get("scope_kind") != raw["scope_kind"]
        and item.get("result_id") != raw["result_id"]
    ]
    inputs["preflight_results"].append({
        "result_id": raw["result_id"], "scope_kind": raw["scope_kind"],
        "artifact_ref": ref, "artifact_hash": digest,
        "packet_sha256": raw["packet_sha256"],
        "snapshot_sha256": schematic_snapshot_sha256(schematic), "worker_status": raw["worker_status"],
        "assessment": raw["assessment"],
    })
    provider_name = f"isolated_preflight.{raw['scope_kind']}"
    inputs["provider_results"] = [
        item for item in inputs.get("provider_results", [])
        if item.get("provider") != provider_name
    ]
    inputs["provider_results"].append({
        "provider": provider_name, "provider_mode": "qualified",
        "artifact_ref": ref, "artifact_hash": digest,
        "snapshot_sha256": schematic_snapshot_sha256(schematic), "result_schema": PREFLIGHT_RESULT_SCHEMA,
    })


def run_core(staging: Path, schematic: Path, inputs: dict[str, Any],
             contract: tuple[Path, str] | None = None) -> dict[str, Any]:
    """Collect the review evidence in process, through the package's public API."""
    provider_dir = staging / "provider_results" / "kicad_auto_mcp"
    provider_dir.mkdir(parents=True, exist_ok=True)
    before_hash = schematic_snapshot_sha256(schematic)
    started = utc_now()
    request = {"schematic_path": str(schematic)}
    if contract is not None:
        request["connectivity_contract_path"] = str(contract[0])
    call_started = time.perf_counter()
    evidence = cached_review_evidence(schematic, contract[0] if contract is not None else None)
    call_ms = (time.perf_counter() - call_started) * 1000
    if evidence["snapshot"]["sha256"] != before_hash:
        raise ValueError("schematic changed before core review evidence collection")
    try:
        append_profile(schematic.parent, {
            "schema_version": "kicad_auto_mcp_profile.v5",
            "source": "review_runner_in_process",
            "recorded_at": utc_now(),
            # The profiling JSONL accumulates across runs, so every writer stamps its own session.
            "server_session_id": RUNNER_SESSION_ID,
            "server_started_at": RUNNER_STARTED_AT,
            "server_pid": os.getpid(),
            "snapshot_hash": before_hash,
            "api": "cached_review_evidence",
            "durations_ms": {"total": round(call_ms, 3)},
            "application_status": "ok",
            "profile_scope": "local_only_not_in_review_bundle",
        })
    except OSError:
        pass
    if contract is not None and evidence.get("connectivity_contract", {}).get("sha256") != contract[1]:
        raise RuntimeError("core review evidence did not apply the handoff's connectivity contract")
    version = str(evidence.get("provider", {}).get("version", "unknown"))
    artifact = provider_dir / "collect_schematic_review_evidence.json"
    save_envelope(artifact, "kicad_auto_mcp", "qualified", "collect_schematic_review_evidence",
                  request, {}, {"structuredContent": evidence, "isError": False}, version,
                  schematic, before_hash, started)
    erc_path = staging / "erc.raw.json"
    mapped_erc_path = staging / "erc.mapped.json"
    netlist_path = staging / "schematic.net"
    dump(erc_path, evidence["erc"]["report"])
    dump(mapped_erc_path, evidence["mapped_erc"])
    netlist_path.write_text(evidence["netlist"].get("raw", ""), encoding="utf-8")

    rel = str(artifact.relative_to(staging))
    digest = artifact_hash(artifact)
    violations = evidence["mapped_erc"].get("violations", [])
    findings = evidence["static_checks"].get("findings", [])
    presentation_findings = evidence["presentation_lint"].get("findings", [])
    blocking_presentation = [item for item in presentation_findings if item.get("blocking")]
    # Non-blocking static findings (an exposed pad to confirm against its datasheet) become
    # review items but do not fail a check.
    blocking_findings = [item for item in findings if item.get("blocking", True)]
    rules = evidence["design_rules"]
    blocking_rules = [*rules["violations"], *rules["questions"]]
    codes = {item.get("code") for item in blocking_findings}
    footprint_codes = codes & ({"invalid_footprint_contract"} | FOOTPRINT_PAD_ROLE_CODES)
    library_codes = {"unresolved_symbol_library", "unresolved_footprint_link", "invalid_symbol_lib_name"}
    nc_codes = {"required_pin_marked_no_connect", "complete_passive_component_marked_no_connect",
                "all_component_pins_marked_no_connect", "no_connect_collision"}
    results = [
        check_result("erc.gate_resolved", "pass" if not violations else "fail",
                     "kicad_auto_mcp.run_erc", "qualified", version, "A", rel, digest,
                     [item.get("erc_code") for item in violations]),
        check_result("netlist.compiles", "pass" if evidence["netlist"].get("success") else "error",
                     "kicad_auto_mcp.generate_netlist", "qualified", version, "A", rel, digest),
        check_result("schematic.static_integrity", "pass" if not blocking_findings else "fail",
                     "kicad_auto_mcp.run_schematic_static_checks", "qualified", version, "A", rel,
                     digest, [item.get("code") for item in blocking_findings]),
        check_result("schematic.library_resolution", "pass" if not (codes & library_codes) else "fail",
                     "kicad_auto_mcp.run_schematic_static_checks", "qualified", version, "A", rel,
                     digest, sorted(codes & library_codes)),
        check_result("schematic.footprint_contracts", "pass" if not footprint_codes else "fail",
                     "kicad_auto_mcp.run_schematic_static_checks", "qualified", version, "A", rel,
                     digest, sorted(footprint_codes)),
        check_result("schematic.grid_integrity", "pass" if "off_grid_object" not in codes else "fail",
                     "kicad_auto_mcp.run_schematic_static_checks", "qualified", version, "A", rel,
                     digest, ["off_grid_object"] if "off_grid_object" in codes else []),
        check_result("schematic.required_pin_nc_integrity", "pass" if not (codes & nc_codes) else "fail",
                     "kicad_auto_mcp.run_schematic_static_checks", "qualified", version, "A", rel,
                     digest, sorted(codes & nc_codes)),
        check_result("schematic.presentation_hard_constraints",
                     "pass" if not blocking_presentation else "fail",
                     "kicad_auto_mcp.run_schematic_presentation_lint", "qualified", version, "B", rel,
                     digest, [item.get("code") for item in blocking_presentation],
                     [f"advisory_score={evidence['presentation_lint'].get('score')}"]),
        check_result("schematic.design_rules", "fail" if blocking_rules else "pass",
                     "kicad_auto_mcp.design_rules", "qualified", version, "A", rel, digest,
                     [item["item_id"] for item in blocking_rules],
                     [f"{rules['coverage']['parts_without_rules']} parts have no rules"]),
        check_result("gui.state_not_conflicting",
                     "pass" if evidence.get("editor_state", {}).get("gui_state_not_conflicting") else "fail",
                     "kicad_auto_mcp.inspect_schematic_editor_state", "qualified", version, "A", rel,
                     digest, evidence.get("editor_state", {}).get("lock_files", []),
                     ["GUI diagnostics remain unknown until reload of this disk snapshot"]),
    ]
    inputs["erc_report_path"] = str(erc_path.relative_to((staging / review_bundle.load(staging / "review_config.json")["project_root"]).resolve()))
    inputs["mapped_erc_path"] = str(mapped_erc_path.relative_to(
        (staging / review_bundle.load(staging / "review_config.json")["project_root"]).resolve()))
    inputs["netlist_path"] = str(netlist_path.relative_to((staging / review_bundle.load(staging / "review_config.json")["project_root"]).resolve()))
    # check_registry.json owns the required list; this only records what this run produced.
    inputs["required_checks"] = sorted(CORE_CHECK_IDS)
    inputs["check_results"] = [item for item in inputs.get("check_results", [])
                               if item.get("check_id") not in CORE_CHECK_IDS] + results
    inputs["review_items"] = [item for item in inputs.get("review_items", [])
                              if not (str(item.get("review_id", "")).startswith("sch.static.") or
                                      str(item.get("review_id", "")).startswith("sch.presentation.") or
                                      str(item.get("review_id", "")).startswith("sch.design_rules."))]
    inputs["review_items"].extend(static_review_item(item, rel) for item in findings)
    inputs["review_items"].extend(presentation_review_item(item, rel) for item in presentation_findings)
    inputs["review_items"].extend(design_rule_review_item(item, section, violations, rel)
                                  for section in ("violations", "excepted", "recommendations")
                                  for item in rules[section])
    inputs["open_confirmations"] = [
        *(item for item in inputs.get("open_confirmations", [])
          if item.get("source_module") != "design_rules"),
        *(design_rule_confirmation(item, rel) for item in rules["questions"])]
    inputs["unsupported_features"] = evidence["graph"].get("unsupported_features", [])
    inputs["sheet_scope"] = "hierarchical" if evidence["graph"]["counts"].get("sheets") else "single_sheet"
    inputs["diagnostic_channels"] = evidence.get("diagnostic_channels", {})
    inputs["editor_state"] = evidence.get("editor_state", {})
    inputs["freshness_evidence"] = {
        "schematic_sha256": before_hash,
        "topology_fingerprint": evidence.get("netlist", {}).get("topology_fingerprint"),
        "library_index_hashes": evidence.get("static_checks", {}).get("library_index_hashes", {}),
        "library_resource_hashes": evidence.get("static_checks", {}).get(
            "library_resource_hashes", {}
        ),
    }
    inputs.setdefault("provider_versions", {})["kicad_auto_mcp"] = version
    inputs["provider_versions"]["design_rules"] = rules["rule_set_sha256"]
    inputs["provider_versions"]["kicad"] = evidence["erc"]["report"].get("kicad_version", "unknown")
    inputs["provider_results"] = [item for item in inputs.get("provider_results", [])
                                  if item.get("provider") != "kicad_auto_mcp"]
    inputs["provider_results"].append({
        "provider": "kicad_auto_mcp", "provider_mode": "qualified",
        "artifact_ref": rel, "artifact_hash": digest, "snapshot_sha256": before_hash,
    })
    return evidence


CORE_STATE_SCHEMA = "sch_review_core_state.v1"


def _core_state_path(staging: Path) -> Path:
    return staging / "review_core_state.json"


def _record_core_state(staging: Path, schematic: Path, inputs: dict[str, Any]) -> Path:
    """Persist the immutable hand-off between collection and semantic review."""
    provider = next((item for item in inputs.get("provider_results", [])
                     if item.get("provider") == "kicad_auto_mcp"), None)
    if not isinstance(provider, dict):
        raise ValueError("core collection did not record kicad_auto_mcp provider evidence")
    artifact_ref = provider.get("artifact_ref")
    artifact_hash = provider.get("artifact_hash")
    if not isinstance(artifact_ref, str) or not isinstance(artifact_hash, str):
        raise ValueError("core provider evidence lacks artifact binding")
    artifact = (staging / artifact_ref).resolve()
    if not artifact.is_file() or artifact_hash != artifact_hash_fn(artifact):
        raise ValueError("core provider evidence is missing or hash-mismatched")
    snapshot = schematic_snapshot_sha256(schematic)
    if snapshot != provider["snapshot_sha256"]:
        raise ValueError("schematic changed since core review evidence collection")
    state = {
        "schema_version": CORE_STATE_SCHEMA,
        "snapshot_sha256": snapshot,
        "snapshot_freshness": {
            "status": "passed",
            "message": "snapshot freshness already passed",
            "snapshot_sha256": snapshot,
            "checked_by": "review_runner",
            "checked_at": utc_now(),
        },
        "core_provider": {"provider": "kicad_auto_mcp", "artifact_ref": artifact_ref,
                          "artifact_hash": artifact_hash},
    }
    inputs["snapshot_freshness"] = state["snapshot_freshness"]
    target = _core_state_path(staging)
    dump(target, state)
    return target


def artifact_hash_fn(path: Path) -> str:
    """Avoid shadowing the persisted hash field in core-state checks."""
    return artifact_hash(path)


def _require_fresh_core_state(staging: Path, schematic: Path,
                              inputs: dict[str, Any], *, already_checked: bool = False) -> Path:
    """Return frozen core evidence; never recollect it while consuming semantic output."""
    state_path = _core_state_path(staging)
    if not state_path.is_file():
        raise ValueError("collect-core must complete before this review stage")
    state = review_bundle.load(state_path)
    if state.get("schema_version") != CORE_STATE_SCHEMA:
        raise ValueError("unsupported core review state schema")
    freshness = state.get("snapshot_freshness")
    if not isinstance(freshness, dict) or freshness.get("status") != "passed" or \
            freshness.get("message") != "snapshot freshness already passed":
        raise ValueError("core review state lacks a passed snapshot freshness receipt")
    if not already_checked:
        snapshot = schematic_snapshot_sha256(schematic)
        if state.get("snapshot_sha256") != snapshot:
            raise ValueError("core review state is stale for the current schematic snapshot")
    elif freshness.get("snapshot_sha256") != state.get("snapshot_sha256"):
        raise ValueError("core review state freshness receipt is internally inconsistent")
    recorded = state.get("core_provider") if isinstance(state.get("core_provider"), dict) else {}
    provider = next((item for item in inputs.get("provider_results", [])
                     if item.get("provider") == "kicad_auto_mcp"), None)
    if not isinstance(provider, dict) or any(provider.get(key) != recorded.get(key)
                                            for key in ("provider", "artifact_ref", "artifact_hash")):
        raise ValueError("review_inputs core provider binding differs from frozen core state")
    artifact_ref = recorded.get("artifact_ref")
    artifact = (staging / artifact_ref).resolve() if isinstance(artifact_ref, str) else None
    if artifact is None or not artifact.is_file() or recorded.get("artifact_hash") != artifact_hash_fn(artifact):
        raise ValueError("frozen core evidence is missing or hash-mismatched")
    return artifact


def _require_final_semantic_prerequisites(inputs: dict[str, Any]) -> None:
    """Only send an electrically closed design to the final semantic review.

    Loop-time checks may report incremental wiring issues, but the isolated agent is reserved for
    the final review of a frozen schematic.  It must not spend context judging reset, boot, or
    protocol intent while ERC, netlist compilation, or deterministic structural checks still fail.
    """
    statuses = {
        item.get("check_id"): item.get("status")
        for item in inputs.get("check_results", [])
        if isinstance(item, dict)
    }
    incomplete = sorted(
        check_id for check_id in FINAL_SEMANTIC_PREREQUISITE_CHECK_IDS
        if statuses.get(check_id) != "pass"
    )
    if incomplete:
        raise ValueError(
            "final semantic review requires a clean frozen core review; "
            f"unresolved checks: {', '.join(incomplete)}"
        )


def _bind_semantic_packet_to_preflight_plan(
    staging: Path, inputs: dict[str, Any], packet: Path,
) -> None:
    """Bind the emitted semantic packet into the already persisted preflight plan."""
    plan_ref = inputs.get("preflight_plan_path")
    if not isinstance(plan_ref, str):
        return
    plan_path = (staging / plan_ref).resolve()
    if not review_bundle.under(plan_path, staging) or not plan_path.is_file():
        raise ValueError("preflight plan is missing before semantic packet binding")
    plan = review_bundle.load(plan_path)
    semantic_scopes = [
        item for item in plan.get("required_scopes", [])
        if isinstance(item, dict) and item.get("scope_kind") == "semantic_review"
    ]
    if len(semantic_scopes) > 1:
        raise ValueError("preflight plan contains multiple semantic_review scopes")
    if semantic_scopes:
        semantic_scopes[0]["packet_path"] = str(packet.relative_to(staging))
        semantic_scopes[0]["packet_sha256"] = artifact_hash(packet)
        semantic_scopes[0]["snapshot_freshness"] = "already_passed"
        dump(plan_path, plan)
        inputs["preflight_plan_hash"] = artifact_hash(plan_path)


def collect_core(staging: Path, *, _freshness_checked: bool = False) -> dict[str, Any]:
    """Collect deterministic evidence once and freeze its artifact identity."""
    root, schematic, handoff, inputs = load_context(
        staging, verify_snapshot=not _freshness_checked,
    )
    config = review_bundle.load(staging / "review_config.json")
    handoff_path = review_bundle.resolve_in_root(root, config["handoff_path"], "handoff")
    contract = review_bundle.generation_connectivity_contract(handoff_path, handoff)
    evidence = run_core(staging, schematic, inputs, contract)
    plan = build_preflight_plan(staging, schematic, inputs, handoff)
    state = _record_core_state(staging, schematic, inputs)
    dump(staging / "review_inputs.json", inputs)
    provider = next(item for item in inputs["provider_results"]
                    if item.get("provider") == "kicad_auto_mcp")
    summary = review_evidence_summary(evidence)
    summary["artifact_refs"] = [{"path": provider["artifact_ref"],
                                 "sha256": provider["artifact_hash"]}]
    return {
        "stage": "collect-core", "core_state": str(state), "review_summary": summary,
        "preflight_plan": str(plan), "preflight_plan_sha256": artifact_hash(plan),
    }


def emit_semantic_packet(staging: Path, *, _freshness_checked: bool = False,
                         max_tool_calls: int | None = None,
                         max_total_tokens: int | None = None) -> dict[str, Any]:
    """Emit a packet from frozen evidence without re-running any core provider."""
    _, schematic, handoff, inputs = load_context(
        staging, verify_snapshot=not _freshness_checked,
    )
    core_artifact = _require_fresh_core_state(staging, schematic, inputs, already_checked=True)
    _require_final_semantic_prerequisites(inputs)
    envelope = review_bundle.load(core_artifact)
    raw = envelope.get("raw_result") if isinstance(envelope, dict) else None
    evidence = ((raw or {}).get("structuredContent") if isinstance(raw, dict) else None) or {}
    packet = build_semantic_agent_packet(
        staging, schematic, handoff, core_artifact, evidence,
        max_tool_calls=max_tool_calls, max_total_tokens=max_total_tokens,
    )
    _bind_semantic_packet_to_preflight_plan(staging, inputs, packet)
    dump(staging / "review_inputs.json", inputs)
    return {"stage": "emit-semantic-packet", "packet": str(packet),
            "packet_sha256": artifact_hash_fn(packet),
            "preflight_plan_sha256": inputs.get("preflight_plan_hash"),
            "snapshot_sha256": schematic_snapshot_sha256(schematic)}


def collect(staging: Path, *, max_tool_calls: int | None = None,
            max_total_tokens: int | None = None) -> dict[str, Any]:
    """Collect the immutable core once and emit the isolated-review packet in one stage."""
    core = collect_core(staging)
    packet = emit_semantic_packet(staging, _freshness_checked=True,
                                  max_tool_calls=max_tool_calls,
                                  max_total_tokens=max_total_tokens)
    return {
        "stage": "collect",
        "core_state": core["core_state"],
        "review_summary": core["review_summary"],
        "preflight_plan": core["preflight_plan"],
        "preflight_plan_sha256": packet["preflight_plan_sha256"] or core["preflight_plan_sha256"],
        "packet": packet["packet"],
        "packet_sha256": packet["packet_sha256"],
        "snapshot_sha256": packet["snapshot_sha256"],
    }


def ingest_result(staging: Path, result_path: str, *, _freshness_checked: bool = False) -> dict[str, Any]:
    """Ingest one normalized semantic or on-demand preflight result."""
    _, schematic, _, inputs = load_context(staging, verify_snapshot=not _freshness_checked)
    _require_fresh_core_state(staging, schematic, inputs, already_checked=True)
    raw = review_bundle.load(Path(result_path).expanduser().resolve())
    if raw.get("scope_kind") == "semantic_review":
        packet = staging / "semantic_agent_packet.json"
        if not packet.is_file():
            raise ValueError("semantic preflight result requires semantic_agent_packet.json")
        ingest_semantic_agent_result(staging, schematic, inputs, result_path)
    elif raw.get("schema_version") == PREFLIGHT_RESULT_SCHEMA:
        ingest_generic_preflight_result(staging, schematic, inputs, result_path)
    else:
        raise ValueError("unsupported preflight result schema")
    dump(staging / "review_inputs.json", inputs)
    return {"stage": "ingest-result", "snapshot_sha256": schematic_snapshot_sha256(schematic)}


def semantic_receipt(staging: Path, result_path: str, args: argparse.Namespace,
                     *, _freshness_checked: bool = False) -> dict[str, Any]:
    """Validate an isolated semantic result and close its conversational boundary."""
    _, schematic, _, inputs = load_context(staging, verify_snapshot=not _freshness_checked)
    _require_fresh_core_state(staging, schematic, inputs, already_checked=True)
    packet = staging / "semantic_agent_packet.json"
    if not packet.is_file():
        raise ValueError("emit-semantic-packet must complete before preflight-receipt")
    return build_semantic_agent_receipt(
        staging,
        schematic,
        result_path,
        wall_time_ms=args.wall_time_ms,
        tool_call_count=args.tool_call_count,
        input_tokens=args.input_tokens,
        output_tokens=args.output_tokens,
        cached_tokens=args.cached_tokens,
        total_tokens=getattr(args, "total_tokens", None),
        counts_unavailable=getattr(args, "counts_unavailable", None),
    )


def preflight_receipt(staging: Path, result_path: str, args: argparse.Namespace,
                      *, _freshness_checked: bool = False) -> dict[str, Any]:
    """Close the bounded conversational boundary for any non-semantic preflight scope."""
    _, schematic, _, inputs = load_context(staging, verify_snapshot=not _freshness_checked)
    _require_fresh_core_state(staging, schematic, inputs, already_checked=True)
    result_file = Path(result_path).expanduser().resolve()
    result = preflight_result.normalize_result(review_bundle.load(result_file))
    if result.get("schema_version") != PREFLIGHT_RESULT_SCHEMA:
        raise ValueError("preflight receipt requires preflight_result.v1")
    expected_packet = _generic_preflight_packet_hash(staging, result)
    errors = preflight_result.validate_result(
        result, packet_sha256=expected_packet, snapshot_sha256=schematic_snapshot_sha256(schematic),
        max_bytes=PREFLIGHT_RESULT_MAX_BYTES,
    )
    if errors:
        raise ValueError("; ".join(errors))
    values = {
        "wall_time_ms": args.wall_time_ms, "tool_call_count": args.tool_call_count,
        "input_tokens": args.input_tokens, "output_tokens": args.output_tokens,
        "cached_tokens": args.cached_tokens, "total_tokens": getattr(args, "total_tokens", None),
    }
    for name, value in values.items():
        if value is not None and (not isinstance(value, int) or value < 0):
            raise ValueError(f"{name} must be a non-negative integer when supplied")
    wall_time_ms = values["wall_time_ms"]
    if wall_time_ms is None:
        recorded_metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
        wall_time_ms = recorded_metrics.get("wall_time_ms")
    receipt = {
        "status": result["worker_status"], "packet_path": str(result_file),
        "packet_sha256": artifact_hash(result_file), "finding_count": len(result["findings"]),
        "blocking_count": sum(
            item.get("level") == "must" and item.get("status") == "fail"
            for item in result["findings"]
        ),
    }
    if len(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > SEMANTIC_RECEIPT_MAX_BYTES:
        raise ValueError("preflight receipt exceeds max_receipt_bytes")
    dump(result_file.parent / "preflight_agent_run.json", {
        "schema_version": "preflight_agent_run.v1", **receipt,
        "input_packet_sha256": expected_packet, "snapshot_sha256": schematic_snapshot_sha256(schematic),
        "assessment": result["assessment"], "metrics": {
            "fork_mode": "none", "wall_time_ms": wall_time_ms,
            "artifact_bytes": result_file.stat().st_size,
            "counts_unavailable": getattr(args, "counts_unavailable", None),
            "tool_call_count": values["tool_call_count"],
            "input_tokens": values["input_tokens"], "output_tokens": values["output_tokens"],
            "cached_tokens": values["cached_tokens"],
            "total_tokens": count_tokens(values["total_tokens"], values["input_tokens"],
                                          values["output_tokens"]),
        },
    })
    return receipt


def finalize(staging: Path, *, _freshness_checked: bool = False) -> dict[str, Any]:
    """Compile the gate from frozen inputs only; it never starts a provider."""
    _, schematic, _, inputs = load_context(staging, verify_snapshot=not _freshness_checked)
    _require_fresh_core_state(staging, schematic, inputs, already_checked=True)
    inputs.setdefault("tooling", {})["mcp_runtime_checked"] = True
    inputs["tooling"]["available_tools"] = [
        "collect_schematic_review_evidence", "read_schematic_summary", "read_schematic_slice",
        "read_schematic_graph", "list_schematic_refs", "get_schematic_pin_locations",
        "generate_netlist", "run_erc", "run_schematic_static_checks", "roundtrip_schematic",
        "resolve_effective_library_tables", "refresh_symbol_index", "refresh_footprint_index",
        "inspect_schematic_editor_state",
    ]
    inputs["tooling"].setdefault("missing_tools", [])
    inputs["tooling"].setdefault("fallbacks_used", [])
    dump(staging / "review_inputs.json", inputs)
    report, errors = review_bundle.compile_report(staging)
    if errors:
        raise ValueError("; ".join(errors))
    dump(staging / "sch_review.json", report)
    return {"stage": "finalize", "gate_result": report["gate_result"],
            "snapshot_sha256": schematic_snapshot_sha256(schematic)}


def ingest_and_finalize(
    staging: Path, result_path: str | list[str], args: argparse.Namespace,
) -> dict[str, Any]:
    """Validate/record all isolated preflight results, then compile the final gate once."""
    require_ingest_counts(args)
    _, schematic, _, inputs = load_context(staging)
    _require_fresh_core_state(staging, schematic, inputs, already_checked=True)
    paths = [result_path] if isinstance(result_path, str) else list(result_path)
    receipts = []
    for path in paths:
        raw = review_bundle.load(Path(path).expanduser().resolve())
        if raw.get("scope_kind") == "semantic_review":
            receipt = semantic_receipt(staging, path, args, _freshness_checked=True)
        else:
            receipt = preflight_receipt(staging, path, args, _freshness_checked=True)
        receipts.append(receipt)
        ingest_result(staging, path, _freshness_checked=True)
    finalized = finalize(staging, _freshness_checked=True)
    return {
        "stage": "ingest-and-finalize",
        "preflight_receipts": receipts,
        "gate_result": finalized["gate_result"],
        "snapshot_sha256": finalized["snapshot_sha256"],
    }


def publish(staging: Path) -> dict[str, Any]:
    """Validate and atomically publish through the review bundle implementation."""
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        result = review_bundle.publish(argparse.Namespace(staging=str(staging)))
    if result != 0:
        raise ValueError("review bundle publication failed")
    config = review_bundle.load(staging / "review_config.json")
    root = (staging / config["project_root"]).resolve()
    destination = root / ".kicad-auto" / "reviews" / config["review_id"]
    return {"stage": "publish", "published_review": str(destination)}


def run(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    budget = {"max_tool_calls": args.semantic_max_tool_calls,
              "max_total_tokens": args.semantic_max_tokens}
    if args.stage == "collect":
        output = collect(staging, **budget)
    elif args.stage == "collect-core":
        output = collect_core(staging)
    elif args.stage == "emit-semantic-packet":
        output = emit_semantic_packet(staging, **budget)
    elif args.stage == "fail-preflight":
        _, schematic, _, _ = load_context(staging)
        output = {
            "stage": "fail-preflight",
            "failure_result": str(create_preflight_failure_result(
                staging, schematic, args.scope_kind, reason=args.reason,
                failure_code=args.failure_code, result_id=args.result_id,
            )),
        }
    elif args.stage == "decline-preflight":
        if not args.scope_kind:
            raise ValueError("decline-preflight requires --scope-kind")
        output = decline_preflight(staging, args.scope_kind, args.reason)
    elif args.stage == "ingest-result":
        paths = args.preflight_result or []
        if not paths:
            raise ValueError("ingest-result requires --preflight-result")
        output = {"results": [ingest_result(staging, path) for path in paths]}
    elif args.stage == "preflight-receipt":
        path = args.preflight_result[0] if args.preflight_result else None
        if not path:
            raise ValueError("preflight-receipt requires --preflight-result")
        raw = review_bundle.load(Path(path).expanduser().resolve())
        output = (semantic_receipt(staging, path, args)
                  if raw.get("scope_kind") == "semantic_review"
                  else preflight_receipt(staging, path, args))
        print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
        return 0
    elif args.stage == "ingest-and-finalize":
        paths = args.preflight_result or []
        if not paths:
            raise ValueError("ingest-and-finalize requires --preflight-result")
        output = ingest_and_finalize(staging, paths, args)
    elif args.stage == "publish":
        output = publish(staging)
    else:
        output = finalize(staging)
    print(json.dumps({"ok": True, "staging": str(staging), **output}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "doctor":
        doctor_parser = argparse.ArgumentParser(prog=f"{Path(sys.argv[0]).name} doctor")
        doctor_parser.parse_args(sys.argv[2:])
        result = runtime_doctor()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 2
    parser = argparse.ArgumentParser(
        description="Run one immutable schematic-review phase.",
        epilog=(
            "Run 'sch_review.py doctor' to preflight dependencies. "
            "Always use the skill launcher: python3 scripts/sch_review.py."
        ),
    )
    parser.add_argument("--staging", required=True)
    parser.add_argument("--stage", required=True,
                        choices=("collect", "ingest-and-finalize", "publish",
                                 "collect-core", "emit-semantic-packet", "fail-preflight",
                                 "decline-preflight", "preflight-receipt", "ingest-result",
                                 "finalize"),
                        help="Run exactly one immutable review phase; stages never recollect prior evidence.")
    parser.add_argument("--preflight-result", action="append",
                        help="hash-bound preflight_result.v1 from an isolated preflight scope; repeatable")
    parser.add_argument("--scope-kind", choices=sorted(preflight_result.SCOPE_KINDS),
                        help="planned preflight scope for --stage fail-preflight or "
                             "decline-preflight (only semantic_review is declinable)")
    parser.add_argument("--failure-code", default="worker_failed",
                        help="bounded failure code for --stage fail-preflight")
    parser.add_argument("--reason",
                        help="bounded failure reason for --stage fail-preflight; the user's "
                             "verbatim instruction for --stage decline-preflight")
    parser.add_argument("--result-id",
                        help="optional safe result ID for --stage fail-preflight")
    parser.add_argument("--wall-time-ms", type=int)
    parser.add_argument("--counts-unavailable", help="reason the harness could not supply counters")
    parser.add_argument("--tool-call-count", type=int)
    parser.add_argument("--input-tokens", type=int)
    parser.add_argument("--output-tokens", type=int)
    parser.add_argument("--cached-tokens", type=int)
    parser.add_argument("--total-tokens", type=int,
                        help="worker total tokens when the runtime reports only a total")
    parser.add_argument("--semantic-max-tool-calls", type=int,
                        help="semantic worker tool-call budget written into the packet "
                             "(collect/emit-semantic-packet; default 18, "
                             "0 = none)")
    parser.add_argument("--semantic-max-tokens", type=int,
                        help="semantic worker total-token budget written into the packet "
                             "(default scales with open items, 0 = none)")
    args = parser.parse_args()
    try:
        return run(args)
    except ModuleNotFoundError as exc:
        print(json.dumps({
            "ok": False,
            "error": {
                "code": "missing_runtime_dependency",
                "dependency": exc.name,
                "message": str(exc),
                "recommended_launcher": f"python3 {LAUNCHER}",
            },
        }, ensure_ascii=False), file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
