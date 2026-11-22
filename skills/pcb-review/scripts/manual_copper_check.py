#!/usr/bin/env python3
"""Hand-drawn copper: every span on the board with the justification it was drawn under.

pcb-generation may draw tracks, arcs and vias by hand only under a recorded
``pcb_manual_copper_justification.v2``.  The span is ordinary copper to DRC and connectivity, so
this check never blocks; it lists each span as a residual with its reasons so a reviewer reads
what no planner produced.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import manual_copper_spans  # noqa: E402

REVIEW_PREFIX = "pcb.routing.manual_copper."
ARTIFACT = "pcb_manual_copper.json"


def run(board: Path, board_graph: dict[str, Any]) -> dict[str, Any]:
    """The justified hand-copper spans ``board`` carries, from its pcb_graph.v1 ``board_graph``."""
    return {"schema_version": "pcb_manual_copper_review.v2",
            "spans": manual_copper_spans(board, board_graph)}


def _summary(span: dict[str, Any]) -> str:
    objects = span["objects_on_board"]
    count = "an unknown number of objects (its workspace is gone)" if objects is None \
        else f"{len(objects)} object(s)"
    citations = ", ".join(f"{item['kind']} {item.get('plan_id') or item.get('finding_id')}"
                          for item in span["evidence"])
    return (f"{span['justification_id']} ({span['intent']}) on {', '.join(span['nets'])}: "
            f"{count} drawn by hand under {citations}")


def residual_risks(report: dict[str, Any]) -> list[str]:
    return [f"Manual copper {_summary(span)}. Reason: {span['reason']} Judgement: "
            f"{span['judgement']}" for span in report["spans"]]


def review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    items = []
    for span in report["spans"]:
        items.append({
            "review_id": f"{REVIEW_PREFIX}{span['justification_id']}", "source": "kicad_auto",
            "level": "should", "severity": 0.2, "score_delta": 0,
            "object_scope": "net", "objects": span["objects_on_board"] or [],
            "category": "routing", "message": f"Manual copper {_summary(span)}.",
            "reason": "No planner produced this copper; DRC and connectivity judge it like any "
                      "other, the justification records why it was drawn by hand.",
            "evidence": {"locations": [span["region_mm"]], "layers": [], "nets": span["nets"],
                         "raw_refs": [artifact_ref], "render_refs": [span["render"]["path"]],
                         "source_refs": [span["path"]],
                         "confidence": 1.0,
                         "manual_copper": {key: span[key] for key in (
                             "justification_id", "sha256", "intent", "region_mm",
                             "evidence", "geometry_facts", "reason", "judgement")}},
            "blocking_level": "non_blocking", "waiver_allowed": False,
            "suggested_fix_kind": "none",
            "suggested_action": "Read the justification against the render; re-plan the span "
                                "with a planner once one can place it.",
        })
    return items
