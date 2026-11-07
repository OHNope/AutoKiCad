"""Power symbols on owner pins, wire ends and project rails, and their plan-apply contract."""

from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.core.cli import generate_netlist
from kicad_auto_mcp.sch.connectivity import local_connection_findings
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.schematic_authoring_tools import add_schematic_symbol
from kicad_auto_mcp.tools.schematic_label_tools import batch_add_standard_power_symbols
from kicad_auto_mcp.tools.schematic_block_planner import place_block_attached_parts


def _add_symbol(path: Path, lib_id: str, reference: str, position: list[float]) -> None:
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": lib_id, "reference": reference, "position": position, "value": reference,
        "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)


def _pin_ref(path: Path, reference: str, number: str) -> dict:
    return next(pin["mcp_ref"] for pin in list_pin_locations(path, reference) if pin["number"] == number)


def _power(path: Path, symbols: list[dict], **kwargs) -> dict:
    preview = batch_add_standard_power_symbols(str(path), symbols, dry_run=True, **kwargs)
    assert preview["success"], preview
    # The plan carries the snapshot binding; applying it needs no request_id.
    applied = batch_add_standard_power_symbols(str(path), plan_id=preview["plan_id"], dry_run=False)
    assert applied["success"] and applied["changed"], applied
    return applied


def _nets(path: Path) -> dict[str, set[str]]:
    return {net["name"].lstrip("/"): {f"{node['reference']}.{node['pin']}" for node in net["nodes"]}
            for net in generate_netlist(path)["topology"]["nets"]}


@pytest.mark.kicad
def test_owner_pin_power_symbol_is_reposed_beside_the_decoupling_wire(tmp_path: Path) -> None:
    """Two caps for one owner pin whose rail symbol sits on the pin tip, as pin anchors leave it."""
    path = tmp_path / "owner-tip-power.kicad_sch"
    create_schematic_file(path, "Owner tip power symbol")
    _add_symbol(path, "Connector_Generic:Conn_01x02", "U1", [76.2, 76.2])
    _add_symbol(path, "Device:C", "C1", [203.2, 152.4])
    _add_symbol(path, "Device:C", "C2", [228.6, 152.4])
    _power(path, [
        {"rail": "+3V3", "anchor": _pin_ref(path, "U1", "1")},
        {"rail": "+3V3", "anchor": _pin_ref(path, "C1", "1")},
        {"rail": "+3V3", "anchor": _pin_ref(path, "C2", "1")},
        {"rail": "GND", "anchor": _pin_ref(path, "C1", "2")},
        {"rail": "GND", "anchor": _pin_ref(path, "C2", "2")},
    ])
    owner = next(pin for pin in list_pin_locations(path, "U1") if pin["number"] == "1")
    owner_symbol = next(item["reference"] for item in read_graph(path)["symbols"]
                        if item["is_power_symbol"] and item["position"] == owner["position"])
    before = generate_netlist(path)["topology_fingerprint"]

    requests = [{"part": cap, "owner_pin": {"reference": "U1", "pin": "1"}, "role": "decoupling"}
                for cap in ("C1", "C2")]
    preview = place_block_attached_parts(str(path), requests, dry_run=True)
    assert preview["success"], preview.get("message")
    applied = place_block_attached_parts(str(path), plan_id=preview["plan_id"], dry_run=False,
                                         response_profile="full")

    assert applied["success"], applied.get("message")
    assert generate_netlist(path)["topology_fingerprint"] == before
    decisions = applied["outcome"]["detail"]["checks"]["block_attached_parts"]["decisions"]
    # The owner's symbol is re-posed once, with the last capacitor on that pin.
    assert "reposed_owner_power_symbols" not in decisions[0]
    reposed = decisions[1]["reposed_owner_power_symbols"]
    assert [item["reference"] for item in reposed] == [owner_symbol]
    symbols = {item["reference"]: item for item in read_graph(path)["symbols"]}
    assert symbols[owner_symbol]["value"] == "+3V3"
    assert symbols[owner_symbol]["position"] == reposed[0]["position"]
    assert local_connection_findings(path, applied["outcome"]["detail"]["checks"]["block_attached_parts"]
                                     ["local_connection_requirements"])["success"] is True


@pytest.mark.kicad
def test_project_rail_power_symbol_draws_a_library_graphic_under_its_own_net(tmp_path: Path) -> None:
    path = tmp_path / "project-rail.kicad_sch"
    create_schematic_file(path, "Project rail")
    _add_symbol(path, "Connector_Generic:Conn_01x02", "J1", [76.2, 76.2])
    _add_symbol(path, "Connector_Generic:Conn_01x02", "J2", [127.0, 76.2])

    with pytest.raises(KicadAutoError, match="lib_id='power:\\+3V3'"):
        batch_add_standard_power_symbols(
            str(path), [{"rail": "+3V3_EXT", "anchor": _pin_ref(path, "J1", "1")}], dry_run=True)

    _power(path, [
        {"rail": "+3V3", "anchor": _pin_ref(path, "J1", "1")},
        {"rail": "+3V3_EXT", "lib_id": "power:+3V3", "anchor": _pin_ref(path, "J2", "1")},
    ])
    # Once the project rail is on the sheet its graphic is reused without a lib_id.
    _power(path, [{"rail": "+3V3_EXT", "anchor": _pin_ref(path, "J2", "2")}])

    nets = _nets(path)
    assert nets["+3V3"] == {"J1.1"}
    assert nets["+3V3_EXT"] == {"J2.1", "J2.2"}
    drawn = {item["value"]: item["lib_id"] for item in read_graph(path)["symbols"] if item["is_power_symbol"]}
    assert drawn == {"+3V3": "power:+3V3", "+3V3_EXT": "power:+3V3"}


@pytest.mark.kicad
def test_power_symbol_anchors_on_a_wire_endpoint(tmp_path: Path) -> None:
    path = tmp_path / "wire-anchor.kicad_sch"
    create_schematic_file(path, "Wire anchor")
    _add_symbol(path, "Connector_Generic:Conn_01x02", "J1", [76.2, 76.2])
    tip = next(pin["position"] for pin in list_pin_locations(path, "J1") if pin["number"] == "1")
    end = [round(tip[0] - 5.08, 4), tip[1]]
    apply_operations(path, [{"op": "add_wire", "arguments": {"start": tip, "end": end}}], dry_run=False)
    wire = next(item["mcp_ref"] for item in read_graph(path)["wires"])

    with pytest.raises(KicadAutoError, match="endpoint"):
        batch_add_standard_power_symbols(str(path), [{"rail": "+5V", "anchor": wire}], dry_run=True)

    applied = _power(path, [{"rail": "+5V", "anchor": wire, "endpoint": "end"}])

    assert applied["counts"]["selected"] == 1
    symbol = next(item for item in read_graph(path)["symbols"] if item["is_power_symbol"])
    assert symbol["position"] == end
    assert symbol["angle"] == 90.0          # the rail graphic continues the wire to the left
    assert _nets(path)["+5V"] == {"J1.1"}


@pytest.mark.kicad
def test_pwr_flag_takes_a_default_reference_and_a_snapshot_binding(tmp_path: Path) -> None:
    path = tmp_path / "flag.kicad_sch"
    create_schematic_file(path, "PWR_FLAG")
    _add_symbol(path, "Connector_Generic:Conn_01x02", "J1", [76.2, 76.2])
    _power(path, [{"rail": "+5V", "anchor": _pin_ref(path, "J1", "1")}])
    intent = {"rail": "+5V", "reason": "connector input", "source_kind": "external_supply",
              "source_objects": [{"reference": "J1", "pin": "1"}]}

    with pytest.raises(KicadAutoError) as stale:
        add_schematic_symbol(str(path), "power:PWR_FLAG", anchor=_pin_ref(path, "J1", "1"),
                             power_flag_intent=intent, expected_snapshot_ref="sha256:" + "0" * 64,
                             dry_run=False)
    assert stale.value.code == "stale_snapshot"
    applied = add_schematic_symbol(str(path), "power:PWR_FLAG", anchor=_pin_ref(path, "J1", "1"),
                                   power_flag_intent=intent,
                                   expected_snapshot_ref=file_sha256(path), dry_run=False)

    assert applied["success"], applied.get("message")
    assert "#FLG001" in {item["reference"] for item in read_graph(path)["symbols"]}
