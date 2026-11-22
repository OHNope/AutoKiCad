"""Review item projection for KiCad parity entries."""
import json
from typing import Any

from kicad_auto_mcp.api import parity_entry_blocks, sha256_hex

REVIEW_PREFIX = "pcb.schematic.parity."

SUGGESTED_ACTIONS = {
    "footprint_symbol_mismatch":
        "Decide which side is intended, then make them agree: set_footprint_attributes on a "
        "generation workspace candidate for DNP/BOM flags, or set_schematic_symbol_attributes on "
        "the schematic; a value or footprint difference needs Update PCB from Schematic (F8). "
        "Rerun the review.",
    "footprint_symbol_field_mismatch":
        "Optional: Update PCB from Schematic (F8) to sync field text.",
    "footprint_filters_mismatch":
        "Optional: check the assigned footprint against the symbol's footprint filters.",
}
DEFAULT_ACTION = ("Update PCB from Schematic (F8) in KiCad on the active project, then start a new "
                  "generation workspace from the updated board and rerun the review.")


def review_items(entries: list[tuple[int, dict[str, Any]]], raw_ref: str
                 ) -> list[dict[str, Any]]:
    """One item per parity entry; `entries` carries each entry's 1-based raw DRC index."""
    items = []
    for index, entry in entries:
        kind = str(entry.get("type") or "schematic_parity")
        blocking = parity_entry_blocks(entry)
        digest = sha256_hex(json.dumps(entry, sort_keys=True))[:12]
        items.append({
            "review_id": f"{REVIEW_PREFIX}{kind}.{digest}", "source": "kicad_builtin",
            "level": "must" if blocking else "should", "severity": 1.0 if blocking else 0.3,
            "score_delta": 0, "object_scope": "footprint", "objects": entry.get("items", []),
            "category": "schematic_parity",
            "message": str(entry.get("description") or kind),
            "reason": ("The board and its schematic disagree about what is built."
                       if blocking else
                       "Field text differs between the footprint and its symbol."),
            "evidence": {"locations": [], "layers": [], "nets": [],
                         "raw_refs": [f"{raw_ref}#violation-{index}"], "render_refs": [],
                         "source_refs": [], "confidence": 1.0,
                         "kicad_severity": str(entry.get("severity") or "")},
            "blocking_level": "blocks_release" if blocking else "non_blocking",
            "waiver_allowed": not blocking,
            "suggested_fix_kind": "schematic_sync",
            "suggested_action": SUGGESTED_ACTIONS.get(kind, DEFAULT_ACTION),
        })
    return items


def gap_item(status: str, reason: str, artifact_ref: str, *, blocking: bool) -> dict[str, Any]:
    """The parity check could not produce evidence: unavailable, stale or not run."""
    return {
        "review_id": f"{REVIEW_PREFIX}{status}", "source": "kicad_auto",
        "level": "must" if blocking else "should", "severity": 1.0 if blocking else 0.3,
        "score_delta": 0, "object_scope": "board", "objects": [], "category": "schematic_parity",
        "message": f"Schematic parity was not checked: {reason}",
        "reason": "Without parity evidence the board may not match its schematic (missing or "
                  "extra parts, pad nets, DNP/BOM attributes).",
        "evidence": {"locations": [], "layers": [], "nets": [], "raw_refs": [artifact_ref],
                     "render_refs": [], "source_refs": [], "confidence": 1.0},
        "blocking_level": "blocks_release" if blocking else "non_blocking",
        "waiver_allowed": not blocking,
        "suggested_fix_kind": "manual_review",
        "suggested_action": ("Fix the cause and rerun the review." if blocking else
                             "Pass --schematic at review init when the board has a schematic."),
    }
