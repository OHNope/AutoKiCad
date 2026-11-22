#!/usr/bin/env python3
"""Mechanical lands that share a contact's pin number on a non-ground board net."""

from __future__ import annotations

from typing import Any

CHECK_ID = "pcb.footprint.mechanical_pad_nets"
REVIEW_PREFIX = "pcb.footprint.mechanical_pad."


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
