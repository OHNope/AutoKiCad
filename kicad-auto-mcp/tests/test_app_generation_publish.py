"""A failed Git checkpoint never undoes a phase; only the checkpoint is retried (Q9)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.app import sch_workflow
from kicad_auto_mcp.app.context import new_context
from kicad_auto_mcp.core.errors import KicadAutoError

PENDING = {"phase": "immutable_publish", "message": "sch: publish", "pathspec": ".",
           "reason": {"error_code": "internal_error", "message": "index locked"}}


def _workflow(tmp_path: Path, status: str) -> Path:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    state = sch_workflow.workflow_state_path(schematic)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"schema_version": sch_workflow.SCHEMA_VERSION,
                                 "schematic_path": str(schematic.resolve()), "status": status,
                                 "checkpoint_pending": PENDING}), encoding="utf-8")
    return schematic


def _state(schematic: Path) -> dict:
    return json.loads(sch_workflow.workflow_state_path(schematic).read_text(encoding="utf-8"))


def test_resume_on_a_complete_workflow_only_takes_the_checkpoint(tmp_path: Path,
                                                                  monkeypatch) -> None:
    schematic = _workflow(tmp_path, "complete")
    monkeypatch.setattr(sch_workflow, "create_git_checkpoint",
                        lambda _root, _message: {"committed": True})
    result = sch_workflow.resume_workflow(schematic)
    assert result["git_checkpoint"] == {"committed": True}
    assert "phase_token" not in result
    state = _state(schematic)
    assert "checkpoint_pending" not in state and state["status"] == "complete"

    sch_workflow.authorize_if_governed(new_context(), schematic, None,
                                       "edit_schematic_symbol_properties", {"topology_write"})
    with pytest.raises(sch_workflow.WorkflowGateError):
        sch_workflow.authorize_if_governed(new_context(), schematic, None,
                                           "add_schematic_wire", {"topology_write"})
    assert _state(schematic) == state


def test_a_still_failing_checkpoint_refuses_the_governed_call(tmp_path: Path,
                                                              monkeypatch) -> None:
    schematic = _workflow(tmp_path, "active")

    def failing(_root: Path, _message: str) -> dict:
        raise RuntimeError("index locked")

    monkeypatch.setattr(sch_workflow, "create_git_checkpoint", failing)
    with pytest.raises(KicadAutoError) as refused:
        sch_workflow.authorize(new_context(), schematic, "token", "add_schematic_wire",
                               {"topology_write"})
    assert refused.value.code == "checkpoint_pending"
    assert _state(schematic)["checkpoint_pending"] == PENDING
