#!/usr/bin/env python3
"""Run deterministic PCB review checks."""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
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
mechanical_pads = import_script("mechanical_pads")
assembly_bodies = import_script("assembly_bodies")
component_roles = import_script("component_roles_check")
fine_via_election = import_script("fine_via_election_check")
pin_field_escape = import_script("pin_field_escape_check")
manual_copper = import_script("manual_copper_check")
board_checks = import_script("board_checks")
parity_items = import_script("schematic_parity")
from kicad_auto_mcp.api import (  # noqa: E402
    PARITY_CHECK_ID, parity_is_bound, gate_override_risk,
    PcbCheckInputs, must_items, read_route_confidence, render_triage, run_pcb_checks, triage_regions,
)

OVERLAP_CHECK = "pcb.routing.collinear_overlap"
WRAP_PREFIX = "pcb.routing.footprint_wrap."
CUSTOM_RULES_ITEM = "pcb.drc.custom_rules_not_loaded"
TRIAGE_ARTIFACT = "pcb_review_triage.json"
RENDER_DIR = "renders"


def stage_check_report(staging: Path, report: dict) -> tuple[list[dict], dict]:
    """Bind each verdict to its primary provider artifact and the shared finding projection."""
    summary_ref = "pcb_check_report.json"
    documents = {summary_ref: {k: v for k, v in report.items() if k != "evidence"}, **report["evidence"]}
    hashes = {}
    for ref, document in documents.items():
        path = staging / ref
        path.parent.mkdir(parents=True, exist_ok=True)
        bundle.write_json_atomic(path, document)
        hashes[ref] = bundle.sha256(path)
    drc_ref = "provider_results/kicad_cli/pcb_drc.json"
    sources = {
        "pcb.file.parseable": "pcb_graph.json", "pcb.drc.clean": drc_ref,
        "pcb.connectivity.complete": "pcb_connectivity.json", OVERLAP_CHECK: "pcb_track_overlap.json",
        "pcb.routing.footprint_wrap": "pcb_footprint_wrap.json", PARITY_CHECK_ID: "pcb_schematic_parity.json",
        component_roles.CHECK_ID: component_roles.ARTIFACT, pin_field_escape.CHECK_ID: pin_field_escape.ARTIFACT,
        mechanical_pads.CHECK_ID: "pcb_mechanical_pads.json", assembly_bodies.SPACING_CHECK: assembly_bodies.ARTIFACT,
        assembly_bodies.COURTYARD_CHECK: assembly_bodies.ARTIFACT,
        **dict.fromkeys(report["evidence"].get(board_checks.ARTIFACT, {}).get("checks", {}), board_checks.ARTIFACT)}
    results = []
    for key, row in report["checks"].items():
        ref = sources.get(key)
        refs = [ref, summary_ref] if ref in hashes else [summary_ref]
        if key in {"pcb.connectivity.complete", PARITY_CHECK_ID} and drc_ref in hashes:
            refs.append(drc_ref)
        results.append({**row, "scope": [], "provider": "kicad_auto_mcp.run_pcb_checks",
                        "provider_version": "v1", "rule_version": "v1", "evidence_level": "A",
                        "artifact_hash": hashes[refs[0]], "config_hash": "", "evidence_refs": refs,
                        "coverage_claims": [key] if row["provider_mode"] == "qualified" else [],
                        "assumptions": row.get("assumptions") or ([row["reason"]] if row["reason"] else [])})
    return results, hashes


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
        "suggested_action": ("Render region_mm and decide with the pcb-generation routing 'Footprint wraps' "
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


def staged_outputs(renders: dict[str, Any], staging: Path) -> dict[str, Any]:
    """The triage renders with their image paths relative to staging (published with it)."""
    def relative(row: dict[str, Any]) -> dict[str, Any]:
        output = {kind: str(Path(path).relative_to(staging))
                  for kind, path in (row.get("output") or {}).items()}
        return {**row, **({"output": output} if output else {})}
    return {"regions": [relative(row) for row in renders["regions"]],
            "overview": relative(renders["overview"])}


def run_triage(board: Path, checks: dict[str, Any], graph: dict[str, Any],
               staging: Path) -> dict[str, Any]:
    """Rank the board-check findings into regions and render the top ones for the model."""
    route_quality, route_error = read_route_confidence(board)
    triage = triage_regions(checks, graph, route_quality, route_error)
    render_dir = staging / RENDER_DIR
    if render_dir.exists():
        shutil.rmtree(render_dir)
    render_dir.mkdir(parents=True)
    triage["renders"] = staged_outputs(render_triage(board, triage, graph, render_dir), staging)
    return triage


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--staging", required=True)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()

    staging = Path(args.staging).expanduser().resolve()
    config = bundle.load(staging / "review_config.json")
    inputs = bundle.load(staging / "review_inputs.json")
    root = (staging / config["project_root"]).resolve()
    board = bundle.resolve_in_root(root, config["board_path"], "board")
    before_hash = bundle.sha256(board)
    registry = bundle.load(staging / bundle.REGISTRY_FILE)
    if registry.get("schema_version") != bundle.REGISTRY_SCHEMA:
        raise ValueError("unsupported check_registry schema_version; run init again")
    _, stale_reason = bundle.dependency_staleness(registry, board)
    if stale_reason:
        raise ValueError(f"review is stale ({stale_reason}); run init again")
    project_value = config.get("project_path")
    project = bundle.resolve_in_root(root, project_value, "project") if project_value else None
    rules_source = bundle.design_rules_source(board, project)

    roles_value = config.get("component_roles_path")
    roles_document = None
    if roles_value:
        roles_path = bundle.resolve_in_root(root, roles_value, "component roles")
        if bundle.sha256(roles_path) != config.get("component_roles_sha256"):
            raise ValueError("component roles changed after review initialization")
        roles_document = bundle.load(roles_path)
    report = run_pcb_checks(PcbCheckInputs(
        board, board.parent, board, root, config, roles_document, config["min_body_gap_mm"],
        config.get("via_plating_mm"), args.timeout))
    if report["board_sha256"] != before_hash or before_hash != config["board_sha256"]:
        raise ValueError("board changed since review initialization")
    evidence = report["evidence"]
    results, hashes = stage_check_report(staging, report)
    suite_ref = "pcb_check_report.json"
    missing = [key for key, ref in (("pcb.file.parseable", "pcb_graph.json"), ("pcb.drc.clean", "drc.raw.json"))
               if ref not in evidence]
    if missing:
        # A failed repeat run must not leave the previous provider reports bound to the gate.
        inputs.update(check_results=results, drc_report_path="", triage_path="", pcb_graph_path="",
                      assembly_bodies_path="", board_checks_path="", provider_results=[])
        bundle.write_json_atomic(staging / "review_inputs.json", inputs)
        misses = must_items(report)
        print(json.dumps({"ok": False, "staging": str(staging), "status": report["status"],
                          "missing_evidence": {key: report["checks"][key]["reason"] for key in missing},
                          "must_items": misses, "generation_misses": misses}))
        return 1
    graph_ref, overlap_ref, wrap_ref = "pcb_graph.json", "pcb_track_overlap.json", "pcb_footprint_wrap.json"
    connectivity_ref = "pcb_connectivity.json"
    drc_ref, report_ref = "provider_results/kicad_cli/pcb_drc.json", "drc.raw.json"
    parity_ref, access_ref = "pcb_schematic_parity.json", component_roles.ARTIFACT
    arrays_ref, bodies_ref, checks_ref = pin_field_escape.ARTIFACT, assembly_bodies.ARTIFACT, board_checks.ARTIFACT
    graph, overlap, wraps = evidence[graph_ref], evidence[overlap_ref], evidence[wrap_ref]
    graph_hash, overlap_hash, wrap_hash = hashes[graph_ref], hashes[overlap_ref], hashes[wrap_ref]
    connectivity, connectivity_hash = evidence[connectivity_ref], hashes[connectivity_ref]
    envelope, drc_hash = evidence[drc_ref], hashes[drc_ref]
    cli_version, custom_rules = envelope["provider_version"], envelope["custom_rules"]
    project_rules = rules_source == "project"
    rules_loaded = custom_rules["status"] in {"loaded", "none"}
    raw_report = evidence[report_ref]
    owners = evidence[bundle.DRC_OWNERS_NAME]
    violations = bundle.extract_drc_violations(raw_report)
    drc_errors, drc_intrinsic, drc_warnings = bundle.split_drc_violations(raw_report, owners)
    parity_report = evidence[parity_ref]
    parity_status, parity_reason = parity_report["status"], parity_report["reason"]
    parity_qualified = report["checks"][PARITY_CHECK_ID]["provider_mode"] == "qualified"
    parity_requested = parity_report["requested"]
    parity_entries = [(i, e) for i, k, e in bundle.drc_entries(raw_report) if k == "schematic_parity"]
    access, arrays = evidence[access_ref], evidence[arrays_ref]
    pad_findings = evidence["pcb_mechanical_pads.json"]
    bodies, checks = evidence[bodies_ref], evidence[checks_ref]
    bodies_mode, bodies_hash = report["checks"][assembly_bodies.SPACING_CHECK]["provider_mode"], hashes[bodies_ref]
    graph_path, report_path, bodies_path = (staging / ref for ref in (graph_ref, report_ref, bodies_ref))
    inputs["board_checks_path"] = str((staging / checks_ref).relative_to(root))
    spans_ref = manual_copper.ARTIFACT
    spans = manual_copper.run(board, graph)
    bundle.write_json_atomic(staging / spans_ref, spans)
    triage = run_triage(board, checks, graph, staging)
    if bundle.sha256(board) != before_hash:
        raise RuntimeError("board changed while the triage renders were produced")
    triage_path = staging / TRIAGE_ARTIFACT
    bundle.write_json_atomic(triage_path, triage)
    inputs["triage_path"] = str(triage_path.relative_to(root))
    inputs["drc_report_path"] = str(report_path.relative_to(root))
    inputs["pcb_graph_path"] = str(graph_path.relative_to(root))
    # The compiler reads the spacing verdict back to grade silk_overlap warnings between parts.
    inputs["assembly_bodies_path"] = str(bodies_path.relative_to(root))
    # check_registry.json owns the required list (the review policy's, bound at init).
    inputs["required_checks"] = list(registry["required_checks"])
    inputs["check_results"] = [item for item in inputs.get("check_results", [])
                               if item.get("check_id") not in report["checks"]] + results
    evidence_ids = {key + ".evidence" for key in report["checks"]}
    inputs["review_items"] = [item for item in inputs.get("review_items", [])
                              if item.get("review_id") not in evidence_ids
                              and not str(item.get("review_id", "")).startswith(
                                  ("pcb.connectivity.", f"{OVERLAP_CHECK}.", CUSTOM_RULES_ITEM,
                                   mechanical_pads.REVIEW_PREFIX, WRAP_PREFIX, "pcb.routing.style_gate.",
                                   assembly_bodies.SPACING_PREFIX, assembly_bodies.COURTYARD_PREFIX,
                                   component_roles.REVIEW_PREFIX,
                                   pin_field_escape.REVIEW_PREFIX, parity_items.REVIEW_PREFIX,
                                   manual_copper.REVIEW_PREFIX,
                                   *board_checks.REVIEW_PREFIXES))]
    inputs["review_items"].extend(parity_items.review_items(parity_entries, report_ref))
    if not parity_qualified:
        # Only an absent schematic is informational; a bound one without evidence blocks.
        gap = ("unavailable" if not parity_is_bound(config) else
               "ignored_rules" if parity_status == "unknown" else parity_status)
        inputs["review_items"].append(parity_items.gap_item(
            gap, parity_reason, parity_ref, blocking=parity_is_bound(config)))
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
    inputs["review_items"].extend(manual_copper.review_items(spans, spans_ref))
    inputs["review_items"].extend(board_checks.review_items(checks, checks_ref))
    if any(f["finding_id"] == "pcb.connectivity.provider_conflict" for f in report["findings"]):
        inputs["review_items"].append(connectivity_conflict_item(connectivity, connectivity_ref))
    if not rules_loaded:
        inputs["review_items"].append(custom_rules_item(custom_rules, drc_ref))
    # Detailed review projections keep their domain evidence. DRC entries are projected by
    # the compiler. Other L1 blockers (including a missing provider) use the shared finding.
    projected = {r["review_id"] for r in inputs["review_items"]}
    for f in report["findings"]:
        compiled_drc = f["check_id"] == "pcb.drc.clean" and f["finding_id"] != "pcb.drc.clean.evidence"
        if f["level"] != "must" or compiled_drc or f["finding_id"] in projected:
            continue
        inputs["review_items"].append({
            "review_id": f["finding_id"], "source": "kicad_auto", "level": "must",
            "severity": 1.0, "score_delta": 0, "object_scope": "segment" if f["objects"] else "board",
            "objects": f["objects"], "category": f["check_id"].split(".")[1], "message": f["message"],
            "reason": f["check_id"], "evidence": {"locations": [f["bbox_mm"]] if f["bbox_mm"] else [],
                "nets": f["nets"], "layers": [], "raw_refs": [suite_ref], "render_refs": [],
                "source_refs": [], "confidence": 1.0},
            "blocking_level": "blocks_release", "waiver_allowed": False,
            "suggested_fix_kind": f["repair_hint"]["fix_kind"], "suggested_action": f["repair_hint"]["action"]})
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
        "available_tools": ["pcb_graph.read_pcb_graph", "pcb_connectivity_analysis",
                            "pcb_track_overlap.collinear_overlap_report",
                            "pcb_footprint_wrap.detect_footprint_wraps",
                            "pcb_body_spacing.assembly_body_report",
                            "connector_access.review_component_roles",
                            "pcb_placement_fanout.unchecked_pin_fields",
                            "kicad_auto_mcp.run_board_checks", "kicad-cli pcb drc"],
        "missing_tools": [], "fallbacks_used": [],
        "design_rules_source": rules_source,
        "drc_custom_rules": custom_rules,
        "project_path": str(project) if project else "",
        "schematic_parity": {"status": parity_status,
                             "schematic_source": config.get("schematic_source", "none"),
                             "schematic_path": config.get("schematic_path", ""),
                             "sheet_count": 1 + len(config.get("schematic_sheets", []))
                             if parity_is_bound(config) else 0,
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
    if not parity_is_bound(config):
        inputs["residual_risks"].append(f"Board/schematic parity was not checked: {parity_reason}.")
    inputs["residual_risks"].extend(fine_via_election.residual_risks(board, graph))
    inputs["residual_risks"].extend(pin_field_escape.residual_risks(arrays))
    inputs["residual_risks"].extend(manual_copper.residual_risks(spans))
    inputs["residual_risks"].extend(board_checks.residual_risks(checks))
    if triage["route_quality"] != "read":
        inputs["residual_risks"].append(
            "Region triage ranked without routing-review per-net confidence: "
            + triage["route_quality_error"])
    render_errors = [row["error"] for row in [*triage["renders"]["regions"],
                                              triage["renders"]["overview"]] if row.get("error")]
    if render_errors:
        inputs["residual_risks"].append("Triage renders missing: " + "; ".join(render_errors[:3]))
    if drc_intrinsic:
        counts = Counter((bundle.footprint_intrinsic_reference(item, owners), bundle.violation_rule(item))
                         for _, item in drc_intrinsic)
        inputs["residual_risks"].append(
            "Library footprint defects, not introduced by this board: " + "; ".join(
                f"{reference} {rule} x{count}" for (reference, rule), count in sorted(counts.items()))
            + ". Fix the footprints or relax the board rule with the user.")
    inputs["residual_risks"].extend(
        gate_override_risk(item) for item in config.get("sch_review_gate_overrides", []))
    bundle.write_json_atomic(staging / "review_inputs.json", inputs)
    misses = must_items(report)
    l1_ids = {item["finding_id"] for item in misses}
    additional = [{"finding_id": item["review_id"], "check_id": item.get("check_id"),
                   "bbox_mm": next(iter(item.get("evidence", {}).get("locations", [])), None),
                   "repair_hint": {"fix_kind": item.get("suggested_fix_kind"),
                                   "action": item.get("suggested_action")}}
                  for item in inputs["review_items"] if item["level"] == "must" and item["review_id"] not in l1_ids]
    print(json.dumps({"ok": True, "status": report["status"], "must_items": misses + additional,
                      "generation_misses": misses, "staging": str(staging), "violations": len(violations),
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
                      "board_checks": {entry["check_id"]: entry["status"]
                                       for entry in checks["checks"].values()},
                      # The regions the model reads next: their render, then their slice.
                      "triage": {"top_regions": [
                          {"region_id": region["region_id"], "name": region["name"],
                           "blocker": region["blocker"], "score": region["score"],
                           "render": render.get("output", {}).get("png") or render.get("error")}
                          for region, render in zip(triage["regions"],
                                                    triage["renders"]["regions"])],
                          "reported_regions": len(triage["reported_regions"]),
                          "board_level": len(triage["board_level"]),
                          "overview": triage["renders"]["overview"].get("output", {}).get("png"),
                          "artifact": TRIAGE_ARTIFACT},
                      "graph_counts": graph["board"]["counts"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
