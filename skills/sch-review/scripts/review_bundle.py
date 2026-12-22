#!/usr/bin/env python3
"""Deterministically compile, validate, and publish sch-review bundles."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import uuid
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    file_sha256 as sha256, schematic_snapshot_sha256, sha256_ref, read_json_object as load, write_bytes_atomic,
    write_json_atomic, is_within as under, resolve_within as resolve_in_root,
    erc_violation_fingerprint, erc_violation_identity, handoff_circuit_status, PROJECTION_FILE,
    projection_bytes, schematic_projection, read_fingerprint,
)

PREFLIGHT_SPEC = importlib.util.spec_from_file_location(
    "sch_review_preflight_result", Path(__file__).with_name("preflight_result.py")
)
preflight_result = importlib.util.module_from_spec(PREFLIGHT_SPEC)
assert PREFLIGHT_SPEC.loader is not None
PREFLIGHT_SPEC.loader.exec_module(preflight_result)

REPORT_SCHEMA = "sch_review.v1"
INPUT_SCHEMA = "sch_review_inputs.v1"
REGISTRY_SCHEMA = "sch_review_check_registry.v1"
REGISTRY_FILE = "check_registry.json"
CORE_REQUIRED_CHECKS = [
    {"check_id": "erc.gate_resolved", "evidence_level": "A",
     "description": "Every ERC violation is resolved or covered by an approved scoped waiver."},
    {"check_id": "netlist.compiles", "evidence_level": "A",
     "description": "The schematic exports a netlist without error."},
    {"check_id": "schematic.static_integrity", "evidence_level": "A",
     "description": "Project-owned static structural checks pass."},
    {"check_id": "schematic.library_resolution", "evidence_level": "A",
     "description": "Every symbol resolves against the bound library index."},
    {"check_id": "schematic.footprint_contracts", "evidence_level": "A",
     "description": "Footprint assignments satisfy their pin/pad contracts."},
    {"check_id": "schematic.grid_integrity", "evidence_level": "A",
     "description": "Symbols, pins and wires stay on the canonical grid."},
    {"check_id": "schematic.required_pin_nc_integrity", "evidence_level": "A",
     "description": "Required pins are driven and no-connects are explicit."},
    {"check_id": "schematic.presentation_hard_constraints", "evidence_level": "A",
     "description": "Presentation compile respected its hard constraints."},
    {"check_id": "schematic.design_rules", "evidence_level": "A",
     "description": "No must-level design rule is violated without the user's exception or waits "
                    "for an answer."},
    {"check_id": "gui.state_not_conflicting", "evidence_level": "A",
     "description": "No unsaved or conflicting KiCad editor state."},
    {"check_id": "semantic.design_intent", "evidence_level": "B",
     "description": "Recovered design intent covers the required semantic partitions."},
]
SATISFIED = {"pass", "not_applicable"}
PREFLIGHT_DECLINE_SCHEMA = "preflight_decline.v1"
# Only the semantic design-intent review may be skipped on the user's word; every deterministic
# check and every on-demand preflight scope stays a hard gate.
DECLINABLE_PREFLIGHT_SCOPES = {"semantic_review": "semantic.design_intent"}
USER_STATEMENT_MAX_CHARS = 2000
UNRESOLVED = {"unknown", "error", "conflict", "not_run", "stale"}
BLOCKING = {"blocks_sch2pcb", "blocks_generation"}
ERC_RULE_POLICY = {
    "pin_not_connected": "permitted",
    "input_pin_not_driven": "permitted",
    "unconnected_wire_endpoint": "permitted",
}
STALE_FINDING_MARKERS = (
    "stale",
    "freshness",
    "snapshot hash",
    "snapshot_sha",
    "handoff hash",
    "handoff_sha",
)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def verify_evidence(staging: Path, result: dict) -> tuple[bool, str]:
    """Confirm a check result points at a real staged artifact with the hash it claims.

    Check results arrive in agent-written `review_inputs.json`. Without this a hand-authored
    `provider_mode: "qualified"` entry could cover any required check with no evidence at all.
    """
    refs = [ref for ref in result.get("evidence_refs", []) if isinstance(ref, str) and ref]
    if not refs:
        return False, "no evidence_refs"
    claimed = str(result.get("artifact_hash") or "")
    if not claimed:
        return False, "no artifact_hash"
    for ref in refs:
        path = (staging / ref.split("#", 1)[0]).resolve()
        if not under(path, staging) or not path.is_file():
            return False, f"evidence artifact is missing from staging: {ref}"
    if sha256((staging / refs[0].split("#", 1)[0]).resolve()) != claimed:
        return False, f"artifact_hash does not match {refs[0]}"
    return True, ""


def erc_summary(raw: dict) -> tuple[list[dict], dict]:
    violations = []
    for sheet in raw.get("sheets", []):
        if isinstance(sheet, dict):
            violations.extend(x for x in sheet.get("violations", []) if isinstance(x, dict))
    if isinstance(raw.get("violations"), list):
        violations.extend(x for x in raw["violations"] if isinstance(x, dict))
    by_severity: dict[str, int] = {}
    for item in violations:
        severity = str(item.get("severity", "unknown")).lower()
        by_severity[severity] = by_severity.get(severity, 0) + 1
    return violations, {"total": len(violations), "by_severity": by_severity}


def erc_policy_hash() -> str:
    encoded = json.dumps(ERC_RULE_POLICY, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def record_review_projection(staging: Path, report: dict) -> None:
    """Write the reviewed schematic's projection into the review and bind its hash.

    The sch2pcb gate diffs it against the schematic it is handed, so an edit that leaves the
    circuit alone does not need a new review. Only publication records it, because only a
    published review reaches the gate. A schematic KiCad cannot export gets no projection, and the
    gate then admits only the exact reviewed bytes.
    """
    schematic = Path(report["project"]["schematic_path"])
    if not schematic.is_file() or schematic_snapshot_sha256(schematic) != report["gate_result"]["input_hashes"]["schematic"]:
        return
    try:
        data = projection_bytes(schematic_projection(schematic))
    except Exception:  # noqa: BLE001 - any export failure leaves the review bound to bytes
        return
    write_bytes_atomic(staging / PROJECTION_FILE, data)
    report["gate_result"]["input_hashes"]["schematic_projection"] = sha256_ref(data)


def handoff_snapshot_basis(root: Path, schematic: Path, handoff_path: Path,
                           handoff: dict) -> tuple[str | None, str]:
    """How the handoff still speaks for the schematic on disk, or None and why not.

    ``exact`` when the bytes match. Either handoff also stays current through a presentation-only
    edit: the semantic handoff's recorded projection (a generation handoff's, through the
    semantic handoff it publishes) is diffed against the schematic (``field_projection``, or
    ``mechanical_additions`` for parts that join no net).
    """
    bound = handoff.get("project", {}).get("schematic_sha256", "")
    if not schematic.is_file():
        return None, "schematic does not exist"
    exact = bool(bound and bound == schematic_snapshot_sha256(schematic))
    if handoff.get("schema_version") != "sch_semantic_analysis_handoff.v1":
        if exact:
            return "exact", ""
        semantic = handoff.get("semantic_analysis") or {}
        semantic_path = (root / str(semantic.get("handoff_path") or "")).resolve()
        if not semantic.get("handoff_path") or not semantic_path.is_file():
            return None, "schematic hash no longer matches generation handoff"
        return handoff_snapshot_basis(root, schematic, semantic_path, load(semantic_path))
    try:
        status = handoff_circuit_status(schematic, handoff_path, handoff.get("project", {}))
    except ValueError as exc:
        return None, f"semantic handoff circuit cannot be compared: {exc}"
    if status["equivalent"]:
        return ("exact" if exact else "field_projection"), ""
    if status.get("mechanical_additions") is not None:
        return "mechanical_additions", ""
    return None, "semantic handoff is stale: " + (
        status.get("reason") or "the circuit changed since analysis ("
        + ", ".join(layer for layer in status["diff"]["changed_layers"]
                    if layer != "presentation") + ")")


def generation_connectivity_contract(handoff_path: Path, handoff: dict) -> tuple[Path, str] | None:
    """The connectivity contract a generation handoff's verification receipt binds, hash-checked.

    Review applies its ``expected_nc`` pins to the static NC rule exactly as generation's gates
    did. A semantic-analysis handoff binds no contract and returns None.
    """
    if handoff.get("schema_version") != "sch_generation_handoff.v1":
        return None
    receipt_ref = next((item for item in handoff.get("artifacts", [])
                        if item.get("kind") == "verification_receipt"), None)
    if receipt_ref is None:
        raise ValueError("generation handoff binds no verification_receipt")
    receipt_path = handoff_path.parent / str(receipt_ref.get("path"))
    if not receipt_path.is_file() or sha256(receipt_path) != receipt_ref.get("sha256"):
        raise ValueError("generation verification_receipt does not match its handoff hash")
    contract_sha256 = load(receipt_path).get("contract_sha256")
    contract_path = handoff_path.parent / "connectivity_contract.json"
    if not contract_path.is_file() or sha256(contract_path) != contract_sha256:
        raise ValueError("generation connectivity_contract.json does not match the "
                         "verification receipt's contract_sha256")
    return contract_path, contract_sha256


def normalize_erc_items(violations: list[dict], evidence_ref: str = "erc.raw.json") -> list[dict]:
    items = []
    for index, violation in enumerate(violations, 1):
        identity = erc_violation_identity(violation)
        rule, message = identity["rule_id"], identity["message"]
        objects, sheet_path = identity["objects"], identity["sheet_path"]
        digest = hashlib.sha256(json.dumps(violation, sort_keys=True).encode()).hexdigest()[:12]
        ambiguous = bool(violation.get("ambiguous_target")) or not objects
        policy = ERC_RULE_POLICY.get(rule, "forbidden")
        fix_kind = "add_no_connect" if rule == "pin_not_connected" and objects and not ambiguous else "manual_review"
        locations = violation.get("locations", [])
        if not isinstance(locations, list):
            locations = []
        items.append({
            "review_id": f"sch.erc.{rule}.{digest}",
            "rule_id": rule, "erc_code": rule,
            "source": "kicad_builtin", "level": "must", "severity": 1.0,
            "score_delta": 0,
            "object_scope": objects[0].get("kind", "schematic") if objects and isinstance(objects[0], dict) else "schematic",
            "objects": objects, "sheet_path": sheet_path,
            "category": "erc", "message": message,
            "reason": "Unresolved KiCad ERC violation.",
            "evidence": {"locations": locations, "mcp_refs": objects,
                         "raw_refs": [evidence_ref, f"erc:{index}"],
                         "render_refs": [], "source_refs": [], "confidence": 1.0},
            "blocking_level": "blocks_sch2pcb",
            "waiver_allowed": policy == "permitted" and bool(objects) and not ambiguous,
            "waiver_policy": policy, "ambiguous_target": ambiguous,
            "violation_fingerprint": erc_violation_fingerprint(violation),
            "suggested_fix_kind": fix_kind,
            "suggested_action": ("Resolve ambiguous object mapping before proposing a fix."
                                 if ambiguous else "Resolve and rerun ERC."),
        })
    return items


def _stale_finding_key(item: object) -> tuple[str, str] | None:
    """Return a stable key only for repeated snapshot/handoff freshness findings.

    Freshness findings from independent workers are useful as corroboration, but they should not
    multiply the review surface.  Keep unrelated findings and distinct stale causes separate.
    Hashes and paths are removed from the key so the same stale handoff is still collapsed when
    workers phrase the concrete artifact location differently.
    """
    if not isinstance(item, dict):
        return None
    detail_values = [item.get("category"), item.get("message"), item.get("reason")]
    text = " ".join(str(value) for value in detail_values if value is not None).casefold()
    if not text:
        text = str(item.get("rule_id") or "").casefold()
    if not any(marker in text for marker in STALE_FINDING_MARKERS):
        return None
    kind = "handoff" if "handoff" in text else "snapshot" if "snapshot" in text else "freshness"
    normalized = re.sub(r"sha256:[0-9a-f]{16,64}", "<hash>", text)
    normalized = re.sub(r"(?:[a-z]:)?[/\\][^\s,;]+", "<path>", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return kind, normalized


def dedupe_stale_review_items(items: list[dict]) -> list[dict]:
    """Collapse duplicate stale-handoff findings while retaining corroboration count."""
    output: list[dict] = []
    indexes: dict[tuple[str, str], int] = {}
    for item in items:
        key = _stale_finding_key(item)
        if key is None:
            output.append(item)
            continue
        existing_index = indexes.get(key)
        if existing_index is None:
            copied = dict(item)
            copied.pop("duplicate_count", None)
            indexes[key] = len(output)
            output.append(copied)
            continue
        existing = output[existing_index]
        existing["duplicate_count"] = int(existing.get("duplicate_count", 1)) + 1
    return output


def erc_suggested_fixes(items: list[dict]) -> list[dict]:
    fixes = []
    for item in items:
        if item.get("category") != "erc" or item.get("suggested_fix_kind") == "manual_review":
            continue
        objects = item.get("objects", [])
        if item.get("ambiguous_target") or not objects:
            continue
        fixes.append({
            "fix_id": "fix." + item["review_id"], "status": "suggested", "risk_level": "low",
            "source_review_ids": [item["review_id"]], "target": objects[0],
            "operation": item["suggested_fix_kind"], "parameters": {},
            "dry_run_supported": True, "requires_user_confirmation": False,
            "requires_recheck": ["schematic_graph", "netlist", "erc"], "blocked_reason": None,
        })
    return fixes


def schematic_erc_read_fingerprint(schematic: Path) -> str | None:
    """The circuit identity a waiver is approved for; None when KiCad cannot export it."""
    try:
        return read_fingerprint(schematic_projection(schematic), "erc.gate_resolved")
    except Exception:  # noqa: BLE001 - no fingerprint leaves every waiver ineffective
        return None


def apply_erc_waivers(items: list[dict], store: dict,
                      erc_read_fingerprint: str | None) -> tuple[list[dict], list[dict]]:
    """Apply only exact, approved, unexpired object/rule waivers for this circuit.

    A waiver binds the ERC read fingerprint, not the file bytes: moving a label or a symbol keeps
    the violation fingerprint (rule, message, objects, sheet) and the circuit, so the approval holds.
    """
    residual: list[dict] = []
    if not isinstance(store, dict) or store.get("schema_version") != "erc_waiver_store.v2":
        return items, [{"kind": "invalid_waiver_store", "reason": "unsupported schema_version"}]
    waivers = store.get("items", [])
    if not isinstance(waivers, list):
        return items, [{"kind": "invalid_waiver_store", "reason": "items must be an array"}]
    now_value = dt.datetime.now(dt.timezone.utc)
    for item in items:
        if item.get("category") != "erc":
            continue
        rule_id = str(item.get("rule_id") or item.get("erc_code") or "")
        objects = item.get("objects", [])
        local_scope = (
            isinstance(objects, list) and bool(objects)
            and all(isinstance(obj, dict) and obj.get("kind") not in {None, "", "schematic"}
                    and "*" not in json.dumps(obj, sort_keys=True) for obj in objects)
        )
        policy_permitted = ERC_RULE_POLICY.get(rule_id, "forbidden") == "permitted"
        item["waiver_policy"] = "permitted" if policy_permitted else "forbidden"
        item["waiver_allowed"] = policy_permitted and local_scope and not item.get("ambiguous_target")
        if not item["waiver_allowed"]:
            continue
        candidates = [waiver for waiver in waivers if isinstance(waiver, dict)
                      and waiver.get("rule_id") == item.get("rule_id")
                      and waiver.get("violation_fingerprint") == item.get("violation_fingerprint")]
        for waiver in candidates:
            reason = None
            if waiver.get("status") != "approved": reason = "waiver is not approved"
            elif waiver.get("policy_hash") != erc_policy_hash(): reason = "waiver policy hash is stale"
            elif erc_read_fingerprint is None: reason = "schematic circuit cannot be fingerprinted"
            elif waiver.get("erc_read_fingerprint") != erc_read_fingerprint:
                reason = "waiver was approved for another circuit"
            elif waiver.get("objects") != item.get("objects"): reason = "waiver object scope does not match"
            elif not str(waiver.get("reason") or "").strip(): reason = "waiver lacks a scoped reason"
            elif not waiver.get("evidence_refs"): reason = "waiver lacks evidence"
            elif not waiver.get("approved_by"): reason = "waiver lacks approval source"
            expiry = waiver.get("expires_at")
            if reason is None and expiry:
                try:
                    expires = dt.datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
                    if expires.tzinfo is None:
                        reason = "waiver expiry lacks timezone"
                    elif expires <= now_value:
                        reason = "waiver has expired"
                except ValueError:
                    reason = "waiver expiry is invalid"
            if reason is None:
                item["covered_by_waiver_id"] = waiver.get("waiver_id")
                item["waiver_evidence_refs"] = waiver.get("evidence_refs", [])
                item["waiver_reason"] = waiver.get("reason")
                break
            residual.append({"kind": "ineffective_waiver", "waiver_id": waiver.get("waiver_id"),
                             "review_id": item.get("review_id"), "reason": reason})
    return items, residual


def erc_mapping_closed(raw: list[dict], mapped: list[dict]) -> bool:
    """Mapped ERC may enrich raw violations but may never remove or substitute one."""
    def identity(item: dict) -> tuple[str, str]:
        rule = str(item.get("erc_code") or item.get("type") or item.get("rule_id") or "violation")
        message = str(item.get("description") or item.get("message") or rule)
        return rule, message
    return Counter(identity(item) for item in raw) == Counter(identity(item) for item in mapped)


def project_erc_policy_items(project: dict) -> list[dict]:
    """Compile project-level ignore/exclusion configuration into non-waivable blockers."""
    findings: list[tuple[str, str, object]] = []

    def visit(value: object, path: list[str]) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = [*path, str(key)]
                if str(key).casefold() == "erc_severities" and isinstance(child, dict):
                    for rule, severity in child.items():
                        if str(severity).casefold() in {"ignore", "ignored", "off", "disabled"}:
                            findings.append(("global_erc_rule_ignored", ".".join(child_path + [str(rule)]), severity))
                elif str(key).casefold() == "erc_exclusions" and isinstance(child, list) and child:
                    findings.append(("project_erc_exclusions_forbidden", ".".join(child_path), len(child)))
                visit(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, [*path, str(index)])

    visit(project, [])
    return [{
        "review_id": f"sch.erc.policy.{code}.{index}", "rule_id": code,
        "source": "custom_rule", "level": "must", "severity": 1.0,
        "object_scope": "schematic", "objects": [], "category": "erc",
        "message": f"Project ERC suppression is forbidden: {path}={value}",
        "reason": "ERC exceptions must be object/rule-scoped approved waivers, never project ignores.",
        "evidence": {"locations": [], "mcp_refs": [], "raw_refs": [path],
                     "render_refs": [], "source_refs": [], "confidence": 1.0},
        "blocking_level": "blocks_sch2pcb", "waiver_allowed": False,
        "waiver_policy": "forbidden", "ambiguous_target": False,
        "suggested_fix_kind": "manual_review",
        "suggested_action": "Remove the project suppression and rerun ERC.",
    } for index, (code, path, value) in enumerate(findings, 1)]


def preflight_decline_errors(value: object, snapshot_sha256: str) -> list[str]:
    """Validate a user-declined preflight scope record against the reviewed snapshot."""
    if not isinstance(value, dict):
        return ["preflight decline must be an object"]
    errors = []
    if value.get("schema_version") != PREFLIGHT_DECLINE_SCHEMA:
        errors.append("unsupported preflight decline schema_version")
    kind = value.get("scope_kind")
    if kind not in DECLINABLE_PREFLIGHT_SCOPES:
        errors.append(f"preflight scope is not user-declinable: {kind}")
    elif value.get("check_id") != DECLINABLE_PREFLIGHT_SCOPES[kind]:
        errors.append("preflight decline check_id does not match its scope")
    decline_id = value.get("decline_id")
    if not isinstance(decline_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", decline_id):
        errors.append("preflight decline_id is not a safe identifier")
    if value.get("snapshot_sha256") != snapshot_sha256:
        errors.append("preflight decline snapshot hash is stale")
    if not isinstance(value.get("packet_sha256"), str) or not preflight_result.HASH.fullmatch(
            value["packet_sha256"]):
        errors.append("preflight decline lacks a packet_sha256 binding")
    if (value.get("authority") or {}).get("kind") != "explicit_user_instruction":
        errors.append("preflight decline authority must be explicit_user_instruction")
    statement = value.get("user_statement")
    if (not isinstance(statement, str) or not statement.strip()
            or len(statement) > USER_STATEMENT_MAX_CHARS):
        errors.append("preflight decline must record the user's statement")
    scopes = value.get("unreviewed_scope_ids")
    if not isinstance(scopes, list) or not scopes or any(not isinstance(x, str) for x in scopes):
        errors.append("preflight decline must list the unreviewed scope ids")
    return errors


def compile_report(staging: Path) -> tuple[dict, list[str]]:
    errors: list[str] = []
    config = load(staging / "review_config.json")
    inputs = load(staging / "review_inputs.json")
    if config.get("schema_version") != "sch_review_config.v1":
        errors.append("unsupported review_config schema_version")
    if inputs.get("schema_version") != INPUT_SCHEMA:
        errors.append("unsupported review_inputs schema_version")
    review_id = config.get("review_id")
    if review_id != staging.name:
        errors.append("review_id must equal staging directory name")

    root = (staging / config.get("project_root", "")).resolve()
    schematic = resolve_in_root(root, config.get("schematic_path", ""), "schematic")
    handoff_path = resolve_in_root(root, config.get("handoff_path", ""), "handoff")
    erc_path = resolve_in_root(root, inputs.get("erc_report_path", ""), "ERC report")
    mapped_erc_value = inputs.get("mapped_erc_path")
    mapped_erc_path = resolve_in_root(root, mapped_erc_value, "mapped ERC") if mapped_erc_value else None
    waiver_store_value = inputs.get("waiver_store_path")
    waiver_store_path = resolve_in_root(root, waiver_store_value, "waiver store") if waiver_store_value else None
    netlist_value = inputs.get("netlist_path")
    netlist_path = resolve_in_root(root, netlist_value, "netlist") if netlist_value else None
    for label, path in (("schematic", schematic), ("handoff", handoff_path), ("ERC report", erc_path)):
        if not path.is_file(): errors.append(f"{label} does not exist: {path}")
    if netlist_path and not netlist_path.is_file(): errors.append(f"netlist does not exist: {netlist_path}")

    handoff = load(handoff_path) if handoff_path.is_file() else {}
    handoff_kind = config.get("handoff_kind") or handoff.get("schema_version") or "legacy_generation"
    handoff_id = config.get("handoff_id") or config.get("generation_id")
    generation_id = config.get("generation_id")
    if handoff_kind == "sch_semantic_analysis_handoff.v1":
        if handoff.get("analysis_id") != handoff_id:
            errors.append("analysis_id does not match semantic handoff")
    elif handoff.get("generation_id") != generation_id:
        errors.append("generation_id does not match handoff")
    current_hash = schematic_snapshot_sha256(schematic) if schematic.is_file() else ""
    bound_hash = handoff.get("project", {}).get("schematic_sha256", "")
    handoff_basis: str | None = None
    stale_reasons: list[str] = []
    if current_hash and bound_hash:
        handoff_basis, reason = handoff_snapshot_basis(root, schematic, handoff_path, handoff)
        if handoff_basis is None:
            stale_reasons.append(reason)
    stale = bool(stale_reasons)
    if not bound_hash: errors.append("handoff does not bind schematic_sha256")
    if handoff.get("schema_version") == "sch_generation_handoff.v1":
        freshness = inputs.get("freshness_evidence", {})
        if freshness.get("schematic_sha256") != current_hash:
            stale_reasons.append("review evidence is not bound to the current schematic hash")
        expected_topology = handoff.get("project", {}).get("topology_fingerprint")
        if not expected_topology or freshness.get("topology_fingerprint") != expected_topology:
            stale_reasons.append("topology fingerprint is missing or stale")
        artifact_by_kind = {item.get("kind"): item for item in handoff.get("artifacts", []) if isinstance(item, dict)}
        if not artifact_by_kind:
            stale_reasons.append("generation artifact closure is missing")
        for kind, artifact in artifact_by_kind.items():
            artifact_file = (handoff_path.parent / str(artifact.get("path", ""))).resolve()
            if not under(artifact_file, root) or not artifact_file.is_file() or sha256(artifact_file) != artifact.get("sha256"):
                stale_reasons.append(f"generation artifact is stale: {kind}")
        semantic = handoff.get("semantic_analysis")
        if not isinstance(semantic, dict):
            stale_reasons.append("semantic handoff binding is missing")
        else:
            semantic_file = (root / str(semantic.get("handoff_path", ""))).resolve()
            if (not under(semantic_file, root) or not semantic_file.is_file() or
                    sha256(semantic_file) != semantic.get("handoff_sha256")):
                stale_reasons.append("semantic handoff hash is stale")
            receipt_file = (handoff_path.parent / str(semantic.get("object_binding_receipt_path", ""))).resolve()
            if (not under(receipt_file, root) or not receipt_file.is_file() or
                    sha256(receipt_file) != semantic.get("object_binding_receipt_sha256")):
                stale_reasons.append("final object binding receipt hash is stale")
            else:
                receipt = load(receipt_file)
                if receipt.get("schematic_sha256") != bound_hash:
                    stale_reasons.append("final object binding receipt does not bind the generation snapshot")
        footprint_artifact = artifact_by_kind.get("footprint_assignment")
        if footprint_artifact:
            footprint_file = (handoff_path.parent / footprint_artifact["path"]).resolve()
            if footprint_file.is_file():
                current_index = freshness.get("library_index_hashes", {}).get("footprint")
                resources = freshness.get("library_resource_hashes", {})
                for index, assignment in enumerate(load(footprint_file).get("items", [])):
                    receipt = assignment.get("resolution_receipt", {}) if isinstance(assignment, dict) else {}
                    if receipt.get("validation_mode") == "trusted_global_binding_fingerprint_v1":
                        # A trusted binding pins resource content, not the whole library index.
                        current = (
                            resources.get("footprint", {}).get(str(receipt.get("footprint_lib_id"))),
                            resources.get("symbol", {}).get(str(receipt.get("symbol_lib_id"))),
                        )
                        pinned = (receipt.get("footprint_resource_sha256"),
                                  receipt.get("symbol_resource_sha256"))
                        if not all(current) or current != pinned:
                            stale_reasons.append(f"footprint resolution receipt is stale: items[{index}]")
                    elif (not current_index or assignment.get("library_index_hash") != current_index or
                            receipt.get("library_index_hash") != current_index):
                        stale_reasons.append(f"footprint resolution receipt is stale: items[{index}]")
                    if not receipt.get("datasheet_evidence_hash"):
                        stale_reasons.append(f"datasheet evidence hash is missing: items[{index}]")
        stale = bool(stale_reasons)
    elif handoff.get("schema_version") == "sch_semantic_analysis_handoff.v1":
        # The schematic is the analysed circuit (checked above, by bytes or projection); the
        # review evidence itself must be collected from the current bytes.
        freshness = inputs.get("freshness_evidence", {})
        if freshness.get("schematic_sha256") != current_hash:
            stale_reasons.append("review evidence is not bound to the current schematic hash")
        for artifact in handoff.get("artifacts", []):
            if not isinstance(artifact, dict):
                stale_reasons.append("semantic artifact reference is invalid")
                continue
            artifact_file = (handoff_path.parent / str(artifact.get("path", ""))).resolve()
            if not under(artifact_file, root) or not artifact_file.is_file() or sha256(artifact_file) != artifact.get("sha256"):
                stale_reasons.append(f"semantic artifact is stale: {artifact.get('kind')}")
        stale = bool(stale_reasons)

    erc_raw = load(erc_path) if erc_path.is_file() else {}
    violations, summary = erc_summary(erc_raw)
    mapped = load(mapped_erc_path) if mapped_erc_path and mapped_erc_path.is_file() else {}
    mapped_violations = mapped.get("violations") if isinstance(mapped.get("violations"), list) else violations
    if mapped_erc_path and not erc_mapping_closed(violations, mapped_violations):
        stale_reasons.append("mapped ERC evidence does not close over every raw violation")
        stale = True
        mapped_violations = violations
    evidence_ref = (str(mapped_erc_path.relative_to(staging)) if mapped_erc_path and under(mapped_erc_path, staging)
                    else "erc.raw.json")
    review_items = normalize_erc_items(mapped_violations, evidence_ref)
    project_value = str(config.get("project_path") or "").strip()
    project_path = (resolve_in_root(root, project_value, "project") if project_value
                    else schematic.with_suffix(".kicad_pro"))
    if project_path.is_file():
        review_items.extend(project_erc_policy_items(load(project_path)))
        recorded_project_hash = config.get("project_sha256")
        if recorded_project_hash and sha256(project_path) != recorded_project_hash:
            stale = True
            stale_reasons.append("project file changed after review initialization")
    else:
        # Without the project file the "no project-level ERC suppression" rule cannot run, so a
        # clean policy scan would be a claim the review never verified.
        review_items.append({
            "review_id": "sch.erc.policy.project_unreadable", "rule_id": "project_erc_policy_unverified",
            "source": "custom_rule", "level": "must", "severity": 1.0,
            "object_scope": "schematic", "objects": [], "category": "erc",
            "message": f"Project file is unavailable, so ERC suppression cannot be verified: {project_path}",
            "reason": "erc_severities and erc_exclusions live in the project file; without it the "
                      "review cannot show that no ERC rule was suppressed.",
            "evidence": {"locations": [], "mcp_refs": [], "raw_refs": [str(project_path)],
                         "render_refs": [], "source_refs": [], "confidence": 1.0},
            "blocking_level": "blocks_sch2pcb", "waiver_allowed": False,
            "waiver_policy": "forbidden", "ambiguous_target": False,
            "suggested_fix_kind": "manual_review",
            "suggested_action": "Bind the project file with --project-path and rerun the review.",
        })
    review_items.extend(x for x in inputs.get("review_items", []) if isinstance(x, dict))

    # Preflight artifacts are the single durable result surface for all delegated review scopes.
    # Validate their registry closure here as well as at ingest so publication cannot be made to
    # depend on a later mutation of staging.
    preflight_metadata = [x for x in inputs.get("preflight_results", []) if isinstance(x, dict)]
    preflight_report: list[dict] = []
    preflight_by_kind: dict[str, list[dict]] = {}
    for index, metadata in enumerate(preflight_metadata):
        label = f"preflight_results[{index}]"
        ref = metadata.get("artifact_ref")
        artifact = (staging / str(ref)).resolve() if isinstance(ref, str) else None
        if (artifact is None or not under(artifact, staging) or not artifact.is_file()
                or metadata.get("artifact_hash") != sha256(artifact)):
            stale_reasons.append(f"{label} artifact is missing or hash-mismatched")
            continue
        try:
            value = load(artifact)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            stale_reasons.append(f"{label} is not valid JSON: {exc}")
            continue
        result_max_bytes = 65536 if value.get("scope_kind") == "semantic_review" else 4096
        result_errors = preflight_result.validate_result(
            value, snapshot_sha256=current_hash, max_bytes=result_max_bytes,
        )
        if result_errors:
            stale_reasons.extend(f"{label}: {error}" for error in result_errors)
            continue
        if value.get("result_id") != metadata.get("result_id"):
            stale_reasons.append(f"{label} result_id does not match its metadata")
        if metadata.get("snapshot_sha256") != current_hash:
            stale_reasons.append(f"{label} snapshot hash is stale")
        if metadata.get("packet_sha256") and value.get("packet_sha256") != metadata.get("packet_sha256"):
            stale_reasons.append(f"{label} packet hash does not match its metadata")
        failure_review_id = f"sch.preflight.worker_failed.{value['result_id']}"
        if (value.get("worker_status") != "complete"
                or value.get("assessment") in {"unknown", "needs_user"}
                ) and not any(item.get("review_id") == failure_review_id for item in review_items):
            failure_reason = "; ".join(
                f"{item.get('code', 'worker_failure')}: {item.get('reason', '')}"
                for item in value.get("failures", []) if isinstance(item, dict)
            ) or "The required preflight result is incomplete."
            review_items.append({
                "review_id": failure_review_id, "source": "custom_rule", "level": "must",
                "severity": 1.0, "score_delta": 0, "object_scope": "schematic",
                "objects": [], "category": "unsupported",
                "message": f"Preflight worker did not provide a complete result: {value['result_id']}",
                "reason": failure_reason,
                "evidence": {"locations": [], "mcp_refs": [], "raw_refs": [ref],
                             "render_refs": [], "source_refs": [], "confidence": 1.0},
                "blocking_level": "blocks_sch2pcb", "waiver_allowed": False,
                "suggested_fix_kind": "manual_review",
                "suggested_action": "Recover the worker result or run this preflight scope serially.",
            })
        preflight_report.append({
            "result_id": value["result_id"], "scope_kind": value["scope_kind"],
            "artifact_ref": ref, "artifact_hash": metadata.get("artifact_hash"),
            "packet_sha256": value["packet_sha256"], "snapshot_sha256": value["snapshot_sha256"],
            "worker_status": value["worker_status"], "assessment": value["assessment"],
        })
        preflight_by_kind.setdefault(value["scope_kind"], []).append(value)

    # A user-declined scope is not a worker result. It binds the user's verbatim instruction to the
    # planned packet and snapshot, stays a blocking item, and is carried as a residual risk, so only
    # a separate hash-bound gate override can admit the review and the skip is never a silent pass.
    declines_report: list[dict] = []
    declined_by_kind: dict[str, dict] = {}
    decline_residuals: list[dict] = []
    decline_metadata = [x for x in inputs.get("preflight_declines", []) if isinstance(x, dict)]
    for index, metadata in enumerate(decline_metadata):
        label = f"preflight_declines[{index}]"
        ref = metadata.get("artifact_ref")
        artifact = (staging / str(ref)).resolve() if isinstance(ref, str) else None
        if (artifact is None or not under(artifact, staging) or not artifact.is_file()
                or metadata.get("artifact_hash") != sha256(artifact)):
            stale_reasons.append(f"{label} artifact is missing or hash-mismatched")
            continue
        value = load(artifact)
        decline_errors = preflight_decline_errors(value, current_hash)
        if decline_errors:
            stale_reasons.extend(f"{label}: {error}" for error in decline_errors)
            continue
        kind = value["scope_kind"]
        if preflight_by_kind.get(kind) or kind in declined_by_kind:
            stale_reasons.append(f"{label} scope has another result or decline: {kind}")
            continue
        declined_by_kind[kind] = value
        review_items.append({
            "review_id": f"sch.preflight.user_declined.{value['decline_id']}",
            "source": "custom_rule", "level": "must", "severity": 1.0, "score_delta": 0,
            "object_scope": "schematic", "objects": [], "category": "unsupported",
            "message": f"User declined the required preflight scope: {kind} ({value['check_id']})",
            "reason": value["user_statement"],
            "evidence": {"locations": [], "mcp_refs": [], "raw_refs": [ref],
                         "render_refs": [], "source_refs": [], "confidence": 1.0},
            "blocking_level": "blocks_sch2pcb", "waiver_allowed": False,
            "suggested_fix_kind": "manual_review",
            "suggested_action": "Run the scope, or record the user's decision with "
                                "confirm_sch_review_gate_override before PCB generation.",
        })
        declines_report.append({
            "decline_id": value["decline_id"], "scope_kind": kind, "check_id": value["check_id"],
            "artifact_ref": ref, "artifact_hash": metadata.get("artifact_hash"),
            "packet_sha256": value["packet_sha256"], "snapshot_sha256": value["snapshot_sha256"],
            "declined_at": value.get("declined_at"), "user_statement": value["user_statement"],
        })
        decline_residuals.append({
            "kind": "preflight_scope_declined_by_user", "scope_kind": kind,
            "check_id": value["check_id"], "decline_id": value["decline_id"],
            "artifact_ref": ref, "user_statement": value["user_statement"],
            "unreviewed_scope_ids": value["unreviewed_scope_ids"],
            "summary": (f"{value['check_id']} was not reviewed: the user explicitly declined it. "
                        "Design intent in the listed scopes is unverified."),
        })

    plan_ref = inputs.get("preflight_plan_path")
    preflight_plan: dict = {}
    if plan_ref:
        plan_path = (staging / str(plan_ref)).resolve()
        if (not under(plan_path, staging) or not plan_path.is_file()
                or inputs.get("preflight_plan_hash") != sha256(plan_path)):
            stale_reasons.append("preflight plan is missing or hash-mismatched")
        else:
            preflight_plan = load(plan_path)
            if preflight_plan.get("schema_version") != "preflight_plan.v1":
                stale_reasons.append("unsupported preflight plan schema")
            if preflight_plan.get("snapshot_sha256") != current_hash:
                stale_reasons.append("preflight plan snapshot hash is stale")
            for planned in preflight_plan.get("required_scopes", []):
                if not isinstance(planned, dict):
                    continue
                kind = planned.get("scope_kind")
                packet_ref = planned.get("packet_path")
                packet_digest = planned.get("packet_sha256")
                if not isinstance(packet_ref, str) or not isinstance(packet_digest, str):
                    stale_reasons.append(f"preflight plan scope lacks packet binding: {kind}")
                else:
                    packet_path = (staging / packet_ref).resolve()
                    if (not under(packet_path, staging) or not packet_path.is_file()
                            or sha256(packet_path) != packet_digest):
                        stale_reasons.append(f"preflight input packet is missing or hash-mismatched: {kind}")
                    for value in [*preflight_by_kind.get(kind, []),
                                  *([declined_by_kind[kind]] if kind in declined_by_kind else [])]:
                        if value.get("packet_sha256") != packet_digest:
                            stale_reasons.append(f"preflight result packet does not match plan: {kind}")
                if not preflight_by_kind.get(kind) and kind not in declined_by_kind:
                    review_items.append({
                        "review_id": f"sch.preflight.missing.{kind}", "source": "custom_rule",
                        "level": "must", "severity": 1.0, "score_delta": 0,
                        "object_scope": "schematic", "objects": [], "category": "unsupported",
                        "message": f"Required preflight scope has no result: {kind}",
                        "reason": "Deterministic suspicion requires an isolated result or serial fallback.",
                        "evidence": {"locations": [], "mcp_refs": [], "raw_refs": [str(plan_ref)],
                                     "render_refs": [], "source_refs": [], "confidence": 1.0},
                        "blocking_level": "blocks_sch2pcb", "waiver_allowed": False,
                        "suggested_fix_kind": "manual_review",
                        "suggested_action": "Run the planned preflight scope and ingest its preflight_result.v1.",
                    })
    review_items = dedupe_stale_review_items(review_items)
    stale = bool(stale_reasons)
    waiver_store = (load(waiver_store_path) if waiver_store_path and waiver_store_path.is_file()
                    else {"schema_version": "erc_waiver_store.v2", "items": []})
    review_items, waiver_residuals = apply_erc_waivers(
        review_items, waiver_store,
        schematic_erc_read_fingerprint(schematic) if waiver_store.get("items") else None)
    if any(item.get("kind") == "invalid_waiver_store" for item in waiver_residuals):
        stale_reasons.append("configured waiver store is invalid")
        stale = True
    unresolved_erc = [item for item in review_items if item.get("category") == "erc"
                      and item.get("blocking_level") in BLOCKING and not item.get("covered_by_waiver_id")]
    suggested_fixes = erc_suggested_fixes(review_items)
    suggested_fixes.extend(x for x in inputs.get("suggested_fixes", []) if isinstance(x, dict))
    check_results = [x for x in inputs.get("check_results", []) if isinstance(x, dict)]
    registry_path = staging / REGISTRY_FILE
    registry: dict = {}
    if registry_path.is_file():
        registry = load(registry_path)
        if registry.get("schema_version") != REGISTRY_SCHEMA:
            errors.append("unsupported check_registry schema_version")
    else:
        errors.append(f"{REGISTRY_FILE} is missing; the gate cannot take required checks from agent input")
    required = [str(x.get("check_id")) for x in registry.get("required_checks", [])
                if isinstance(x, dict) and x.get("check_id")]
    declared = [str(x) for x in inputs.get("required_checks", [])]
    if any(check_id not in required for check_id in declared):
        errors.append("review_inputs declares required checks that the registry does not own")
    by_id = {x.get("check_id"): x for x in check_results if isinstance(x.get("check_id"), str)}
    if "erc.gate_resolved" in by_id:
        by_id["erc.gate_resolved"]["status"] = "pass" if not unresolved_erc else "fail"
    covered = 0
    uncovered = []
    failed_checks = []
    declined_checks = []
    declined_check_ids = {value["check_id"] for value in declined_by_kind.values()}
    for check_id in required:
        result = by_id.get(check_id)
        if not result:
            uncovered.append(check_id); continue
        status = result.get("status")
        evidence_ok, evidence_problem = verify_evidence(staging, result)
        if not evidence_ok:
            result["evidence_verification"] = evidence_problem
        qualified = (result.get("provider_mode") == "qualified"
                     and check_id in result.get("coverage_claims", []) and evidence_ok)
        # "declined" covers a check only through a validated decline record for that check.
        if status == "declined" and check_id not in declined_check_ids:
            qualified = False
        if qualified and status in SATISFIED | {"fail", "declined"}:
            covered += 1
        else:
            uncovered.append(check_id)
        if status == "fail": failed_checks.append(check_id)
        if status == "declined": declined_checks.append(check_id)
    coverage = covered / len(required) if required else 0.0

    unsupported = [x for x in inputs.get("unsupported_features", []) if x]
    confirmations = [x for x in inputs.get("open_confirmations", []) if isinstance(x, dict)]
    blocking_confirmations = [x for x in confirmations if x.get("status") == "open" and x.get("blocking_level") in BLOCKING]
    blocking_items = [x for x in review_items if x.get("blocking_level") in BLOCKING and not x.get("covered_by_waiver_id")]
    if stale:
        status, reasons = "stale", list(dict.fromkeys(stale_reasons))
    elif unsupported:
        status, reasons = "unsupported", ["relevant unsupported schematic features remain"]
    elif blocking_confirmations:
        status, reasons = "needs_user", ["blocking confirmation requires a user decision"]
    elif (unresolved_erc or blocking_items or failed_checks or declined_checks or uncovered
          or coverage < 1.0):
        status, reasons = "fail", []
        if unresolved_erc: reasons.append(f"{len(unresolved_erc)} unresolved ERC violation(s)")
        if blocking_items and not unresolved_erc: reasons.append("blocking review items remain")
        if failed_checks: reasons.append("required checks failed: " + ", ".join(failed_checks))
        if declined_checks:
            reasons.append("required checks declined by user: " + ", ".join(declined_checks))
        if uncovered: reasons.append("required checks lack qualified passing evidence: " + ", ".join(uncovered))
    else:
        status, reasons = "pass", ["all deterministic gate conditions passed"]

    hashes = {"schematic": current_hash, "handoff": sha256(handoff_path) if handoff_path.is_file() else "",
              "erc": sha256(erc_path) if erc_path.is_file() else ""}
    if netlist_path and netlist_path.is_file(): hashes["netlist"] = sha256(netlist_path)
    if mapped_erc_path and mapped_erc_path.is_file(): hashes["mapped_erc"] = sha256(mapped_erc_path)
    if waiver_store_path and waiver_store_path.is_file(): hashes["waiver_store"] = sha256(waiver_store_path)
    if plan_ref and preflight_plan:
        hashes["preflight_plan"] = sha256((staging / str(plan_ref)).resolve())
    for item in preflight_report:
        hashes[f"preflight:{item['result_id']}"] = item["artifact_hash"]
    for item in declines_report:
        hashes[f"preflight_decline:{item['decline_id']}"] = item["artifact_hash"]
    hashes["erc_rule_policy"] = erc_policy_hash()
    if under(erc_path, staging):
        raw_report_ref = str(erc_path.relative_to(staging))
    elif under(erc_path, root):
        raw_report_ref = str(erc_path.relative_to(root))
    else:
        raw_report_ref = None
    report = {
        "schema_version": REPORT_SCHEMA,
        "project": {"project_path": config.get("project_path", ""),
                    "schematic_path": str(schematic), "sheet_scope": inputs.get("sheet_scope", "single_sheet"),
                    "reviewed_at": now(), "generation_id": generation_id, "handoff_kind": handoff_kind,
                    "handoff_id": handoff_id, "review_id": review_id},
        "tooling": inputs.get("tooling", {"mcp_runtime_checked": False, "available_tools": [], "missing_tools": [], "fallbacks_used": []}),
        "gate_result": {"status": status, "sch2pcb_allowed": status == "pass", "reasons": reasons,
                        "handoff_freshness_basis": handoff_basis,
                        "input_hashes": hashes,
                        "registry_hash": sha256(registry_path) if registry_path.is_file() else "",
                        "rule_config_hash": inputs.get("rule_config_hash") or erc_policy_hash(),
                        "provider_versions": inputs.get("provider_versions", {}),
                        "required_check_coverage": coverage},
        "erc": {"clean": not violations, "summary": summary, "raw_report_ref": raw_report_ref},
        "review_items": review_items, "required_checks": required, "check_results": check_results,
        "provider_results": inputs.get("provider_results", []), "suggested_fixes": suggested_fixes,
        "preflight_plan": preflight_plan,
        "preflight_results": preflight_report,
        "preflight_declines": declines_report,
        "open_confirmations": confirmations, "unsupported_features": unsupported,
        "residual_risks": [*inputs.get("residual_risks", []), *waiver_residuals,
                           *decline_residuals],
        "diagnostic_channels": inputs.get("diagnostic_channels", {
            "cli_erc_clean": not violations, "library_resolution_clean": None,
            "gui_editor_diagnostics_clean": None, "gui_snapshot_matches_disk": None,
        }),
        "editor_state": inputs.get("editor_state", {}),
    }
    return report, errors


def init(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    schematic = resolve_in_root(root, args.schematic, "schematic")
    handoff = resolve_in_root(root, args.handoff, "handoff")
    handoff_data = load(handoff)
    basis, reason = handoff_snapshot_basis(root, schematic, handoff, handoff_data)
    if basis is None:
        raise ValueError(reason)
    handoff_kind = handoff_data.get("schema_version")
    if handoff_kind == "sch_semantic_analysis_handoff.v1":
        handoff_id = handoff_data.get("analysis_id")
        generation_id = None
    else:
        handoff_kind = handoff_kind or "sch_generation_handoff.v1"
        generation_id = args.generation_id or handoff_data.get("generation_id")
        handoff_id = generation_id
    if not handoff_id: raise ValueError("handoff does not declare generation_id or analysis_id")
    review_id = args.review_id or f"review-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    staging = root / ".kicad-auto" / "review-staging" / review_id
    staging.mkdir(parents=True, exist_ok=False)
    project_config = args.project_path or ""
    project_file = (resolve_in_root(root, project_config, "project") if project_config
                    else schematic.with_suffix(".kicad_pro"))
    write_json_atomic(staging / "review_config.json", {
        "schema_version": "sch_review_config.v1", "review_id": review_id,
        "generation_id": generation_id, "handoff_kind": handoff_kind, "handoff_id": handoff_id,
        "project_root": "../../..",
        "project_path": (project_config or (str(project_file.relative_to(root))
                                            if project_file.is_file() else "")),
        "project_sha256": sha256(project_file) if project_file.is_file() else "",
        "schematic_path": str(schematic.relative_to(root)),
        "handoff_path": str(handoff.relative_to(root)),
    })
    write_json_atomic(staging / REGISTRY_FILE, {
        "schema_version": REGISTRY_SCHEMA, "registry_version": "hierarchy-v1",
        "required_checks": CORE_REQUIRED_CHECKS,
    })
    write_json_atomic(staging / "review_inputs.json", {
        "schema_version": INPUT_SCHEMA, "erc_report_path": "", "mapped_erc_path": None,
        "netlist_path": None,
        "tooling": {"mcp_runtime_checked": False, "available_tools": [], "missing_tools": [], "fallbacks_used": []},
        "registry_hash": "", "rule_config_hash": "", "provider_versions": {},
        "preflight_plan_path": None, "preflight_plan_hash": "", "preflight_results": [],
        "preflight_declines": [],
        "required_checks": [], "check_results": [], "review_items": [], "provider_results": [],
        "suggested_fixes": [], "open_confirmations": [], "unsupported_features": [], "residual_risks": [],
        "waiver_store_path": (".kicad-auto/confirmations/waivers.json"
                              if (root / ".kicad-auto/confirmations/waivers.json").is_file() else None),
    })
    print(staging)
    return 0


def validate(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    report, errors = compile_report(staging)
    if not errors: write_json_atomic(staging / "sch_review.json", report)
    print(json.dumps({"ok": not errors, "errors": errors, "report": report}, ensure_ascii=False, indent=2))
    return 0 if not errors else 2


def publish(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    report, errors = compile_report(staging)
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, indent=2), file=sys.stderr); return 2
    record_review_projection(staging, report)
    write_json_atomic(staging / "sch_review.json", report)
    config = load(staging / "review_config.json")
    root = (staging / config["project_root"]).resolve()
    destination = root / ".kicad-auto" / "reviews" / config["review_id"]
    if destination.exists(): raise FileExistsError(f"published review exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Copy then swap, so publication is atomic and the staging area stays inspectable after it,
    # matching pcb-review. Cleanup owns removing staging, not publication.
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    shutil.copytree(staging, temporary)
    os.replace(temporary, destination)
    print(destination)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init")
    p.add_argument("--project-root", required=True); p.add_argument("--schematic", required=True)
    p.add_argument("--handoff", required=True); p.add_argument("--project-path")
    p.add_argument("--generation-id"); p.add_argument("--review-id"); p.set_defaults(func=init)
    for name, func in (("validate", validate), ("publish", publish)):
        p = sub.add_parser(name); p.add_argument("--staging", required=True); p.set_defaults(func=func)
    args = parser.parse_args()
    try: return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr); return 2


if __name__ == "__main__":
    raise SystemExit(main())
