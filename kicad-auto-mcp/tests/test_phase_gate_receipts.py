"""Receipt-chain and phase-gate regressions from the gen-sp4main-r2 run (2026-10-08)."""

import json
import subprocess
from pathlib import Path

import pytest

from kicad_auto_mcp.app import sch_workflow as generation_workflow
from kicad_auto_mcp.app.context import new_context
from kicad_auto_mcp.runtime import mcp_responses
from kicad_auto_mcp.app.sch_workflow import (WorkflowGateError, authorize, begin_workflow,
                                                complete_phase, create_requirements_receipt,
                                                phase_contract, record_failure, resume_workflow)
from kicad_auto_mcp.pcb.project_init import initialize_kicad_project
from workflow_fixtures import gate_valid_content


def _begin(tmp_path: Path, generation_id: str = "gen-receipts") -> tuple[Path, Path, str]:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic\n", encoding="utf-8")
    staging = tmp_path / ".kicad-auto" / "staging" / generation_id
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(json.dumps({
        "schema_version": "sch_generation_handoff.v1", "generation_id": generation_id,
        "project": {"project_root": "../../..", "schematic_path": schematic.name},
    }) + "\n", encoding="utf-8")
    (staging / "project_spec.json").write_text(json.dumps({
        "schema_version": "project_spec.v1", "generation_id": generation_id, "items": [],
    }) + "\n", encoding="utf-8")
    (staging / "signal_intent.json").write_text(json.dumps({
        "schema_version": "signal_intent.v1", "generation_id": generation_id, "interfaces": [],
    }) + "\n", encoding="utf-8")
    started = begin_workflow(schematic, generation_id, staging)
    return schematic, staging, str(started["phase_token"])


def _artifact(staging: Path, kind: str, state: dict) -> dict[str, str]:
    path = staging / "workflow-artifacts" / f"{kind}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(gate_valid_content(kind, state)) + "\n", encoding="utf-8")
    return {"kind": kind, "path": str(path)}


def test_requirement_and_source_receipts_name_their_producers(tmp_path: Path) -> None:
    schematic, staging, token = _begin(tmp_path)
    producers = {item["kind"]: item["producer_api"]
                 for item in phase_contract(schematic)["required_artifacts"]}
    assert producers == {"requirements_receipt": "build_requirements_receipt"}

    # The living project_spec.json is not a requirements receipt.
    with pytest.raises(WorkflowGateError, match="build_requirements_receipt"):
        complete_phase(schematic, token, [
            {"kind": "requirements_receipt", "path": str(staging / "project_spec.json")},
        ])
    built = create_requirements_receipt(schematic, token)
    advanced = complete_phase(schematic, token, built["output_artifacts"])
    producers = {item["kind"]: item["producer_api"]
                 for item in phase_contract(schematic)["required_artifacts"]}
    assert producers == {"source_mpn_evidence_receipt": "validate_source_evidence_closure"}
    assert advanced["phase"] == "source_mpn_evidence"


def test_requirements_receipt_needs_interface_intent_before_topology(tmp_path: Path) -> None:
    schematic, staging, token = _begin(tmp_path)
    (staging / "signal_intent.json").unlink()
    with pytest.raises(WorkflowGateError, match="signal_intent.json is missing"):
        create_requirements_receipt(schematic, token)
    (staging / "signal_intent.json").write_text(json.dumps({
        "schema_version": "signal_intent.v0", "generation_id": "x", "interfaces": [],
    }), encoding="utf-8")
    with pytest.raises(WorkflowGateError, match="signal_intent.v1"):
        create_requirements_receipt(schematic, token)


def test_project_spec_edits_after_requirements_keep_the_chain_and_drift_fails_next_completion(
    tmp_path: Path,
) -> None:
    schematic, staging, token = _begin(tmp_path)
    state = complete_phase(schematic, token,
                           create_requirements_receipt(schematic, token)["output_artifacts"])
    # Stage 2 (core parts, board_spec.py) keeps editing the working project_spec.json.
    spec = json.loads((staging / "project_spec.json").read_text(encoding="utf-8"))
    spec["board_spec"] = {"max_working_current_amps": 2.0}
    (staging / "project_spec.json").write_text(json.dumps(spec) + "\n", encoding="utf-8")
    state = complete_phase(schematic, str(state["phase_token"]),
                           [_artifact(staging, "source_mpn_evidence_receipt", state)])

    # A bound artifact rewritten in place fails the very next completion, not phases later.
    bound = Path(state["receipts"][1]["output_snapshot"]["artifacts"][0]["path"])
    bound.write_text(bound.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(WorkflowGateError, match="receipt chain.*source_mpn_evidence_receipt"):
        complete_phase(schematic, str(state["phase_token"]),
                       [_artifact(staging, "library_contract_receipt", state)])


def test_same_class_failures_count_across_input_digests(tmp_path: Path) -> None:
    schematic, _, token = _begin(tmp_path)
    first = record_failure(schematic, token, "presentation_compile", "digest-a", {})
    second = record_failure(schematic, token, "presentation_compile", "digest-b", {})
    record = second["failure_budget"]["classes"]["presentation_compile"]
    assert first["status"] == "active"
    assert (second["status"], record["count"]) == ("diagnosis_required", 2)
    assert second["batch_diagnostic"]["input_digests"] == ["digest-a", "digest-b"]


def test_a_different_build_needs_an_explicit_acknowledgement(tmp_path: Path, monkeypatch) -> None:
    schematic, _, token = _begin(tmp_path)
    started = json.loads(generation_workflow.workflow_state_path(schematic).read_text())
    assert started["build"]["git_sha"]
    monkeypatch.setattr(generation_workflow, "capture_build",
                        lambda: {"git_sha": "f" * 40, "dirty": False})
    monkeypatch.setattr(generation_workflow, "executed_code_differs", lambda a, b: a != b)

    with pytest.raises(WorkflowGateError, match="build_changed"):
        authorize(new_context(), schematic, token, "complete_phase", {"requirements"})
    with pytest.raises(WorkflowGateError, match="acknowledge"):
        resume_workflow(schematic, acknowledge_build="0" * 40)
    resumed = resume_workflow(schematic, acknowledge_build="f" * 40)
    authorize(new_context(), schematic, str(resumed["phase_token"]), "complete_phase", {"requirements"})
    assert resumed["build"]["git_sha"] == "f" * 40
    assert resumed["build_history"][0]["git_sha"] == started["build"]["git_sha"]


def test_preparation_receipt_id_survives_the_model_envelope() -> None:
    receipt_id = "sha256:" + "a" * 64
    projected = mcp_responses._project_model_response({
        "receipt_id": receipt_id, "receipt": {"kind": "k", "sha256": receipt_id},
    })
    assert projected["receipt_id"] == receipt_id


def test_new_subproject_in_existing_repo_gets_a_scoped_baseline(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(tmp_path), *args], check=True,
                              capture_output=True, text=True).stdout
    git("init", "--quiet")
    (tmp_path / "README.md").write_text("root\n", encoding="utf-8")
    git("add", "README.md")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "root")
    child = tmp_path / "main-board"
    child.mkdir()
    (child / "notes.txt").write_text("pre-existing uncommitted work\n", encoding="utf-8")
    template = tmp_path / "kicad.kicad_pro"
    template.write_text(json.dumps({
        "board": {}, "boards": [], "libraries": {},
        "meta": {"filename": "kicad.kicad_pro", "version": 1},
        "net_settings": {}, "pcbnew": {}, "sheets": [], "text_variables": {},
    }), encoding="utf-8")

    result = initialize_kicad_project(child / "main.kicad_pro", template_paths=[template])

    checkpoint = result["git"]["checkpoint"]
    assert checkpoint["committed"] is True
    assert sorted(git("show", "--name-only", "--format=", "HEAD").split()) == [
        "main-board/main.kicad_pcb", "main-board/main.kicad_pro"]
    assert "main-board/notes.txt" in git("status", "--porcelain")
    assert checkpoint["commit"] == git("rev-parse", "HEAD").strip()
