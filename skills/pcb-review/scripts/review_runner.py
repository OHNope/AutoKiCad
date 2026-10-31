#!/usr/bin/env python3
"""Run deterministic PCB review checks."""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent


def import_script(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPT_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


bundle = import_script("review_bundle")
pcb_graph = import_script("pcb_graph")
pcb_connectivity = import_script("pcb_connectivity")
mechanical_pads = import_script("mechanical_pads")
assembly_bodies = import_script("assembly_bodies")
component_roles = import_script("component_roles_check")
pin_field_escape = import_script("pin_field_escape_check")
parity = bundle.parity
# review_bundle put kicad-auto-mcp/src on sys.path.
from kicad_auto_mcp.api import (  # noqa: E402
    normalize_unconnected_items, rebase_project_library_tables, detect_footprint_wraps,
    collinear_overlap_report, DrcCustomRulesError, verify_drc_custom_rules, read_pcb_graph,
    kicad_cli_executable,
)
CORE_CHECKS = ("pcb.file.parseable", "pcb.drc.clean", "pcb.connectivity.complete",
               "pcb.placement.component_roles")
OVERLAP_CHECK = "pcb.routing.collinear_overlap"
WRAP_PREFIX = "pcb.routing.footprint_wrap."
# Removed after the DRC run; the provider envelope records what was staged there.
DRC_SCRATCH = "drc-scratch"
CUSTOM_RULES_ITEM = "pcb.drc.custom_rules_not_loaded"


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def run(argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def version(cli: str) -> str:
    proc = run([cli, "version"], timeout=15)
    return proc.stdout.strip() or proc.stderr.strip() or "unknown"


def check_result(check_id: str, status: str, provider: str, mode: str, version_value: str,
                 artifact_ref: str, artifact_hash: str, findings: list[Any] | None = None,
                 evidence_level: str = "A", assumptions: list[str] | None = None) -> dict:
    return {
        "check_id": check_id, "status": status, "scope": [], "provider": provider,
        "provider_mode": mode, "provider_version": version_value, "rule_version": "v1",
        "evidence_level": evidence_level, "artifact_hash": artifact_hash, "config_hash": "",
        "coverage_claims": [check_id] if mode == "qualified" else [],
        "findings": findings or [], "evidence_refs": [artifact_ref],
        "assumptions": assumptions or [],
    }


def overlap_review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    """One non-blocking item per net whose same-layer collinear segments overlap.

    The copper is electrically fine and KiCad DRC is silent, but every summed length (net
    length, pair skew, tuning) over-counts by ``overlap_mm``.
    """
    items = []
    for net in report.get("nets", []):
        name = net.get("net_name") or f"net:{net['net']}"
        groups = [group for group in report.get("groups", []) if group["net"] == net["net"]]
        items.append({
            "review_id": f"{OVERLAP_CHECK}.net.{net['net']}", "source": "kicad_auto",
            "level": "should", "severity": 0.5, "score_delta": 0,
            "object_scope": "net", "objects": [f"net:{net['net']}"], "category": "routing",
            "message": (f"Net {name} has {net['group_count']} same-layer collinear overlap group(s): "
                        f"summed track length {net['summed_length_mm']} mm vs union "
                        f"{net['union_length_mm']} mm ({net['overlap_mm']} mm double-counted)."),
            "reason": "Same-net collinear segments cover each other; DRC does not flag them but "
                      "length statistics and tuning over-count.",
            "evidence": {"locations": [], "layers": net.get("layers", []), "nets": [name],
                         "raw_refs": [artifact_ref], "render_refs": [], "source_refs": [],
                         "confidence": 1.0,
                         "segments": [oid for group in groups for oid in group["object_ids"]]},
            "blocking_level": "non_blocking", "waiver_allowed": True,
            "suggested_fix_kind": "merge_collinear_tracks",
            "suggested_action": "Run cleanup_pcb_workspace_track_overlaps for this net in a "
                                "generation workspace, then recheck lengths.",
        })
    return items


def footprint_wrap_review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    """One non-blocking item per track that wraps a footprint; the agent decides the lever."""
    return [{
        "review_id": f"{WRAP_PREFIX}{item['reference']}.net-{item['net']}", "source": "kicad_auto",
        "level": "should", "severity": 0.5, "score_delta": 0,
        "object_scope": "footprint", "objects": [item["reference"], f"net:{item['net']}"],
        "category": "routing",
        "message": (f"Net {item['net_name']} wraps {item['reference']}: it hugs "
                    f"{item['coverage']:.0%} of the part's clearance ring and turns "
                    f"{item['normal_span_deg']:.0f} degrees around it."),
        "reason": "The part blocks the net's natural path; rotating it, moving one to three "
                  "neighbours or rerouting usually removes the detour.",
        "evidence": {"locations": [item["region_mm"]], "layers": [item["layer"]],
                     "nets": [item["net_name"]], "raw_refs": [artifact_ref], "render_refs": [],
                     "source_refs": [], "confidence": 0.8, "segments": item["hugging_tracks"],
                     "rotation_evidence": item["rotation_evidence"]},
        "blocking_level": "non_blocking", "waiver_allowed": True,
        "suggested_fix_kind": "footprint_wrap_agent_decision",
        "suggested_action": ("Render region_mm and decide with the pcb-routing 'Footprint wraps' "
                             "loop; levers in order: " + ", ".join(item["suggested_levers"]) + "."),
    } for item in report.get("wraps", [])]


def overlap_repair_intents(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "repair_id": f"repair.pcb.merge_collinear_tracks.net-{net['net']}", "status": "suggested",
        "risk_level": "low", "source_review_ids": [f"{OVERLAP_CHECK}.net.{net['net']}"],
        "scope": "net", "targets": [f"net:{net['net']}"], "operation": "merge_collinear_tracks",
        "parameters": {"net_name": net.get("net_name", ""),
                       "summed_length_mm": net["summed_length_mm"],
                       "union_length_mm": net["union_length_mm"]},
        "requires_user_confirmation": False,
        "requires_recheck": ["pcb.connectivity.complete", "pcb.drc.clean", OVERLAP_CHECK],
        "blocked_reason": None,
    } for net in report.get("nets", [])]


def connectivity_review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    items = []
    for net in report.get("disconnected_nets", []):
        code = net["net_code"]
        name = net.get("net_name") or f"net:{code}"
        items.append({
            "review_id": f"pcb.connectivity.net.{code}", "source": "kicad_auto",
            "level": "must", "severity": 1.0, "score_delta": 0,
            "object_scope": "net", "objects": [f"net:{code}"], "category": "connectivity",
            "message": f"Net {name} has {net['island_count']} disconnected copper islands.",
            "reason": "Pads assigned to one net are not joined by track/via copper.",
            "evidence": {"locations": [], "layers": [], "nets": [name],
                         "raw_refs": [artifact_ref], "render_refs": [], "source_refs": [],
                         "confidence": 1.0},
            "blocking_level": "blocks_release", "waiver_allowed": False,
            "suggested_fix_kind": "reroute",
            "suggested_action": "Route the disconnected islands and rerun connectivity plus DRC.",
        })
    return items


def connectivity_repair_intents(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "repair_id": f"repair.pcb.reroute.net-{net['net_code']}", "status": "suggested",
        "risk_level": "medium", "source_review_ids": [f"pcb.connectivity.net.{net['net_code']}"],
        "scope": "net", "targets": [f"net:{net['net_code']}"], "operation": "reroute",
        "parameters": {"net_code": net["net_code"], "net_name": net.get("net_name", ""),
                       "islands": net.get("islands", [])},
        "requires_user_confirmation": False,
        "requires_recheck": ["pcb.connectivity.complete", "pcb.drc.clean"],
        "blocked_reason": None,
    } for net in report.get("disconnected_nets", [])]


def connectivity_verdict(project_rules: bool, unconnected: list[Any],
                         report: dict[str, Any]) -> tuple[str, list[str]]:
    """Decide `pcb.connectivity.complete` from KiCad's verdict plus the geometric analyzer.

    KiCad's `unconnected_items` is computed over the board's saved copper including filled
    zones, so it answers the zone and arc nets the geometric analyzer reports as unknown. It
    reads the persisted fill rather than refilling, so a stale or unfilled zone shows up as
    unconnected on its own. The geometric analyzer stays as an independent corroborator: when it
    claims a break KiCad does not see, neither result is trustworthy and the check is a conflict.
    """
    if not project_rules:
        assumptions = ["KiCad connectivity was not qualified because DRC ran on default rules."]
        return ("pass" if report["status"] == "pass" else
                "fail" if report["status"] == "fail" else "unknown"), assumptions
    assumptions = ["KiCad unconnected_items qualifies zone and arc nets over the board's saved "
                   "copper; a stale or unfilled zone is reported as unconnected."]
    if unconnected:
        return "fail", assumptions
    if report["status"] == "fail":
        return "conflict", assumptions + [
            "The geometric analyzer found disconnected islands on nets KiCad reports as connected."]
    return "pass", assumptions


def connectivity_conflict_item(report: dict[str, Any], artifact_ref: str) -> dict[str, Any]:
    nets = [net.get("net_name") or f"net:{net['net_code']}"
            for net in report.get("disconnected_nets", [])]
    return {
        "review_id": "pcb.connectivity.provider_conflict", "source": "kicad_auto",
        "level": "must", "severity": 1.0, "score_delta": 0,
        "object_scope": "board", "objects": [], "category": "connectivity",
        "message": f"Connectivity providers disagree on {len(nets)} net(s): " + ", ".join(nets[:10]),
        "reason": "KiCad reports no unconnected item while the geometric analyzer reports "
                  "disconnected islands. One of the two is wrong, so neither qualifies as evidence.",
        "evidence": {"locations": [], "layers": [], "nets": nets,
                     "raw_refs": [artifact_ref], "render_refs": [], "source_refs": [],
                     "confidence": 1.0},
        "blocking_level": "blocks_release", "waiver_allowed": False,
        "suggested_fix_kind": "manual_review",
        "suggested_action": "Compare the analyzer islands with KiCad's ratsnest before trusting "
                            "either connectivity result.",
    }


def stage_drc_input(scratch: Path, board: Path, board_hash: str) -> list[dict[str, Any]]:
    """Mirror what kicad-cli reads beside the board into `scratch`, under the board's basename.

    The board, its `.kicad_pro` and `.kicad_dru`, and the project library tables with
    `${KIPRJMOD}` pinned to the board's directory: DRC there applies the same rules and
    libraries as in place, KiCad's own side files (`.kicad_prl`, lock files) land in scratch,
    and a schematic can be staged beside the copy for parity.
    """
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True)
    staged = []
    for source in (board, board.with_suffix(".kicad_pro"), board.with_suffix(".kicad_dru")):
        if source.is_file():
            shutil.copyfile(source, scratch / source.name)
            staged.append({"file": source.name, "sha256": bundle.sha256(scratch / source.name)})
    if staged[0]["sha256"] != board_hash:
        raise RuntimeError("board changed while it was being staged for DRC")
    staged.extend({"file": receipt["table"], "rebased_from": receipt["source_path"]}
                  for receipt in rebase_project_library_tables(board.parent, scratch, overwrite=True)
                  if receipt["status"] == "written")
    return staged


def custom_rules_evidence(drc_input: Path) -> dict[str, Any]:
    """Whether KiCad loads the staged `.kicad_dru`; kicad-cli drops every rule of one it cannot.

    A rejected or unproven file is evidence (`status` not `loaded`/`none`, with `error_code` and
    the KiCad parse error), not a crash: the DRC still runs, it just cannot qualify.
    """
    try:
        evidence = verify_drc_custom_rules(drc_input)
    except DrcCustomRulesError as exc:
        evidence = {**exc.drc_custom_rules, "error_code": exc.error_code, "message": str(exc)}
    if evidence.get("kicad_dru"):
        evidence["kicad_dru"] = f"{DRC_SCRATCH}/{Path(evidence['kicad_dru']).name}"
    return evidence


def custom_rules_item(evidence: dict[str, Any], artifact_ref: str) -> dict[str, Any]:
    return {
        "review_id": CUSTOM_RULES_ITEM, "source": "kicad_auto", "level": "must", "severity": 1.0,
        "score_delta": 0, "object_scope": "board", "objects": [], "category": "drc",
        "message": evidence["message"],
        "reason": "kicad-cli exits 0 and reports nothing when it drops the custom rules, so this "
                  "DRC report was computed without them.",
        "evidence": {"locations": [], "layers": [], "nets": [], "raw_refs": [artifact_ref],
                     "render_refs": [], "source_refs": [], "confidence": 1.0,
                     "parse_error": evidence.get("parse_error")},
        "blocking_level": "blocks_release", "waiver_allowed": False,
        "suggested_fix_kind": "manual_review",
        "suggested_action": "Fix the .kicad_dru where the parse error points, then rerun the review.",
    }


def parity_outcome(config: dict[str, Any], fresh: bool, stale_reason: str, problems: list[str],
                   proc: subprocess.CompletedProcess[str], entries: list[tuple[int, dict]],
                   ignored: list[str]) -> tuple[str, str, int | None]:
    """(status, reason, console count) for `pcb.schematic.parity`; only pass/fail are evidence."""
    if not parity.is_bound(config):
        return "unknown", config.get("schematic_unavailable_reason") or "no schematic is bound", None
    if not fresh:
        return "stale", stale_reason, None
    if problems:
        return "error", "; ".join(problems), None
    count = parity.console_count(proc.stdout, proc.stderr)
    if count is None:
        notes = [line.strip() for line in f"{proc.stdout}\n{proc.stderr}".splitlines()
                 if "parity" in line.lower() or "annotated" in line.lower()]
        return "error", ("kicad-cli reported no schematic parity result"
                         + (": " + " ".join(notes) if notes else "")), None
    if count != len(entries):
        return "error", (f"kicad-cli reported {count} parity issue(s) but its JSON report holds "
                         f"{len(entries)}"), count
    if any(parity.is_blocking(entry) for _, entry in entries):
        return "fail", "", count
    if ignored:
        return "unknown", ("the project's rule severities ignore " + ", ".join(ignored)
                           + ", so KiCad did not check them"), count
    return "pass", "", count


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--staging", required=True)
    parser.add_argument("--kicad-cli", default=None,
                        help="kicad-cli to run (default: PATH, then the standard KiCad install)")
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()

    staging = Path(args.staging).expanduser().resolve()
    config = bundle.load(staging / "review_config.json")
    inputs = bundle.load(staging / "review_inputs.json")
    root = (staging / config["project_root"]).resolve()
    board = bundle.resolve_in_root(root, config["board_path"], "board")
    before_hash = bundle.sha256(board)
    if before_hash != config.get("board_sha256"):
        raise ValueError("board changed after review initialization")
    project_value = config.get("project_path")
    project = bundle.resolve_in_root(root, project_value, "project") if project_value else None
    if bundle.design_rules_changed(config, board):
        raise ValueError("project design rules changed after review initialization")
    rules_source = bundle.design_rules_source(board, project)

    graph = pcb_graph.extract(board)
    if graph["source"]["sha256"] != before_hash:
        raise RuntimeError("PCB graph was not extracted from the reviewed snapshot")
    graph_path = staging / "pcb_graph.json"
    bundle.write_json_atomic(graph_path, graph)
    graph_ref, graph_hash = str(graph_path.relative_to(staging)), bundle.sha256(graph_path)
    connectivity = pcb_connectivity.analyze(graph)
    connectivity_path = staging / "pcb_connectivity.json"
    bundle.write_json_atomic(connectivity_path, connectivity)
    connectivity_ref = str(connectivity_path.relative_to(staging))
    connectivity_hash = bundle.sha256(connectivity_path)
    overlap = collinear_overlap_report(graph["objects"]["tracks"])
    overlap_path = staging / "pcb_track_overlap.json"
    bundle.write_json_atomic(overlap_path, overlap)
    overlap_ref, overlap_hash = str(overlap_path.relative_to(staging)), bundle.sha256(overlap_path)
    try:
        wraps = detect_footprint_wraps(board)
    except Exception as exc:  # informative provider: it never fails the review
        wraps = {"schema_version": "pcb_footprint_wrap.v1", "success": False,
                 "error": str(exc), "wraps": []}
    wrap_path = staging / "pcb_footprint_wrap.json"
    bundle.write_json_atomic(wrap_path, wraps)
    wrap_ref, wrap_hash = str(wrap_path.relative_to(staging)), bundle.sha256(wrap_path)

    if args.kicad_cli is None:
        cli = kicad_cli_executable()
    else:
        cli = shutil.which(args.kicad_cli) if not Path(args.kicad_cli).is_absolute() else args.kicad_cli
    if not cli:
        raise RuntimeError(f"kicad-cli not found: {args.kicad_cli}")
    provider_dir = staging / "provider_results" / "kicad_cli"
    provider_dir.mkdir(parents=True, exist_ok=True)
    report_path = staging / "drc.raw.json"
    schematic_fresh, schematic_stale_reason = parity.freshness(root, config)
    scratch = staging / DRC_SCRATCH
    drc_input = scratch / board.name
    schematic_files: list[dict[str, Any]] = []
    parity_problems: list[str] = []
    try:
        staged_inputs = stage_drc_input(scratch, board, before_hash)
        custom_rules = custom_rules_evidence(drc_input)
        if parity.is_bound(config) and schematic_fresh:
            schematic_files, parity_problems = parity.stage(root, config, scratch, board.stem)
        parity_requested = bool(schematic_files) and not parity_problems
        command = [str(cli), "pcb", "drc", "--format", "json", "--severity-all",
                   *(["--schematic-parity"] if parity_requested else []),
                   "--output", str(report_path), str(drc_input)]
        started_at = now()
        proc = run(command, timeout=args.timeout)
        after_hash = bundle.sha256(board)
        input_after_hash = bundle.sha256(drc_input)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if before_hash != after_hash or input_after_hash != before_hash:
        raise RuntimeError("kicad-cli mutated immutable PCB snapshot")
    raw_report = bundle.load(report_path) if report_path.is_file() else None
    cli_version = version(str(cli))
    envelope_path = provider_dir / "pcb_drc.json"
    bundle.write_json_atomic(envelope_path, {
        "schema_version": "pcb_review_provider_call.v1", "provider": "kicad_cli",
        "provider_mode": "qualified", "provider_version": cli_version, "tool": "pcb drc",
        "command": command, "started_at": started_at, "ended_at": now(), "exit_code": proc.returncode,
        "stdout": proc.stdout, "stderr": proc.stderr, "snapshot_path": str(board),
        "snapshot_sha256_before": before_hash, "snapshot_sha256_after": after_hash,
        "snapshot_unchanged": True, "report_path": str(report_path),
        "drc_input": f"{DRC_SCRATCH}/{board.name}", "staged_inputs": staged_inputs,
        "custom_rules": custom_rules,
        "schematic_parity_requested": parity_requested, "staged_schematic_files": schematic_files,
    })
    if proc.returncode != 0 or raw_report is None:
        raise RuntimeError(f"KiCad DRC failed: exit={proc.returncode} stderr={proc.stderr.strip()}")

    violations = bundle.extract_drc_violations(raw_report)
    # Only error-severity violations and unconnected items decide the check; warnings (silkscreen,
    # library-table notices) and errors inside one input footprint become non_blocking review
    # items when the bundle compiles.
    drc_errors, drc_intrinsic, drc_warnings = bundle.split_drc_violations(raw_report)
    rules = [bundle.violation_rule(item) for _, item in drc_errors]
    drc_ref, drc_hash = str(envelope_path.relative_to(staging)), bundle.sha256(envelope_path)
    # Without the project's own .kicad_pro beside the board, KiCad checks the board against its
    # default rules and netclasses, so the result cannot qualify the project's DRC requirement.
    project_rules = rules_source == "project"
    # A report computed after KiCad dropped the custom rules looks clean and is not evidence.
    rules_loaded = custom_rules["status"] in {"loaded", "none"}
    drc_qualified = project_rules and rules_loaded
    drc_status = ("unknown" if not project_rules else "error" if not rules_loaded
                  else "pass" if not drc_errors else "fail")
    drc_assumptions = ([f"{len(drc_warnings)} warning-severity DRC finding(s) are reported "
                        "non-blocking."] if drc_warnings else []) + (
        [f"{len(drc_intrinsic)} error-severity DRC finding(s) lie inside one footprint and are "
         "reported apart as library footprint defects (pcb.drc.footprint_intrinsic.*)."]
        if drc_intrinsic else []) + [
        f"Schematic parity entries are judged by {parity.CHECK_ID}, not by this check."] + (
        [] if rules_loaded else [custom_rules["message"]])
    results = [
        check_result("pcb.file.parseable", "pass", "pcb_graph.extract", "qualified", "v1",
                     graph_ref, graph_hash),
        check_result("pcb.drc.clean", drc_status, "kicad_cli.pcb_drc",
                     "qualified" if drc_qualified else "shadow", cli_version, drc_ref, drc_hash,
                     rules, assumptions=drc_assumptions + ([] if project_rules else
                     ["No .kicad_pro beside the board: KiCad default design rules were used."])),
    ]
    unconnected = normalize_unconnected_items(
        raw_report.get("unconnected_items", []) if isinstance(raw_report, dict) else [])
    connectivity_status, connectivity_assumptions = connectivity_verdict(
        project_rules, unconnected, connectivity)
    connectivity_qualified = project_rules and connectivity_status != "conflict"
    results.append({
        **check_result("pcb.connectivity.complete", connectivity_status,
                       "kicad_cli.pcb_drc+pcb_connectivity.analyze" if project_rules
                       else "pcb_connectivity.analyze",
                       "qualified" if connectivity_qualified else "shadow",
                       cli_version if project_rules else "v1",
                       drc_ref if project_rules else connectivity_ref,
                       drc_hash if project_rules else connectivity_hash,
                       [item.get("net_name") or f"net:{item['net_code']}"
                        for item in connectivity.get("disconnected_nets", [])],
                       assumptions=connectivity_assumptions),
        "evidence_refs": [drc_ref, connectivity_ref] if project_rules else [connectivity_ref],
    })
    results.append(check_result(
        OVERLAP_CHECK, overlap["status"], "pcb_track_overlap.collinear_overlap_report",
        "qualified", "v1", overlap_ref, overlap_hash,
        [item.get("net_name") or f"net:{item['net']}" for item in overlap["nets"]],
        assumptions=overlap["limitations"]))
    roles_value = config.get("component_roles_path")
    roles_document = None
    if roles_value:
        roles_path = bundle.resolve_in_root(root, roles_value, "component roles")
        if bundle.sha256(roles_path) != config.get("component_roles_sha256"):
            raise ValueError("component roles changed after review initialization")
        roles_document = bundle.load(roles_path)
    # The component-role and pin-field checks share one pcb_graph.v1 read of the snapshot.
    board_graph = read_pcb_graph(board)
    if board_graph["source"]["sha256"] != before_hash:
        raise RuntimeError("board graph was not read from the reviewed snapshot")
    access = component_roles.run(board_graph, roles_document)
    access_path = staging / component_roles.ARTIFACT
    bundle.write_json_atomic(access_path, access)
    access_ref, access_hash = str(access_path.relative_to(staging)), bundle.sha256(access_path)
    results.append(check_result(
        component_roles.CHECK_ID, access["status"], "connector_access.review_component_roles",
        "qualified", "v1", access_ref, access_hash,
        [f"{item['reference']}:{item['code']}" for item in access["findings"]],
        assumptions=access["limitations"] + ([] if roles_document else
                                             ["No component roles were supplied at init."])))
    arrays = pin_field_escape.run(board, board_graph)
    arrays_path = staging / pin_field_escape.ARTIFACT
    bundle.write_json_atomic(arrays_path, arrays)
    arrays_ref, arrays_hash = str(arrays_path.relative_to(staging)), bundle.sha256(arrays_path)
    results.append(check_result(
        pin_field_escape.CHECK_ID, arrays["status"], "pcb_placement_fanout.unchecked_pin_fields",
        "qualified", "v1", arrays_ref, arrays_hash,
        [item["reference"] for item in arrays["arrays"] if item["blocking"]],
        assumptions=arrays["limitations"]))
    parity_entries = [(index, item) for index, key, item in bundle.drc_entries(raw_report)
                      if key == "schematic_parity"]
    report_ref = str(report_path.relative_to(staging))
    ignored = parity.ignored_blocking_types(board.with_suffix(".kicad_pro"))
    parity_status, parity_reason, parity_count = parity_outcome(
        config, schematic_fresh, schematic_stale_reason, parity_problems, proc, parity_entries,
        ignored)
    parity_path = staging / "pcb_schematic_parity.json"
    bundle.write_json_atomic(parity_path, {
        "schema_version": parity.ARTIFACT_SCHEMA, "status": parity_status, "reason": parity_reason,
        "binding": {key: config.get(key, "") for key in (
            "schematic_path", "schematic_sha256", "schematic_source", "schematic_sheets",
            "schematic_unavailable_reason")},
        "requested": parity_requested, "console_count": parity_count,
        "ignored_blocking_types": ignored, "drc_envelope_ref": drc_ref,
        "entries": [{"raw_ref": f"{report_ref}#violation-{index}", "type": item.get("type", ""),
                     "kicad_severity": item.get("severity", ""),
                     "blocking": parity.is_blocking(item),
                     "description": item.get("description", ""), "items": item.get("items", [])}
                    for index, item in parity_entries],
        "limitations": parity.LIMITATIONS,
    })
    parity_ref, parity_hash = str(parity_path.relative_to(staging)), bundle.sha256(parity_path)
    parity_qualified = parity_status in {"pass", "fail"}
    results.append({
        **check_result(parity.CHECK_ID, parity_status, "kicad_cli.pcb_drc.schematic_parity",
                       "qualified" if parity_qualified else "shadow", cli_version, parity_ref,
                       parity_hash,
                       [f"{item.get('type', '')}: {item.get('description', '')}"
                        for _, item in parity_entries if parity.is_blocking(item)],
                       assumptions=([parity_reason] if parity_reason else []) + parity.LIMITATIONS),
        "evidence_refs": [parity_ref, drc_ref] if parity_requested else [parity_ref],
    })
    pad_findings = mechanical_pads.findings(graph)
    results.append(check_result(
        mechanical_pads.CHECK_ID, "fail" if any(item["blocking"] for item in pad_findings)
        else "pass", "footprint_pad_roles", "qualified", "v1", graph_ref, graph_hash,
        [f"{item['reference']}.{item['pin']}:{item['net']}" for item in pad_findings],
        assumptions=["Pad area uses the stored pad size; custom-shape primitives are not added."]))
    bodies = assembly_bodies.run(board, float(config.get("min_body_gap_mm",
                                                         assembly_bodies.DEFAULT_MIN_BODY_GAP_MM)))
    bodies_path = staging / assembly_bodies.ARTIFACT
    bundle.write_json_atomic(bodies_path, bodies)
    bodies_ref, bodies_hash = str(bodies_path.relative_to(staging)), bundle.sha256(bodies_path)
    bodies_mode = "shadow" if bodies["status"] == "error" else "qualified"
    results.append(check_result(
        assembly_bodies.SPACING_CHECK, assembly_bodies.spacing_status(bodies),
        "pcb_body_spacing.assembly_body_report", bodies_mode, "v1", bodies_ref, bodies_hash,
        [assembly_bodies.describe_pair(row) for row in bodies["violations"]],
        assumptions=assembly_bodies.spacing_assumptions(bodies)))
    results.append(check_result(
        assembly_bodies.COURTYARD_CHECK, assembly_bodies.courtyard_status(bodies),
        "pcb_body_spacing.assembly_body_report", bodies_mode, "v1", bodies_ref, bodies_hash,
        [f"{row['library_id']}:{finding['code']}" for row in bodies["courtyard_findings"]
         for finding in row["findings"]],
        assumptions=["A courtyard must enclose the pads and the F.Fab body (the silk outline "
                     "when there is no F.Fab), and hugging the pads within 0.05 mm is flagged."]))
    inputs["drc_report_path"] = str(report_path.relative_to(root))
    inputs["pcb_graph_path"] = str(graph_path.relative_to(root))
    # The compiler reads the spacing verdict back to grade silk_overlap warnings between parts.
    inputs["assembly_bodies_path"] = str(bodies_path.relative_to(root))
    # check_registry.json owns the required list; this only records what this run produced.
    inputs["required_checks"] = list(CORE_CHECKS) + (
        [parity.CHECK_ID] if parity.is_bound(config) else [])
    inputs["check_results"] = [item for item in inputs.get("check_results", [])
                               if item.get("check_id") not in (*CORE_CHECKS, OVERLAP_CHECK,
                                                               mechanical_pads.CHECK_ID,
                                                               assembly_bodies.SPACING_CHECK,
                                                               assembly_bodies.COURTYARD_CHECK,
                                                               component_roles.CHECK_ID,
                                                               pin_field_escape.CHECK_ID,
                                                               parity.CHECK_ID)] + results
    inputs["review_items"] = [item for item in inputs.get("review_items", [])
                              if not str(item.get("review_id", "")).startswith(
                                  ("pcb.connectivity.", f"{OVERLAP_CHECK}.", CUSTOM_RULES_ITEM,
                                   mechanical_pads.REVIEW_PREFIX, WRAP_PREFIX,
                                   assembly_bodies.SPACING_PREFIX, assembly_bodies.COURTYARD_PREFIX,
                                   component_roles.REVIEW_PREFIX,
                                   pin_field_escape.REVIEW_PREFIX, parity.REVIEW_PREFIX))]
    inputs["review_items"].extend(parity.review_items(parity_entries, report_ref))
    if not parity_qualified:
        # Only an absent schematic is informational; a bound one without evidence blocks.
        gap = ("unavailable" if not parity.is_bound(config) else
               "ignored_rules" if parity_status == "unknown" else parity_status)
        inputs["review_items"].append(parity.gap_item(
            gap, parity_reason, parity_ref, blocking=parity.is_bound(config)))
    inputs["review_items"].extend(connectivity_review_items(connectivity, connectivity_ref))
    inputs["review_items"].extend(overlap_review_items(overlap, overlap_ref))
    inputs["review_items"].extend(footprint_wrap_review_items(wraps, wrap_ref))
    inputs["review_items"].extend(mechanical_pads.review_items(pad_findings, graph_ref))
    inputs["review_items"].extend(assembly_bodies.spacing_review_items(bodies, bodies_ref))
    inputs["review_items"].extend(assembly_bodies.courtyard_review_items(bodies, bodies_ref))
    inputs["review_items"].extend(component_roles.review_items(access, access_ref))
    question_id = f"{component_roles.REVIEW_PREFIX}user_question"
    inputs["open_confirmations"] = [item for item in inputs.get("open_confirmations", [])
                                    if item.get("confirmation_id") != question_id]
    if access["user_question"]:
        # Every needs_user record goes to the user as one batched question.
        inputs["open_confirmations"].append({
            "confirmation_id": question_id, "status": "open", "blocking_level": "blocks_release",
            "question": access["user_question"], "evidence_refs": [access_ref]})
    inputs["review_items"].extend(pin_field_escape.review_items(arrays, arrays_ref))
    if connectivity_status == "conflict":
        inputs["review_items"].append(connectivity_conflict_item(connectivity, connectivity_ref))
    if not rules_loaded:
        inputs["review_items"].append(custom_rules_item(custom_rules, drc_ref))
    inputs["repair_intents"] = [item for item in inputs.get("repair_intents", [])
                                if not str(item.get("repair_id", "")).startswith(
                                    ("repair.pcb.reroute.net-", "repair.pcb.merge_collinear_tracks."))]
    inputs["repair_intents"].extend(connectivity_repair_intents(connectivity))
    inputs["repair_intents"].extend(overlap_repair_intents(overlap))
    inputs.setdefault("provider_versions", {}).update({"pcb_graph": "v1", "kicad_cli": cli_version})
    inputs["provider_results"] = [item for item in inputs.get("provider_results", [])
                                  if item.get("provider") not in {"pcb_graph", "pcb_connectivity",
                                                                  "pcb_track_overlap", "kicad_cli",
                                                                  "pcb_footprint_wrap",
                                                                  "pcb_body_spacing"}]
    # A board whose nets the collector cannot read must not reach a pass through an empty
    # net list; carry the gap into the gate as an unsupported feature.
    graph_unsupported = [item for item in graph.get("unsupported_features", []) if item]
    inputs["unsupported_features"] = [item for item in inputs.get("unsupported_features", [])
                                      if not (isinstance(item, dict)
                                              and item.get("feature") == "unresolved_net_reference")]
    inputs["unsupported_features"].extend(graph_unsupported)
    inputs["provider_results"].extend([
        {"provider": "pcb_graph", "provider_mode": "qualified", "artifact_ref": graph_ref,
         "artifact_hash": graph_hash, "snapshot_sha256": before_hash},
        {"provider": "pcb_connectivity", "provider_mode": "qualified",
         "artifact_ref": connectivity_ref, "artifact_hash": connectivity_hash,
         "snapshot_sha256": before_hash},
        {"provider": "pcb_track_overlap", "provider_mode": "qualified",
         "artifact_ref": overlap_ref, "artifact_hash": overlap_hash,
         "snapshot_sha256": before_hash},
        {"provider": "kicad_cli", "provider_mode": "qualified" if rules_loaded else "shadow",
         "artifact_ref": drc_ref,
         "artifact_hash": drc_hash, "snapshot_sha256": before_hash},
        {"provider": "pcb_footprint_wrap", "provider_mode": "shadow", "artifact_ref": wrap_ref,
         "artifact_hash": wrap_hash, "snapshot_sha256": before_hash},
        {"provider": "pcb_body_spacing", "provider_mode": bodies_mode, "artifact_ref": bodies_ref,
         "artifact_hash": bodies_hash, "snapshot_sha256": before_hash},
    ])
    # The orchestrator's delegation record survives the runner's rewrite of the tooling block.
    delegation = (inputs.get("tooling") or {}).get(
        "delegation", {"mode": "unrecorded", "serial_scopes": []})
    inputs["tooling"] = {"runtime_checked": True, "delegation": delegation,
        "available_tools": ["pcb_graph.extract", "pcb_connectivity.analyze",
                            "pcb_track_overlap.collinear_overlap_report",
                            "pcb_footprint_wrap.detect_footprint_wraps",
                            "pcb_body_spacing.assembly_body_report",
                            "connector_access.review_component_roles",
                            "pcb_placement_fanout.unchecked_pin_fields", "kicad-cli pcb drc"],
        "missing_tools": [], "fallbacks_used": [],
        "design_rules_source": rules_source,
        "drc_custom_rules": custom_rules,
        "project_path": str(project) if project else "",
        "schematic_parity": {"status": parity_status,
                             "schematic_source": config.get("schematic_source", "none"),
                             "schematic_path": config.get("schematic_path", ""),
                             "sheet_count": 1 + len(config.get("schematic_sheets", []))
                             if parity.is_bound(config) else 0,
                             "requested": parity_requested}}
    inputs["residual_risks"] = [
        "Zone and arc nets are qualified by KiCad's unconnected_items over the board's saved "
        "copper; the geometric analyzer independently qualifies straight track and through-via nets.",
        "Semantic placement other than connector access and 3+-row pad arrays, routing "
        "aesthetics, datasheet-layout, "
        "and experimental SI/EMC checks are not release coverage.",
    ]
    if not project_rules:
        inputs["residual_risks"].append(
            "DRC ran against KiCad default rules because no .kicad_pro sits beside the board; "
            "project netclasses, clearances and custom .kicad_dru rules were not applied.")
    if not rules_loaded:
        inputs["residual_risks"].append(
            "KiCad did not load the project's .kicad_dru, so DRC ran without any custom rule: "
            + custom_rules["message"])
    if not parity.is_bound(config):
        inputs["residual_risks"].append(f"Board/schematic parity was not checked: {parity_reason}.")
    inputs["residual_risks"].extend(pin_field_escape.residual_risks(arrays))
    if drc_intrinsic:
        counts = Counter((bundle.footprint_intrinsic_reference(item), bundle.violation_rule(item))
                         for _, item in drc_intrinsic)
        inputs["residual_risks"].append(
            "Library footprint defects, not introduced by this board: " + "; ".join(
                f"{reference} {rule} x{count}" for (reference, rule), count in sorted(counts.items()))
            + ". Fix the footprints or relax the board rule with the user.")
    inputs["residual_risks"].extend(
        parity.gate_override_risk(item) for item in config.get("sch_review_gate_overrides", []))
    bundle.write_json_atomic(staging / "review_inputs.json", inputs)
    print(json.dumps({"ok": True, "staging": str(staging), "violations": len(violations),
                      "drc_errors": len(drc_errors), "drc_warnings": len(drc_warnings),
                      "drc_footprint_intrinsic": len(drc_intrinsic),
                      "drc_custom_rules": custom_rules["status"],
                      "connectivity": connectivity["summary"],
                      "track_overlap": overlap["summary"],
                      "footprint_wraps": wraps.get("wrap_count", wraps.get("error")),
                      "assembly_bodies": {"min_gap_mm": bodies["min_gap_mm"],
                                          "spacing_violations": len(bodies["violations"]),
                                          "courtyard_findings": len(bodies["courtyard_findings"]),
                                          "error": bodies.get("error")},
                      "schematic_parity": {"status": parity_status, "reason": parity_reason,
                                           "issues": len(parity_entries)},
                      # Every open needs_user record, as the one question to ask the user.
                      "user_question": access["user_question"],
                      "graph_counts": graph["board"]["counts"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
