"""An unused module power output declared ``expected_nc`` by the connectivity contract."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.blocks import unused_pin_plan
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.review import static_schematic_checks
from kicad_auto_mcp.tools.read_tools import collect_schematic_review_evidence
from kicad_auto_mcp.tools.verification_tools import commit_connectivity_gate
from generation_workflow_support import _advance_to_connectivity_with_contract, _typed_manifest


def _regulator(path: Path) -> dict[str, dict]:
    """AMS1117: pin 1 GND power_in, pin 2 VO power_out, pin 3 VI power_in."""
    create_schematic_file(path, "expected nc")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Regulator_Linear:AMS1117-3.3", "reference": "U1", "position": [63.5, 50.8],
        "value": "AMS1117", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    return {pin["number"]: pin for pin in list_pin_locations(path, "U1")}


def _no_connect(path: Path, pin: dict) -> None:
    apply_operations(path, [{"op": "add_no_connect", "arguments": {"position": pin["position"]}}],
                     dry_run=False)


def _blocking(result: dict) -> set[tuple[str, str]]:
    return {(item["code"], str(item.get("pin"))) for item in result["findings"] if item.get("blocking")}


@pytest.mark.kicad
def test_contract_expected_nc_waives_a_power_out_marker_but_never_a_power_in(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    pins = _regulator(path)
    _no_connect(path, pins["2"])
    _no_connect(path, pins["3"])

    assert {("required_pin_marked_no_connect", "2"), ("required_pin_marked_no_connect", "3")} \
        <= _blocking(static_schematic_checks(path))

    waived = static_schematic_checks(path, expected_nc_pins={("U1", "2"), ("U1", "3")})
    assert ("required_pin_marked_no_connect", "2") not in _blocking(waived)
    assert ("required_pin_marked_no_connect", "3") in _blocking(waived)
    advisory = [item for item in waived["findings"] if item["code"] == "expected_nc_power_out_pin"]
    assert [(item["pin"], item["blocking"]) for item in advisory] == [("2", False)]


@pytest.mark.kicad
def test_unused_pin_plan_marks_a_declared_power_out_pin_and_refuses_a_power_in(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    pins = _regulator(path)

    plan = unused_pin_plan(path, [], expected_nc_pins=[{"reference": "U1", "pin": "2"}])
    assert [item["arguments"]["position"] for item in plan["operations"]] == [pins["2"]["position"]]
    assert {item["pin"] for item in plan["skipped"]} == {"1", "3"}

    with pytest.raises(ValueError, match="expected_nc_power_in_pin"):
        unused_pin_plan(path, [], expected_nc_pins=[{"reference": "U1", "pin": "3"}])


@pytest.mark.kicad
def test_connectivity_gate_honours_contract_expected_nc_on_a_power_out_pin(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    pins = _regulator(schematic)
    _no_connect(schematic, pins["2"])
    contract = {**_typed_manifest(), "required_pins": [
        {"reference": "U1", "pin": "2", "expected_nc": True},
    ]}
    token, receipt_id, _ = _advance_to_connectivity_with_contract(schematic, tmp_path, contract)

    result = commit_connectivity_gate(str(schematic), receipt_id, token)

    # The only static finding on this sheet is the marker the contract declared.
    assert _blocking(static_schematic_checks(schematic)) == {("required_pin_marked_no_connect", "2")}
    assert result["gate_passed"] is True, result
    assert result["counts"]["static_blocking"] == 0


@pytest.mark.kicad
def test_review_evidence_applies_the_contract_expected_nc_rule(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    pins = _regulator(schematic)
    _no_connect(schematic, pins["2"])
    _no_connect(schematic, pins["3"])
    contract = tmp_path / "connectivity_contract.json"
    contract.write_text(json.dumps({**_typed_manifest(), "required_pins": [
        {"reference": "U1", "pin_number": "2", "expected_nc": True},
        {"reference": "U1", "pin_number": "3", "expected_nc": True},
    ]}))

    evidence = collect_schematic_review_evidence(
        str(schematic), response_profile="full", artifact_backed=False,
        connectivity_contract_path=str(contract),
    )

    # Review waives the declared power_out marker as generation did; the power_in one still blocks.
    assert evidence["connectivity_contract"]["sha256"] == file_sha256(contract)
    assert ("required_pin_marked_no_connect", "2") not in _blocking(evidence["static_checks"])
    assert ("required_pin_marked_no_connect", "3") in _blocking(evidence["static_checks"])
