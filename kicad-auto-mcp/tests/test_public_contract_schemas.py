import asyncio
import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
import jsonschema
from mcp.server.fastmcp.exceptions import ToolError

from kicad_auto_mcp.runtime.generation_workflow import (
    begin_workflow,
    complete_phase,
    create_topology_write_receipt,
    phase_contract,
)
from kicad_auto_mcp.server import mcp
from kicad_auto_mcp.tools.workflow_tools import get_tool_input_schema
from kicad_auto_mcp.tools.workflow_tools import _validate_and_publish_semantic_handoff
from kicad_auto_mcp.core.hash_utils import file_sha256
from workflow_fixtures import gate_valid_content


def _artifact(root: Path, kind: str) -> dict[str, str]:
    staging_dirs = list((root / ".kicad-auto" / "staging").glob("gen-*"))
    artifact_root = staging_dirs[0] / "workflow-artifacts" if staging_dirs else root
    artifact_root.mkdir(parents=True, exist_ok=True)
    path = artifact_root / f"{kind}.json"
    states = list((root / ".kicad-auto" / "generation-workflows").glob("*.json"))
    state = json.loads(states[0].read_text(encoding="utf-8")) if len(states) == 1 else None
    content = gate_valid_content(kind, state) if state else {"kind": kind}
    path.write_text(json.dumps(content) + "\n", encoding="utf-8")
    return {
        "kind": kind,
        "path": str(path),
        "sha256": file_sha256(path),
    }


def _tool(name: str):
    return next(tool for tool in asyncio.run(mcp.list_tools()) if tool.name == name)


def test_nested_mcp_inputs_publish_closed_json_schemas() -> None:
    symbol = _tool("add_schematic_symbol").inputSchema
    power_intent = symbol["$defs"]["PowerFlagIntent"]
    assert power_intent["additionalProperties"] is False
    assert set(power_intent["required"]) == {
        "rail", "reason", "source_kind", "source_objects",
    }
    assert power_intent["properties"]["source_kind"]["enum"] == [
        "external_supply", "passive_conversion_output",
    ]

    completion = _tool("complete_schematic_generation_phase").inputSchema
    artifact = completion["$defs"]["GenerationArtifactBinding"]
    assert artifact["additionalProperties"] is False
    assert set(artifact["required"]) == {"kind", "path"}
    sha_schema = artifact["properties"]["sha256"]["anyOf"][0]
    assert sha_schema["pattern"].startswith("^sha256:")

    labels = _tool("resolve_net_label_anchors").inputSchema
    pin_request = labels["$defs"]["PinNetLabelRequest"]
    wire_request = labels["$defs"]["WireNetLabelRequest"]
    assert set(labels["$defs"]["PinAnchor"]["required"]) >= {
        "kind", "schematic_path", "locator",
    }
    assert "endpoint" not in pin_request["required"]
    assert "endpoint" in wire_request["required"]

    required_pins = _tool("add_no_connects_to_unused_pins").inputSchema
    variants = required_pins["properties"]["required_pins"]["items"]["anyOf"]
    assert len(variants) == 3
    assert all(
        schema["additionalProperties"] is False
        for schema in required_pins["$defs"].values()
    )

    safe_fix = _tool("apply_safe_erc_fix").inputSchema
    # ``fix`` is omitted when a dry run's plan_id is applied, so it is nullable.
    fix = next(item for item in safe_fix["properties"]["fix"]["anyOf"] if "discriminator" in item)
    assert fix["discriminator"]["propertyName"] == "kind"
    assert set(fix["discriminator"]["mapping"]) == {
        "no_connects", "pwr_flags", "delete_isolated_power_symbols",
    }
    assert safe_fix["$defs"]["PowerFlagsErcFix"]["additionalProperties"] is False
    assert safe_fix["$defs"]["PowerFlagIntent"]["properties"]["source_kind"]["enum"] == [
        "external_supply", "passive_conversion_output",
    ]


def test_pcb_layout_and_patch_contracts_are_discoverable() -> None:

    # The published discriminator and the executor must accept exactly the same operations;
    # a hand-kept list here went stale the first time an operation was added.
    from kicad_auto_mcp.pcb.pcb_board import ALLOWED_OPERATIONS
    expected_operations = set(ALLOWED_OPERATIONS)
    for tool_name in ("apply_pcb_generation_patch", "apply_pcb_workspace_patch"):
        schema = _tool(tool_name).inputSchema
        operations = schema["properties"]["operations"]["items"]
        assert operations["discriminator"]["propertyName"] == "op"
        macros = ({"remove_net_copper", "add_local_clearance_rule", "set_netclass_fields",
                   "assign_fine_vias"}
                  if tool_name == "apply_pcb_workspace_patch" else set())
        assert set(operations["discriminator"]["mapping"]) == expected_operations | macros
        move = schema["$defs"]["MoveFootprintOperation"]
        assert set(move["required"]) == {"op", "target", "arguments"}
        assert move["properties"]["op"]["const"] == "move_footprint"
        assert schema["$defs"]["PcbPointArguments"]["properties"]["position"]["minItems"] == 2

    entry = _tool("create_pcb_generation_workspace_from_manual_update").inputSchema
    assert "final_object_binding_receipt_path" in entry["properties"]


def test_deployed_tool_schema_lookup_and_validation_error_are_actionable() -> None:
    lookup = get_tool_input_schema("apply_safe_erc_fix")
    assert lookup["success"] is True
    assert lookup["server_version"]
    assert lookup["schema_hash"].startswith("sha256:")
    assert lookup["input_schema"] == _tool("apply_safe_erc_fix").inputSchema

    async def invalid_call() -> None:
        await mcp.call_tool(
            "apply_safe_erc_fix",
            {
                "schematic_path": "/tmp/board.kicad_sch",
                "fix": {
                    "kind": "pwr_flags",
                    "flags": [{
                        "intent": {
                            "rail": "+5V",
                            "reason": "external input",
                            "source_kind": "not_external",
                            "source_objects": [],
                        },
                    }],
                },
            },
        )

    with pytest.raises(ToolError) as caught:
        asyncio.run(invalid_call())
    detail = json.loads(str(caught.value))
    assert detail["error_code"] == "invalid_tool_input"
    assert detail["json_pointer"] == "/fix/flags/0/intent/source_kind"
    assert detail["enum"] == ["external_supply", "passive_conversion_output"]
    assert {"source_kind", "source_objects", "anchor"} <= set(detail["expected_fields"])
    assert "pin_mcp_ref" not in detail["expected_fields"]
    assert detail["expected_schema"] == lookup["input_schema"]


def test_presentation_operation_schema_lookup_includes_variants_examples_and_version_hash() -> None:
    lookup = get_tool_input_schema("apply_presentation_transaction")
    operations = next(item for item in lookup["input_schema"]["properties"]["operations"]["anyOf"]
                      if item.get("type") == "array")["items"]
    assert operations["discriminator"]["propertyName"] == "op"
    assert {"add_group", "replace_group_members", "remove_group", "set_field_visibility"} <= set(
        operations["discriminator"]["mapping"]
    )
    discovery = lookup["discovery"]["operations"][0]
    variants = {item["operation"]: item for item in discovery["variants"]}
    assert variants["replace_group_members"]["example"]["target"]["uuid"]
    assert variants["set_field_visibility"]["example"]["arguments"]["visible"] is False
    assert len(variants["add_text"]["example"]["arguments"]["position"]) == 2
    assert lookup["discovery"]["defs_count"] == len(lookup["input_schema"]["$defs"])
    validator = jsonschema.Draft202012Validator(lookup["input_schema"])
    base = {
        "schematic_path": "/tmp/board.kicad_sch",
        "expected_snapshot_sha256": "sha256:" + "0" * 64,
    }
    for item in variants.values():
        validator.validate({**base, "operations": [item["example"]]})


def test_unknown_tool_schema_requires_stop_without_probing() -> None:
    lookup = get_tool_input_schema("not_a_deployed_tool")

    assert lookup["success"] is False
    assert lookup["error_code"] == "unknown_api_id"
    assert lookup["stop_required"] is True
    assert lookup["probing_allowed"] is False


def test_generation_closure_and_batch_slice_contracts_are_public() -> None:
    closure = _tool("audit_generation_evidence_closure").inputSchema
    assert {"schematic_path", "semantic_handoff_path", "phase_token"} <= set(closure["required"])
    slices = _tool("read_schematic_slices").inputSchema
    assert "queries" in slices["required"]
    query = slices["$defs"]["SchematicSliceQuery"]
    assert query["additionalProperties"] is False


def test_batch_symbol_tools_publish_complete_coordinate_free_item_schema() -> None:
    for tool_name in ("preflight_batch_symbol_layout", "batch_add_schematic_symbols"):
        schema = _tool(tool_name).inputSchema
        symbol = schema["properties"]["symbols"]["items"]
        placement = symbol["properties"]["placement_intent"]

        assert "$ref" not in symbol
        assert "$ref" not in placement
        assert symbol["additionalProperties"] is False
        assert set(symbol["required"]) == {"lib_id", "reference", "placement_intent"}
        assert "position" not in symbol["properties"]
        assert placement["additionalProperties"] is False
        assert set(placement["required"]) == {
            "block_id", "row", "order", "member_order",
        }


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")
def test_phase_contract_and_topology_receipt_builder_close_artifacts(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    shutil.copyfile(Path(__file__).parent / "fixtures" / "native_kicad10.kicad_sch", schematic)
    staging = tmp_path / ".kicad-auto/staging/gen-contract"
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(json.dumps({
        "schema_version": "sch_generation_handoff.v1",
        "generation_id": "gen-contract",
        "project": {"project_root": "../../..", "schematic_path": schematic.name},
    }) + "\n", encoding="utf-8")
    state = begin_workflow(schematic, "gen-contract", staging)
    token = state["phase_token"]
    for kind in (
        "requirements_receipt", "source_mpn_evidence_receipt", "library_contract_receipt",
    ):
        state = complete_phase(schematic, token, [_artifact(tmp_path, kind)])
        token = state["phase_token"]

    contract = phase_contract(schematic)
    assert contract["phase"] == "topology_write"
    assert contract["required_artifact_kinds"] == [
        "topology_spec", "topology_write_receipt",
    ]
    assert contract["transition_rules"]["next_phase"] == "connectivity_contract"
    assert contract["transition_rules"]["completion_api"] == (
        "complete_schematic_generation_phase"
    )
    assert all(item["artifact_schema"]["required"] == ["kind", "path"]
               for item in contract["required_artifacts"])

    built = create_topology_write_receipt(schematic, token)

    assert [item["kind"] for item in built["output_artifacts"]] == [
        "topology_write_receipt", "topology_spec",
    ]
    for binding in built["output_artifacts"]:
        artifact_path = Path(binding["path"])
        assert binding["sha256"] == (
            file_sha256(artifact_path)
        )
    # The receipt builder is the producer: the as-built spec comes from the snapshot itself.
    spec = json.loads((staging / "topology_spec.json").read_text(encoding="utf-8"))
    assert spec["source"]["schematic_sha256"] == file_sha256(schematic)
    assert [item["reference"] for item in spec["items"] if item["kind"] == "component"] == [
        "C1", "R1"]
    [vin] = [item for item in spec["items"] if item["kind"] == "net" and item["name"] == "/VIN"]
    assert [(node["reference"], node["pin"]) for node in vin["nodes"]] == [("C1", "1"), ("R1", "1")]
    assert complete_phase(schematic, token, built["output_artifacts"])["phase"] == (
        "connectivity_contract")


def test_semantic_publish_preserves_validator_diagnostics() -> None:
    diagnostic = {
        "success": False,
        "classification": "coverage_mismatch",
        "fresh": False,
        "error": "ValueError",
        "error_code": "semantic_handoff_coverage_mismatch",
        "message": "placement_scopes coverage is incomplete",
        "json_pointer": "/artifacts/coverage/placement_scopes",
    }
    with (
        patch("kicad_auto_mcp.tools.workflow_tools.resolve_schematic_path", return_value=Path("/tmp/board.kicad_sch")),
        patch("kicad_auto_mcp.tools.workflow_tools.authorize_generation_phase"),
        patch(
            "kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff",
            return_value=diagnostic,
        ),
    ):
        result = _validate_and_publish_semantic_handoff(
            "/tmp/board.kicad_sch", "/tmp/semantic.json", "phase-token",
        )

    assert result == diagnostic
