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
