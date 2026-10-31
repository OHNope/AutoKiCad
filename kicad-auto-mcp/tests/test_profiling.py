from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.core.profiling import instrument_material_tool, mark_cache_hit, stage
from kicad_auto_mcp.core.models import WriteResult


def test_material_profile_is_local_and_not_added_to_tool_result(tmp_path: Path) -> None:
    schematic = tmp_path / "profiled.kicad_sch"
    schematic.write_text("(kicad_sch (version 20250114))\n", encoding="utf-8")

    def collect_schematic_review_evidence(schematic_path: str) -> dict[str, object]:
        with stage("parse"):
            _ = Path(schematic_path).read_text(encoding="utf-8")
        mark_cache_hit(True)
        return {"success": True, "result": "review-evidence"}

    result = instrument_material_tool(collect_schematic_review_evidence)(str(schematic))

    assert result == {"success": True, "result": "review-evidence"}
    profile = tmp_path / ".kicad-auto" / "profiling" / "mcp-calls.jsonl"
    record = json.loads(profile.read_text(encoding="utf-8"))
    assert record["api"] == "collect_schematic_review_evidence"
    assert record["snapshot_hash"].startswith("sha256:")
    assert record["input_size"]["request_bytes"] > 0
    assert record["durations_ms"]["parse"] >= 0
    assert record["durations_ms"]["total"] >= record["durations_ms"]["parse"]
    assert record["cache_hit"] is True
    assert record["retry_count"] == 0
    assert "profiling" not in result


def test_non_material_tool_is_not_profiled(tmp_path: Path) -> None:
    def server_info(schematic_path: str) -> dict[str, bool]:
        return {"success": True}

    result = instrument_material_tool(server_info)(str(tmp_path / "unused.kicad_sch"))

    assert result == {"success": True}
    assert not (tmp_path / ".kicad-auto" / "profiling").exists()


@pytest.mark.parametrize(("returned", "error_code"), [
    ({"success": False, "error_code": "invalid_member",
      "json_pointer": "/operations/0/arguments/members/0"}, "invalid_member"),
    (WriteResult(success=False, dry_run=True, error="ValueError", message="invalid"),
     "ValueError"),
    # A planner verdict carries its error code in ``status``.
    ({"success": False, "status": "constraint_not_met"}, "constraint_not_met"),
], ids=["error_code", "write_result", "planner_status"])
def test_application_failure_is_not_profiled_as_ok(
        tmp_path: Path, returned: object, error_code: str) -> None:
    schematic = tmp_path / "failed.kicad_sch"
    schematic.write_text("(kicad_sch (version 20250114))\n", encoding="utf-8")

    def validate_schematic(schematic_path: str) -> object:
        return returned

    instrument_material_tool(validate_schematic)(str(schematic))
    record = json.loads((tmp_path / ".kicad-auto/profiling/mcp-calls.jsonl").read_text())

    assert record["transport_status"] == "ok"
    assert record["application_status"] == "error"
    assert record["error_code"] == error_code
    if isinstance(returned, dict) and "json_pointer" in returned:
        assert record["json_pointer"] == returned["json_pointer"]


def _profile_records(root: Path) -> list[dict]:
    text = (root / ".kicad-auto" / "profiling" / "mcp-calls.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line]


def test_calls_without_run_arguments_are_attributed_to_the_projects_workflow(
        tmp_path: Path) -> None:
    schematic = tmp_path / "attributed.kicad_sch"
    schematic.write_text("(kicad_sch (version 20250114))\n", encoding="utf-8")
    workflows = tmp_path / ".kicad-auto" / "generation-workflows"
    workflows.mkdir(parents=True)
    (workflows / "state.json").write_text(json.dumps({
        "workflow_id": "workflow-abc123", "generation_id": "gen-42",
        "phase": "topology", "status": "active",
    }), encoding="utf-8")

    def resolve_footprints_batch(project_path: str) -> dict[str, object]:
        return {"success": True}

    instrument_material_tool(resolve_footprints_batch)(str(tmp_path))
    correlation = _profile_records(tmp_path)[-1]["correlation"]

    # The call takes a project path and nothing else, so without this the record named no run.
    assert correlation["workflow_id"] == "workflow-abc123"
    assert correlation["generation_id"] == "gen-42"
    assert correlation["phase"] == "topology"
    assert correlation["workflow_status"] == "active"


def test_an_explicit_argument_outranks_the_derived_run_context(tmp_path: Path) -> None:
    workflows = tmp_path / ".kicad-auto" / "generation-workflows"
    workflows.mkdir(parents=True)
    (workflows / "state.json").write_text(json.dumps({
        "workflow_id": "workflow-stale", "generation_id": "gen-stale",
    }), encoding="utf-8")

    def complete_schematic_generation_phase(project_path: str,
                                            generation_id: str) -> dict[str, object]:
        return {"success": True}

    instrument_material_tool(complete_schematic_generation_phase)(str(tmp_path), "gen-explicit")
    correlation = _profile_records(tmp_path)[-1]["correlation"]

    assert correlation["generation_id"] == "gen-explicit"
    assert correlation["workflow_id"] == "workflow-stale"


def test_the_call_that_opens_a_workflow_is_attributed_to_it(tmp_path: Path) -> None:
    schematic = tmp_path / "opened.kicad_sch"
    schematic.write_text("(kicad_sch (version 20250114))\n", encoding="utf-8")

    def begin_schematic_generation_workflow(schematic_path: str) -> dict[str, object]:
        workflows = Path(schematic_path).parent / ".kicad-auto" / "generation-workflows"
        workflows.mkdir(parents=True, exist_ok=True)
        (workflows / "state.json").write_text(json.dumps({
            "workflow_id": "workflow-new", "generation_id": "gen-new", "phase": "handoff",
        }), encoding="utf-8")
        return {"success": True}

    instrument_material_tool(begin_schematic_generation_workflow)(str(schematic))

    assert _profile_records(tmp_path)[-1]["correlation"]["workflow_id"] == "workflow-new"


def test_a_pcb_workspace_call_is_attributed_to_its_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "gen-pcb-7"
    workspace.mkdir()
    (workspace / "workspace.json").write_text(
        json.dumps({"generation_id": "gen-pcb-7"}), encoding="utf-8")

    def route_pcb_workspace_net(workspace_path: str) -> dict[str, object]:
        return {"success": True}

    instrument_material_tool(route_pcb_workspace_net)(str(workspace))
    correlation = _profile_records(workspace)[-1]["correlation"]

    assert correlation["workspace_id"] == "gen-pcb-7"
    assert correlation["generation_id"] == "gen-pcb-7"


def test_the_client_session_is_recorded_when_the_client_declares_one(
        tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_MCP_SESSION_ID", "session-9f2c")

    def run_erc(project_path: str) -> dict[str, object]:
        return {"success": True}

    instrument_material_tool(run_erc)(str(tmp_path))

    # One server process serves many agent sessions, so its own id cannot separate them.
    assert _profile_records(tmp_path)[-1]["client_session_id"] == "session-9f2c"


def test_profiling_records_a_partial_route_as_partial_not_error(tmp_path: Path) -> None:
    @instrument_material_tool
    def route_something(board_path: str) -> dict[str, object]:
        return {"success": False, "status": "partially_routed", "partial": True}

    route_something(board_path=str(tmp_path / "board.kicad_pcb"))
    record = json.loads((tmp_path / ".kicad-auto" / "profiling" / "mcp-calls.jsonl")
                        .read_text(encoding="utf-8").splitlines()[-1])
    assert record["application_status"] == "partial"
    assert record["partial_outcome"] is True
    assert record["result_status"] == "partially_routed"
    # A partial outcome is not an error, so it carries no error code.
    assert "error_code" not in record


def test_profiling_leaves_cache_hit_null_for_tools_without_a_cache(tmp_path: Path) -> None:
    """43 uninstrumented calls reading ``false`` was misread as "the cache never hit"."""
    @instrument_material_tool
    def uncached(board_path: str) -> dict[str, object]:
        return {"success": True}

    uncached(board_path=str(tmp_path / "board.kicad_pcb"))
    record = json.loads((tmp_path / ".kicad-auto" / "profiling" / "mcp-calls.jsonl")
                        .read_text(encoding="utf-8").splitlines()[-1])
    assert record["cache_hit"] is None


def test_profiling_records_a_gate_rejection_as_rejected(tmp_path: Path) -> None:
    """A rolled-back apply is the gate's verdict about the candidate, not a failed call."""
    @instrument_material_tool
    def route_something(board_path: str) -> dict[str, object]:
        return {"success": False, "status": "connectivity_rejected",
                "error_code": "connectivity_gate_failed"}

    route_something(board_path=str(tmp_path / "board.kicad_pcb"))
    record = json.loads((tmp_path / ".kicad-auto" / "profiling" / "mcp-calls.jsonl")
                        .read_text(encoding="utf-8").splitlines()[-1])
    assert record["application_status"] == "rejected"
    assert record["result_status"] == "connectivity_rejected"
    assert "error_code" not in record
