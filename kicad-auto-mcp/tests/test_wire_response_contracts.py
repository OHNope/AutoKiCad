"""Wire response contracts: the projected response is validated against each tool's contract."""

import asyncio
import json
from pathlib import Path

import pytest

from kicad_auto_mcp import server
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.runtime import mcp_responses
from kicad_auto_mcp.runtime.response_contracts import (
    contract_errors, require_wire_contract, response_fields,
)
from kicad_auto_mcp.tools.workflow_tools import get_tool_input_schema
from board_fixtures import skew_window


def _call(name: str, arguments: dict, *, refused: bool = False) -> dict:
    result = asyncio.run(server.mcp.call_tool_as_client(name, arguments))
    text = result.content[0].text
    assert result.isError is refused, text
    return json.loads(text)


def _ldo(mpn: str) -> dict:
    return {"op": "add", "entry": {"level": "prefer", "category": "ldo", "parts": [{"mpn": mpn}],
                                   "source": "user_request", "statement": f"prefer {mpn}"}}


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    root = tmp_path / "project"
    root.mkdir()
    return root


def test_preference_branches_hold_their_contract_on_the_wire(project: Path) -> None:
    # Before the project table exists its tier reports only counts.entries.
    absent = _call("resolve_component_preferences", {"project_dir": str(project)})
    assert absent["tables"]["project"]["counts"] == {"entries": 0}
    empty = _call("resolve_component_preferences",
                  {"project_dir": str(project), "needs": [{"category": "ldo"}], "scope": "project"})
    # An empty result keeps the contract's required lists instead of pruning them away.
    assert empty["needs"][0]["status"] == "miss" and empty["needs"][0]["candidates"] == []

    written = _call("record_component_preferences", {
        "project_dir": str(project), "scope": "project", "operations": [_ldo("TLV75533")],
        "expected_snapshot_ref": None})
    assert written["counts"] == {"entries": 1} and written["snapshot_ref"].startswith("snapshot:")

    summary = _call("resolve_component_preferences", {"project_dir": str(project)})
    assert summary["response_profile"] == "summary" and "attribute_registry" not in summary
    full = _call("resolve_component_preferences",
                 {"project_dir": str(project), "response_profile": "full"})
    assert full["attribute_registry"] and full["tables"]["project"]["entries"]

    stale = _call("record_component_preferences", {
        "project_dir": str(project), "scope": "project", "operations": [_ldo("AP2112K-3.3")],
        "expected_snapshot_ref": "sha256:" + "0" * 64}, refused=True)
    assert stale["error_code"] == "stale_snapshot"
    assert stale["reason"]["snapshot_ref"] == written["snapshot_ref"]


def test_wrong_types_and_missing_nested_fields_break_the_contract() -> None:
    record = {"success": True, "scope": "project", "snapshot_ref": "snapshot:" + "a" * 20,
              "affected_ids": ["pref.a"], "counts": {"entries": 1}}
    assert contract_errors("record_component_preferences", record, None) == []
    as_int = {**record, "counts": 1}
    assert contract_errors("record_component_preferences", as_int, None)
    with pytest.raises(KicadAutoError) as broken:
        require_wire_contract("record_component_preferences", as_int, None)
    assert broken.value.code == "response_contract_violation"

    need = {"need_id": "need-0", "category": "ldo", "status": "hit", "candidates": [{"tier": "project"}],
            "conflicts": [], "overrides": [], "avoided": [], "lock_candidates": []}
    resolved = {"success": True, "schema_version": "v", "scope": "effective", "tables": {},
                "needs": [need]}
    assert contract_errors("resolve_component_preferences", resolved, None) == []
    missing_nested = {**resolved, "needs": [{**need, "candidates": [{}]}]}
    assert contract_errors("resolve_component_preferences", missing_nested, None)
    old_name = {key: value for key, value in resolved.items() if key != "needs"} | {"results": [need]}
    assert contract_errors("resolve_component_preferences", old_name, None)


def test_compaction_reports_a_contract_break_after_projection() -> None:
    broken = {"success": True, "scope": "project", "snapshot_ref": "sha256:" + "b" * 64,
              "affected_ids": [], "counts": {"entries": "one"}}
    with pytest.raises(KicadAutoError):
        mcp_responses._compact_converted_tool_result(broken, None, {}, tool_name="record_component_preferences")
    good = {**broken, "counts": {"entries": 0}}
    wire = mcp_responses._compact_converted_tool_result(good, None, {}, tool_name="record_component_preferences")
    # The required empty list survives pruning, and the guard digest is shortened, not renamed.
    assert wire["affected_ids"] == [] and wire["snapshot_ref"].startswith("snapshot:")


def test_describe_exposes_generated_response_fields_and_the_published_input_schema() -> None:
    lookup = get_tool_input_schema("record_component_preferences")
    fields = lookup["response_fields"]
    assert fields == response_fields("record_component_preferences")
    assert {"snapshot_ref", "counts", "affected_ids"} <= set(fields["success"]["default"]["required"])
    assert "stale_snapshot" in fields["error"]["error_codes"]
    assert lookup["response_schema"]["error"]["required"] == ["success", "error_code", "message"]
    published = next(tool for tool in asyncio.run(server.mcp.list_tools())
                     if tool.name == "record_component_preferences").inputSchema
    assert lookup["input_schema"] == published


def test_an_unexpected_field_names_its_parent_and_suggested_pointer(tmp_path: Path) -> None:
    refused = _call("apply_pcb_workspace_patch", {
        "workspace_path": str(tmp_path), "operations": [{
            "op": "add_via", "via_type": "through",
            "arguments": {"at": [1, 1], "size_mm": 0.6, "drill_mm": 0.3, "net": 1}}]}, refused=True)
    reason = refused["reason"]
    assert reason["json_pointer"] == "/operations/0/via_type"
    assert reason["unexpected_fields"] == ["via_type"]
    assert reason["expected_fields"] == ["arguments", "op"]
    assert reason["expected_parent"] == "arguments"
    assert reason["suggested_pointer"] == "/operations/0/arguments/via_type"


def test_a_pair_profile_with_two_mistakes_returns_both_errors() -> None:
    from kicad_auto_mcp.pcb.pcb_special_routing import SpecialProfileError, _validate_profile

    profile = {"schema_version": "special_routing_profile.v2", "profile_id": "usb", "kind": "differential_pair",
               "evidence_refs": ["datasheet#usb"], "skew": skew_window(0.1), "target_spacing_mm": 0.2,
               "spacing_tolerance_mm": 0.02, "pair_nodes": "not-a-list", "pair_legs": [],
               "escape_radius_mm": 1.0, "minimum_track_width_mm": 0.5}
    with pytest.raises(SpecialProfileError) as refused:
        _validate_profile(profile, [["pad:a"], ["pad:b"]], 0.2, "project_netclass_of_selected_nets")
    codes = [item["code"] for item in refused.value.reason["errors"]]
    assert codes == ["pair_nodes_not_list", "escape_minimum_width"]
    assert "project_netclass_of_selected_nets" in refused.value.reason["errors"][1]["message"]


def test_the_board_only_entry_refuses_a_semantic_handoff(tmp_path: Path) -> None:
    # sc035hgs C-109J: the handoff was recorded as bound with no input closure, so every
    # semantic reader saw a board-only entry (length tuning: semantic_handoff_missing).
    refused = _call("create_pcb_generation_workspace", {
        "active_board_path": str(tmp_path / "board.kicad_pcb"), "workspace_root": str(tmp_path),
        "semantic_handoff_path": str(tmp_path / "handoff.json")}, refused=True)
    assert refused["error_code"] == "invalid_tool_input"
    assert refused["reason"]["unexpected_fields"] == ["semantic_handoff_path"]
