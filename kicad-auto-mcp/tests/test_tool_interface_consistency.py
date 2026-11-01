"""Tool-surface contracts: published bounds, the dry-run → plan_id → apply loop, phase gates,
identity projection and the attached geometry of a reference slice."""

import asyncio
import json
from pathlib import Path

import pytest

from kicad_auto_mcp import server, tool_cli
from kicad_auto_mcp.runtime import toolsets
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.app.sch_workflow import ALLOWED_API_IDS, WorkflowGateError, begin_workflow
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.runtime.mcp_responses import _project_model_response
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.tools.read_tools import read_schematic_slice
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.schematic_label_tools import delete_schematic_objects
from kicad_auto_mcp.tools.workflow_tools import get_tool_input_schema


def _resistor_sheet(path: Path) -> dict[str, list[float]]:
    """R1 with a wire to #PWR01 (GND) on pin 2 and a wire to label SIG on pin 1."""
    create_schematic_file(path, "Interface")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8], "value": "10k",
        "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    pins = {item["number"]: item["position"] for item in list_pin_locations(path, "R1")}
    top, bottom = pins["1"], pins["2"]
    apply_operations(path, [
        {"op": "add_symbol", "arguments": {
            "lib_id": "power:GND", "reference": "#PWR01", "position": [bottom[0], bottom[1] + 5.08],
            "value": "GND", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
        }},
        {"op": "add_wire", "arguments": {"start": bottom, "end": [bottom[0], bottom[1] + 5.08]}},
        {"op": "add_wire", "arguments": {"start": top, "end": [top[0], top[1] - 5.08]}},
        {"op": "add_label", "arguments": {"text": "SIG", "position": [top[0], top[1] - 5.08]}},
    ], dry_run=False)
    return pins


def test_runtime_bounds_are_published_and_enforced_by_the_schema() -> None:
    pins = get_tool_input_schema("get_schematic_pin_locations")["input_schema"]["properties"]
    assert (pins["max_items"]["minimum"], pins["max_items"]["maximum"]) == (1, 500)
    assert pins["response_profile"]["enum"] == ["summary", "scoped", "full"]
    evidence = get_tool_input_schema("collect_schematic_review_evidence")["input_schema"]
    assert evidence["properties"]["max_failure_items"]["maximum"] == 20

    result = asyncio.run(server.mcp.call_tool_as_client(
        "get_schematic_pin_locations", {"schematic_path": "x", "max_items": 501},
    ))
    assert result.isError
    detail = json.loads(result.content[0].text)
    assert detail["error_code"] == "invalid_tool_input"
    assert detail["reason"]["json_pointer"] == "/max_items"


def test_every_phase_granted_schematic_write_applies_by_plan_id() -> None:
    names = set().union(*(toolsets.phase_tools(phase, ids) for phase, ids in ALLOWED_API_IDS.items()))
    missing = []
    for name in sorted(names):
        tool = server.mcp.get_tool(name)
        properties = tool.parameters.get("properties", {}) if tool else {}
        # Project files and libraries, not a schematic write.
        if "dry_run" in properties and "plan_id" not in properties and name not in {
                "export_project_sources", "create_project_symbol_from_pin_table"}:
            missing.append(name)
    assert missing == []
    assert "plan_token" not in get_tool_input_schema(
        "apply_presentation_transaction")["input_schema"]["properties"]


@pytest.mark.kicad
def test_dry_run_plan_id_applies_once_without_resending_the_payload(tmp_path: Path) -> None:
    schematic = tmp_path / "plan.kicad_sch"
    _resistor_sheet(schematic)
    label = read_graph(schematic)["labels"][0]
    targets = [{"kind": "label", "locator": {"text": "SIG", "position": label["position"]}}]

    preview = delete_schematic_objects(str(schematic), targets)
    assert preview["status"] == "previewed" and preview["plan_id"]
    applied = delete_schematic_objects(str(schematic), plan_id=preview["plan_id"], dry_run=False)
    assert applied["status"] == "committed"
    assert applied["checks"]["write_plan"]["plan_id"] == preview["plan_id"]
    assert read_graph(schematic)["labels"] == []

    with pytest.raises(KicadAutoError) as again:
        delete_schematic_objects(str(schematic), plan_id=preview["plan_id"], dry_run=False)
    assert again.value.code == "plan_stale"
    with pytest.raises(ValueError, match="not both"):
        delete_schematic_objects(str(schematic), targets, plan_id=preview["plan_id"])


@pytest.mark.kicad
def test_delete_schematic_objects_is_phase_gated_in_a_managed_workflow(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _resistor_sheet(schematic)
    staging = tmp_path / ".kicad-auto" / "staging" / "gen-gate"
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(json.dumps({
        "schema_version": "sch_generation_handoff.v1", "generation_id": "gen-gate",
        "project": {"project_root": "../../..", "schematic_path": schematic.name},
    }) + "\n", encoding="utf-8")
    begin_workflow(schematic, "gen-gate", staging)
    wire = read_graph(schematic)["wires"][0]

    with pytest.raises(WorkflowGateError):
        delete_schematic_objects(
            str(schematic),
            [{"kind": "wire", "locator": {"start": wire["start"], "end": wire["end"]}}],
        )


def test_binding_key_and_plan_id_survive_the_model_projection() -> None:
    key = "component-binding.v1:" + "ab" * 32
    projected = _project_model_response({
        "component_bindings": [{"reference": "U1", "binding_key": key}],
        "plan_id": "cd" * 32, "response_hash": "ef" * 32,
    })
    assert projected["component_bindings"][0]["binding_key"] == key
    assert projected["plan_id"] == "cd" * 32
    assert "response_hash" not in projected


@pytest.mark.kicad
def test_compiled_presentation_transaction_always_carries_operations(tmp_path: Path) -> None:
    schematic = tmp_path / "unmanaged.kicad_sch"
    create_schematic_file(schematic, "Unmanaged")

    result = asyncio.run(server.mcp.call_tool_as_client(
        "compile_semantic_presentation_transaction",
        {"schematic_path": str(schematic), "phase_token": "none"},
    ))

    assert result.isError and result.structuredContent["success"] is False


@pytest.mark.kicad
def test_reference_slice_returns_attached_geometry_filtered_by_object_kind(tmp_path: Path) -> None:
    schematic = tmp_path / "slice.kicad_sch"
    _resistor_sheet(schematic)

    sliced = read_schematic_slice(
        str(schematic), scope={"kind": "reference", "value": "R1"},
        object_kinds=["wires", "labels", "power_symbols", "junctions", "no_connects"],
    )

    items = sliced["items"]
    assert set(items) == {"wires", "labels", "power_symbols", "junctions", "no_connects"}
    assert len(items["wires"]) == 2
    assert [label["text"] for label in items["labels"]] == ["SIG"]
    assert [symbol["reference"] for symbol in items["power_symbols"]] == ["#PWR01"]
    unfiltered = read_schematic_slice(str(schematic), scope={"kind": "reference", "value": "R1"})
    assert {"symbols", "pins", "wires", "power_symbols"} <= set(unfiltered["items"])


def test_cli_describe_and_list_print_descriptions_and_schemas(capsys) -> None:
    try:
        assert tool_cli.describe_main(["read_schematic_slice"]) == tool_cli.EXIT_OK
        described = json.loads(capsys.readouterr().out)
        lookup = get_tool_input_schema("read_schematic_slice")
        assert described["description"].startswith("Return a summary")
        assert described["schema_hash"] == lookup["schema_hash"]
        assert described["input_schema"] == lookup["input_schema"]
        assert tool_cli.describe_main(["no_such_tool"]) == tool_cli.EXIT_TOOL_ERROR
        assert json.loads(capsys.readouterr().out)["error"]["error_code"] == "unknown_api_id"

        assert tool_cli.list_main(["--profile", "sch"]) == tool_cli.EXIT_OK
        listed = json.loads(capsys.readouterr().out)
        names = {item["name"] for item in listed["tools"]}
        assert "read_schematic_slice" in names and "route_pcb_workspace_net" not in names
    finally:
        tool_cli.TOOL_VISIBILITY.deactivate()


@pytest.mark.parametrize("argv", [["describe", "--help"], ["list", "--help"]])
def test_server_routes_describe_and_list_subcommands(argv, capsys) -> None:
    with pytest.raises(SystemExit) as exited:
        server.main(argv)
    assert exited.value.code == 0
    assert f"kicad-auto-mcp {argv[0]}" in capsys.readouterr().out
