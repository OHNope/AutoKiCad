"""Default responses of the schematic-generation writers and handoff tools stay compact.

Each test pins the model-visible shape through the server's own ``tools/call`` handler (the
``kicad-auto-mcp call`` path), a byte bound on it, and that the detail it dropped is still
reachable through ``response_profile="full"`` or the persisted artifact.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.sch import component_preferences as cp
from kicad_auto_mcp import server
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.object_binding import object_binding_receipt, snapshot_object_refs
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.sch_write_checks import compact_milestone_checks
from kicad_auto_mcp.core.snapshot_refs import make_snapshot_ref
from kicad_auto_mcp.runtime.projection import _compact_write_checks

FIXTURE = Path(__file__).parent / "fixtures" / "native_kicad10.kicad_sch"


def _call(name: str, arguments: dict, *, refused: bool = False) -> tuple[dict, int]:
    result = asyncio.run(server.mcp.call_tool_as_client(name, arguments))
    text = result.content[0].text
    assert result.isError is refused, text
    return json.loads(text), len(text.encode())


def _symbol(lib_id: str, reference: str, position: list[float], angle: float = 0.0) -> dict:
    footprint = {"Device:C": "Capacitor_SMD:C_0603_1608Metric",
                 "Connector_Generic:Conn_01x02":
                     "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"}.get(lib_id, "")
    return {"op": "add_symbol", "arguments": {
        "lib_id": lib_id, "reference": reference, "position": position, "value": reference,
        "footprint": footprint, "properties": {}, "unit": 1, "angle": angle}}


def _erc(*violations: tuple[str, str]) -> dict:
    return {"success": True, "stdout": "raw", "report": {"sheets": [{"path": "/", "violations": [
        {"type": kind, "severity": "error", "description": kind,
         "items": [{"description": where, "pos": {"x": 1, "y": 2}, "uuid": "u"}]}
        for kind, where in violations]}]}, "mapped": {"violations": ["large"]}}


def _checks(erc: dict, static_findings: list[dict]) -> dict:
    return {"erc": erc,
            "static_checks": {"success": True, "schematic_path": "/tmp/candidate.kicad_sch",
                              "library_resolution_clean": True, "findings": static_findings},
            "presentation_lint": {"success": True, "score": 90, "findings": [
                {"code": "text_over_symbol_body", "blocking": False, "reference": "U1"}]}}


def test_milestone_checks_keep_counts_and_only_new_findings(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic\n", encoding="utf-8")
    old = ("pin_not_connected", "Symbol U1 Pin 2")
    new = [("power_pin_not_driven", f"Symbol #PWR{index:02d} Pin 1") for index in range(8)]
    blocker = {"code": "duplicate_reference", "blocking": True, "reference": "R1",
               "object_refs": [{"kind": "symbol"}]}
    before = _checks(_erc(old), [])
    after = _checks(_erc(old, *new), [blocker])

    compact = compact_milestone_checks(before, after, schematic)

    erc = compact["erc"]
    assert erc["violation_count"] == 9
    assert erc["by_type"] == {"pin_not_connected": 1, "power_pin_not_driven": 8}
    assert erc["new_violations_count"] == 8 and erc["new_violations_truncated"] is True
    assert erc["new_violations"][0] == {"type": "power_pin_not_driven", "severity": "error",
                                        "description": "power_pin_not_driven",
                                        "items": ["Symbol #PWR00 Pin 1"]}
    assert len(erc["new_violations"]) == 5
    assert "report" not in erc and "mapped" not in erc and "stdout" not in erc
    static = compact["static_checks"]
    assert static["blocking_count"] == 1 and static["library_resolution_clean"] is True
    assert static["new_findings"] == [{"code": "duplicate_reference", "blocking": True,
                                       "reference": "R1"}]
    assert "schematic_path" not in static
    assert compact["presentation_lint"]["new_hard_findings_count"] == 0
    # The complete candidate reports stay recoverable.
    report = json.loads(Path(compact["full_report"]["path"]).read_text(encoding="utf-8"))
    assert report["erc"] == after["erc"]
    assert compact["full_report"]["sha256"].startswith("sha256:")
    # The write-response compaction keeps the true total and the bounded preview.
    projected = _compact_write_checks({"erc": erc}, keep_failure_detail=False)["erc"]
    assert projected["new_violations_count"] == 8 and len(projected["new_violations"]) == 5


@pytest.mark.kicad
def test_milestone_presentation_dry_run_omits_the_kicad_erc_report(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    create_schematic_file(schematic, "Milestone dry run")
    apply_operations(schematic, [_symbol("Device:C", "C1", [50.8, 50.8])], dry_run=False)
    arguments = {"schematic_path": str(schematic), "expected_snapshot_ref": file_sha256(schematic),
                 "operations": [{"op": "add_text", "arguments": {
                     "text": "POWER", "position": [25.4, 25.4]}}], "dry_run": True}

    with patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase", return_value={}):
        compact, size = _call("apply_presentation_transaction", arguments)
        full, _ = _call("apply_presentation_transaction", {**arguments, "response_profile": "full"})

    assert compact["success"] is True, compact
    checks = compact["checks"]
    assert set(checks["erc"]) <= {"success", "violation_count", "by_type", "new_violations_count",
                                  "new_violations", "new_violations_truncated"}
    assert "plan" not in compact and "changed_refs" not in compact
    assert Path(checks["full_report"]["path"]).is_file()
    assert size < 2800, size
    assert full["outcome"]["detail"]["operations"] and "report" not in full["checks"]["erc"]


@pytest.mark.kicad
def test_block_attached_parts_dry_run_defaults_to_counts_and_plan_id(tmp_path: Path) -> None:
    schematic = tmp_path / "decoupling.kicad_sch"
    create_schematic_file(schematic, "Compact decoupling")
    apply_operations(schematic, [_symbol("Connector_Generic:Conn_01x02", "U1", [76.2, 76.2]),
                                 _symbol("Device:C", "C1", [203.2, 152.4])], dry_run=False)
    pins = {(item["reference"], item["number"]): item["position"]
            for item in list_pin_locations(schematic)}
    apply_operations(schematic, [
        {"op": "add_label", "arguments": {"text": "1V8", "position": pins[("U1", "1")], "angle": 0}},
        {"op": "add_label", "arguments": {"text": "1V8", "position": pins[("C1", "1")], "angle": 0}},
        _symbol("power:GND", "#PWR01", pins[("C1", "2")]),
    ], dry_run=False)
    arguments = {"schematic_path": str(schematic), "dry_run": True, "requests": [
        {"part": "C1", "owner_pin": {"reference": "U1", "pin": "1"}, "role": "decoupling"}]}

    compact, size = _call("place_block_attached_parts", arguments)
    full, _ = _call("place_block_attached_parts", {**arguments, "response_profile": "full"})

    assert compact["success"] is True, compact
    assert compact["plan_id"] and compact["counts"]["operations"] > 0
    # The snapshot guards survive the model projection as short refs.
    assert compact["snapshot"]["before"] == make_snapshot_ref(file_sha256(schematic))
    assert compact["snapshot"]["after"].startswith("snapshot:")
    assert "plan" not in compact and "changed_refs" not in compact
    placement = compact["checks"]["block_attached_parts"]
    assert placement["decisions_count"] == 1 and "decisions" not in placement
    assert placement["verification"]["passed"] is True
    assert size < 2500, size
    detail = full["outcome"]["detail"]
    assert detail["operations"] and detail["checks"]["block_attached_parts"]["decisions"]


def _publish(tmp_path: Path, response_profile: str | None) -> tuple[dict, int]:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic\n", encoding="utf-8")
    handoff = tmp_path / "handoff.json"
    handoff.write_text('{"state":"partial"}\n', encoding="utf-8")
    closure = {"success": True, "gate_passed": True, "findings": [],
               "counts": {"sources": 2, "components": 3, "blocking": 0},
               "component_bindings": [{"object_ref_id": f"object.R{i}"} for i in range(40)]}
    state = {"phase": "presentation", "sequence": 6, "status": "active", "phase_token": "next",
             "allowed_api_ids": [f"tool_{index}" for index in range(60)],
             "receipts": [{"phase": f"phase_{index}", "receipt_sha256": "sha256:" + "e" * 64,
                           "output_snapshot": {"artifacts": [{"path": "/x" * 40}]}}
                          for index in range(6)]}
    arguments = {"schematic_path": str(schematic), "semantic_handoff_path": str(handoff),
                 "phase_token": "phase"}
    if response_profile:
        arguments["response_profile"] = response_profile
    with (patch("kicad_auto_mcp.tools.workflow_tools.authorize_phase"),
          patch("kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff", return_value={
              "success": True, "classification": "fresh", "handoff": {
                  "schematic_sha256": file_sha256(schematic),
                  "readiness": {"schematic_ready": True},
                  "coverage": {"components": {f"R{i}": "covered" for i in range(40)}}}}),
          patch("kicad_auto_mcp.tools.workflow_tools.validate_source_evidence_closure_file",
                return_value=closure),
          patch("kicad_auto_mcp.app.sch_workflow.complete_phase", return_value=state),
          patch("kicad_auto_mcp.app.sch_workflow.create_git_checkpoint",
                return_value={"success": True, "committed": True, "commit": "abc123"})):
        return _call("validate_and_publish_semantic_handoff", arguments)


def test_publish_returns_gate_token_checkpoint_and_counts_only(tmp_path: Path) -> None:
    compact, size = _publish(tmp_path, None)
    full, _ = _publish(tmp_path, "full")

    assert compact["success"] is True and compact["gate_passed"] is True
    assert (compact["phase"], compact["phase_token"]) == ("presentation", "next")
    assert compact["git_checkpoint"]["committed"] is True
    assert compact["counts"] == {"sources": 2, "components": 3, "blocking": 0,
                                 "workflow_receipts": 6}
    assert compact["source_evidence_closure_receipt"]["kind"] == "source_evidence_closure"
    for dropped in ("semantic_handoff", "source_evidence_closure", "receipts", "allowed_api_ids"):
        assert dropped not in compact
    assert size < 1500, size
    assert len(full["receipts"]) == 6 and full["allowed_api_ids"]
    assert full["source_evidence_closure"]["component_bindings"]


@pytest.mark.kicad
def test_rebind_returns_locators_and_counts_not_bindings(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_bytes(FIXTURE.read_bytes())
    rows = snapshot_object_refs(schematic)
    previous_dir = tmp_path / ".kicad-auto/design-data/semantics/sem-v1"
    previous_dir.mkdir(parents=True)
    refs = previous_dir / "object_refs.json"
    refs.write_text(json.dumps({"schema_version": "semantic_object_refs.v1", "analysis_id": "sem-v1",
                                "items": [{"object_ref_id": row["object_ref_id"],
                                           "binding_status": "unique", "uuid": "old",
                                           "reference": row["reference"]} for row in rows]}))
    previous = previous_dir / "handoff.json"
    previous.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1", "analysis_id": "sem-v1",
        "state": "partial", "project": {"schematic_path": schematic.name},
        "artifacts": [{"kind": "object_refs", "path": refs.name, "sha256": file_sha256(refs)}],
    }))
    final_refs = tmp_path / ".kicad-auto/work/final-object-refs.json"
    final_refs.parent.mkdir(parents=True)
    final_refs.write_text(json.dumps(object_binding_receipt(
        analysis_id="sem-v1", handoff_path=previous, schematic=schematic, rows=rows,
        required_ids={row["object_ref_id"] for row in rows})))
    arguments = {"previous_handoff": str(previous), "current_schematic": str(schematic),
                 "final_object_refs": str(final_refs)}

    def rebind(extra: dict) -> tuple[dict, int]:
        with (patch("kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff",
                    return_value={"success": True, "classification": "rebind_needed"}),
              patch("kicad_auto_mcp.tools.semantic_rebind.inspect_semantic_analysis_handoff",
                    return_value={"analysis_id": "rebound"})):
            return _call("rebind_semantic_handoff", {**arguments, **extra})

    compact, size = rebind({})
    full, _ = rebind({"response_profile": "full"})

    assert compact["success"] is True, compact
    assert compact["counts"] == {"bindings": 2, "changed_refs": 2}
    assert Path(compact["semantic_handoff_path"]).is_file()
    receipt = json.loads(Path(compact["object_binding_receipt_path"]).read_text())
    assert len(receipt["bindings"]) == 2
    for dropped in ("bindings", "rebind_receipt", "handoff"):
        assert dropped not in compact
    assert size < 1200, size
    assert len(full["bindings"]) == 2 and full["rebind_receipt"]["changed_refs"]


def test_preference_listing_defaults_to_counts_and_filters_entries(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    project = tmp_path / "project"
    project.mkdir()
    cp.record(str(project), "project", [{"op": "add", "entry": {
        "level": "prefer", "category": category, "parts": [{"mpn": mpn}], "tags": tags,
        "source": "user_request", "statement": f"use {mpn}"}} for category, mpn, tags in (
            ("ldo", "TLV75533", []), ("other", "CR2032", ["battery"]),
            ("other", "SG90", ["servo"]))], None)

    summary, size = _call("resolve_component_preferences", {"project_dir": str(project)})
    assert summary["response_profile"] == "summary"
    assert summary["tables"]["project"]["counts"] == {
        "entries": 3, "by_category": {"ldo": 1, "other": 2}, "by_level": {"prefer": 3}}
    assert summary["tables"]["global"]["counts"]["entries"] == len(cp.seed_entries())
    assert "entries" not in summary["tables"]["project"] and "attribute_registry" not in summary
    assert size < 1500, size

    listed = cp.resolve(str(project), None, categories=["ldo"])
    assert [row["parts"][0]["mpn"] for row in listed["tables"]["project"]["entries"]] == ["TLV75533"]
    assert listed["tables"]["global"]["entries"] == []
    capacitors = cp.resolve(str(project), None, tiers=["global"], categories=["capacitor"])
    assert capacitors["tables"]["project"]["entries"] == []
    assert {row["category"] for row in capacitors["tables"]["global"]["entries"]} == {"capacitor"}
    wanted = listed["tables"]["project"]["entries"][0]["id"]
    by_id = cp.resolve(str(project), None, ids=[wanted, "pref.missing"])
    assert [row["id"] for row in by_id["tables"]["project"]["entries"]] == [wanted]
    assert by_id["missing_ids"] == ["pref.missing"]
    full = cp.resolve(str(project), None, response_profile="full")
    assert len(full["tables"]["project"]["entries"]) == 3 and full["attribute_registry"]
    with pytest.raises(cp.PreferenceError) as refused:
        cp.resolve(str(project), [{"category": "ldo"}], categories=["ldo"])
    assert refused.value.code == "invalid_filter"


def test_preference_snapshot_ref_from_resolve_guards_the_next_record(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    project = tmp_path / "project"
    project.mkdir()

    def record(guard: str | None, mpn: str, level: str = "avoid", refused: bool = False) -> dict:
        entry = {"level": level, "category": "ldo", "parts": [{"mpn": mpn}],
                 "source": "user_request", "statement": f"{level} {mpn}"}
        return _call("record_component_preferences", {
            "project_dir": str(project), "scope": "project",
            "operations": [{"op": "add", "entry": entry}], "expected_snapshot_ref": guard},
            refused=refused)[0]

    created = record(None, "TLV75533", "prefer")
    tables = _call("resolve_component_preferences", {"project_dir": str(project)})[0]["tables"]
    guard = tables["project"]["snapshot_ref"]
    assert guard.startswith("snapshot:") and guard == created["snapshot_ref"]
    assert tables["global"]["snapshot_ref"].startswith("snapshot:")

    written = record(guard, "AP2112K-3.3")
    assert written["success"] is True and written["counts"] == {"entries": 2}
    assert written["snapshot_ref"] == make_snapshot_ref(cp.load_project(project)[1])
    stale = record(guard, "XC6206", refused=True)
    assert stale["error_code"] == "stale_snapshot"
    assert stale["reason"]["snapshot_ref"] == written["snapshot_ref"]
    assert stale["recovery_action"]["operation"] == "resolve_component_preferences"


def test_full_pin_and_slice_reads_name_the_schematic_once(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_bytes(FIXTURE.read_bytes())

    pins, _ = _call("get_schematic_pin_locations",
                    {"schematic_path": str(schematic), "response_profile": "full"})
    assert pins["schematic_path"] == str(schematic.resolve())
    assert pins["pins"] and all("schematic_path" not in pin["mcp_ref"] for pin in pins["pins"])
    assert all(pin["mcp_ref"]["locator"] for pin in pins["pins"])

    evidence = {"success": True, "snapshot": {"path": str(schematic.resolve())},
                "graph": {"symbols": [{"reference": "R1", "mcp_ref": {
                    "kind": "symbol", "schematic_path": str(schematic.resolve()),
                    "locator": {"reference": "R1"}}}]},
                "mapped_erc": {"violations": [{"object_refs": [{
                    "kind": "pin", "schematic_path": "/tmp/.board.candidate.kicad_sch",
                    "locator": {"reference": "R1"}}]}]}}
    with patch("kicad_auto_mcp.tools.read_tools.cached_review_evidence", return_value=evidence):
        full, _ = _call("read_schematic_slice",
                        {"schematic_path": str(schematic), "response_profile": "full"})
    assert full["schematic_path"] == str(schematic.resolve())
    assert "schematic_path" not in full["graph"]["symbols"][0]["mcp_ref"]
    # A ref into another file (a validation candidate) keeps its own path; the cache is untouched.
    assert full["mapped_erc"]["violations"][0]["object_refs"][0]["schematic_path"]
    assert evidence["graph"]["symbols"][0]["mcp_ref"]["schematic_path"]
