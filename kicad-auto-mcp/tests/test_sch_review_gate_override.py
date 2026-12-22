"""Which failed sch reviews confirm_sch_review_gate_override may admit to PCB generation.

The review shapes mirror what skills/sch-review emitted on 2026-10-15: a failed worker result
whose blocker reason carries the failure text, and a complete-but-unknown result with two blockers.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pytest
from referencing import Registry, Resource

from kicad_auto_mcp.core.hash_utils import file_sha256, sha256_ref
from kicad_auto_mcp.sch.schematic_projection import PROJECTION_FILE, project_netlist, projection_bytes
from kicad_auto_mcp.pcb.pcb_sch_review_gate import (
    _sch_review_override_eligibility, create_sch_review_gate_override, inspect_sch_review_gate)

SEMANTIC = "semantic.design_intent"
RUNNER = Path(__file__).resolve().parents[2] / "skills" / "sch-review" / "scripts" / "review_runner.py"
SPEC = importlib.util.spec_from_file_location("sch_review_runner_decline", RUNNER)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)
SCHEMAS = Path(__file__).parents[2] / "docs/contracts/pcb-generation/schemas"


def _validate_override(document: dict) -> None:
    common = json.loads((SCHEMAS / "common.v1.schema.json").read_text(encoding="utf-8"))
    schema = json.loads((SCHEMAS / "sch_review_gate_override.v3.schema.json").read_text(
        encoding="utf-8"))
    registry = Registry().with_resource(common["$id"], Resource.from_contents(common))
    jsonschema.Draft202012Validator(schema, registry=registry).validate(document)


def _blocker(review_id: str, **extra) -> dict:
    return {"review_id": review_id, "blocking_level": "blocks_sch2pcb", "level": "must",
            "category": "unsupported", "reason": "user_declined: skip", **extra}


def _review(tmp_path: Path, schematic: Path, gap: str) -> tuple[Path, dict]:
    digest = file_sha256(schematic)
    projection = projection_bytes(project_netlist("(export)", {}, []))
    (tmp_path / PROJECTION_FILE).write_bytes(projection)
    rid = "preflight.semantic_review.failed-1"
    status, provider = "fail", "isolated_semantic_agent"
    results, declines = [], []
    reasons = ["blocking review items remain", f"required checks failed: {SEMANTIC}"]
    if gap == "declined":
        status, provider = "declined", "user_decision"
        reasons[1] = f"required checks declined by user: {SEMANTIC}"
        declines = [{"decline_id": "preflight.semantic_review.user-declined-1",
                     "scope_kind": "semantic_review", "snapshot_sha256": digest,
                     "user_statement": "不需要复核直接开始"}]
        items = [_blocker("sch.preflight.user_declined.preflight.semantic_review.user-declined-1")]
    else:
        worker = {"failed": "failed", "partial": "partial", "unknown": "complete"}[gap]
        results = [{"result_id": rid, "scope_kind": "semantic_review", "worker_status": worker,
                    "assessment": "unknown", "snapshot_sha256": digest}]
        items = [_blocker(f"sch.preflight.worker_failed.{rid}")]
        if gap == "unknown":
            items.append(_blocker(f"sch.preflight.preflight_unknown.{rid}"))
    document = {
        "schema_version": "sch_review.v1",
        "project": {"review_id": "review-1", "schematic_path": str(schematic)},
        "gate_result": {"status": "fail", "sch2pcb_allowed": False, "required_check_coverage": 1.0,
                        "reasons": reasons, "input_hashes": {"schematic": digest,
                                         "schematic_projection": sha256_ref(projection)}},
        "check_results": [{"check_id": "erc.gate_resolved", "status": "pass"},
                          {"check_id": SEMANTIC, "status": status, "provider": provider}],
        "review_items": items, "preflight_results": results, "preflight_declines": declines,
        "open_confirmations": [],
    }
    return tmp_path / "sch_review.json", document


def _write(path: Path, document: dict) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.fixture
def schematic(tmp_path: Path) -> Path:
    path = tmp_path / "main.kicad_sch"
    path.write_text("(kicad_sch)", encoding="utf-8")
    return path


@pytest.mark.parametrize("gap,reason_code", [
    ("failed", "semantic_preflight_result_incomplete"),
    ("partial", "semantic_preflight_result_incomplete"),
    ("unknown", "semantic_preflight_result_incomplete"),
    ("declined", "semantic_review_declined_by_user"),
])
def test_semantic_preflight_gaps_are_overridable(tmp_path, schematic, gap, reason_code):
    path, document = _review(tmp_path, schematic, gap)
    review = _write(path, document)
    statement = "不需要复核直接开始"
    override = create_sch_review_gate_override(
        schematic, review, file_sha256(schematic), file_sha256(review), statement)
    assert override["success"], override
    assert override["scope"]["reason_code"] == reason_code
    recorded = json.loads(Path(override["path"]).read_text(encoding="utf-8"))
    assert recorded["reason"] == statement
    _validate_override(recorded)
    assert inspect_sch_review_gate(schematic, review, Path(override["path"]))["ok"]


def _erc_blocker(document: dict) -> None:
    document["gate_result"]["reasons"] = ["1 unresolved ERC violation(s)",
                                          f"required checks failed: {SEMANTIC}",
                                          "required checks failed: erc.gate_resolved"]
    document["check_results"][0]["status"] = "fail"
    document["review_items"].append({"review_id": "sch.erc.1", "category": "erc",
                                     "blocking_level": "blocks_sch2pcb"})


def _static_blocker(document: dict) -> None:
    document["review_items"].append({"review_id": "sch.static.off_grid.1",
                                     "blocking_level": "blocks_sch2pcb"})


def _semantic_verdict(document: dict) -> None:
    document["preflight_results"][0]["assessment"] = "fail"


def _open_confirmation(document: dict) -> None:
    document["open_confirmations"] = [{"confirmation_id": "c1", "status": "open"}]


@pytest.mark.parametrize("mutate", [_erc_blocker, _static_blocker, _semantic_verdict,
                                    _open_confirmation])
def test_blockers_outside_the_semantic_gap_are_refused(tmp_path, schematic, mutate):
    path, document = _review(tmp_path, schematic, "failed")
    mutate(document)
    eligibility = _sch_review_override_eligibility(schematic, _write(path, document))
    assert not eligibility["ok"], eligibility



def _declinable_review_staging(tmp_path):
    """A frozen review whose deterministic checks pass and whose semantic scope is planned."""
    root = tmp_path
    schematic = root / "main.kicad_sch"; schematic.write_text("(kicad_sch)")
    handoff = root / ".kicad-auto/generations/gen-1/handoff_manifest.json"
    handoff.parent.mkdir(parents=True)
    handoff.write_text(json.dumps({"generation_id": "gen-1",
                                   "project": {"schematic_sha256": runner.artifact_hash(schematic)}}))
    (root / "main.kicad_pro").write_text("{}")
    (root / "erc.json").write_text(json.dumps({"sheets": [{"violations": []}]}))
    staging = root / ".kicad-auto/review-staging/review-1"; staging.mkdir(parents=True)
    (staging / "review_config.json").write_text(json.dumps({
        "schema_version": "sch_review_config.v1", "review_id": "review-1",
        "generation_id": "gen-1", "project_root": "../../..", "project_path": "main.kicad_pro",
        "project_sha256": runner.artifact_hash(root / "main.kicad_pro"),
        "schematic_path": "main.kicad_sch",
        "handoff_path": ".kicad-auto/generations/gen-1/handoff_manifest.json",
        "sheet_scope": "single_sheet"}))
    (staging / "check_registry.json").write_text(json.dumps({
        "schema_version": runner.review_bundle.REGISTRY_SCHEMA, "registry_version": "test",
        "required_checks": [{"check_id": "erc.gate_resolved"},
                            {"check_id": "semantic.design_intent"}]}))
    core = staging / "core.json"; core.write_text("{}")
    packet = staging / "semantic_agent_packet.json"
    packet.write_text(json.dumps({"design_rules": {"open_items": []}}))
    plan = staging / "preflight_plan.json"
    plan.write_text(json.dumps({
        "schema_version": "preflight_plan.v1", "snapshot_sha256": runner.artifact_hash(schematic),
        "policy": "deterministic_first_on_demand",
        "required_scopes": [{"scope_id": "preflight.semantic_review",
                             "scope_kind": "semantic_review", "required": True,
                             "packet_path": packet.name,
                             "packet_sha256": runner.artifact_hash(packet)}],
        "blocked_scopes": [], "deterministic_findings": []}))
    (staging / "review_inputs.json").write_text(json.dumps({
        "schema_version": runner.review_bundle.INPUT_SCHEMA, "erc_report_path": "erc.json",
        "preflight_plan_path": plan.name, "preflight_plan_hash": runner.artifact_hash(plan),
        "preflight_results": [], "preflight_declines": [], "provider_results": [],
        "check_results": [runner.check_result(
            "erc.gate_resolved", "pass", "kicad_auto_mcp.run_erc", "qualified", "t", "A",
            core.name, runner.artifact_hash(core))],
        "review_items": [], "open_confirmations": [], "unsupported_features": [],
        "residual_risks": []}))
    return schematic, staging


def test_user_declined_semantic_review_admits_sch2pcb_only_through_the_override(tmp_path):
    schematic, staging = _declinable_review_staging(tmp_path)
    statement = "不需要复核直接开始"
    with patch.object(runner, "_require_fresh_core_state"):
        # The 2026-10-15 incident: a failed worker result was ingested before the user declined.
        failed = runner.create_preflight_failure_result(
            staging, schematic, "semantic_review", reason="user_declined", failure_code="user_declined")
        inputs = json.loads((staging / "review_inputs.json").read_text())
        runner.ingest_semantic_agent_result(staging, schematic, inputs, str(failed))
        (staging / "review_inputs.json").write_text(json.dumps(inputs))
        output = runner.decline_preflight(staging, "semantic_review", statement)

    gate = output["gate_result"]
    assert (gate["status"], gate["sch2pcb_allowed"], gate["required_check_coverage"]) == (
        "fail", False, 1.0)
    assert "required checks declined by user: semantic.design_intent" in gate["reasons"]
    review = staging / "sch_review.json"
    report = json.loads(review.read_text())
    assert report["preflight_results"] == []  # no fabricated or stale worker result remains
    assert [item["user_statement"] for item in report["preflight_declines"]] == [statement]
    blockers = [item["review_id"] for item in report["review_items"]
                if item["blocking_level"] == "blocks_sch2pcb"]
    assert blockers == [f"sch.preflight.user_declined.{output['decline']['decline_id']}"]
    assert any(risk.get("kind") == "preflight_scope_declined_by_user"
               and risk["user_statement"] == statement for risk in report["residual_risks"])

    # Publication records the projection.
    projection = projection_bytes(project_netlist("(export)", {}, []))
    (staging / PROJECTION_FILE).write_bytes(projection)
    report["gate_result"]["input_hashes"]["schematic_projection"] = sha256_ref(projection)
    _write(review, report)
    override = create_sch_review_gate_override(
        schematic, review, file_sha256(schematic), file_sha256(review), statement)
    assert override["success"], override
    assert override["scope"]["reason_code"] == "semantic_review_declined_by_user"
    entry = inspect_sch_review_gate(schematic, review, Path(override["path"]))
    assert entry["ok"], entry


def test_decline_cannot_replace_a_semantic_verdict(tmp_path):
    schematic, staging = _declinable_review_staging(tmp_path)
    inputs = json.loads((staging / "review_inputs.json").read_text())
    inputs["preflight_results"] = [{"result_id": "preflight.semantic.1",
                                    "scope_kind": "semantic_review", "assessment": "fail"}]
    (staging / "review_inputs.json").write_text(json.dumps(inputs))
    with patch.object(runner, "_require_fresh_core_state"):
        try:
            runner.decline_preflight(staging, "semantic_review", "skip it")
        except ValueError as exc:
            assert "concluded result" in str(exc)
        else:
            raise AssertionError("a decline replaced a semantic verdict")
