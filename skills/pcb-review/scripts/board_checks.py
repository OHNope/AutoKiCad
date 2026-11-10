#!/usr/bin/env python3
"""Signal-path, reference-plane, stackup and power-via checks: one module, ten check results.

The measurements live in kicad-auto-mcp (``run_board_checks``); this module writes them as one
staged artifact, one check result per check and one review item per finding.  A finding's
``level`` is its own (``must`` only with datasheet, config or user evidence); only a ``must``
finding blocks release.  An ``unknown`` finding stays in the report and ranks its region.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import run_board_checks  # noqa: E402

ARTIFACT = "pcb_board_checks.json"
CHECK_IDS = (
    "pcb.signal_path.series_termination", "pcb.signal_path.xsignal_length",
    "pcb.signal_path.match_group", "pcb.signal_path.branch_stub",
    "pcb.reference_plane.adjacent_coverage", "pcb.reference_plane.transition",
    "pcb.reference_plane.split_crossing", "pcb.reference_plane.via_slot",
    "pcb.stackup.signal_over_power", "pcb.power.via_current", "pcb.power.entry_current",
)
REVIEW_PREFIXES = ("pcb.signal_path.", "pcb.reference_plane.", "pcb.stackup.", "pcb.power.")
FIX_KIND = {
    "pcb.signal_path.series_termination": "footprint_move",
    "pcb.signal_path.xsignal_length": "reroute",
    "pcb.signal_path.match_group": "reroute",
    "pcb.signal_path.branch_stub": "footprint_move",
    "pcb.reference_plane.adjacent_coverage": "zone_repair",
    "pcb.reference_plane.transition": "add_return_via",
    "pcb.reference_plane.split_crossing": "reroute",
    "pcb.reference_plane.via_slot": "zone_repair",
    "pcb.stackup.signal_over_power": "manual_review",
    "pcb.power.via_current": "add_return_via",
    "pcb.power.entry_current": "pad_zone_connection",
}


def run(board: Path, graph: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    plating = config.get("via_plating_mm")
    result = run_board_checks(board, graph, via_plating_mm=float(plating) if plating else None)
    return {"schema_version": "pcb_board_checks.v1", **result}


def check_entries(report: dict[str, Any]) -> list[dict[str, Any]]:
    """``{check_id, status, level, reason, findings: [ids]}`` per check, in CHECK_IDS order."""
    return [{"check_id": check_id, "status": report["checks"][check_id]["status"],
             "level": report["checks"][check_id]["level"],
             "reason": report["checks"][check_id]["reason"],
             "findings": [item["finding_id"] for item in report["checks"][check_id]["findings"]]}
            for check_id in CHECK_IDS]


def review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    items = []
    for check_id in CHECK_IDS:
        for finding in report["checks"][check_id]["findings"]:
            must = finding["level"] == "must"
            items.append({
                "review_id": finding["finding_id"], "source": "kicad_auto",
                "level": finding["level"], "severity": 1.0 if must else 0.5, "score_delta": 0,
                "object_scope": "net" if finding.get("net_name") else "board",
                "objects": finding["objects"], "category": check_id.split(".")[1],
                "message": finding["message"],
                "reason": f"{check_id}: {finding['outcome']}"
                          + (f" (signal class {finding['signal_class']})"
                             if finding.get("signal_class") else ""),
                "evidence": {"locations": [finding["bbox_mm"]] if finding.get("bbox_mm") else [],
                             "layers": [], "nets": [finding["net_name"]] if finding.get("net_name")
                             else [], "raw_refs": [artifact_ref], "render_refs": [],
                             "source_refs": [], "confidence": 1.0,
                             "outcome": finding["outcome"], "pads": finding.get("pads", []),
                             "exceedance": finding["exceedance"], "measured": finding["measured"]},
                "blocking_level": "blocks_release" if must else "non_blocking",
                "waiver_allowed": not must,
                "suggested_fix_kind": FIX_KIND[check_id],
                "suggested_action": "Look at the region render, then fix with the routing or "
                                    "placement lever the fix kind names.",
            })
    return items


def residual_risks(report: dict[str, Any]) -> list[str]:
    risks = []
    if report["stackup"]["status"] != "read":
        risks.append("The board declares no stackup: reference adjacency uses stack order only "
                     "and via barrel lengths have no source.")
    for check_id in CHECK_IDS:
        check = report["checks"][check_id]
        if check["status"] == "not_applicable":
            risks.append(f"{check_id} not applicable: {check['reason']}.")
    return risks
