#!/usr/bin/env python3
"""Component roles: every footprint has an AI-authored role record, and connectors and onboard
antennas sit the way their records say."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import review_component_roles  # noqa: E402

CHECK_ID = "pcb.placement.component_roles"
REVIEW_PREFIX = "pcb.placement.component_roles."
ARTIFACT = "pcb_component_roles.json"


def run(board_graph: dict[str, Any], component_roles: dict[str, Any] | None) -> dict[str, Any]:
    """Review the board's full pcb_graph.v1 (footprint envelopes and outline)."""
    return review_component_roles(board_graph, component_roles)


def review_items(report: dict[str, Any], artifact_ref: str) -> list[dict[str, Any]]:
    return [{
        "review_id": f"{REVIEW_PREFIX}{item['reference'] or 'board'}.{item['code']}",
        "source": "kicad_auto", "level": item["level"],
        "severity": 1.0 if item["blocking"] else 0.5, "score_delta": 0,
        "object_scope": "footprint" if item["object_id"] else "board",
        "objects": [item["object_id"]] if item["object_id"] else [],
        "category": "placement", "message": item["message"],
        "reason": "What a part is comes only from its role record; a cable or mating board can "
                  "only be inserted from the side the connector opening faces, and an onboard "
                  "antenna needs its end at a board edge.",
        "evidence": {"locations": [], "layers": [], "nets": [], "raw_refs": [artifact_ref],
                     "render_refs": [], "source_refs": [], "confidence": 1.0,
                     "component_roles": {"code": item["code"], **item.get("evidence", {})}},
        "blocking_level": "blocks_release" if item["blocking"] else "non_blocking",
        "waiver_allowed": True,
        "suggested_fix_kind": "placement_repair",
        "suggested_action": item["suggested_action"],
    } for item in report["findings"]]
