"""PWR_FLAG poses on 2.54 mm-pitch connector pins that already carry power or wiring."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.core.errors import KicadAutoError

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.schematic_label_tools import batch_add_standard_power_symbols
from kicad_auto_mcp.sch.schematic_power_attachment import PowerAttachmentScene, plan_pin_power_attachment

_INTRINSIC = {"power:GND": 270.0, "power:PWR_FLAG": 90.0, "power:+3V3": 90.0, "power:+5V": 90.0}
_TIP = [50.8, 50.8]
_FLAG = [{"lib_id": "power:PWR_FLAG", "reference": "#FLG1"}]


def _power(reference: str, lib_id: str, position: list[float], angle: float) -> dict:
    return {"reference": reference, "lib_id": lib_id, "is_power_symbol": True, "position": position,
            "angle": angle, "value": lib_id.split(":")[1],
            "mcp_ref": {"kind": "symbol", "locator": {"reference": reference}}}


def _wire(start: list[float], end: list[float]) -> dict:
    return {"start": start, "end": end, "uuid": f"w{start}{end}",
            "mcp_ref": {"kind": "wire", "locator": {"start": start, "end": end}}}


def _scene(symbols: list[dict], wires: list[dict], pins: list[list[float]]) -> PowerAttachmentScene:
    graph = {"symbols": symbols, "wires": wires, "labels": [], "junctions": [], "no_connects": []}
    return PowerAttachmentScene(graph, [{"reference": "J1", "position": point} for point in pins],
                                _INTRINSIC.__getitem__)


def test_flag_takes_a_perpendicular_slot_beside_a_kept_rail_on_a_wired_pin() -> None:
    # J1.1 (top pin): +5V faces outward on the tip and a capacitor wire leaves the tip outward.
    scene = _scene([_power("#PWR1", "power:+5V", _TIP, 90.0)],
                   [_wire(_TIP, [40.64, 50.8])], [_TIP, [50.8, 53.34]])

    plan = plan_pin_power_attachment(scene, {"position": _TIP, "outward_angle": 180}, _FLAG)

    symbols = {item["reference"]: item for item in plan["placement"]["symbols"]}
    assert symbols["#PWR1"]["action"] == "unchanged"
    assert symbols["#FLG1"]["direction"] == "up" and symbols["#FLG1"]["position"] == _TIP
    assert [operation["op"] for operation in plan["operations"]] == ["add_symbol"]


def test_flag_extends_a_shared_stub_past_neighbouring_ground_graphics() -> None:
    # +3V3 sits at the end of a 2.54 mm stub; the neighbouring pins' GND symbols face outward on
    # their tips, so a flag beside +3V3 on that stub touches one of them whichever way it faces.
    stub_end = [48.26, 50.8]
    scene = _scene(
        [_power("#PWR1", "power:+3V3", stub_end, 90.0),
         _power("#PWR2", "power:GND", [50.8, 48.26], 270.0),
         _power("#PWR3", "power:GND", [50.8, 53.34], 270.0)],
        [_wire(_TIP, stub_end)], [_TIP, [50.8, 48.26], [50.8, 53.34]])

    plan = plan_pin_power_attachment(scene, {"position": _TIP, "outward_angle": 180}, _FLAG)

    placement = plan["placement"]
    assert placement["pose"] == "stub" and placement["stub_length_mm"] == 5.08
    origin = [45.72, 50.8]
    assert {item["reference"]: item["position"] for item in placement["symbols"]} == {
        "#PWR1": origin, "#FLG1": origin}
    ops = plan["operations"]
    assert {"op": "delete_wire", "target": {"locator": {"start": _TIP, "end": stub_end}}} in ops
    assert {"op": "add_wire", "arguments": {"start": _TIP, "end": origin}} in ops


@pytest.mark.kicad
def test_batch_places_declared_flags_with_their_rails_on_a_full_connector(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    create_schematic_file(path, "flags")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Connector_Generic:Conn_01x04", "reference": "J1", "position": [63.5, 50.8],
        "value": "Conn", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    pins = {pin["number"]: pin["mcp_ref"] for pin in list_pin_locations(path, "J1")}

    def flag(rail: str, pin: str) -> dict:
        return {"rail": "PWR_FLAG", "anchor": pins[pin], "power_flag_intent": {
            "rail": rail, "reason": "enters from the harness", "source_kind": "external_supply",
            "source_objects": [{"reference": "J1", "pin": pin}]}}

    symbols = [
        {"rail": "+5V", "anchor": pins["1"]}, flag("+5V", "1"),
        {"rail": "GND", "anchor": pins["2"]},
        flag("+3V3", "3"), {"rail": "+3V3", "anchor": pins["3"]},
        {"rail": "GND", "anchor": pins["4"]},
    ]
    result = batch_add_standard_power_symbols(
        str(path), symbols, expected_snapshot_ref=file_sha256(path), request_id="req-flags",
        dry_run=False)

    assert result["success"], result
    flags = [item for item in read_graph(path)["symbols"] if item["lib_id"] == "power:PWR_FLAG"]
    assert len(flags) == 2
    assert all(item["reference"].startswith("#FLG") for item in flags)


@pytest.mark.kicad
def test_batch_flags_three_rails_of_a_fully_powered_connector(tmp_path: Path) -> None:
    # 2026-10-20 Stamp-P4 J1: +5V / GND / +3V3_EXT / GND on four 2.54 mm pins, grouped by rail,
    # so pin 4 is posed before pin 3 and its flag used to face pin 3, leaving pin 3 no pose.
    path = tmp_path / "board.kicad_sch"
    create_schematic_file(path, "flags")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Connector_Generic:Conn_01x04", "reference": "J1", "position": [63.5, 50.8],
        "value": "Conn", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    pins = {pin["number"]: pin["mcp_ref"] for pin in list_pin_locations(path, "J1")}

    def flag(rail: str, pin: str) -> dict:
        return {"rail": "PWR_FLAG", "anchor": pins[pin], "power_flag_intent": {
            "rail": rail, "reason": "enters from the harness", "source_kind": "external_supply",
            "source_objects": [{"reference": "J1", "pin": pin}]}}

    symbols = [
        {"rail": "+5V", "anchor": pins["1"]}, {"rail": "GND", "anchor": pins["2"]},
        {"rail": "GND", "anchor": pins["4"]}, {"rail": "+3V3", "anchor": pins["3"]},
        flag("+5V", "1"), flag("GND", "4"), flag("+3V3", "3"),
    ]
    result = batch_add_standard_power_symbols(
        str(path), symbols, expected_snapshot_ref=file_sha256(path), request_id="req-flags",
        dry_run=False)

    assert result["success"], result
    flags = [item for item in read_graph(path)["symbols"] if item["lib_id"] == "power:PWR_FLAG"]
    assert len(flags) == 3


@pytest.mark.kicad
def test_batch_rejects_a_flag_whose_intent_fails_the_policy(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    create_schematic_file(path, "flags")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Connector_Generic:Conn_01x04", "reference": "J1", "position": [63.5, 50.8],
        "value": "Conn", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    pin = next(item["mcp_ref"] for item in list_pin_locations(path, "J1") if item["number"] == "1")

    with pytest.raises(KicadAutoError, match="pwr_flag_source_not_on_rail"):
        batch_add_standard_power_symbols(str(path), [
            {"rail": "+5V", "anchor": pin},
            # The declared source pin is not on the flagged rail.
            {"rail": "PWR_FLAG", "anchor": pin, "power_flag_intent": {
                "rail": "+3V3", "reason": "wrong rail", "source_kind": "external_supply",
                "source_objects": [{"reference": "J1", "pin": "1"}]}},
        ])
