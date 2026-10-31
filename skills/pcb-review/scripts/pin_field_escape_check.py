#!/usr/bin/env python3
"""Pad arrays of three or more rows: escape never checked, so only the user's acceptance passes.

The placement gate reports such a BGA/LGA-style array as a blocking ``pin_field_escape_unchecked``
finding.  A board can reach review without that gate (manual update, an imported board, a move
after the gate), so the review detects the arrays itself with the gate's own detection.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    apply_pin_field_confirmations, pin_field_confirmations, unchecked_pin_fields,
)

CHECK_ID = "pcb.placement.pin_field_escape"
REVIEW_PREFIX = "pcb.placement.pin_field_escape."
ARTIFACT = "pcb_pin_field_escape.json"
LIMITATIONS = [
    "The escape capacity of a 3+-row pad array is never evaluated; an accepted array passes on "
    "the user's recorded acceptance, not on a fan-out proof.",
    "An array is the placement gate's pad lattice: an interior pad with a neighbour on all four "
    "sides whose routed net differs from a neighbour's, so an all-one-net thermal grid is not one.",
]


def run(board: Path, board_graph: dict[str, Any]) -> dict[str, Any]:
    """Review ``board`` from its pcb_graph.v1 ``board_graph``."""
    arrays = unchecked_pin_fields(board_graph)
    apply_pin_field_confirmations(arrays, pin_field_confirmations(board, board_graph))
    return {"schema_version": "pcb_pin_field_escape_review.v1",
            "status": "fail" if any(item["blocking"] for item in arrays) else "pass",
            "arrays": arrays, "limitations": LIMITATIONS}


def _shape(item: dict[str, Any]) -> str:
    rows, columns = item["lattice_rows_columns"]
    return f"{item['reference']} ({item['library_id']}): {rows}x{columns} pad array"


def residual_risks(report: dict[str, Any]) -> list[str]:
    return [f"{_shape(item)}: escape capacity never checked; the user accepted it "
            f"({item['user_accepted']['confirmation_id']}: {item['user_accepted']['reason']})."
            for item in report["arrays"] if item.get("user_accepted")]


def review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    items = []
    for item in report["arrays"]:
        accepted, stale = item.get("user_accepted"), item.get("confirmation_invalidated")
        if accepted:
            message = (f"{_shape(item)}: escape capacity not checked; accepted by the user "
                       f"({accepted['confirmation_id']}).")
            action = "Carry the accepted risk into the report; no change is needed."
        else:
            message = item["message"] + (
                f"; the user's acceptance {stale['confirmation_id']} no longer matches the "
                f"footprint (changed: {', '.join(stale['changed'])})" if stale else "")
            action = (f"Ask the user whether to accept {item['reference']}'s unchecked escape; "
                      "only on their explicit acceptance record it with "
                      f"confirm_pcb_pin_field_escape(board_path, '{item['reference']}', reason). "
                      "Otherwise prove the fan-out (escape pattern, via-in-pad or HDI) or "
                      "redesign the footprint or placement, then review again.")
        items.append({
            "review_id": f"{REVIEW_PREFIX}{item['reference']}", "source": "kicad_auto",
            "level": "must" if item["blocking"] else "should",
            "severity": 1.0 if item["blocking"] else 0.5, "score_delta": 0,
            "object_scope": "footprint", "objects": [item["footprint_id"]],
            "category": "placement", "message": message,
            "reason": "Interior pads of a 3+-row array escape between other pads or by via; no "
                      "check measures that, so only the user can accept it.",
            "evidence": {"locations": [], "layers": [], "nets": [], "raw_refs": [artifact_ref],
                         "render_refs": [], "source_refs": [], "confidence": 1.0,
                         "pin_field_escape": {key: item[key] for key in (
                             "library_id", "lattice_rows_columns", "lattice_pitch_mm",
                             "interior_pad_count", "interior_pads", "user_accepted",
                             "confirmation_invalidated") if item.get(key) is not None}},
            "blocking_level": "blocks_release" if item["blocking"] else "non_blocking",
            # The acceptance is the bound confirmation, never a review waiver.
            "waiver_allowed": False,
            "suggested_fix_kind": "user_confirmation" if item["blocking"] else "none",
            "suggested_action": action,
        })
    return items
