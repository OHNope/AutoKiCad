#!/usr/bin/env python3
"""Mechanical lands that share a contact's pin number on a non-ground board net."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    is_ground_or_no_net, mechanical_pad_net_finding, shared_number_mechanical_pads,
)

CHECK_ID = "pcb.footprint.mechanical_pad_nets"
REVIEW_PREFIX = "pcb.footprint.mechanical_pad."


def findings(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Judge every footprint of a `pcb_review_graph.v1` graph by its lands' own board nets."""
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    pads_by_footprint: dict[str, list[dict[str, Any]]] = {}
    for pad in graph["objects"]["pads"]:
        pads_by_footprint.setdefault(pad["footprint_id"], []).append(pad)
    result = []
    for footprint_id, pads in pads_by_footprint.items():
        footprint = footprints.get(footprint_id, {})
        library_id = footprint.get("library_id", "")
        rows = [{"number": pad["number"],
                 "position": [pad["local_position"]["x_mm"], pad["local_position"]["y_mm"]],
                 "size": [pad["size"]["x_mm"], pad["size"]["y_mm"]]} for pad in pads]
        for candidate in shared_number_mechanical_pads(rows, footprint_name=library_id):
            land = pads[candidate["pad_index"]]
            if is_ground_or_no_net(land.get("net_name")):
                continue
            finding = mechanical_pad_net_finding(
                candidate, reference=footprint.get("reference", "?"), footprint=library_id,
                net_name=land["net_name"])
            result.append({**finding, "pad_object_id": land["object_id"],
                           "footprint_object_id": footprint_id})
    return result


def review_items(items: list[dict[str, Any]], artifact_ref: str) -> list[dict[str, Any]]:
    return [{
        "review_id": f"{REVIEW_PREFIX}{item['reference']}.{item['pin']}.{item['pad']['pad_index']}",
        "source": "kicad_auto", "level": item["level"],
        "severity": 1.0 if item["blocking"] else 0.5, "score_delta": 0,
        "object_scope": "pad", "objects": [item["pad_object_id"], item["footprint_object_id"]],
        "category": "footprint", "message": item["reason"],
        "reason": "A land that shares a contact's pin number receives that contact's net, so the "
                  "router treats it as a connection point for the net.",
        "evidence": {"locations": [], "layers": [], "nets": [item["net"]],
                     "raw_refs": [artifact_ref], "render_refs": [], "source_refs": [],
                     "confidence": 1.0, "pad": item["pad"]},
        "blocking_level": "blocks_release" if item["blocking"] else "non_blocking",
        # A tab the datasheet deliberately ties to this net is a legitimate design.
        "waiver_allowed": True,
        "suggested_fix_kind": "footprint_library_fix",
        "suggested_action": item["suggested_action"],
    } for item in items]
