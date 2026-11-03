#!/usr/bin/env python3
"""Compile, validate, and atomically publish immutable PCB review bundles."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import shutil
import uuid
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    CHECK_STATUSES, dependency_drift, required_checks, review_dependencies,
    file_sha256 as sha256, read_json_object as load, write_json_atomic,
    is_within as under, resolve_within as resolve_in_root, is_blocking_violation,
    footprint_intrinsic_reference,
)


def _sibling_script(name: str):
    spec = importlib.util.spec_from_file_location(f"pcb_review_{name}",
                                                  Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


parity = _sibling_script("schematic_parity")

REPORT_SCHEMA = "pcb_review.v1"
INPUT_SCHEMA = "pcb_review_inputs.v1"
CONFIG_SCHEMA = "pcb_review_config.v1"
REGISTRY_SCHEMA = "pcb_review_check_registry.v2"
REGISTRY_FILE = "check_registry.json"
LEVELS = {"must", "should"}
BLOCKING = {"blocks_generation", "blocks_release"}
# How the scoped review work ran: ``parallel`` (fresh-context workers), ``serial`` (no launcher or
# a failed dispatch; ``serial_scopes`` names what ran inline), ``unrecorded`` (the init default).
DELEGATION_MODES = {"unrecorded", "parallel", "serial"}


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def verify_evidence(staging: Path, result: dict) -> tuple[bool, str]:
    """Confirm a check result points at a real staged artifact with the hash it claims.

    Check results arrive in agent-written `review_inputs.json`. Without this, a hand-authored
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
    primary = (staging / refs[0].split("#", 1)[0]).resolve()
    if sha256(primary) != claimed:
        return False, f"artifact_hash does not match {refs[0]}"
    return True, ""


def design_rules_source(board: Path, project: Path | None) -> str:
    """KiCad reads design rules from files beside the board; without them DRC uses its defaults."""
    if project and project.is_file() and project.resolve() == board.with_suffix(".kicad_pro").resolve():
        return "project"
    return "kicad_defaults"


def dependency_staleness(registry: dict, board: Path) -> tuple[dict, str]:
    """(recomputed dependencies, stale reason or "") of ``board`` against the registry's record.

    The registry binds the fingerprint of every input the review reads and of the check policy at
    ``init``; resume (the runner), compile and publication recompute it, so a changed board, rule,
    semantic handoff, signal path, stackup or policy stales the review.
    """
    current = review_dependencies(board)
    drift = dependency_drift(registry.get("dependencies") or {}, current)
    return current, ("review dependencies changed after initialization: " + ", ".join(drift)
                     if drift else "")


def gate_outcome(check_id: str, result: dict) -> str:
    """``ok``, ``blocks`` or a format problem for one required check's result.

    ``pass``/``not_applicable`` (with its reason) satisfy the gate; ``fail`` and ``unknown`` block
    when the result's ``level`` is ``must`` and are reported otherwise, so a check whose findings
    are only ``should`` never blocks.
    """
    status, level = result.get("status"), result.get("level")
    if status not in CHECK_STATUSES:
        return f"{check_id}: unsupported status {status!r}"
    if level is not None and level not in LEVELS:
        return f"{check_id}: unsupported level {level!r}"
    if status == "not_applicable" and not result.get("reason"):
        return f"{check_id}: not_applicable needs a reason"
    return "blocks" if status in {"fail", "unknown"} and level == "must" else "ok"


DRC_REPORT_KEYS = ("violations", "drc_violations", "unconnected_items", "schematic_parity")


def drc_entries(raw: dict) -> list[tuple[int, str, dict]]:
    """Every raw DRC entry as (1-based index, report key, entry); `#violation-N` uses the index."""
    entries: list[tuple[int, str, dict]] = []
    for key in DRC_REPORT_KEYS:
        value = raw.get(key, [])
        for item in value if isinstance(value, list) else []:
            if isinstance(item, dict):
                entries.append((len(entries) + 1, key, item))
    return entries


def extract_drc_violations(raw: dict) -> list[dict]:
    return [item for _, _, item in drc_entries(raw)]


WARNING_ACTIONS = {
    "lib_footprint_issues": "project library table does not include the footprint's library; "
                            "informational for fabrication",
}
SILK_ACTION = "optional: plan_pcb_silkscreen_cleanup on user request"
SAMPLE_LIMIT = 5
#: `pcb.assembly.body_spacing` default; `init --min-body-gap-mm` overrides it per review.
DEFAULT_MIN_BODY_GAP_MM = 0.2
BODY_SPACING_PREFIX = "pcb.assembly.body_spacing."
#: KiCad names a footprint item "Segment of U6 on F.Silkscreen"; the reference follows "of".
_FOOTPRINT_OF = re.compile(r"\bof\s+(\S+?)(?:\s+on\s|\s*$)")


def violation_rule(item: dict) -> str:
    return str(item.get("type") or item.get("rule_id") or "violation")


def violation_severity(item: dict) -> str:
    return str(item.get("severity") or "error").lower()


DrcEntries = list[tuple[int, dict]]


#: Beside the raw DRC report: the footprint-ownership index of the board it checked
#: (``footprint_item_owners``), so a finding is placed inside a footprint by uuid.
DRC_OWNERS_NAME = "drc.footprint_owners.json"


def drc_footprint_owners(drc_path: Path | None) -> dict:
    """The ownership index written beside ``drc_path``; none places nothing (fail closed)."""
    path = drc_path.with_name(DRC_OWNERS_NAME) if drc_path else None
    return load(path) if path and path.is_file() else {}


def split_drc_violations(raw: dict, owners: dict) -> tuple[DrcEntries, DrcEntries, DrcEntries]:
    """Split raw DRC entries into (errors, footprint_intrinsic, warnings) with 1-based raw indexes.

    The index follows `extract_drc_violations` order so `#violation-N` raw refs stay stable.
    Severity follows the MCP gate rule (`is_blocking_violation`).  Unconnected items are always
    errors, whatever severity KiCad reports for them -- including a zone cited against itself,
    which is one pour split into disconnected islands, exactly as the MCP gates count it.
    Schematic parity entries belong to `pcb.schematic.parity`, which grades them by type rather
    than by KiCad's default `warning`, so they are left out here.  An error-severity violation
    inside one footprint (`footprint_intrinsic_reference`) came with the input footprint, not
    from the board, and is reported apart from the errors as a library footprint defect.
    """
    errors: DrcEntries = []
    intrinsic: DrcEntries = []
    warnings: DrcEntries = []
    for index, key, item in drc_entries(raw):
        if key == "schematic_parity":
            continue
        if key == "unconnected_items":
            errors.append((index, item))
        elif not is_blocking_violation(item):
            warnings.append((index, item))
        else:
            (intrinsic if footprint_intrinsic_reference(item, owners) else errors).append((index, item))
    return errors, intrinsic, warnings


def drc_summary(violations: list[dict]) -> dict:
    by_severity: dict[str, int] = {}
    by_rule: dict[str, int] = {}
    for item in violations:
        severity = str(item.get("severity", "unknown")).lower()
        rule = str(item.get("type") or item.get("rule_id") or "unknown")
        by_severity[severity] = by_severity.get(severity, 0) + 1
        by_rule[rule] = by_rule.get(rule, 0) + 1
    return {"total": len(violations), "by_severity": by_severity, "by_rule": by_rule}


def drc_block(raw: dict, owners: dict, raw_ref: str, rules_source: str) -> dict:
    errors, intrinsic, warnings = split_drc_violations(raw, owners)
    counts: dict[tuple[str, str], int] = {}
    for group, severity in ((errors, "error"), (intrinsic, "footprint_intrinsic"),
                            (warnings, None)):
        for _, item in group:
            key = (violation_rule(item), severity or violation_severity(item))
            counts[key] = counts.get(key, 0) + 1
    return {"clean": not errors, "error_count": len(errors), "warning_count": len(warnings),
            "footprint_intrinsic_count": len(intrinsic),
            "schematic_parity_count": sum(1 for _, key, _ in drc_entries(raw)
                                          if key == "schematic_parity"),
            "by_type": [{"type": rule, "severity": severity, "count": count}
                        for (rule, severity), count in sorted(counts.items())],
            "summary": drc_summary(extract_drc_violations(raw)),
            "raw_report_ref": raw_ref or None, "design_rules_source": rules_source}


def silk_overlap_pair(violation: dict) -> frozenset[str] | None:
    """The two footprint references a silk_overlap warning names, when they differ."""
    if violation_rule(violation) != "silk_overlap":
        return None
    refs = []
    for item in violation.get("items", []):
        match = _FOOTPRINT_OF.search(str(item.get("description") or "")) \
            if isinstance(item, dict) else None
        refs.append(match.group(1) if match else "")
    pair = frozenset(refs)
    return pair if len(refs) == 2 and len(pair) == 2 and "" not in pair else None


def body_spacing_silk_items(promoted: dict[frozenset[str], list[tuple[int, dict]]],
                            body_pairs: dict[frozenset[str], list[str]], raw_ref: str,
                            bodies_ref: str) -> list[dict]:
    """Silk overlaps between two parts whose bodies are within the assembly minimum.

    They are the visible symptom of `pcb.assembly.body_spacing`, not cosmetic silk, and block
    release with it: the SC035HGS adapter's 18 U-U silk_overlap warnings were filed as cosmetic
    while JLCPCB rejected the same parts for touching bodies.
    """
    items = []
    for pair, members in sorted(promoted.items(), key=lambda item: body_pairs[item[0]]):
        refs = body_pairs[pair]
        spacing_id = BODY_SPACING_PREFIX + "-".join(refs)
        items.append({
            "review_id": f"pcb.drc.warning.silk_overlap.{'-'.join(refs)}",
            "source": "kicad_builtin", "level": "must", "severity": 1.0, "score_delta": 0,
            "object_scope": "footprint",
            "objects": [obj for _, violation in members[:SAMPLE_LIMIT]
                        for obj in violation.get("items", [])],
            "category": "drc",
            "message": (f"{len(members)} KiCad silk_overlap warning(s) between {refs[0]} and "
                        f"{refs[1]}, whose component bodies are closer than the assembly minimum "
                        f"({spacing_id})."),
            "reason": "Silk overlap between two parts whose bodies are too close is a placement "
                      "defect, not cosmetic silk.",
            "evidence": {"locations": [], "layers": [], "nets": [],
                         "raw_refs": [f"{raw_ref}#violation-{index}" for index, _ in members],
                         "render_refs": [], "source_refs": [bodies_ref], "confidence": 1.0,
                         "body_spacing_review_id": spacing_id},
            "blocking_level": "blocks_release", "waiver_allowed": True,
            "suggested_fix_kind": "footprint_move",
            "suggested_action": f"Move {refs[0]} or {refs[1]} until {spacing_id} passes; silkscreen "
                                "cleanup does not fix this.",
        })
    return items


def footprint_intrinsic_items(intrinsic: DrcEntries, owners: dict, raw_ref: str) -> list[dict]:
    """One `pcb.drc.footprint_intrinsic.<ref>.<type>` item per footprint and violation type.

    Every cited item belongs to that footprint, which generation only moves whole, so the defect
    came with the input footprint (its library) or with the board rule it is checked against.
    It is reported apart from the generation's defects and does not block release.
    """
    groups: dict[tuple[str, str], DrcEntries] = {}
    for index, violation in intrinsic:
        key = (footprint_intrinsic_reference(violation, owners) or "", violation_rule(violation))
        groups.setdefault(key, []).append((index, violation))
    items = []
    for (reference, rule), members in sorted(groups.items()):
        first = members[0][1]
        items.append({
            "review_id": f"pcb.drc.footprint_intrinsic.{reference}.{rule}",
            "source": "kicad_builtin", "level": "should", "severity": 0.5, "score_delta": 0,
            "object_scope": "footprint",
            "objects": [obj for _, violation in members[:SAMPLE_LIMIT]
                        for obj in violation.get("items", [])],
            "category": "library_footprint",
            "message": f"{len(members)} KiCad DRC error(s) of type {rule} inside footprint "
                       f"{reference}: " + str(first.get("description") or rule),
            "reason": f"Every cited item belongs to {reference} itself; the defect came with the "
                      "input footprint, not with this board's placement or copper.",
            "evidence": {"locations": [], "layers": [], "nets": [],
                         "raw_refs": [f"{raw_ref}#violation-{index}" for index, _ in members],
                         "render_refs": [], "source_refs": [], "confidence": 1.0,
                         "footprint_reference": reference},
            "blocking_level": "non_blocking", "waiver_allowed": True,
            "suggested_fix_kind": "library_footprint",
            "suggested_action": f"Fix {reference}'s footprint in its library or swap it; for a "
                                "rule-limited gap, ask the user whether to relax the board rule.",
        })
    return items


def normalize_drc_items(raw: dict, owners: dict, raw_ref: str,
                        body_pairs: dict[frozenset[str], list[str]] | None = None,
                        bodies_ref: str = "") -> list[dict]:
    """Error items, one library footprint item per (reference, type), one non-blocking item per
    warning type, and the body-spacing silk overlaps.

    ``body_pairs`` maps each reference pair `pcb.assembly.body_spacing` failed to its ordered
    references; ``None`` when the spacing was not measured, and the silk warnings keep their
    plain warning grade.
    """
    errors, intrinsic, warnings = split_drc_violations(raw, owners)
    items = []
    for index, violation in errors:
        rule = violation_rule(violation)
        message = str(violation.get("description") or violation.get("message") or rule)
        digest = hashlib.sha256(json.dumps(violation, sort_keys=True).encode()).hexdigest()[:12]
        items.append({
            "review_id": f"pcb.drc.{rule}.{digest}",
            "source": "kicad_builtin", "level": "must", "severity": 1.0,
            "score_delta": 0, "object_scope": "board", "objects": violation.get("items", []),
            "category": "drc", "message": message,
            "reason": "Unresolved KiCad DRC error-severity violation.",
            "evidence": {"locations": violation.get("locations", []), "layers": [], "nets": [],
                         "raw_refs": [f"{raw_ref}#violation-{index}"], "render_refs": [],
                         "source_refs": [], "confidence": 1.0},
            "blocking_level": "blocks_release", "waiver_allowed": False,
            "suggested_fix_kind": "manual_review",
            "suggested_action": "Resolve the violation and rerun affected PCB checks.",
        })
    items.extend(footprint_intrinsic_items(intrinsic, owners, raw_ref))
    groups: dict[str, list[tuple[int, dict]]] = {}
    promoted: dict[frozenset[str], list[tuple[int, dict]]] = {}
    for index, violation in warnings:
        pair = silk_overlap_pair(violation) if body_pairs else None
        if pair in (body_pairs or {}):
            promoted.setdefault(pair, []).append((index, violation))
            continue
        groups.setdefault(violation_rule(violation), []).append((index, violation))
    for rule, members in sorted(groups.items()):
        samples = [obj for _, violation in members[:SAMPLE_LIMIT]
                   for obj in violation.get("items", [])]
        first = members[0][1]
        items.append({
            "review_id": f"pcb.drc.warning.{rule}", "source": "kicad_builtin", "level": "info",
            "severity": 0.0, "score_delta": 0, "object_scope": "board", "objects": samples,
            "category": "drc",
            "message": f"{len(members)} KiCad DRC {violation_severity(first)}(s) of type {rule}: "
                       + str(first.get("description") or first.get("message") or rule),
            "reason": ("None of these overlaps is between two parts whose bodies are closer "
                       "than the assembly minimum (pcb.assembly.body_spacing); cosmetic, never a "
                       "release blocker."
                       if rule == "silk_overlap" and body_pairs is not None else
                       "Warning-severity DRC finding; reported, never a release blocker."),
            "evidence": {"locations": [], "layers": [], "nets": [],
                         "raw_refs": [f"{raw_ref}#violation-{index}" for index, _ in members],
                         "render_refs": [], "source_refs": [], "confidence": 1.0},
            "blocking_level": "non_blocking", "waiver_allowed": True,
            "suggested_fix_kind": "silkscreen_cleanup" if rule.startswith("silk_") else "none",
            "suggested_action": SILK_ACTION if rule.startswith("silk_") else WARNING_ACTIONS.get(
                rule, "informational; no release action required"),
        })
    items.extend(body_spacing_silk_items(promoted, body_pairs or {}, raw_ref, bodies_ref))
    return items


def compile_report(staging: Path) -> tuple[dict, list[str]]:
    errors: list[str] = []
    config = load(staging / "review_config.json")
    inputs = load(staging / "review_inputs.json")
    if config.get("schema_version") != CONFIG_SCHEMA:
        errors.append("unsupported review_config schema_version")
    if inputs.get("schema_version") != INPUT_SCHEMA:
        errors.append("unsupported review_inputs schema_version")
    if config.get("review_id") != staging.name:
        errors.append("review_id must equal staging directory name")
    delegation = (inputs.get("tooling") or {}).get("delegation")
    if delegation is not None and not (
            isinstance(delegation, dict) and delegation.get("mode") in DELEGATION_MODES
            and isinstance(delegation.get("serial_scopes", []), list)):
        errors.append("tooling.delegation must be {mode: parallel|serial|unrecorded, "
                      "serial_scopes: [...]}")

    root = (staging / config.get("project_root", "")).resolve()
    board = resolve_in_root(root, config.get("board_path", ""), "board")
    project_value = config.get("project_path")
    project = resolve_in_root(root, project_value, "project") if project_value else None
    if not board.is_file():
        errors.append(f"board does not exist: {board}")
    if project and not project.is_file():
        errors.append(f"project does not exist: {project}")

    registry_path = staging / REGISTRY_FILE
    registry: dict = {}
    if registry_path.is_file():
        registry = load(registry_path)
        if registry.get("schema_version") != REGISTRY_SCHEMA:
            errors.append("unsupported check_registry schema_version")
    else:
        errors.append(f"{REGISTRY_FILE} is missing; the gate cannot take required checks from agent input")
    current_board_hash = sha256(board) if board.is_file() else ""
    dependencies: dict = {}
    stale, stale_reason = False, ""
    if board.is_file() and registry:
        try:
            dependencies, stale_reason = dependency_staleness(registry, board)
        except (OSError, ValueError) as exc:
            errors.append(f"review dependencies cannot be read: {exc}")
        stale = bool(stale_reason)
    if not stale:
        schematic_fresh, schematic_reason = parity.freshness(root, config)
        if not schematic_fresh:
            stale, stale_reason = True, schematic_reason
    drc_value = inputs.get("drc_report_path")
    drc_path = resolve_in_root(root, drc_value, "DRC report") if drc_value else None
    graph_value = inputs.get("pcb_graph_path")
    graph_path = resolve_in_root(root, graph_value, "PCB graph") if graph_value else None
    if not drc_path or not drc_path.is_file():
        errors.append("DRC report is missing")
    if not graph_path or not graph_path.is_file():
        errors.append("PCB graph is missing")
    drc_raw = load(drc_path) if drc_path and drc_path.is_file() else {}
    graph_raw = load(graph_path) if graph_path and graph_path.is_file() else {}
    bodies_value = inputs.get("assembly_bodies_path")
    bodies_path = resolve_in_root(root, bodies_value, "assembly bodies") if bodies_value else None
    if bodies_path and not bodies_path.is_file():
        errors.append("assembly body spacing artifact is missing")
    bodies_raw = load(bodies_path) if bodies_path and bodies_path.is_file() else {}
    body_pairs = ({frozenset(row["refs"]): list(row["refs"]) for row in bodies_raw["violations"]}
                  if bodies_raw.get("status") == "ok" else None)
    bodies_ref = (str(bodies_path.relative_to(staging))
                  if bodies_path and under(bodies_path, staging) else str(bodies_value or ""))
    triage_value = inputs.get("triage_path")
    triage_path = resolve_in_root(root, triage_value, "region triage") if triage_value else None
    if not triage_path or not triage_path.is_file():
        errors.append("region triage is missing")
    triage_raw = load(triage_path) if triage_path and triage_path.is_file() else {}
    owners = drc_footprint_owners(drc_path)
    drc_errors, _, _ = split_drc_violations(drc_raw, owners)
    raw_ref = str(drc_path.relative_to(staging)) if drc_path and under(drc_path, staging) else str(drc_value or "")
    review_items = normalize_drc_items(drc_raw, owners, raw_ref, body_pairs, bodies_ref)
    review_items.extend(item for item in inputs.get("review_items", []) if isinstance(item, dict))

    required = [str(item) for item in registry.get("required_checks", []) if item]
    declared = [str(item) for item in inputs.get("required_checks", [])]
    if any(check_id not in required for check_id in declared):
        errors.append("review_inputs declares required checks that the registry does not own")

    results = [item for item in inputs.get("check_results", []) if isinstance(item, dict)]
    by_id = {item.get("check_id"): item for item in results if isinstance(item.get("check_id"), str)}
    for result in results:
        outcome = gate_outcome(str(result.get("check_id")), result)
        if outcome not in {"ok", "blocks"}:
            errors.append(outcome)
    covered = 0
    uncovered: list[str] = []
    failed: list[str] = []
    undecided: list[str] = []
    for check_id in required:
        result = by_id.get(check_id)
        if not result:
            uncovered.append(check_id)
            continue
        claims = result.get("coverage_claims", [])
        evidence_ok, evidence_problem = verify_evidence(staging, result)
        qualified = result.get("provider_mode") == "qualified" and check_id in claims and evidence_ok
        if not evidence_ok:
            result["evidence_verification"] = evidence_problem
        if not qualified:
            uncovered.append(check_id)
            continue
        covered += 1
        if gate_outcome(check_id, result) == "blocks":
            (failed if result["status"] == "fail" else undecided).append(check_id)
    coverage = covered / len(required) if required else 0.0

    unsupported = [item for item in inputs.get("unsupported_features", []) if item]
    confirmations = [item for item in inputs.get("open_confirmations", []) if isinstance(item, dict)]
    blocking_confirmations = [item for item in confirmations if item.get("status") == "open"
                              and item.get("blocking_level") in BLOCKING]
    blocking_items = [item for item in review_items if item.get("blocking_level") in BLOCKING
                      and not item.get("covered_by_waiver_id")]

    if stale:
        status, reasons = "stale", [stale_reason]
    elif unsupported:
        status, reasons = "unsupported", ["relevant unsupported PCB features remain"]
    elif blocking_confirmations:
        status, reasons = "needs_user", ["blocking confirmation requires a user decision"]
    elif drc_errors or blocking_items or failed or undecided or uncovered or coverage < 1.0:
        status, reasons = "fail", []
        if drc_errors:
            reasons.append(f"{len(drc_errors)} unresolved DRC error(s)")
        if blocking_items and not drc_errors:
            reasons.append("blocking PCB review items remain")
        if failed:
            reasons.append("required checks failed: " + ", ".join(failed))
        if undecided:
            reasons.append("required checks could not decide a must-level object: "
                           + ", ".join(undecided))
        if uncovered:
            reasons.append("required checks lack qualified evidence: " + ", ".join(uncovered))
    else:
        status, reasons = "pass", ["all deterministic PCB gate conditions passed"]

    hashes = {"board": current_board_hash, **(dependencies.get("inputs") or {})}
    if project and project.is_file():
        hashes["project"] = sha256(project)
    if drc_path and drc_path.is_file():
        hashes["drc"] = sha256(drc_path)
    if graph_path and graph_path.is_file():
        hashes["pcb_graph"] = sha256(graph_path)
    if bodies_path and bodies_path.is_file():
        hashes["assembly_bodies"] = sha256(bodies_path)
    if triage_path and triage_path.is_file():
        hashes["triage"] = sha256(triage_path)
    hashes.update(parity.input_hashes(root, config))
    report = {
        "schema_version": REPORT_SCHEMA,
        "project": {"board_path": str(board), "project_path": str(project) if project else "",
                    "review_id": config.get("review_id"), "reviewed_at": now()},
        "tooling": inputs.get("tooling", {}),
        "gate_result": {
            "status": status, "release_allowed": status == "pass",
            "generation_iteration_allowed": status not in {"stale", "unsupported"},
            "reasons": reasons, "input_hashes": hashes,
            # Publication recomputes this for the candidate and refuses any drift.
            "dependencies": dependencies,
            "registry_hash": sha256(registry_path) if registry_path.is_file() else "",
            "rule_config_hash": inputs.get("rule_config_hash", ""),
            "provider_versions": inputs.get("provider_versions", {}),
            "required_check_coverage": coverage,
        },
        "drc": drc_block(drc_raw, owners, raw_ref, config.get("design_rules_source", "unknown")),
        "pcb_graph": {"schema_version": graph_raw.get("schema_version", ""),
                      "counts": graph_raw.get("board", {}).get("counts", {}),
                      "artifact_ref": str(graph_path.relative_to(staging))
                      if graph_path and under(graph_path, staging) else graph_value},
        "triage": triage_summary(triage_raw, staging, triage_path),
        "required_checks": required, "check_results": results, "review_items": review_items,
        "repair_intents": inputs.get("repair_intents", []),
        "provider_results": inputs.get("provider_results", []),
        "open_confirmations": confirmations, "unsupported_features": unsupported,
        "residual_risks": inputs.get("residual_risks", []),
    }
    return report, errors


def triage_summary(triage: dict, staging: Path, path: Path | None) -> dict:
    """The report's view of the region triage: the top regions with their renders, the count of
    the rest, and where the full artifact (slices, net confidence) is."""
    renders = (triage.get("renders") or {}).get("regions") or []
    return {
        "artifact_ref": str(path.relative_to(staging)) if path and under(path, staging) else "",
        "route_quality": triage.get("route_quality", "unavailable"),
        "top_regions": [{**{key: region.get(key) for key in (
            "region_id", "name", "block_id", "bbox_mm", "blocker", "score", "nets", "checks",
            "findings")}, "render": render.get("output") or {"error": render.get("error", "")}}
            for region, render in zip(triage.get("regions") or [], renders)],
        "overview": ((triage.get("renders") or {}).get("overview") or {}).get("output") or {},
        "reported_regions": len(triage.get("reported_regions") or []),
        "board_level_findings": len(triage.get("board_level") or []),
    }


def init(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    board = resolve_in_root(root, args.board, "board")
    if not board.is_file():
        raise ValueError(f"board does not exist: {board}")
    project = resolve_in_root(root, args.project, "project") if args.project else None
    if project is None and board.with_suffix(".kicad_pro").is_file():
        project = board.with_suffix(".kicad_pro")
    roles = resolve_in_root(root, args.component_roles, "component roles") \
        if getattr(args, "component_roles", None) else None
    if roles is not None and not roles.is_file():
        raise ValueError(f"component roles do not exist: {roles}")
    min_gap = float(getattr(args, "min_body_gap_mm", DEFAULT_MIN_BODY_GAP_MM))
    if not min_gap >= 0:
        raise ValueError("--min-body-gap-mm must be a non-negative number of mm")
    plating = getattr(args, "via_plating_mm", None)
    if plating is not None and not plating > 0:
        raise ValueError("--via-plating-mm must be a positive number of mm")
    # The schematic the board must match: a generation workspace's bound one, else the KiCad
    # project's own beside the board. Bound here so a later schematic edit makes the review stale.
    schematic = parity.discover(root, board, getattr(args, "schematic", None))
    review_id = args.review_id or f"pcb-review-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    staging = root / ".kicad-auto" / "pcb-review-staging" / review_id
    staging.mkdir(parents=True, exist_ok=False)
    write_json_atomic(staging / "review_config.json", {
        "schema_version": CONFIG_SCHEMA, "review_id": review_id, "project_root": "../../..",
        "board_path": str(board.relative_to(root)),
        "project_path": str(project.relative_to(root)) if project else "",
        "board_sha256": sha256(board),
        "design_rules_source": design_rules_source(board, project),
        # component_roles.v1: the AI-authored role record of every part (connector access and
        # onboard antennas included).
        "component_roles_path": str(roles.relative_to(root)) if roles else "",
        "component_roles_sha256": sha256(roles) if roles else "",
        "min_body_gap_mm": min_gap,
        # Via barrel plating from the fab or the user; without it pcb.power.via_current stays
        # at ``should`` (its policy default has no source).
        **({"via_plating_mm": plating} if plating is not None else {}),
        **schematic,
        "sch_review_gate_overrides": parity.sch_review_gate_overrides(root, board, schematic),
    })
    # The policy owns the required set; parity is required whenever a schematic is bound. A
    # board with none (a board-only entry) reports the check not_applicable with the reason.
    write_json_atomic(staging / REGISTRY_FILE, {
        "schema_version": REGISTRY_SCHEMA,
        "required_checks": required_checks(parity.is_bound(schematic)),
        "dependencies": review_dependencies(board),
    })
    write_json_atomic(staging / "review_inputs.json", {
        "schema_version": INPUT_SCHEMA, "drc_report_path": "", "pcb_graph_path": "",
        "tooling": {"runtime_checked": False, "available_tools": [], "missing_tools": [],
                    "fallbacks_used": [],
                    "delegation": {"mode": "unrecorded", "serial_scopes": []}},
        "registry_hash": "", "rule_config_hash": "", "provider_versions": {},
        "required_checks": [], "check_results": [], "review_items": [],
        "repair_intents": [], "provider_results": [], "open_confirmations": [],
        "unsupported_features": [], "residual_risks": [],
    })
    print(staging)
    return 0


def validate(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    report, errors = compile_report(staging)
    if not errors:
        write_json_atomic(staging / "pcb_review.json", report)
    print(json.dumps({"ok": not errors, "errors": errors, "report": report}, ensure_ascii=False, indent=2))
    return 0 if not errors else 2


def publish(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    report, errors = compile_report(staging)
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, indent=2))
        return 2
    write_json_atomic(staging / "pcb_review.json", report)
    config = load(staging / "review_config.json")
    root = (staging / config["project_root"]).resolve()
    destination = root / ".kicad-auto" / "pcb-reviews" / config["review_id"]
    if destination.exists():
        raise ValueError(f"published review already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    shutil.copytree(staging, temp)
    os.replace(temp, destination)
    print(destination)
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    commands = result.add_subparsers(dest="command", required=True)
    create = commands.add_parser("init")
    create.add_argument("--project-root", required=True)
    create.add_argument("--board", required=True)
    create.add_argument("--project")
    create.add_argument("--review-id")
    create.add_argument("--component-roles",
                        help="the semantic handoff's component_roles.json (component_roles.v1)")
    create.add_argument("--schematic",
                        help="root .kicad_sch for schematic parity when neither a generation "
                             "workspace nor a same-named file beside the board binds one")
    create.add_argument("--min-body-gap-mm", type=float, default=DEFAULT_MIN_BODY_GAP_MM,
                        help="minimum gap between same-side component bodies for "
                             "pcb.assembly.body_spacing (default 0.2, JLCPCB's assembly minimum)")
    create.add_argument("--via-plating-mm", type=float,
                        help="via barrel plating thickness from the fab or the user; it lets "
                             "pcb.power.via_current reach must when the rail budget has evidence")
    create.set_defaults(func=init)
    check = commands.add_parser("validate")
    check.add_argument("--staging", required=True)
    check.set_defaults(func=validate)
    release = commands.add_parser("publish")
    release.add_argument("--staging", required=True)
    release.set_defaults(func=publish)
    return result


def main() -> int:
    args = parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
