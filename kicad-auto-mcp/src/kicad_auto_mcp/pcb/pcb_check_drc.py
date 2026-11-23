"""Isolated KiCad DRC, connectivity corroboration and bound schematic parity."""
from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ..core.cli import kicad_version, pcb_drc_report
from ..core.drc_custom_rules import DrcCustomRulesError, verify_drc_custom_rules
from ..core.drc_normalization import (drc_entries, footprint_intrinsic_reference, footprint_item_owners,
                                      group_drc_warnings, normalize_unconnected_items, violation_rule,
                                      split_drc_violations)
from ..core.errors import ProviderUnavailable
from ..core.fileio import read_json_object
from ..core.hash_utils import file_sha256, sha256_hex
from ..core.library_tables import rebase_project_library_tables
from . import pcb_schematic_parity as parity
from .pcb_check_report import CheckReport
from .pcb_connectivity_analysis import open_connection_report

DRC = "pcb.drc.clean"
CONNECTIVITY = "pcb.connectivity.complete"
PARITY = parity.CHECK_ID
DRC_SCRATCH = "drc-scratch"


def connectivity_report(graph: dict[str, Any]) -> dict[str, Any]:
    """The geometric connectivity corroborator: the package's open-connection analysis."""
    open_connections, by_net = open_connection_report(graph)
    return {"schema_version": "pcb_connectivity_report.v2",
            "status": "fail" if by_net else "pass",
            "summary": {"disconnected_nets": len(by_net),
                        "open_connections": len(open_connections)},
            "disconnected_nets": [{"net_code": item["net"], "net_name": item["net_name"],
                                   "open_count": item["open_count"],
                                   "island_count": item["component_count"]}
                                  for item in by_net]}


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


def stage_drc_input(scratch: Path, board: Path, board_hash: str, project_board: Path) -> list[dict[str, Any]]:
    """Mirror what kicad-cli reads beside the board into `scratch`, under the board's basename.

    The board, its `.kicad_pro` and `.kicad_dru`, and the project library tables with
    `${KIPRJMOD}` pinned to the board's directory: DRC there applies the same rules and
    libraries as in place, KiCad's own side files (`.kicad_prl`, lock files) land in scratch,
    and a schematic can be staged beside the copy for parity.
    """
    scratch.mkdir(parents=True)
    staged = []
    for source in (board, project_board.with_suffix(".kicad_pro"), project_board.with_suffix(".kicad_dru")):
        if source.is_file():
            target = scratch / board.with_suffix(source.suffix).name
            shutil.copyfile(source, target)
            staged.append({"file": target.name, "sha256": file_sha256(target)})
    if staged[0]["sha256"] != board_hash:
        raise RuntimeError("board changed while it was being staged for DRC")
    staged.extend({"file": receipt["table"], "rebased_from": receipt["source_path"]}
                  for receipt in rebase_project_library_tables(project_board.parent, scratch, overwrite=True)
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
        evidence = {**exc.drc_custom_rules, "error_code": exc.code, "message": exc.message}
    if evidence.get("kicad_dru"):
        evidence["kicad_dru"] = f"{DRC_SCRATCH}/{Path(evidence['kicad_dru']).name}"
    return evidence


def _drc_finding(report, key, entry, prefix, level, kind, action):
    rule = violation_rule(entry)
    digest = sha256_hex(json.dumps(entry, sort_keys=True))[:12]
    items = entry.get("items", [])
    points = [obj["pos"] for obj in items if "pos" in obj]
    box = ([fn(p[axis] for p in points) for axis, fn in
            (("x", min), ("y", min), ("x", max), ("y", max))] if points else None)
    report.finding(key, f"{prefix}.{rule}.{digest}", entry.get("description") or rule,
                   kind, action, level=level, objects=[o["uuid"] for o in items if o.get("uuid")],
                   box=box)


def starved_thermal_repair(entries: list[dict], owners: dict) -> tuple[str, str]:
    """The repair hint of ``starved_thermal`` entries: each starved pad's own solid connection.

    The pad has no room for the required spokes, so no thermal dimension can fix it; flooding
    that one pad leaves every other pad's relief alone.
    """
    pads = sorted({(owner["reference"], owner["pad"]) for entry in entries
                   for item in entry.get("items", [])
                   if (owner := owners.get(str(item.get("uuid")))) and owner.get("pad")})
    if not pads:
        return "manual_review", "Resolve the KiCad violation."
    operations = ", ".join(
        f'{{op: set_pad_zone_connection, target: {{reference: {reference}}}, '
        f'arguments: {{pad: "{pad}", zone_connection: solid}}}}' for reference, pad in pads)
    return ("pad_zone_connection",
            f"apply_pcb_workspace_patch [{operations}, {{op: fill_zones}}]")


def measure_drc(report: CheckReport, board: Path, project_board: Path, root: Path,
                binding: dict, selected: set[str], timeout: int) -> None:
    before = report.report["board_sha256"]
    with TemporaryDirectory(prefix="pcb-check-") as directory:
        scratch = Path(directory) / DRC_SCRATCH
        staged = stage_drc_input(scratch, board, before, project_board)
        target = scratch / board.name
        rules = custom_rules_evidence(target)
        files, problems = [], []
        fresh, reason = True, ""
        if PARITY in selected and parity.is_bound(binding):
            fresh, reason = parity.freshness(root, binding)
            if fresh:
                files, problems = parity.stage(root, binding, scratch, board.stem)
        requested = bool(files) and not problems
        output = Path(directory) / "drc.raw.json"
        started = dt.datetime.now(dt.timezone.utc).isoformat()
        try:
            call = pcb_drc_report(target, output, schematic_parity=requested, timeout_s=timeout)
            raw = read_json_object(output)
        except Exception as exc:
            raise ProviderUnavailable("kicad-cli", f"DRC produced no usable report: {exc}") from exc
        if file_sha256(target) != before:
            raise RuntimeError("KiCad changed the staged board")
        project_rules = target.with_suffix(".kicad_pro").is_file()
        ignored = parity.ignored_blocking_types(target.with_suffix(".kicad_pro"))
    loaded = rules["status"] in {"loaded", "none"}
    mode = "qualified" if project_rules and loaded else "shadow"
    report.evidence["provider_results/kicad_cli/pcb_drc.json"] = {
        "schema_version": "pcb_review_provider_call.v1", "provider": "kicad_cli",
        "provider_mode": mode, "provider_version": kicad_version(), "tool": "pcb drc", **call,
        "started_at": started, "ended_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "snapshot_path": str(board), "snapshot_sha256_before": before, "snapshot_sha256_after": before,
        "snapshot_unchanged": True, "report_path": "drc.raw.json", "drc_input": f"{DRC_SCRATCH}/{board.name}",
        "staged_inputs": staged, "custom_rules": rules, "schematic_parity_requested": requested,
        "staged_schematic_files": files}
    report.evidence["drc.raw.json"] = raw
    if DRC in selected:
        owners = footprint_item_owners(board.read_text(encoding="utf-8"))
        report.evidence["drc.footprint_owners.json"] = owners
        errors, intrinsic, warnings = split_drc_violations(raw, owners)
        why = (rules["message"] if not loaded else "No matching project rules beside the board."
               if not project_rules else "")
        report.check(DRC, "unknown" if why else "fail" if errors else "pass", mode=mode, reason=why,
                     labels=[violation_rule(e) for _, e in errors])
        if not loaded:
            report.finding(DRC, "pcb.drc.custom_rules_not_loaded", why, "manual_review",
                           "Repair the project custom rules and rerun DRC.", outcome="unknown")
        for _, entry in errors:
            kind, action = (starved_thermal_repair([entry], owners)
                            if violation_rule(entry) == "starved_thermal" else
                            ("manual_review", "Resolve the KiCad violation."))
            _drc_finding(report, DRC, entry, "pcb.drc", "must", kind, action)
        defects = {}
        for _, entry in intrinsic:
            reference = footprint_intrinsic_reference(entry, owners)
            defects.setdefault((reference, violation_rule(entry)), []).append(entry)
        for (ref, rule), entries in defects.items():
            report.finding(DRC, f"pcb.drc.footprint_intrinsic.{ref}.{rule}",
                           f"{len(entries)} {rule} violation(s) inside {ref}.", "library_footprint",
                           "Fix the library footprint.", level="should",
                           objects=sorted({obj["uuid"] for entry in entries for obj in entry.get("items", [])
                                           if obj.get("uuid")}))
        bodies = report.evidence.get("pcb_assembly_bodies.json", {})
        body_pairs = {frozenset(r["refs"]): r for r in bodies.get("violations", [])}
        cosmetic, promoted = group_drc_warnings(warnings, body_pairs)
        for rule, entries in cosmetic.items():
            kind, action = (starved_thermal_repair([entry for _, entry in entries], owners)
                            if rule == "starved_thermal" else
                            ("manual_review", "Inspect the raw DRC warning."))
            report.finding(DRC, f"pcb.drc.warning.{rule}", f"{len(entries)} KiCad warning(s): {rule}.",
                           kind, action, level="info")
        for pair in promoted:
            row = body_pairs[pair]
            report.finding(DRC, f"pcb.drc.warning.silk_overlap.{'-'.join(row['refs'])}",
                           "Silk overlaps between bodies below the minimum spacing.", "footprint_move",
                           "Move the parts apart.", objects=row["footprint_ids"])
    if CONNECTIVITY in selected:
        analyzer = report.evidence["pcb_connectivity.json"]
        state, notes = connectivity_verdict(project_rules, normalize_unconnected_items(
            raw.get("unconnected_items", [])), analyzer)
        report.check(CONNECTIVITY, "unknown" if state == "conflict" else state,
                     reason=" ".join(notes), mode="qualified" if project_rules and state != "conflict"
                     else "shadow", labels=[n["net_name"] for n in analyzer["disconnected_nets"]])
        for row in analyzer["disconnected_nets"]:
            report.finding(CONNECTIVITY, f"pcb.connectivity.net.{row['net_code']}",
                           f"{row['net_name']} has {row['island_count']} islands.", "reroute",
                           "Join the disconnected copper.", nets=[row["net_name"]],
                           objects=[f"net:{row['net_code']}"], outcome="unknown" if state == "conflict" else "fail")
        if state == "conflict":
            report.finding(CONNECTIVITY, "pcb.connectivity.provider_conflict", notes[-1],
                           "manual_review", "Compare the islands with KiCad's ratsnest.", outcome="unknown",
                           nets=[row["net_name"] for row in analyzer["disconnected_nets"]])
        if DRC not in selected:
            for entry in raw.get("unconnected_items", []):
                _drc_finding(report, CONNECTIVITY, entry, "pcb.drc", "must", "reroute", "Join the islands.")
    if PARITY in selected:
        entries = [(i, e) for i, k, e in drc_entries(raw) if k == "schematic_parity"]
        state, reason, count = parity.parity_outcome(binding, fresh, reason, problems, call, entries, ignored)
        qualified = state in {"pass", "fail"}
        report.check(PARITY, ("not_applicable" if not parity.is_bound(binding) else state
                              if qualified else "unknown"), reason=reason,
                     mode="qualified" if qualified else "shadow",
                     labels=[f"{e.get('type', '')}: {e.get('description', '')}" for _, e in entries
                             if parity.is_blocking(e)])
        report.evidence["pcb_schematic_parity.json"] = {
            "schema_version": parity.ARTIFACT_SCHEMA, "status": state, "reason": reason,
            "binding": {k: v for k, v in binding.items() if k.startswith("schematic_")},
            "requested": requested, "console_count": count, "ignored_blocking_types": ignored,
            "drc_envelope_ref": "provider_results/kicad_cli/pcb_drc.json", "limitations": parity.LIMITATIONS,
            "entries": [{"raw_ref": f"drc.raw.json#violation-{i}", "type": e.get("type", ""),
                         "blocking": parity.is_blocking(e), "kicad_severity": e.get("severity", ""),
                         "description": e.get("description", ""), "items": e.get("items", [])}
                        for i, e in entries]}
        for _, e in entries:
            _drc_finding(report, PARITY, e, PARITY, "must" if parity.is_blocking(e) else "should",
                         "schematic_sync", "Synchronize the board with its bound schematic.")
        if not qualified:
            gap = ("unavailable" if not parity.is_bound(binding) else
                   "ignored_rules" if state == "unknown" else state)
            report.finding(PARITY, f"{PARITY}.{gap}", reason, "manual_review",
                           "Restore schematic parity evidence.", outcome="unknown",
                           level="must" if parity.is_bound(binding) else "should")
