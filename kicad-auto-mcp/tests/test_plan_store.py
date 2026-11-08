"""Stored plans load in a fixed order and fail closed at each step."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.app import plan_store
from kicad_auto_mcp.app.plan_store import OperationsBody, PlanKind
from kicad_auto_mcp.app.sch_edits import load_write_plan, persist_write_plan
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.outcome import PlanResult, SolverRef, SubjectRef

KIND = plan_store.register(PlanKind(
    kind="test-route", body_version="test-route.v1", body_model=OperationsBody,
    planner="plan_test", apply_operation="apply_test",
    required_dependencies=("design_rules",), freshness="neighbourhood",
    evaluator_version="test.v1"))
EXACT = plan_store.register(PlanKind(
    kind="test-exact", body_version="test-exact.v1", body_model=OperationsBody,
    planner="plan_exact", apply_operation="apply_exact",
    required_dependencies=("design_rules",), freshness="exact", evaluator_version="exact.v1"))
SUBJECT = SubjectRef(kind="pcb_board", identity={"board": "b"}, state={"board": "sha256:a"})


def _put(root: Path, kind: PlanKind = KIND, dependencies=None):
    return plan_store.put(root, kind, subject=SUBJECT,
                          dependencies=dependencies or {"design_rules": "sha256:r"},
                          reach_mm=1.0, solver=SolverRef(provider="test"),
                          result=PlanResult(status="solved", applicable=True, complete=True),
                          body={"operations": [{"op": "add_track"}]})


def _code(call) -> str:
    with pytest.raises(KicadAutoError) as refused:
        call()
    return refused.value.code


def test_the_full_digest_is_checked_not_just_the_prefix(tmp_path: Path) -> None:
    envelope = _put(tmp_path)
    assert plan_store.load(tmp_path, envelope.plan_id, "apply_test").plan_id == envelope.plan_id
    path = next((tmp_path / plan_store.PLAN_DIR).glob("*.json"))
    document = json.loads(path.read_text())
    document["body"]["operations"].append({"op": "add_via"})
    path.write_text(json.dumps(document))
    assert _code(lambda: plan_store.load(tmp_path, envelope.plan_id, "apply_test")) == \
        "plan_not_found"


def test_an_unregistered_body_version_or_missing_dependency_is_refused(tmp_path: Path) -> None:
    envelope = _put(tmp_path)
    path = next((tmp_path / plan_store.PLAN_DIR).glob("*.json"))
    document = json.loads(path.read_text())
    document["body_version"] = "test-route.v0"
    path.write_text(json.dumps(document))
    assert _code(lambda: plan_store.load(tmp_path, envelope.plan_id, "apply_test")) == \
        "artifact_format_outdated"
    with pytest.raises(ValueError):
        _put(tmp_path, dependencies={"other": "sha256:x"})


def test_exact_and_neighbourhood_freshness(tmp_path: Path) -> None:
    moved = {"board": "sha256:b"}
    neighbourhood, exact = _put(tmp_path), _put(tmp_path, EXACT)
    plan_store.require_fresh(neighbourhood, {"design_rules": "sha256:r"}, moved,
                             neighbourhood_holds=lambda: True)
    assert _code(lambda: plan_store.require_fresh(
        exact, {"design_rules": "sha256:r"}, moved, neighbourhood_holds=lambda: True)) == \
        "plan_stale"
    assert _code(lambda: plan_store.require_fresh(
        neighbourhood, {"design_rules": "sha256:other"}, SUBJECT.state)) == "plan_stale"


def test_a_consumed_plan_is_stale_and_names_its_consumer() -> None:
    consumer = {"patch_id": "patch-0001", "operation_id": "op-1", "receipt": "patch-0001.json"}
    with pytest.raises(KicadAutoError) as stale:
        plan_store.require_unconsumed("plan:test-route:" + "0" * 20, consumer)
    assert stale.value.code == "plan_stale" and stale.value.reason["consumed_by"] == consumer


def test_a_schematic_write_plan_is_an_exact_envelope(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    record = persist_write_plan(schematic, "add_schematic_wire", [{"op": "add_wire"}],
                                "sha256:a")
    assert record["plan_id"].startswith("plan:sch-add-schematic-wire:")
    assert load_write_plan(schematic, record["plan_id"], "add_schematic_wire",
                           "sha256:a")["operations"] == [{"op": "add_wire"}]
    assert _code(lambda: load_write_plan(schematic, record["plan_id"], "add_schematic_wire",
                                         "sha256:b")) == "plan_stale"


def test_durable_plan_locator_and_tampering(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    envelope = _put(project)
    plan_store.record_locator(project, envelope.plan_id)
    assert plan_store.locate(envelope.plan_id) == project.resolve()
    assert plan_store.load(plan_store.locate(envelope.plan_id), envelope.plan_id,
                           "apply_test").plan_id == envelope.plan_id
    locator = next((tmp_path / ".cache" / "kicad-auto" / "plan-locators").glob("*.json"))
    locator.write_text(json.dumps({"plan_id": "another", "root": str(project)}))
    assert _code(lambda: plan_store.locate(envelope.plan_id)) == "plan_not_found"
