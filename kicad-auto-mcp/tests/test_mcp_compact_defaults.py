import pytest
import asyncio
import json

import jsonschema
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session
from pathlib import Path

from kicad_auto_mcp.sch.design_rule_report import design_rule_report
from kicad_auto_mcp.sch.rule_circuit import circuit_of
from kicad_auto_mcp.sch.schematic_projection import project_netlist
from kicad_auto_mcp.runtime import mcp_responses
from kicad_auto_mcp import server
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from generation_workflow_support import fake_write
from kicad_auto_mcp.core.models import PinAnchor
from kicad_auto_mcp.pcb.pcb_routing_errors import fail_closed_incomplete_route
from kicad_auto_mcp.core.snapshot_refs import make_snapshot_ref
from kicad_auto_mcp.tools.presentation_tools import validate_semantic_presentation_coverage
from kicad_auto_mcp.tools.read_tools import collect_schematic_review_evidence
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.schematic_label_tools import batch_add_standard_power_symbols, batch_delete_schematic_symbols
from kicad_auto_mcp.app.sch_edits import write_schematic
from kicad_auto_mcp.tools.verification_tools import generate_netlist, run_erc
from kicad_auto_mcp.tools.workflow_tools import begin_schematic_generation_workflow, get_generation_phase_contract, inspect_schematic_generation_workflow


@pytest.mark.kicad
def test_mcp_transport_prunes_nulls_and_empty_lists_recursively(tmp_path: Path) -> None:
    schematic = tmp_path / "empty.kicad_sch"
    create_schematic_file(schematic, "Empty response filtering")

    filtered = mcp_responses._compact_converted_tool_result({
        "response_profile": "summary",
        "component": {"datasheet": "", "footprint_lib_id": "", "empty": {}},
        "zero": 0,
        "false": False,
    })
    assert filtered == {"response_profile": "summary", "zero": 0, "false": False}

    content, structured = asyncio.run(server.mcp.call_tool(
        "get_schematic_pin_locations",
        {"schematic_path": str(schematic), "response_profile": "summary"}
    ))

    assert "reference" not in structured
    assert json.loads(content[0].text) == structured

    content, structured = asyncio.run(server.mcp.call_tool(
        "list_schematic_refs",
        {
            "schematic_path": str(schematic),
            "kinds": ["symbol"],
            "response_profile": "scoped",
        }
    ))
    assert "refs" not in structured
    assert json.loads(content[0].text) == structured


@pytest.mark.kicad
def test_transport_keeps_schema_required_empty_arrays(tmp_path: Path) -> None:
    schematic = tmp_path / "no_nc_needed.kicad_sch"
    create_schematic_file(schematic, "Empty NC plan")

    _, structured = asyncio.run(server.mcp.call_tool(
        "add_no_connects_to_unused_pins",
        {"schematic_path": str(schematic), "required_pins": [], "response_profile": "full",
         "dry_run": True}
    ))

    # "nothing to no-connect" is a valid result, and the response must still satisfy the
    # published output schema or clients reject an otherwise successful response.
    assert structured["success"] is True
    assert "changed_refs" not in structured
    jsonschema.validate(
        structured, server.mcp.get_tool("add_no_connects_to_unused_pins").output_schema,
    )


@pytest.mark.kicad
def test_no_connect_writes_default_to_counts_with_an_artifact_backed_plan(tmp_path: Path) -> None:
    schematic = tmp_path / "compact_nc.kicad_sch"
    create_schematic_file(schematic, "Compact NC plan")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric",
        "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)

    _, structured = asyncio.run(server.mcp.call_tool(
        "add_no_connects_to_unused_pins",
        {"schematic_path": str(schematic), "required_pins": [], "dry_run": True}
    ))

    # Every per-pin list used to appear in plan.operations, changed_refs and checks at once.
    # Compact keeps the counts; the receipt itself stays backend-owned and is not copied into the
    # model context as an artifact id/hash/path.
    assert structured["success"] is True
    assert structured["response_profile"] == "compact"
    assert structured["counts"] == {"operations": 0, "changed_refs": 0, "blocked_items": 0}
    assert "plan" not in structured and "changed_refs" not in structured
    plan = structured["checks"]["unused_pin_plan"]
    assert plan["skipped_count"] == 2 and plan["component_class_exclusions_count"] == 2
    assert "skipped" not in plan and "component_class_exclusions" not in plan
    assert "artifact_id" not in structured
    assert "response_hash" not in structured
    assert "artifact_path" not in structured
    assert structured["plan_id"].startswith("plan:sch-add-no-connects-to-unused-pins:")
    jsonschema.validate(
        structured, server.mcp.get_tool("add_no_connects_to_unused_pins").output_schema,
    )
    # Applying the plan by plan_id returns one response, not a response wrapped twice.
    _, applied = asyncio.run(server.mcp.call_tool(
        "add_no_connects_to_unused_pins",
        {"schematic_path": str(schematic), "plan_id": structured["plan_id"], "dry_run": False}
    ))
    assert applied["success"] is True, applied


def test_model_response_projection_keeps_apply_written_states_as_snapshot_refs() -> None:
    before, after = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    projected = mcp_responses._project_model_response({
        "success": True, "status": "committed",
        "effects": {"operations": {"move_footprint": 1},
                    "written": {"board": {"before": before, "after": after}}},
    })
    assert projected["effects"]["written"]["board"] == {
        "before": make_snapshot_ref(before), "after": make_snapshot_ref(after)}


def test_model_response_projection_shortens_snapshots_and_drops_schema_metadata() -> None:
    digest = "a" * 64
    projected = mcp_responses._project_model_response({
        "success": True,
        "response_hash": f"sha256:{digest}",
        "artifact_id": "review:a123",
        "artifact_path": "/private/backend/review.json",
        "snapshot": {"path": "/private/project/main.kicad_sch", "sha256": f"sha256:{digest}"},
        "input_schema": {"properties": {"title": {"default": "", "type": "string"}}},
        "ok": False,
        "count": 0,
        "label": "",
        "component": {"datasheet": "", "footprint_lib_id": "", "empty": {}},
    })

    # A persisted snapshot's path and digest are backend evidence; the projection drops them and
    # never renames a key.  The guard the model passes back is the code's own ``snapshot_ref``.
    assert "snapshot" not in projected
    assert "response_hash" not in projected
    assert "artifact_id" not in projected
    assert "artifact_path" not in projected
    assert "default" not in projected["input_schema"]["properties"]["title"]
    assert projected["ok"] is False and projected["count"] == 0
    assert "label" not in projected
    assert "component" not in projected

    full = mcp_responses._project_model_response({
        "response_profile": "full", "response_hash": "sha256:" + digest,
        "artifact_path": "/private/backend/review.json",
        "snapshot": {"path": "/private/project/main.kicad_sch", "sha256": f"sha256:{digest}"},
    })
    assert full["response_hash"].startswith("sha256:")
    assert full["artifact_path"].endswith("review.json")
    assert full["snapshot"]["sha256"] == f"sha256:{digest}"
    assert mcp_responses._compact_converted_tool_result(
        {"response_profile": "full", "empty": ""},
    ) == {"response_profile": "full", "empty": ""}
    full_without_echo = {
        "empty": "", "topology_fingerprint": "sha256:" + digest,
    }
    assert mcp_responses._compact_converted_tool_result(
        full_without_echo, arguments={"response_profile": "full"},
    ) == full_without_echo


def test_model_response_projection_drops_backend_topology_integrity_fields() -> None:
    digest = "c" * 64
    projected = mcp_responses._project_model_response({
        "topology_fingerprint": f"sha256:{digest}",
        "before_topology_fingerprint": digest,
        "after_topology_fingerprint": f"sha256:{digest}",
        "symbolic_fingerprint": "provider-topology-1",
    })

    assert "topology_fingerprint" not in projected
    assert "before_topology_fingerprint" not in projected
    assert "after_topology_fingerprint" not in projected
    assert projected["symbolic_fingerprint"] == "provider-topology-1"


def test_model_response_projection_never_shows_drc_violation_uuids() -> None:
    """Apply receipts carry DRC delta digests whose identity joins KiCad UUIDs; the model sees the
    cited items' human facts only, wherever the delta is nested."""
    uuid_a, uuid_b = "3f2a1b4c-0000-4000-8000-000000000001", "9c1b2d3e-0000-4000-8000-000000000002"
    violation = {"type": "clearance", "severity": "error", "description": "Clearance violation",
                 "items": [{"uuid": uuid_a, "pos": {"x": 1, "y": 2}, "description": "Track"},
                           {"uuid": uuid_b, "pos": {"x": 3, "y": 4}, "description": "Pad 1"}],
                 "identity": f"clearance|{uuid_a}|{uuid_b}"}
    projected = mcp_responses._project_model_response({
        "gate": {"drc_delta": {"newly_introduced_violations": [violation]}},
        "failure": {"apply": {"drc_delta": {"baseline_identity_drift": [violation]}}},
        "note": {"identity": "workspace-7"},
    })

    text = json.dumps(projected)
    assert uuid_a not in text and uuid_b not in text
    assert projected["gate"]["drc_delta"]["newly_introduced_violations"][0]["items"][0]["pos"] == {
        "x": 1, "y": 2}
    assert projected["note"]["identity"] == "workspace-7"


def test_model_response_projection_drops_receipt_hashes_and_raw_pad_ids() -> None:
    digest = "b" * 64
    projected = mcp_responses._project_model_response({
        "artifacts": {
            "graph": {
                "artifact_id": "artifact:pcb_graph.json",
                "schema_version": "pcb_graph.v1",
                "workspace_relative_path": "pcb_graph.json",
                "path": "/private/backend/pcb_graph.json",
                "sha256": f"sha256:{digest}",
            },
        },
        "pad_ids": ["pad:one", "pad:two"],
        "start_pad_id": "pad:one",
        "end_pad_id": "pad:two",
        "reference": "J1.1",
    })

    assert "sha256" not in projected["artifacts"]["graph"]
    assert "path" not in projected["artifacts"]["graph"]
    assert projected["pad_ids"] == []
    assert "start_pad_id" not in projected
    assert "end_pad_id" not in projected
    assert projected["reference"] == "J1.1"


def test_model_response_projection_redacts_tokens_embedded_in_diagnostics() -> None:
    projected = mcp_responses._project_model_response({
        "message": (
            "sidecar rejected pad:00000000-0000-0000-0000-000000000000 "
            "after sha256:" + "c" * 64
        ),
    })

    assert "pad:" not in projected["message"]
    assert "sha256:" not in projected["message"]


def test_incomplete_route_is_not_reported_as_success() -> None:
    result = fail_closed_incomplete_route({
        "success": True, "status": "routable",
        "metrics": {"requested_connection_count": 8, "routed_connection_count": 6,
                     "unrouted_connection_count": 2},
    }, partial_ok=False)
    assert result["success"] is False
    assert result["status"] == "partially_routed"


@pytest.mark.kicad
def test_model_response_uses_component_aliases_for_native_members(tmp_path: Path) -> None:
    schematic = tmp_path / "aliases.kicad_sch"
    create_schematic_file(schematic, "Alias projection")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric",
        "properties": {}, "unit": 1, "angle": 0,
    }}, {"op": "add_symbol", "arguments": {
        "lib_id": "Device:C", "reference": "C1", "position": [76.2, 50.8],
        "value": "100n", "footprint": "Capacitor_SMD:C_0603_1608Metric",
        "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    graph = read_graph(schematic)
    by_reference = {item["reference"]: item for item in graph["symbols"]}

    projected = mcp_responses._project_model_response({
        "schematic_path": str(schematic),
        "symbols": graph["symbols"],
        "top_level_groups": [{
            "block_id": "block.power",
            "members": [by_reference["R1"]["uuid"], by_reference["C1"]["uuid"]],
        }],
        "transaction": {"operations": [{
            "op": "add_group",
            "arguments": {"name": "block.power", "members": [by_reference["R1"]["uuid"]]},
        }]},
    })

    assert {item["reference"] for item in projected["symbols"]} == {"R1", "C1"}
    assert all("uuid" not in item and "mcp_ref" not in item for item in projected["symbols"])
    assert projected["top_level_groups"][0]["members"] == ["R1", "C1"]
    operation = projected["transaction"]["operations"][0]
    assert operation["arguments"]["members"] == ["R1"]


def test_model_projection_hides_unresolved_native_uuid_strings() -> None:
    projected = mcp_responses._project_model_response({
        "members": ["123e4567-e89b-12d3-a456-426614174000"],
        "uuid": "123e4567-e89b-12d3-a456-426614174000",
    })

    assert projected == {"members": []}


@pytest.mark.kicad
def test_mcp_refs_are_projected_to_one_component_reference_alias(tmp_path: Path) -> None:
    schematic = tmp_path / "refs.kicad_sch"
    create_schematic_file(schematic, "Reference aliases")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric",
        "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)

    _, structured = asyncio.run(server.mcp.call_tool(
        "list_schematic_refs",
        {"schematic_path": str(schematic), "kinds": ["symbol"], "response_profile": "scoped"}
    ))

    ref = structured["refs"][0]
    assert ref["reference"] == "R1"
    assert "uuid" not in ref and "mcp_ref" not in ref and "fingerprint" not in ref
    assert "locator" not in ref


@pytest.mark.kicad
def test_compact_endpoint_selectors_remain_usable_by_anchor_tools(tmp_path: Path) -> None:
    schematic = tmp_path / "anchor-selectors.kicad_sch"
    create_schematic_file(schematic, "Anchor selectors")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric",
        "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)

    _, pins = asyncio.run(server.mcp.call_tool(
        "get_schematic_pin_locations",
        {"schematic_path": str(schematic), "reference": "R1", "response_profile": "scoped"}
    ))
    pin_anchor = PinAnchor.model_validate(pins["pins"][0]["mcp_ref"])
    assert pin_anchor.locator.reference == "R1"
    assert pin_anchor.alias == "R1.1"


def test_tool_schema_transport_omits_empty_defaults_and_redundant_hashes() -> None:
    _, result = asyncio.run(server.mcp.call_tool(
        "get_tool_input_schema", {"api_id": "create_schematic"}
    ))

    # A property *named* title survives title stripping; its generated keyword does not.
    title = result["input_schema"]["properties"]["title"]
    assert title == {"type": "string"}
    assert result["schema_hash"].startswith("sha256:")

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "default" not in tools["create_schematic"].inputSchema["properties"]["title"]


def test_published_input_schemas_carry_no_generated_titles() -> None:
    def titles(node: object) -> list[str]:
        if isinstance(node, list):
            return [title for item in node for title in titles(item)]
        if not isinstance(node, dict):
            return []
        found = [node["title"]] if isinstance(node.get("title"), str) else []
        return found + [
            title for key, item in node.items()
            if key not in {"default", "enum", "const", "examples"} for title in titles(item)
        ]

    tools = asyncio.run(server.mcp.list_tools())
    assert {tool.name: titles(tool.inputSchema) for tool in tools if titles(tool.inputSchema)} == {}


def test_wire_tools_list_publishes_compact_schemas() -> None:
    async def listed() -> dict[str, types.Tool]:
        async with create_connected_server_and_client_session(server.mcp) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    tools = asyncio.run(listed())
    assert "default" not in tools["create_schematic"].inputSchema["properties"]["title"]
    assert tools["create_schematic"].outputSchema == server.mcp.get_tool("create_schematic").output_schema


@pytest.mark.kicad
def test_snapshot_ref_is_accepted_by_schematic_freshness_guard(tmp_path: Path) -> None:
    schematic = tmp_path / "snapshot_ref.kicad_sch"
    create_schematic_file(schematic, "Snapshot ref")
    digest = file_sha256(schematic)

    result = write_schematic(
        schematic, [], dry_run=True, preserve_topology=False,
        expected_snapshot_ref=make_snapshot_ref(digest),
    )

    assert result.status == "no_change"  # accepted: an empty write against the guarded snapshot


@pytest.mark.kicad
def test_netlist_and_erc_default_to_artifact_backed_summaries(tmp_path: Path, monkeypatch) -> None:
    schematic = tmp_path / "compact.kicad_sch"
    create_schematic_file(schematic, "Compact defaults")
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.cli_netlist", lambda path: {
        "success": True, "raw": "large raw report", "topology_fingerprint": "topology",
        "topology": {"components": [{"reference": "U1"}], "nets": [{"name": "/VCC"}]},
    })
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.cli_erc", lambda path: {
        "success": True, "report": {"sheets": []}, "raw": {"large": "report"},
    })
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.map_erc_objects", lambda path, result: {
        "count": 1, "violations": [{"rule_id": "pin_not_connected"}],
    })

    netlist = generate_netlist(str(schematic))
    erc = run_erc(str(schematic))

    artifacts = schematic.parent / ".kicad-auto" / "read-artifacts"
    assert netlist["counts"] == {"components": 1, "nets": 1}
    assert "topology" not in netlist and "artifact_path" not in netlist
    assert netlist["artifact_id"].startswith("netlist:")
    assert erc["counts"] == {"violations": 1}
    assert erc["by_type"] == {"pin_not_connected": 1}
    assert erc["top_N"][0]["type"] == "pin_not_connected"
    assert "report" not in erc and "artifact_path" not in erc
    assert erc["artifact_id"].startswith("erc:")
    assert len(list(artifacts.glob("*.json"))) == 2


@pytest.mark.kicad
def test_workflow_inspect_artifact_backs_history_until_full_is_requested(
        tmp_path: Path, monkeypatch) -> None:
    schematic = tmp_path / "workflow.kicad_sch"
    create_schematic_file(schematic, "Workflow summary")
    staging = tmp_path / ".kicad-auto/staging/gen-compact-defaults"
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(
        '{"schema_version":"sch_generation_handoff.v1",'
        '"generation_id":"gen-compact-defaults",'
        '"project":{"project_root":"../../..","schematic_path":"workflow.kicad_sch"}}\n',
        encoding="utf-8",
    )
    started = begin_schematic_generation_workflow(
        str(schematic), "gen-compact-defaults", str(staging),
    )
    assert "created_at" not in started and "updated_at" not in started
    assert "receipts" not in started

    summary = inspect_schematic_generation_workflow(str(schematic))
    history = inspect_schematic_generation_workflow(str(schematic), include_history=True)
    full = inspect_schematic_generation_workflow(
        str(schematic), include_history=True, response_profile="full",
    )

    assert summary["phase"] == "requirements"
    assert summary["phase_token"] is None
    assert "receipts" not in summary
    assert "receipts" not in history
    assert history["counts"]["receipts"] == 0
    assert Path(history["artifact_path"]).is_file()
    assert full["receipts"] == []

    contract = get_generation_phase_contract(str(schematic))
    contract_full = get_generation_phase_contract(
        str(schematic), response_profile="full",
    )
    assert contract["phase"] == "requirements"
    assert "transition_rules" not in contract
    assert "required_artifacts" not in contract
    assert Path(contract["artifact_path"]).is_file()
    assert contract_full["transition_rules"]["next_phase"] == "source_mpn_evidence"
    assert set(contract_full["allowed_tool_ids"]) >= {
        "get_generation_phase_contract", "complete_schematic_generation_phase",
    }

    mocked_state = {
        "phase": "source_mpn_evidence", "sequence": 1, "status": "active",
        "allowed_api_ids": ["read"],
        "receipts": [{
            "phase": "requirements", "sequence": 0,
            "completed_at": "2026-07-22T02:29:11.065172+00:00",
            "output_snapshot": {"schematic_sha256": "sha256:snapshot", "artifacts": []},
        }],
    }
    monkeypatch.setattr("kicad_auto_mcp.tools.workflow_tools.inspect_generation_workflow", lambda path: mocked_state)
    timestamp_free = inspect_schematic_generation_workflow(
        str(schematic), include_history=True, response_profile="summary",
    )
    assert "completed_at" not in timestamp_free["recent_receipt"]
    assert "completed_at" not in timestamp_free["receipt_chain"][0]


def test_review_evidence_compact_response_keeps_objects_in_artifact(
        tmp_path: Path, monkeypatch) -> None:
    schematic = tmp_path / "review.kicad_sch"
    schematic.write_text("schematic\n", encoding="utf-8")
    evidence = {
        "success": True,
        "provider": {"name": "kicad-auto-mcp", "version": "test"},
        "snapshot": {"path": str(schematic), "sha256": "snapshot"},
        "graph": {
            "counts": {"symbols": 1, "labels": 100, "no_connects": 40},
            "symbols": [{"uuid": "symbol-uuid"}],
            "labels": [{"uuid": f"label-{index}"} for index in range(100)],
            "no_connects": [{"uuid": f"nc-{index}"} for index in range(40)],
            "unsupported_features": [],
        },
        "pins": {"count": 2},
        "netlist": {"success": True, "topology_fingerprint": "topology",
                    "topology": {"nets": [], "components": []}, "raw": "large netlist"},
        "erc": {"success": True},
        "mapped_erc": {"count": 1, "violations": [{
            "rule_id": "coverage", "missing_members": ["a", "b"],
            "unowned_members": ["c"],
        }]},
        "static_checks": {"success": True, "counts": {}, "findings": []},
        "presentation_lint": {"success": True, "counts": {}, "findings": [],
                              "presentation_hard_constraints_ok": True, "score": 100},
        "roundtrip": {"success": True, "stages": {"erc": {"success": True}}},
        "design_rules": design_rule_report(circuit_of(project_netlist("(export)", {}, [])), tmp_path),
    }
    monkeypatch.setattr("kicad_auto_mcp.tools.read_tools.cached_review_evidence",
                        lambda path, contract: evidence)

    compact = collect_schematic_review_evidence(str(schematic))
    full = collect_schematic_review_evidence(
        str(schematic), include_raw_netlist=True, response_profile="full",
    )
    full_with_roundtrip = collect_schematic_review_evidence(
        str(schematic), include_raw_netlist=True, include_roundtrip=True,
        response_profile="full",
    )

    assert compact["response_profile"] == "compact"
    assert compact["counts"]["labels"] == 100
    assert "graph" not in compact and "netlist" not in compact
    assert compact["failures"] == [{
        "rule_id": "coverage", "missing_count": 2, "unowned_count": 1,
    }]
    assert Path(compact["artifact_path"]).is_file()
    assert "roundtrip" not in json.loads(Path(compact["artifact_path"]).read_text())
    assert full["graph"]["labels"][0]["uuid"] == "label-0"
    assert full["netlist"]["raw"] == "large netlist"
    assert "roundtrip" not in full
    assert full_with_roundtrip["roundtrip"]["success"] is True

    stale = asyncio.run(server.mcp.call_tool_as_client("collect_schematic_review_evidence", {
        "schematic_path": str(schematic),
        "generation_verification_receipt_path": str(tmp_path / "missing.json"),
    }))
    assert stale.isError and stale.structuredContent["error_code"] == "review_stale"
    assert stale.structuredContent["reason"]["receipt_errors"]


@pytest.mark.kicad
def test_semantic_presentation_summary_returns_only_uuid_difference_counts(
        tmp_path: Path, monkeypatch) -> None:
    schematic = tmp_path / "presentation.kicad_sch"
    create_schematic_file(schematic, "Presentation coverage")
    handoff = tmp_path / "handoff.json"
    handoff.write_text("{}\n", encoding="utf-8")
    coverage = {
        "success": True,
        "presentation_ok": False,
        "schematic_sha256": "sha256:snapshot",
        "counts": {"required_blocks": 1, "covered_blocks": 0, "blocking_count": 1},
        "findings": [{
            "code": "semantic_block_group_incomplete", "block_id": "block.power",
            "missing_members": ["missing-a", "missing-b"],
            "unowned_members": ["unowned-a"],
        }],
        "block_coverage": [{
            "block_id": "block.power", "status": "incomplete", "mode": "frame",
            "members": ["member-a", "member-b"],
            "group_members": ["member-a", "unowned-a"],
            "coverage_mismatch": {"missing": ["missing-b"], "unowned": ["unowned-a"]},
        }],
    }
    monkeypatch.setattr("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase", lambda *args: {})
    monkeypatch.setattr("kicad_auto_mcp.tools.presentation_tools._workflow_semantic_handoff", lambda state: handoff)
    monkeypatch.setattr("kicad_auto_mcp.tools.presentation_tools.validate_semantic_coverage", lambda path, handoff, graph: coverage)
    monkeypatch.setattr("kicad_auto_mcp.tools.presentation_tools.cli_netlist", lambda path: {
        "success": True, "topology_fingerprint": "topology",
    })
    receipt = tmp_path / "receipt.json"
    receipt.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr("kicad_auto_mcp.tools.presentation_tools.persist_generation_artifact", lambda *args: {
        "kind": "presentation_receipt", "path": str(receipt),
        "sha256": "sha256:receipt",
    })

    result = validate_semantic_presentation_coverage(
        str(schematic), "opaque-token", response_profile="summary",
    )

    assert result["gate_passed"] is False
    assert result["failures"] == [{
        "code": "semantic_block_group_incomplete", "block_id": "block.power",
        "missing_count": 2, "unowned_count": 1,
    }]
    assert result["block_coverage"] == [{
        "block_id": "block.power", "status": "incomplete", "mode": "frame",
        "missing_count": 1, "unowned_count": 1,
    }]
    assert "members" not in result["block_coverage"][0]
    assert Path(result["artifact_path"]).is_file()


@pytest.mark.kicad
def test_batch_power_and_delete_default_to_bounded_artifact_backed_responses(
        tmp_path: Path, monkeypatch) -> None:
    schematic = tmp_path / "batch.kicad_sch"
    create_schematic_file(schematic, "Batch compact defaults")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric",
        "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    monkeypatch.setattr("kicad_auto_mcp.tools.schematic_label_tools.write_schematic", lambda *args, **kwargs: fake_write("previewed"))

    power = batch_add_standard_power_symbols(
        str(schematic),
        [{"rail": "GND", "position": [float(index), 0.0]} for index in range(3)],
        max_returned=1,
    )
    target = read_graph(schematic)["symbols"][0]["mcp_ref"]
    delete = batch_delete_schematic_symbols(str(schematic), [target])

    assert set(power) <= {"success", "operation_id", "status", "applied", "changed", "snapshot", "topology", "counts", "plan_id"}
    assert power["plan_id"].startswith("plan:sch-batch-add-standard-power-symbols:")
    assert power["counts"] == {"requested": 3, "selected": 3, "blocked": 0}
    assert len(power["snapshot"]["selected_placements"]) == 1
    assert "position" not in power["snapshot"]["selected_placements"][0]
    assert "angle" not in power["snapshot"]["selected_placements"][0]
    assert power["snapshot"]["selected_placements_truncated"]
    assert "plan" not in power and power["snapshot"]["artifact_id"].startswith("batch-power-symbol-placement:")
    assert set(delete) <= {"success", "operation_id", "status", "applied", "changed", "snapshot", "topology", "counts", "plan_id"}
    assert "plan" not in delete and delete["snapshot"]["artifact_id"].startswith("batch-symbol-deletion:")


def test_phase_contract_artifact_for_an_unwritten_schematic_goes_to_the_project(
        tmp_path: Path, monkeypatch) -> None:
    """Before the schematic exists its path must not become a directory of artifacts."""
    schematic = tmp_path / "main.kicad_sch"
    monkeypatch.setattr("kicad_auto_mcp.tools.workflow_tools.generation_phase_contract",
                        lambda path: {"phase": "requirements", "sequence": 0,
                                      "allowed_api_ids": []})

    contract = get_generation_phase_contract(str(schematic))

    assert contract["success"] is True, contract
    assert not schematic.exists()
    artifact = Path(contract["artifact_path"])
    assert artifact.is_file()
    assert artifact.parent == tmp_path / ".kicad-auto" / "read-artifacts"


def test_a_path_named_by_its_hash_is_dropped_not_cut() -> None:
    projected = mcp_responses._project_model_response({
        "success": True, "plan_id": "plan:schematic-update:4c5c2c92b7dbb76ef3d2",
        "proposals": {"board": {"path": "/p/.kicad-auto/sch2pcb-proposals/" + "c" * 64 + ".bin"}}})
    assert "path" not in (projected.get("proposals") or {}).get("board", {})
