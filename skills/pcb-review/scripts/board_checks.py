#!/usr/bin/env python3
"""Signal-path, reference-plane, stackup and power-via checks: one module, eleven check results.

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
from kicad_auto_mcp.api import FIX_KIND  # noqa: E402

ARTIFACT = "pcb_board_checks.json"
REVIEW_PREFIXES = ("pcb.signal_path.", "pcb.reference_plane.", "pcb.stackup.", "pcb.power.")

def review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    if report["schema_version"] != "pcb_board_checks.v2":
        raise ValueError("unsupported board checks report")
    items = []
    for check_id in report["checks"]:
        for finding in report["checks"][check_id]["findings"]:
            must = finding["level"] == "must"
            planes = finding["measured"].get("affected_planes", [])
            nets = sorted({plane["plane_net"] for plane in planes})
            if not nets and finding.get("net_name"):
                nets = [finding["net_name"]]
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
                             "layers": sorted({plane["layer"] for plane in planes}), "nets": nets, "raw_refs": [artifact_ref], "render_refs": [],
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
    for check_id in report["checks"]:
        check = report["checks"][check_id]
        if check["status"] == "not_applicable":
            risks.append(f"{check_id} not applicable: {check['reason']}.")
    return risks
