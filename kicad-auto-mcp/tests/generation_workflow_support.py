"""Shared fixtures of the generation workflow tests: imports and phase-advancing helpers,
re-exported whole through ``__all__``."""

import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.app import sch_workflow
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.connectivity import ConnectivityContractError
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.app.sch_workflow import (
    ALLOWED_API_IDS,
    WorkflowGateError,
    workflow_state_path,
    begin_workflow,
    classify_workflow_state,
    complete_phase,
    phase_contract,
    record_failure,
    reopen_phase,
    resume_after_diagnosis,
    resume_workflow,
)
from kicad_auto_mcp.pcb.project_init import initialize_project_git_repository
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.presentation_tools import (apply_presentation_transaction,
                                                     apply_topology_preserving_local_routing_transaction,
                                                     create_schematic_block,
                                                     reflow_schematic_blocks,
                                                     validate_schematic_block_layout)
from kicad_auto_mcp.tools.schematic_authoring_tools import add_schematic_symbol
from kicad_auto_mcp.tools.schematic_label_tools import (add_no_connect, add_schematic_wire,
                                                        batch_add_standard_power_symbols)
from kicad_auto_mcp.server import mcp
from kicad_auto_mcp.app.sch_workflow import persist_generation_artifact
from kicad_auto_mcp.tools.verification_tools import (_validate_power_flags_only, close_power_flags,
                                                     commit_connectivity_gate,
                                                     finalize_schematic_verification,
                                                     precheck_power_flags,
                                                     prepare_connectivity_contract,
                                                     validate_connectivity_contract,
                                                     validate_schematic_functional_block_connectivity)
from kicad_auto_mcp.tools.workflow_tools import (complete_schematic_generation_phase,
                                                 rebind_semantic_handoff,
                                                 validate_and_publish_semantic_handoff,
                                                 validate_existing_semantic_handoff)
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.outcome import (ApplyOutcome, ArtifactRef, Effects, SubjectRef,
                                         ValidationReport, WrittenState)
from kicad_auto_mcp.core.hash_utils import file_sha256
from workflow_fixtures import gate_valid_content

# The final verifier's own checks, isolated from the evidence-closure audit (covered separately).


_READY_HANDOFF = {"schema_version": "sch_semantic_analysis_handoff.v1", "state": "ready",
                  "coverage": {"status": "complete", "readiness": {"schematic_ready": True}}}


_REAL_CHECKPOINT = sch_workflow.create_git_checkpoint


@pytest.fixture(autouse=True)
def checkpoint_only_inside_git(monkeypatch):
    """Fixture projects outside a Git repository have nothing to checkpoint."""
    def checkpoint(root, message):
        if not (Path(root) / ".git").exists():
            return {"success": True, "committed": False, "reason": "no_changes"}
        return _REAL_CHECKPOINT(root, message)
    monkeypatch.setattr(sch_workflow, "create_git_checkpoint", checkpoint)


def _passing_evidence_closure(path, handoff, workflow_state, **_):
    return {"schema_version": "evidence_closure_receipt.v1", "status": "passed",
            "gate_passed": True, "semantic_handoff": {"path": str(handoff)},
            "failure_reasons": []}


def _artifact(root: Path, kind: str, value: object | None = None) -> dict[str, str]:
    state_path = workflow_state_path(root / "board.kicad_sch")
    if not state_path.is_file():
        candidates = list((root / ".kicad-auto" / "generation-workflows").glob("*.json"))
        state_path = candidates[0] if len(candidates) == 1 else state_path
    state = json.loads(state_path.read_text(encoding="utf-8"))
    artifact_root = Path(state["generation_staging"]) / "workflow-artifacts"
    artifact_root.mkdir(parents=True, exist_ok=True)
    path = artifact_root / f"{kind}.json"
    path.write_text(json.dumps(value or gate_valid_content(kind, state)) + "\n", encoding="utf-8")
    return {
        "kind": kind,
        "path": str(path),
        "sha256": file_sha256(path),
    }


def _begin_workflow(schematic: Path, generation_id: str) -> dict[str, object]:
    staging = schematic.parent / ".kicad-auto" / "staging" / generation_id
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(json.dumps({
        "schema_version": "sch_generation_handoff.v1",
        "generation_id": generation_id,
        "project": {"project_root": "../../..", "schematic_path": schematic.name},
    }) + "\n", encoding="utf-8")
    return begin_workflow(schematic, generation_id, staging)


def _advance_to_connectivity(schematic: Path, root: Path) -> str:
    state = _begin_workflow(schematic, "gen-test")
    token = state["phase_token"]
    for kinds in (
        ("requirements_receipt",),
        ("source_mpn_evidence_receipt",),
        ("library_contract_receipt",),
        ("topology_write_receipt", "topology_spec"),
    ):
        state = complete_phase(schematic, token, [_artifact(root, kind) for kind in kinds])
        token = state["phase_token"]
    assert state["phase"] == "connectivity_contract"
    return token


def _advance_to_connectivity_with_contract(
    schematic: Path, root: Path, contract: dict[str, object],
) -> tuple[str, str, Path]:
    state = _begin_workflow(schematic, "gen-contract")
    token = state["phase_token"]
    for kind in (
        "requirements_receipt", "source_mpn_evidence_receipt", "library_contract_receipt",
    ):
        state = complete_phase(schematic, token, [_artifact(root, kind)])
        token = state["phase_token"]
    contract_path = root / "connectivity_contract.json"
    contract_path.write_text(json.dumps(contract) + "\n", encoding="utf-8")
    state = complete_phase(schematic, token, [
        _artifact(root, "topology_write_receipt"),
        _artifact(root, "topology_spec"),
    ])
    contract_sha = file_sha256(contract_path)
    prepared = persist_generation_artifact(
        schematic, "connectivity_preparation_receipt", {
            "schema_version": "connectivity_preparation_receipt.v1",
            "schematic_path": str(schematic.resolve()),
            "schematic_sha256": file_sha256(schematic),
            "contract_path": str(contract_path),
            "contract_sha256": contract_sha,
            "contract_schema_version": contract.get("schema_version"),
            "topology_fingerprint": "topology-prepared",
            "findings": [],
            "status": "passed",
        },
    )
    receipt_id = prepared["sha256"]
    return state["phase_token"], receipt_id, contract_path


def _typed_manifest() -> dict[str, object]:
    return {
        "schema_version": "connectivity_contract.v1",
        "ground_net": "GND",
        "power_rails": ["VIN"],
        "functional_blocks": [],
        "required_block_kinds": [],
        "devices": [],
        "decoupling_capacitors": [],
        "required_pins": [],
        "power_flags": [],
    }


def _advance_to_topology_write(schematic: Path, root: Path) -> str:
    state = _begin_workflow(schematic, "gen-block")
    token = state["phase_token"]
    for kind in (
        "requirements_receipt",
        "source_mpn_evidence_receipt",
        "library_contract_receipt",
    ):
        state = complete_phase(schematic, token, [_artifact(root, kind)])
        token = state["phase_token"]
    assert state["phase"] == "topology_write"
    return token



def fake_write(status: str = "committed", snapshot: str = "sha256:" + "0" * 64,
               **detail: object) -> ApplyOutcome:
    """A schematic write outcome for tests that stand in for ``write_schematic``."""
    subject = SubjectRef(kind="schematic", identity={"schematic": "board.kicad_sch"},
                         state={"schematic": snapshot, "topology": "topology"})
    committed = status == "committed"
    return ApplyOutcome(
        operation="schematic_write", operation_id="op-test", subject=subject,
        after=subject if committed else None, status=status, complete=True,
        validation=ValidationReport(policy_id="sch.write.fast"),
        effects=Effects(written=[WrittenState(name="schematic", before=snapshot, after=snapshot)]),
        receipt=ArtifactRef(artifact_id="artifact:receipt", path="receipt", sha256=snapshot)
        if committed else None,
        detail={"checks": {}, "changed_refs": [],
                "topology": {"before": "topology", "after": "topology", "match": True},
                "snapshot": {"before": snapshot, "after": snapshot}, **detail})



def refused(call) -> str:
    """The message of a refused call, whether the tool raised or returned the error envelope."""
    try:
        result = call()
    except (KicadAutoError, ValueError) as exc:
        return str(getattr(exc, "message", exc))
    assert result["success"] is False, result
    return str(result.get("message") or result["errors"][0]["message"])


__all__ = [name for name in globals() if not name.startswith("__")]
