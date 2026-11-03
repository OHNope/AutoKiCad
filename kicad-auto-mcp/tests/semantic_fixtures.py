"""Minimal current-format semantic handoff artifacts for tests.

Each kind carries exactly its registered schema (``SEMANTIC_ARTIFACT_REGISTRY``), so a fixture
reads through the one fail-closed semantic reader like a published handoff does.
"""

from __future__ import annotations

from typing import Any, Iterable

from kicad_auto_mcp.sch.generation_artifact_schemas import (SEMANTIC_ARTIFACT_REGISTRY,
                                                            SEMANTIC_HANDOFF_ARTIFACTS)

#: The placement scopes a ready handoff with no antenna, closed roles and no interfaces has.
READY_PLACEMENT_SCOPES = [
    {"scope_id": "pcb_placement.antenna", "status": "not_applicable", "guidance_ids": [],
     "gaps": [], "justification": "no onboard antenna"},
    {"scope_id": "pcb_placement.component_roles", "status": "complete", "guidance_ids": [],
     "gaps": []},
    {"scope_id": "pcb_placement.signal_paths", "status": "complete", "guidance_ids": [],
     "gaps": []},
]
#: The coverage status fields of a handoff that is ready for schematic and PCB.
READY_COVERAGE = {
    "status": "complete",
    "covered_scopes": ["ordinary_net_routing", "semantic_functional_block_placement",
                       "pcb_placement.antenna", "pcb_placement.component_roles",
                       "pcb_placement.signal_paths"],
    "degraded_scopes": [], "blocked_scopes": [], "unresolved_items": [],
    "readiness": {"schematic_ready": True, "pcb_ready": True, "schematic_blockers": [],
                  "pcb_blockers": []},
}

# The circuit the example's signal paths run on: U1.27 -> R1 -> J2.5 (SD_CLK), U1.29 <-> J2.7
# (SD_DAT0, pulled up by R5), and R9 limiting a status LED.
EXAMPLE_NETS = [
    {"name": "SD_CLK_SRC", "pins": ["R1.2", "U1.27"]},
    {"name": "SD_CLK", "pins": ["J2.5", "R1.1"]},
    {"name": "SD_DAT0", "pins": ["J2.7", "R5.1", "U1.29"]},
    {"name": "+3V3", "pins": ["R5.2"]},
    {"name": "STATUS", "pins": ["R9.1", "U1.30"]},
    {"name": "LED_A", "pins": ["D1.1", "R9.2"]},
]
EXAMPLE_INTENT = {"schema_version": "signal_intent.v1", "analysis_id": "sem-example", "interfaces": [{
    "interface_id": "microsd", "host_refs": ["U1"], "device_refs": ["J2"],
    "signals": [
        {"signal": "SD_CLK", "class": "clock", "direction": "unidirectional",
         "driver_side": "host", "match_group": "sdio",
         "series_parts": [{"ref": "R1", "role": "source_termination", "placement": "near_driver"}]},
        {"signal": "SD_DAT0", "class": "data", "direction": "bidirectional",
         "driver_side": "host", "match_group": "sdio", "series_parts": []}],
    "match_groups": [{"group_id": "sdio", "reference_signal": "SD_CLK", "window_mm": 1.27,
                      "evidence_refs": ["example-layout-guide#sdio"]}],
    "evidence_refs": ["prompt#microsd"]}]}


def semantic_documents(analysis_id: str, *, coverage: dict[str, Any],
                       placement_scopes: list[dict[str, Any]] | None = None,
                       component_roles: Iterable[dict[str, Any]] = (),
                       signal_paths: Iterable[dict[str, Any]] = (),
                       interfaces: Iterable[dict[str, Any]] = ()) -> dict[str, dict[str, Any]]:
    """kind -> document for every handoff kind; ``coverage`` holds the coverage.v2 status fields
    (status, covered/degraded/blocked scopes, unresolved items, readiness)."""
    scopes = list(READY_PLACEMENT_SCOPES if placement_scopes is None else placement_scopes)
    documents = {kind: {"schema_version": SEMANTIC_ARTIFACT_REGISTRY[kind],
                        "analysis_id": analysis_id, "items": []}
                 for kind in sorted(SEMANTIC_HANDOFF_ARTIFACTS)}
    documents["signal_intent"] = {"schema_version": SEMANTIC_ARTIFACT_REGISTRY["signal_intent"],
                                  "analysis_id": analysis_id, "interfaces": list(interfaces)}
    documents["pcb_guidance"] = {
        "schema_version": SEMANTIC_ARTIFACT_REGISTRY["pcb_guidance"], "analysis_id": analysis_id,
        "recovery_pipeline": "sch_semantic_analysis", "items": [], "placement_scopes": scopes,
        "signal_paths": list(signal_paths), "non_series_passives": [],
        "special_net_classification": []}
    documents["coverage"] = {"schema_version": SEMANTIC_ARTIFACT_REGISTRY["coverage"],
                             "analysis_id": analysis_id, "unknown_scopes": [], **coverage,
                             "placement_scopes": scopes}
    documents["component_roles"]["items"] = list(component_roles)
    return documents
