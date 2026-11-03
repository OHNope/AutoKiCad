from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.sch.schematic_power_attachment import (
    PowerAttachmentError,
    PowerAttachmentScene,
    plan_pin_power_attachment,
)
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.tools.schematic_label_tools import add_standard_power_symbol, apply_safe_erc_fix

_INTRINSIC = {"power:GND": 270.0, "power:PWR_FLAG": 90.0, "power:+3V3": 90.0}
_TIP = [50.8, 50.8]


def _scene(wires: list[dict] | None = None) -> PowerAttachmentScene:
    graph = {"symbols": [], "wires": wires or [], "labels": [], "junctions": [], "no_connects": []}
    return PowerAttachmentScene(graph, [], _INTRINSIC.__getitem__)


def _directions(outward: int, rail: str) -> dict[str, str]:
    plan = plan_pin_power_attachment(
        _scene(), {"position": _TIP, "outward_angle": outward},
        [{"lib_id": f"power:{rail}", "reference": "#PWR1"},
         {"lib_id": "power:PWR_FLAG", "reference": "#FLG1"}],
    )
    return {item["lib_id"]: item["direction"] for item in plan["placement"]["symbols"]}


@pytest.mark.parametrize(("outward", "rail", "expected"), [
    (180, "GND", ("down", "up")), (0, "GND", ("down", "up")),
    (90, "GND", ("up", "left")), (270, "GND", ("down", "left")),
    (180, "+3V3", ("left", "up")), (0, "+3V3", ("right", "up")),
    (90, "+3V3", ("up", "left")), (270, "+3V3", ("down", "left")),
])
def test_shared_pin_direction_table_never_points_into_the_body(outward, rail, expected) -> None:
    directions = _directions(outward, rail)

    assert (directions[f"power:{rail}"], directions["power:PWR_FLAG"]) == expected
    into_body = {0: "left", 90: "down", 180: "right", 270: "up"}[outward]
    assert into_body not in directions.values()


def test_shared_pin_without_a_clear_pose_fails_closed() -> None:
    # A wire leaving the pin outward blocks the outward-facing rail at the tip and every stub.
    wire = {"start": _TIP, "end": [_TIP[0] - 20.32, _TIP[1]], "uuid": "w", "mcp_ref": {"kind": "wire"}}
    with pytest.raises(PowerAttachmentError) as caught:
        plan_pin_power_attachment(
            _scene([wire]), {"position": _TIP, "outward_angle": 180},
            [{"lib_id": "power:+3V3", "reference": "#PWR1"},
             {"lib_id": "power:PWR_FLAG", "reference": "#FLG1"}],
        )
    assert caught.value.code == "power_attachment_no_clear_slot"



def test_no_clear_pose_lists_a_same_net_pin_that_fits() -> None:
    # J1.2's outward wire blocks every pose; J1.4 is on the same net through label N and is clear.
    far, other = [_TIP[0] - 20.32, _TIP[1]], [_TIP[0], _TIP[1] + 10.16]
    graph = {"symbols": [], "junctions": [], "no_connects": [],
             "wires": [{"start": _TIP, "end": far, "uuid": "w", "mcp_ref": {"kind": "wire"}}],
             "labels": [{"text": "N", "position": far, "mcp_ref": {"kind": "label"}},
                        {"text": "N", "position": other, "mcp_ref": {"kind": "label"}}]}
    pins = [{"reference": "J1", "number": "2", "position": _TIP, "outward_angle": 180},
            {"reference": "J1", "number": "4", "position": other, "outward_angle": 180}]
    with pytest.raises(PowerAttachmentError) as caught:
        plan_pin_power_attachment(
            PowerAttachmentScene(graph, pins, _INTRINSIC.__getitem__), pins[0],
            [{"lib_id": "power:+3V3", "reference": "#PWR1"},
             {"lib_id": "power:PWR_FLAG", "reference": "#FLG1"}],
        )
    assert caught.value.code == "power_attachment_no_clear_slot"
    assert [item["pin"] for item in caught.value.details["alternative_pins"]] == ["J1.4"]
    assert "J1.4" in str(caught.value)

@pytest.mark.kicad
def test_pwr_flag_on_a_grounded_side_pin_moves_gnd_to_an_outward_stub(tmp_path: Path) -> None:
    path = tmp_path / "flag-gnd.kicad_sch"
    create_schematic_file(path, "Power attachment")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Connector_Generic:Conn_01x04", "reference": "J1", "position": [63.5, 50.8],
        "value": "Conn", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    pin = next(item for item in list_pin_locations(path, "J1") if item["number"] == "2")
    assert pin["outward_angle"] == 180

    ground = add_standard_power_symbol(
        str(path), "GND", anchor=pin["mcp_ref"], dry_run=False,
        expected_snapshot_sha256=file_sha256(path), request_id="req-gnd",
    )
    assert ground["success"] is True, ground
    # Down at the tip would land on pin 3; the lone GND keeps its outward pose.
    assert ground["checks"]["power_symbol_placement"]["attachment"]["fallback"] == "outward"

    result = apply_safe_erc_fix(str(path), {"kind": "pwr_flags", "flags": [{
        "anchor": pin["mcp_ref"],
        "intent": {"rail": "GND", "reason": "connector ground", "source_kind": "external_supply",
                   "source_objects": ["J1"]},
    }]}, dry_run=False)

    assert result["success"] is True, result
    # The flag moved GND out onto a 2.54 mm stub.
    end = [round(pin["position"][0] - 2.54, 4), pin["position"][1]]
    graph = read_graph(path)
    power = {item["lib_id"]: item for item in graph["symbols"] if item["is_power_symbol"]}
    assert power["power:GND"]["position"] == end and power["power:GND"]["angle"] == 0.0
    assert power["power:PWR_FLAG"]["position"] == end and power["power:PWR_FLAG"]["angle"] == 0.0
    assert any(wire["start"] == pin["position"] and wire["end"] == end for wire in graph["wires"])
