"""Minimal phase artifacts that pass the generation phase gate's content validation."""

from __future__ import annotations

from typing import Any


def gate_valid_content(kind: str, state: dict[str, Any]) -> dict[str, Any]:
    """Schema-valid content for kinds the gate validates; a placeholder for every other kind."""
    generation_id = state["generation_id"]
    if kind == "requirements_receipt":
        return {"schema_version": "requirements_receipt.v2",
                "workflow_id": state["workflow_id"], "generation_id": generation_id,
                "phase": "requirements",
                "project_spec": {"kind": "project_spec", "path": "project_spec.json"},
                "requirements": {},
                "signal_intent": {"kind": "signal_intent", "path": "signal_intent.json"},
                "interface_intent": {"schema_version": "signal_intent.v1",
                                     "generation_id": generation_id, "interfaces": []},
                "status": "passed",
                "created_at": "2026-01-01T00:00:00+00:00"}
    if kind == "source_mpn_evidence_receipt":
        return {"schema_version": "source_evidence_closure.v1", "status": "passed",
                "gate_passed": True}
    if kind == "library_contract_receipt":
        return {"schema_version": "footprint_assignment.v1", "generation_id": generation_id,
                "items": []}
    if kind == "topology_spec":
        return {"schema_version": "topology_spec.v1", "generation_id": generation_id,
                "source": {"producer": "build_topology_write_receipt",
                           "schematic_sha256": "sha256:" + "0" * 64,
                           "electrical_fingerprint": "sha256:" + "0" * 64},
                "items": []}
    if kind == "topology_write_receipt":
        return {"schema_version": "topology_write_receipt.v1",
                "workflow_id": state["workflow_id"], "generation_id": generation_id,
                "phase": "topology_write", "schematic_sha256": "sha256:" + "0" * 64,
                "topology_spec": {"kind": "topology_spec", "path": "topology_spec.json"},
                "status": "passed", "created_at": "2026-01-01T00:00:00+00:00"}
    return {"kind": kind}
