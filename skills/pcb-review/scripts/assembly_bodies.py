#!/usr/bin/env python3
"""Courtyard sanity and assembly body spacing for the PCB review.

KiCad's courtyard check trusts the library courtyard.  The SC035HGS adapter passed it, the
placement gate and this review with SOT-23-5 bodies touching, because the imported courtyards were
drawn on the pad box; JLCPCB then rejected the PCBA order.  These checks measure the bodies.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    DEFAULT_MIN_BODY_GAP_MM, WEAK_BODY_SOURCES, assembly_body_report, describe_pair)

SPACING_CHECK = "pcb.assembly.body_spacing"
COURTYARD_CHECK = "pcb.footprint.courtyard_sanity"
SPACING_PREFIX = "pcb.assembly.body_spacing."
COURTYARD_PREFIX = "pcb.footprint.courtyard."
ARTIFACT = "pcb_assembly_bodies.json"
EXCLUSION_CODES = {"courtyard_excludes_pads", "courtyard_excludes_fab_body",
                   "courtyard_excludes_silk_outline"}
_FINDING_TEXT = {
    "courtyard_missing": "has no courtyard",
    "courtyard_excludes_pads": "courtyard leaves pads {pad_numbers} out by up to "
                               "{max_protrusion_mm} mm",
    "courtyard_excludes_fab_body": "courtyard leaves the F.Fab body out by up to "
                                   "{max_protrusion_mm} mm",
    "courtyard_excludes_silk_outline": "courtyard leaves the silk body outline out by up to "
                                       "{max_protrusion_mm} mm (no F.Fab layer)",
    "courtyard_hugs_pads": "courtyard hugs the pads (largest margin {max_margin_mm} mm), so it "
                           "carries no body or assembly margin",
}


def run(board: Path, min_gap_mm: float = DEFAULT_MIN_BODY_GAP_MM) -> dict[str, Any]:
    """The `pcb_assembly_spacing.v1` report; a provider failure becomes an `error` report."""
    try:
        return {**assembly_body_report(board, min_gap_mm), "status": "ok"}
    except Exception as exc:  # noqa: BLE001 - reported as a blocking provider error
        return {"schema_version": "pcb_assembly_spacing.v1", "status": "error", "error": str(exc),
                "min_gap_mm": min_gap_mm, "violations": [], "closest_pairs": [],
                "courtyard_findings": [], "body_sources": {}, "limitations": []}


def spacing_status(report: dict[str, Any]) -> str:
    if report.get("status") == "error":
        return "error"
    return "fail" if report["violations"] else "pass"


def courtyard_status(report: dict[str, Any]) -> str:
    if report.get("status") == "error":
        return "error"
    return "fail" if report["courtyard_findings"] else "pass"


def spacing_assumptions(report: dict[str, Any]) -> list[str]:
    weak = sorted(ref for source in WEAK_BODY_SOURCES
                  for ref in report.get("body_sources", {}).get(source, []))
    return [f"Minimum body gap {report['min_gap_mm']:g} mm (JLCPCB's assembly minimum by default).",
            *report.get("limitations", []),
            *([f"{len(weak)} footprint(s) have neither F.Fab nor silk and were measured by "
               f"courtyard or pads: {', '.join(weak[:20])}"] if weak else [])]


def blocking_pairs(report: dict[str, Any]) -> set[frozenset[str]]:
    """Reference pairs whose bodies are within the minimum: their silk overlap is not cosmetic."""
    return {frozenset(row["refs"]) for row in report.get("violations", [])}


def spacing_review_id(refs: list[str]) -> str:
    return f"{SPACING_PREFIX}{'-'.join(refs)}"


def spacing_review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    """One blocking item per same-side pair closer than the minimum, with the measured gap."""
    if report.get("status") == "error":
        return [{
            "review_id": f"{SPACING_PREFIX}provider_error", "source": "kicad_auto",
            "level": "must", "severity": 1.0, "score_delta": 0, "object_scope": "board",
            "objects": [], "category": "assembly",
            "message": f"Assembly body spacing could not be measured: {report.get('error')}",
            "reason": "Without body evidence a touching or overlapping pair cannot be ruled out.",
            "evidence": {"locations": [], "layers": [], "nets": [], "raw_refs": [artifact_ref],
                         "render_refs": [], "source_refs": [], "confidence": 1.0},
            "blocking_level": "blocks_release", "waiver_allowed": False,
            "suggested_fix_kind": "manual_review",
            "suggested_action": "Fix the board read error and rerun the review.",
        }]
    minimum = report["min_gap_mm"]
    items = []
    for row in report["violations"]:
        first, second = row["refs"]
        shortfall = round(minimum - row["gap_mm"], 3)
        items.append({
            "review_id": spacing_review_id(row["refs"]), "source": "kicad_auto",
            "level": "must", "severity": 1.0, "score_delta": 0, "object_scope": "footprint",
            "objects": row["footprint_ids"], "category": "assembly",
            "message": (f"{describe_pair(row)} on the {row['side']} side: the component bodies "
                        f"need at least {minimum:g} mm for assembly "
                        f"(short by {shortfall:.3f} mm)."),
            "reason": ("An assembler rejects parts whose bodies are closer than its minimum "
                       "(JLCPCB: 0.2 mm). KiCad's courtyard check cannot see this when a library "
                       "courtyard excludes the body."),
            "evidence": {"locations": [], "layers": [], "nets": [], "raw_refs": [artifact_ref],
                         "render_refs": [], "source_refs": [], "confidence": 1.0,
                         "gap_mm": row["gap_mm"], "min_gap_mm": minimum,
                         "references": row["refs"], "body_sources": row["body_sources"]},
            "blocking_level": "blocks_release", "waiver_allowed": True,
            "suggested_fix_kind": "footprint_move",
            "suggested_action": (f"Move {first} or {second} until the bodies are {minimum:g} mm "
                                 "apart, then rerun validate_pcb_placement and this review; silk "
                                 "overlap between them is the same defect, not a silk cleanup."),
        })
    return items


def courtyard_review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    """One non-blocking item per library footprint whose courtyard misrepresents the part."""
    items = []
    for row in report.get("courtyard_findings", []):
        text = "; ".join(_FINDING_TEXT[finding["code"]].format(
            **{key: (", ".join(value) if isinstance(value, list) else value)
               for key, value in finding.items()}) for finding in row["findings"])
        excludes = any(finding["code"] in EXCLUSION_CODES for finding in row["findings"])
        items.append({
            "review_id": f"{COURTYARD_PREFIX}{row['library_id']}", "source": "kicad_auto",
            "level": "should", "severity": 0.5 if excludes else 0.3, "score_delta": 0,
            "object_scope": "footprint", "objects": row["footprint_ids"], "category": "footprint",
            "message": f"{row['library_id']} ({', '.join(row['references'])}): {text}.",
            "reason": ("KiCad's courtyard DRC and any courtyard-based placement check trust this "
                       "outline; the assembly body spacing check measures the bodies instead."),
            "evidence": {"locations": [], "layers": [], "nets": [], "raw_refs": [artifact_ref],
                         "render_refs": [], "source_refs": [], "confidence": 1.0,
                         "findings": row["findings"], "references": row["references"]},
            "blocking_level": "non_blocking", "waiver_allowed": True,
            "suggested_fix_kind": "footprint_library_fix",
            "suggested_action": ("Redraw the courtyard around pads and body plus the IPC margin "
                                 "(0.25 mm nominal) and add an F.Fab body outline in the library."),
        })
    return items
