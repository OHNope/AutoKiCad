import json
from pathlib import Path

from kicad_auto_mcp.app.sch_preflight import run_schematic_generation_preflight
from kicad_auto_mcp.tools.workflow_tools import server_info
from kicad_auto_mcp.tools.workflow_tools import inspect_schematic_editor_state


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "board.kicad_pro"
    project.write_text(json.dumps({
        "board": {}, "boards": [], "libraries": {}, "meta": {"filename": project.name, "version": 1},
        "net_settings": {}, "pcbnew": {}, "sheets": [], "text_variables": {},
    }), encoding="utf-8")
    return project


def _index(kind: str, project_path: Path, major: str) -> dict:
    assert kind == "footprint"
    assert project_path.suffix == ".kicad_pro"
    return {"kind": "footprint", "count": 42, "library_index_hash": "index-hash", "kicad_major": int(major.split(".")[0]), "config_version": "10.99"}


def _run(project: Path, **kwargs):
    return run_schematic_generation_preflight(
        project, project.with_suffix(".kicad_sch"),
        version_provider=lambda: "10.99.0",
        format_provider=lambda: 20260306,
        footprint_index_provider=_index,
        **kwargs,
    )


def test_generation_preflight_allows_source_work_only_after_all_local_checks_pass(tmp_path: Path) -> None:
    result = _run(_project(tmp_path))

    assert result["success"] is True
    assert result["blocking_reasons"] == []
    assert result["may_download_sources"] is True
    assert result["may_parse_components"] is True
    assert "model_roundtrip_plan" not in result
    assert {item["name"] for item in result["checks"]} >= {
        "footprint_index", "kicad_version", "project_format", "blocking_confirmations",
    }


def test_generation_preflight_blocks_open_or_stale_blocking_confirmation(tmp_path: Path) -> None:
    project = _project(tmp_path)
    queue = project.parent / ".kicad-auto/confirmations/items.json"
    queue.parent.mkdir(parents=True)
    queue.write_text(json.dumps({"items": [
        {"confirmation_id": "conf.1", "status": "open", "blocking_level": "blocks_generation"},
        {"confirmation_id": "conf.2", "status": "open", "blocking_level": "non_blocking"},
    ]}), encoding="utf-8")

    result = _run(project)
    check = next(item for item in result["checks"] if item["name"] == "blocking_confirmations")

    assert result["success"] is False
    assert check["blocking_ids"] == ["conf.1"]
    assert result["may_download_sources"] is False


def test_generation_preflight_blocks_invalid_project_and_footprint_index(tmp_path: Path) -> None:
    project = tmp_path / "board.kicad_pro"
    project.write_text("not-json", encoding="utf-8")

    result = run_schematic_generation_preflight(
        project, project.with_suffix(".kicad_sch"),
        version_provider=lambda: "10.99.0",
        format_provider=lambda: 20260306,
        footprint_index_provider=lambda *_: {
            "kind": "footprint", "count": 0, "library_index_hash": "", "kicad_major": 10,
        },
    )

    assert {"project_format", "footprint_index"} <= set(result["blocking_reasons"])
    assert result["next_action"] == "stop"


def test_missing_schematic_editor_state_is_normal_not_created(tmp_path: Path) -> None:
    path = tmp_path / "new.kicad_sch"

    result = inspect_schematic_editor_state(str(path))

    assert result["success"] is True
    assert result["state"] == "not_created"
    assert result["gui_conflict"] is False
    assert result["gui_state_not_conflicting"] is True
    assert result["disk_sha256"] is None


def test_server_info_binds_build_schema_and_actual_deployed_capabilities(monkeypatch) -> None:
    monkeypatch.setattr("kicad_auto_mcp.tools.workflow_tools.executable", lambda: "kicad-cli")
    monkeypatch.setattr("kicad_auto_mcp.tools.workflow_tools.kicad_version", lambda: "9.0.0")
    monkeypatch.setattr("kicad_auto_mcp.tools.workflow_tools.schematic_format_version", lambda: 20250114)
    monkeypatch.setattr("kicad_auto_mcp.tools.workflow_tools.build_git_sha", lambda: "a" * 40)

    info = server_info()

    assert info["server_info_schema_version"] == "kicad_auto_mcp_server_info.v2"
    assert info["build_git_sha"] == "a" * 40
    capabilities = info["runtime_capabilities"]
    assert capabilities["schema_version"] == "kicad_auto_mcp_runtime_capabilities.v1"
    assert capabilities["tool_count"] == len(capabilities["deployed_tools"])
    assert "validate_connectivity_contract" in capabilities["deployed_tools"]
    assert "apply_atomic_schematic_patch" in capabilities["deployed_tools"]
    assert "search_symbols" in capabilities["capability_tools"]["library_resolution"]
    assert capabilities["unavailable_capability_tools"] == {}
    assert capabilities["contracts"]["net_label_anchor_placement"] == "net_label_anchor_placement.v1"
    assert capabilities["contracts"]["background_operations"] is False
    assert info["schematic_topology"]["caller_authored_net_label_coordinates"] is False
    assert "allowed_range" not in info["schematic_generation_orchestration"]


def test_generation_preflight_rejects_stable_kicad_10(tmp_path: Path) -> None:
    project = _project(tmp_path)
    result = run_schematic_generation_preflight(
        project, project.with_suffix(".kicad_sch"),
        version_provider=lambda: "10.0.8", format_provider=lambda: 20260306,
        footprint_index_provider=_index,
    )
    assert "kicad_version" in result["blocking_reasons"]
