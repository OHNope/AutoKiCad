#!/usr/bin/env python3
"""Validate hash-bound findings packets from bounded read-only analysis workers.

Component and semantic workers have their own packet shapes. Read-only analysis scopes — PCB
review checks, placement and routing studies, post-fill measurements, visual review — return
findings rather than decisions or recovered design intent, so they share this one packet type
instead of inventing a shape per skill. The size ceilings exist to keep worker output out of the
orchestrator's context: only the index and the receipt are ever read in full.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import worker_packet


SCHEMA_VERSION = "worker_findings_packet.v1"
STATUS = {"complete", "partial", "blocked", "failed"}
RESULT_KINDS = {"findings", "measurements", "candidates", "coverage_gaps"}
SCOPE_KINDS = {
    "pcb_review_check",
    "pcb_placement_study",
    "pcb_routing_study",
    "pcb_postfill_study",
    "pcb_visual_review",
    "generic_preflight",
}
MAX_INPUT_ARTIFACTS = 24
MAX_RESULT_ITEMS = 80
MAX_INDEX_ENTRIES = 24
MAX_INDEX_BYTES = 4096
MAX_BLOCKERS = 24
MAX_EVIDENCE = 80


def _bounded_string(value: object, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _artifact_errors(value: object, label: str, root: Path | None) -> list[str]:
    return worker_packet._artifact_errors(value, label, root)


def _evidence_errors(evidence: object, root: Path | None) -> tuple[list[str], list[Any]]:
    if not isinstance(evidence, list) or len(evidence) > MAX_EVIDENCE:
        return [f"evidence must contain at most {MAX_EVIDENCE} entries"], []
    errors: list[str] = []
    for index, item in enumerate(evidence):
        errors.extend(_artifact_errors(item, f"evidence[{index}]", root))
        if not isinstance(item, dict) or not _bounded_string(item.get("locator"), 240):
            errors.append(f"evidence[{index}] requires a bounded locator")
    return errors, evidence


def _index_errors(index: object, results: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(index, list) or not 1 <= len(index) <= MAX_INDEX_ENTRIES:
        return [f"index must contain 1..{MAX_INDEX_ENTRIES} result slice entries"]
    if len(json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_INDEX_BYTES:
        errors.append(f"index must serialize to at most {MAX_INDEX_BYTES} bytes")
    indexed_kinds: set[str] = set()
    indexed_items: defaultdict[str, set[int]] = defaultdict(set)
    whole_kinds: set[str] = set()
    seen_pointers: set[str] = set()
    for position, item in enumerate(index):
        label = f"index[{position}]"
        if not isinstance(item, dict):
            errors.append(f"{label} must be an object")
            continue
        if set(item) != {"kind", "json_pointer", "status", "item_count"}:
            errors.append(f"{label} must contain only kind, json_pointer, status, and item_count")
        kind = item.get("kind")
        if kind not in RESULT_KINDS:
            errors.append(f"{label}.kind is invalid")
        else:
            indexed_kinds.add(kind)
        pointer = item.get("json_pointer")
        if isinstance(pointer, str) and pointer in seen_pointers:
            errors.append(f"{label}.json_pointer is duplicated")
        elif isinstance(pointer, str):
            seen_pointers.add(pointer)
        whole_pointer = f"/results/{kind}"
        if pointer == whole_pointer:
            whole_kinds.add(str(kind))
        elif isinstance(pointer, str) and pointer.startswith(f"{whole_pointer}/"):
            suffix = pointer.removeprefix(f"{whole_pointer}/")
            if not suffix.isdigit() or int(suffix) >= len(results.get(kind, [])):
                errors.append(f"{label}.json_pointer has an invalid result item index")
            else:
                indexed_items[str(kind)].add(int(suffix))
        else:
            errors.append(f"{label}.json_pointer must target its result kind or one result item")
        if item.get("status") not in STATUS:
            errors.append(f"{label}.status is invalid")
        count = item.get("item_count")
        if not isinstance(count, int) or count < 0:
            errors.append(f"{label}.item_count must be a non-negative integer")
        elif isinstance(results.get(kind), list):
            expected = len(results[kind]) if pointer == whole_pointer else 1
            if count != expected:
                errors.append(f"{label}.item_count does not match its selected result slice")
    if set(results) != indexed_kinds:
        errors.append("index must cover every and only published result kind")
    for kind, items in results.items():
        if kind not in whole_kinds and indexed_items[kind] != set(range(len(items))):
            errors.append(f"index must expose the complete results.{kind} collection")
    return errors


def _blocker_errors(blockers: object, evidence: list[Any]) -> list[str]:
    if not isinstance(blockers, list) or len(blockers) > MAX_BLOCKERS:
        return [f"blockers must contain at most {MAX_BLOCKERS} entries"]
    errors: list[str] = []
    for position, item in enumerate(blockers):
        label = f"blockers[{position}]"
        if not isinstance(item, dict):
            errors.append(f"{label} must be an object")
            continue
        if set(item) != {"id", "scope", "reason", "evidence_refs"}:
            errors.append(f"{label} has unknown or missing fields")
        for key, limit in (("id", 160), ("scope", 160), ("reason", 480)):
            if not _bounded_string(item.get(key), limit):
                errors.append(f"{label}.{key} must be a bounded string")
        refs = item.get("evidence_refs")
        if (not isinstance(refs, list) or len(refs) > 12 or
                any(not isinstance(ref, int) or ref < 0 or ref >= len(evidence) for ref in refs)):
            errors.append(f"{label} has invalid evidence_refs")
    return errors


def validate_packet(packet: object, root: Path | None = None) -> list[str]:
    """Validate the public findings worker packet contract and its artifact bindings."""
    if not isinstance(packet, dict):
        return ["packet must be an object"]
    allowed = {
        "schema_version", "packet_id", "dispatch_sha256", "scope", "scope_kind",
        "input_artifacts", "status", "index", "results", "blockers", "evidence",
    }
    required = allowed - {"dispatch_sha256"}
    errors = [f"unknown packet fields: {sorted(set(packet) - allowed)}"] if set(packet) - allowed else []
    errors.extend(f"missing {key}" for key in sorted(required - set(packet)))
    if packet.get("schema_version") != SCHEMA_VERSION:
        errors.append("unsupported schema_version")
    if not _bounded_string(packet.get("packet_id"), 160):
        errors.append("packet_id must be a non-empty string of at most 160 characters")
    dispatch_sha = packet.get("dispatch_sha256")
    if dispatch_sha is not None and (
        not isinstance(dispatch_sha, str) or not worker_packet.HASH.fullmatch(dispatch_sha)
    ):
        errors.append("dispatch_sha256 must be a SHA-256 when supplied")
    if not _bounded_string(packet.get("scope"), 160):
        errors.append("scope must be a non-empty string of at most 160 characters")
    if packet.get("scope_kind") not in SCOPE_KINDS:
        errors.append("scope_kind is invalid")
    if packet.get("status") not in STATUS:
        errors.append("invalid status")

    inputs = packet.get("input_artifacts")
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUT_ARTIFACTS:
        errors.append(f"input_artifacts must contain 1..{MAX_INPUT_ARTIFACTS} artifact references")
    else:
        errors.extend(error for index, item in enumerate(inputs)
                      for error in _artifact_errors(item, f"input_artifacts[{index}]", root))

    evidence_errors, evidence = _evidence_errors(packet.get("evidence"), root)
    errors.extend(evidence_errors)

    results = packet.get("results")
    if not isinstance(results, dict):
        errors.append("results must be an object")
        results = {}
    else:
        unknown = set(results) - RESULT_KINDS
        if unknown:
            errors.append(f"results has unknown kinds: {sorted(unknown)}")
        if not results:
            errors.append("results must contain at least one result kind")
        for kind, items in results.items():
            if not isinstance(items, list) or len(items) > MAX_RESULT_ITEMS:
                errors.append(f"results.{kind} must contain at most {MAX_RESULT_ITEMS} entries")
            elif any(not isinstance(item, dict) for item in items):
                errors.append(f"results.{kind} entries must be objects")

    errors.extend(_index_errors(packet.get("index"), results if isinstance(results, dict) else {}))
    errors.extend(_blocker_errors(packet.get("blockers"), evidence))
    return errors


def result_counts(packet: dict[str, Any]) -> tuple[int, int]:
    findings = sum(len(items) for items in packet.get("results", {}).values())
    blockers = len(packet.get("blockers", []))
    return findings + blockers, blockers
