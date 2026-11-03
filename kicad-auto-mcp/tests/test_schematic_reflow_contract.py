from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import load, read_graph
from kicad_auto_mcp.tools.schematic_logical_reflow_tools import (
    compile_chip_centric_logical_reflow_plan, compile_owner_decoupling_reflow_plan,
    compile_schematic_net_label_deduplication_plan, experimental_chip_centric_logical_reflow,
    experimental_deduplicate_schematic_net_labels, experimental_normalize_schematic_text_orientation,
    experimental_reflow_owner_local_decoupling,
)


def _add_symbol(path: Path, lib_id: str, reference: str, position: list[float], *, angle: float = 0.0) -> None:
    footprints = {
        "Connector_Generic:Conn_01x01": "Connector_PinHeader_2.54mm:PinHeader_1x01_P2.54mm_Vertical",
        "Connector_Generic:Conn_01x02": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
        "Device:C": "Capacitor_SMD:C_0603_1608Metric",
        "Device:R": "Resistor_SMD:R_0603_1608Metric",
    }
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": lib_id,
        "reference": reference,
        "position": position,
        "value": reference,
        # Keep the fixture PCB-ready without tying the contract to a product footprint.
        # Power symbols are annotation-only; every placed component gets a matching
        # generic footprint so milestone validation is meaningful.
        "footprint": "" if lib_id.startswith("power:") else footprints[lib_id],
        "properties": {},
        "unit": 1,
        "angle": angle,
    }}], dry_run=False)


def _pins(path: Path) -> dict[tuple[str, str], dict]:
    return {(item["reference"], item["number"]): item for item in list_pin_locations(path)}


def _label(path: Path, text: str, position: list[float], *, angle: float = 0.0) -> None:
    apply_operations(path, [{"op": "add_label", "arguments": {
        "text": text, "position": position, "angle": angle,
    }}], dry_run=False)


def _make_generic_local_branch(path: Path, *, remote_boundary: bool = False) -> None:
    """Build the smallest owner/branch fixture without product-specific refs or nets."""
    create_schematic_file(path, "Generic schematic reflow contract")
    _add_symbol(path, "Connector_Generic:Conn_01x02", "U1", [50.8, 50.8])
    _add_symbol(path, "Device:R", "R1", [88.9, 76.2])
    if remote_boundary:
        _add_symbol(path, "Connector_Generic:Conn_01x01", "U2", [127.0, 50.8])
    pins = _pins(path)
    for reference in ["U1", "R1"] + (["U2"] if remote_boundary else []):
        _label(path, "CTRL_LOCAL", pins[(reference, "1")]["position"])
    _label(path, "1V8_CORE", pins[("R1", "2")]["position"])


@pytest.mark.parametrize(
    ("remote_boundary", "expected_local_labels"),
    [(False, 1), (True, 2)],
    ids=["single-local-net", "local-net-with-remote-boundary"],
)
@pytest.mark.kicad
def test_generic_owner_branch_contract_preserves_topology_and_boundaries(
    tmp_path: Path, remote_boundary: bool, expected_local_labels: int,
) -> None:
    schematic = tmp_path / "generic-owner-branch.kicad_sch"
    _make_generic_local_branch(schematic, remote_boundary=remote_boundary)
    plan = compile_chip_centric_logical_reflow_plan(schematic, anchor_references=["U1"])

    result = experimental_chip_centric_logical_reflow(
        str(schematic), anchor_references=["U1"], dry_run=False,
    )

    assert result["success"] is True
    assert result["topology"]["match"] is True
    direct = next(item for item in plan["direct_nets"] if item["net"] == "CTRL_LOCAL")
    assert direct["status"] == "direct"
    assert direct["direct_wire"]
    assert direct["anchor_terminal"]["reference"] == "U1"
    assert [label["text"] for label in read_graph(schematic)["labels"]].count("CTRL_LOCAL") == expected_local_labels
    branch = next(item for item in read_graph(schematic)["symbols"] if item["reference"] == "R1")
    assert branch["position"] != [88.9, 76.2]


@pytest.mark.kicad
def test_branch_whose_direct_wire_would_touch_a_foreign_object_keeps_its_labels(tmp_path: Path) -> None:
    schematic = tmp_path / "generic-blocked-path.kicad_sch"
    _make_generic_local_branch(schematic)
    anchor = _pins(schematic)[("U1", "1")]
    step = {0: (2.54, 0.0), 90: (0.0, -2.54), 180: (-2.54, 0.0), 270: (0.0, 2.54)}[
        int(anchor["outward_angle"]) % 360]
    # Another net's label sits on the straight run the relocated branch would draw.
    _label(schematic, "OTHER_NET", [anchor["position"][0] + step[0], anchor["position"][1] + step[1]])

    reflow = compile_chip_centric_logical_reflow_plan(schematic, anchor_references=["U1"])
    assert [item["net"] for item in reflow["direct_nets"]] == []
    blocked = next(item for item in reflow["preserved_nets"] if item["net"] == "CTRL_LOCAL")
    assert blocked["reason"] == "direct_path_blocked:foreign_label:OTHER_NET"


@pytest.mark.kicad
def test_generic_explicit_scope_does_not_move_unrelated_branch(tmp_path: Path) -> None:
    schematic = tmp_path / "generic-scope.kicad_sch"
    _make_generic_local_branch(schematic)
    _add_symbol(schematic, "Connector_Generic:Conn_01x01", "U9", [127.0, 50.8])
    _add_symbol(schematic, "Device:R", "R9", [152.4, 76.2])
    pins = _pins(schematic)
    _label(schematic, "OTHER_LOCAL", pins[("U9", "1")]["position"])
    _label(schematic, "OTHER_LOCAL", pins[("R9", "1")]["position"])
    plan = compile_chip_centric_logical_reflow_plan(schematic, anchor_references=["U1"])

    result = experimental_chip_centric_logical_reflow(
        str(schematic), anchor_references=["U1"], dry_run=False,
    )

    assert result["success"] is True
    assert [item["net"] for item in plan["direct_nets"]] == ["CTRL_LOCAL"]
    unrelated = next(item for item in read_graph(schematic)["symbols"] if item["reference"] == "R9")
    assert unrelated["position"] == [152.4, 76.2]


@pytest.mark.kicad
def test_generic_owner_pin_decoupling_contract(tmp_path: Path) -> None:
    schematic = tmp_path / "generic-owner-decoupling.kicad_sch"
    create_schematic_file(schematic, "Generic owner-pin decoupling contract")
    _add_symbol(schematic, "Connector_Generic:Conn_01x02", "U1", [101.6, 76.2])
    _add_symbol(schematic, "Device:C", "C1", [50.8, 50.8])
    pins = _pins(schematic)
    owner_pin = pins[("U1", "1")]
    cap_pin = pins[("C1", "1")]
    cap_symbol = next(item for item in read_graph(schematic)["symbols"] if item["reference"] == "C1")
    delta = [owner_pin["position"][0] - cap_pin["position"][0],
             owner_pin["position"][1] - cap_pin["position"][1]]
    apply_operations(schematic, [{"op": "transform_symbol", "target": cap_symbol["mcp_ref"],
                                  "arguments": {"position": [cap_symbol["position"][0] + delta[0],
                                                               cap_symbol["position"][1] + delta[1]],
                                                 "angle": 0.0}}], dry_run=False)
    pins = _pins(schematic)
    _add_symbol(schematic, "power:GND", "#PWR01", pins[("C1", "2")]["position"])

    ownership = [{
        "reference": "C1",
        "owner": {"reference": "U1", "pin": "1"},
        "rail": "1V8_CORE",
        "connection_mode": "direct_local",
    }]
    plan = compile_owner_decoupling_reflow_plan(schematic, ownership, references=["C1"])
    result = experimental_reflow_owner_local_decoupling(
        str(schematic), ownership, references=["C1"], dry_run=False,
    )

    assert result["success"] is True
    assert result["topology"]["match"] is True
    pins = _pins(schematic)
    graph = read_graph(schematic)
    symbols = {item["reference"]: item for item in graph["symbols"]}
    assert pins[("U1", "1")]["position"] == pins[("C1", "1")]["position"]
    assert pins[("C1", "2")]["position"] == symbols["#PWR01"]["position"]
    assert plan["decisions"][0]["connection_mode"] == "direct_local"


@pytest.mark.kicad
def test_generic_power_label_semantics_and_duplicate_cleanup(tmp_path: Path) -> None:
    """Labels are semantic metadata; equal labels on one wired component collapse once."""
    schematic = tmp_path / "generic-label-contract.kicad_sch"
    create_schematic_file(schematic, "Generic label semantics contract")
    _add_symbol(schematic, "Connector_Generic:Conn_01x01", "U1", [50.8, 50.8])
    _add_symbol(schematic, "Connector_Generic:Conn_01x01", "U2", [76.2, 50.8])
    _add_symbol(schematic, "Connector_Generic:Conn_01x01", "U3", [50.8, 76.2])
    pins = _pins(schematic)

    signal_start = pins[("U1", "1")]["position"]
    signal_end = pins[("U2", "1")]["position"]
    apply_operations(schematic, [{"op": "add_wire", "arguments": {
        "start": signal_start, "end": signal_end,
    }}], dry_run=False)
    _label(schematic, "CTRL_3V3", signal_start)
    _label(schematic, "CTRL_3V3", signal_end)

    power_pin = pins[("U3", "1")]["position"]
    power_end = [power_pin[0] - 12.7, power_pin[1]]
    apply_operations(schematic, [{"op": "add_wire", "arguments": {
        "start": power_pin, "end": power_end,
    }}], dry_run=False)
    _label(schematic, "+3.3V", power_end)
    _label(schematic, "1V8_CORE", power_pin)

    checks = compile_schematic_net_label_deduplication_plan(schematic)
    result = experimental_deduplicate_schematic_net_labels(str(schematic), dry_run=False)

    assert result["success"] is True
    assert result["topology"]["match"] is True
    assert result["checks"]["net_label_deduplication"]["counts"]["labels_removed"] == 1
    semantics = checks["power_label_semantics"]
    assert semantics["+3.3V"]["semantic"] == "power"
    assert semantics["1V8_CORE"]["semantic"] == "power"
    assert semantics["CTRL_3V3"]["semantic"] == "signal"
    assert [item["text"] for item in read_graph(schematic)["labels"]].count("CTRL_3V3") == 1


def _field_angle(path: Path, reference: str, field_name: str) -> float:
    for symbol in load(path)[1:]:
        if not isinstance(symbol, list) or not symbol or str(symbol[0]) != "symbol":
            continue
        fields = [item for item in symbol if isinstance(item, list) and item and str(item[0]) == "property"]
        if not any(len(item) >= 3 and item[1] == "Reference" and item[2] == reference for item in fields):
            continue
        field = next(item for item in fields if len(item) >= 3 and item[1] == field_name)
        at = next(item for item in field if isinstance(item, list) and item and str(item[0]) == "at")
        return float(at[3]) if len(at) > 3 else 0.0
    raise AssertionError(f"missing {reference}.{field_name}")


@pytest.mark.kicad
def test_generic_text_orientation_contract_keeps_editable_text_horizontal(tmp_path: Path) -> None:
    schematic = tmp_path / "generic-text-orientation.kicad_sch"
    create_schematic_file(schematic, "Generic text orientation contract")
    _add_symbol(schematic, "Device:R", "R1", [50.8, 50.8])
    apply_operations(schematic, [
        {"op": "add_label", "arguments": {"text": "SIGNAL", "position": [63.5, 50.8], "angle": 90}},
        {"op": "set_field_position", "target": {"locator": {"reference": "R1"}},
         "arguments": {"field": "Value", "position": [50.8, 54.61], "angle": 90}},
    ], dry_run=False)

    result = experimental_normalize_schematic_text_orientation(str(schematic), dry_run=False)

    assert result["success"] is True
    assert result["topology"]["match"] is True
    assert result["checks"]["horizontal_text_normalization"]["counts"] == {"fields": 1, "labels": 1}
    assert _field_angle(schematic, "R1", "Value") == 0.0


@pytest.mark.kicad
def test_far_bypass_capacitor_is_rewired_beside_owner_pin_without_net_change(tmp_path: Path) -> None:
    """A cap placed far away with a rail label moves beside the owner pin and gets a real wire."""
    from kicad_auto_mcp.core.cli import generate_netlist
    from kicad_auto_mcp.sch.connectivity import local_connection_findings
    from kicad_auto_mcp.tools.schematic_block_planner import place_block_attached_parts

    schematic = tmp_path / "generic-far-decoupling.kicad_sch"
    create_schematic_file(schematic, "Generic far decoupling contract")
    _add_symbol(schematic, "Connector_Generic:Conn_01x02", "U1", [76.2, 76.2])
    # LDO-like crowding: an existing horizontal input cap already touches the owner pin.
    owner = _pins(schematic)[("U1", "1")]["position"]
    _add_symbol(schematic, "Device:C", "C2", [owner[0] - 3.81, owner[1]], angle=270.0)
    _add_symbol(schematic, "Device:C", "C1", [203.2, 152.4])
    pins = _pins(schematic)
    _label(schematic, "1V8_CORE", owner)
    _label(schematic, "1V8_CORE", pins[("C1", "1")]["position"])
    _add_symbol(schematic, "power:GND", "#PWR01", pins[("C1", "2")]["position"])
    _add_symbol(schematic, "power:GND", "#PWR02", pins[("C2", "2")]["position"], angle=270.0)
    before_netlist = generate_netlist(schematic)["topology_fingerprint"]

    request = [{"part": "C1", "owner_pin": {"reference": "U1", "pin": "1"}, "role": "decoupling"}]
    preview = place_block_attached_parts(str(schematic), request, dry_run=True)
    assert preview["success"] is True, preview.get("message")
    assert preview["plan_id"]
    applied = place_block_attached_parts(str(schematic), plan_id=preview["plan_id"], dry_run=False)

    assert applied["success"] is True, applied.get("message")
    assert applied["checks"]["block_attached_parts"]["verification"]["passed"] is True
    assert generate_netlist(schematic)["topology_fingerprint"] == before_netlist
    pins = _pins(schematic)
    rail, ground = pins[("C1", "1")]["position"], pins[("C1", "2")]["position"]
    assert abs(rail[0] - owner[0]) + abs(rail[1] - owner[1]) <= 25.4
    assert all(round(value / 1.27, 4).is_integer() for value in rail + ground)
    symbols = {item["reference"]: item for item in read_graph(schematic)["symbols"]}
    assert symbols["#PWR01"]["position"] == ground
    assert "1V8_CORE" not in {item["text"] for item in read_graph(schematic)["labels"]
                              if item["position"] == rail}
    contract = local_connection_findings(schematic, [{
        "id": "attached-C1", "connectivity_mode": "direct_local_wires",
        "pins": [{"reference": "C1", "pin": "1"}, {"reference": "U1", "pin": "1"}],
    }])
    assert contract["success"] is True
    with pytest.raises(KicadAutoError) as replay:
        place_block_attached_parts(str(schematic), plan_id=preview["plan_id"], dry_run=False)
    assert replay.value.code == "plan_stale"


@pytest.mark.kicad
def test_repeated_block_rail_labels_are_joined_by_one_wire_without_net_change(tmp_path: Path) -> None:
    """Two same-net labels inside one block become a drawn wire; the far boundary label stays."""
    from kicad_auto_mcp.core.cli import generate_netlist
    from kicad_auto_mcp.sch.connectivity import schematic_wire_groups
    from kicad_auto_mcp.sch.schematic import point_key
    from kicad_auto_mcp.tools.schematic_block_label_join_tools import compile_block_label_join_plan, join_block_local_labels

    schematic = tmp_path / "generic-label-join.kicad_sch"
    create_schematic_file(schematic, "Generic block label join contract")
    _add_symbol(schematic, "Connector_Generic:Conn_01x02", "U1", [76.2, 76.2])
    _add_symbol(schematic, "Device:R", "R1", [55.88, 60.96])
    _add_symbol(schematic, "Device:R", "R2", [177.8, 152.4])        # another block
    pins = _pins(schematic)
    for key in (("U1", "1"), ("R1", "2"), ("R2", "1")):
        _label(schematic, "VRAIL", pins[key]["position"])
    _label(schematic, "PULL", pins[("R1", "1")]["position"])
    before_netlist = generate_netlist(schematic)["topology_fingerprint"]

    request = [{"block_members": ["U1", "R1"], "net": "VRAIL"}]
    decision = compile_block_label_join_plan(schematic, request)["decisions"][0]
    preview = join_block_local_labels(str(schematic), request, dry_run=True)
    assert preview["success"] is True, preview.get("message")
    assert decision["status"] == "joined" and len(decision["removed_labels"]) == 1
    applied = join_block_local_labels(str(schematic), plan_id=preview["plan_id"], dry_run=False)

    assert applied["success"] is True, applied.get("message")
    assert applied["checks"]["block_local_label_join"]["membership_verification"]["passed"] is True
    assert generate_netlist(schematic)["topology_fingerprint"] == before_netlist
    graph, pins = read_graph(schematic), _pins(schematic)
    groups = schematic_wire_groups(graph, list(pins.values()))
    root = groups.find(point_key(pins[("U1", "1")]["position"]))
    assert groups.find(point_key(pins[("R1", "2")]["position"])) == root
    vrail = [item for item in graph["labels"] if item["text"] == "VRAIL"]
    assert len([item for item in vrail if groups.find(point_key(item["position"])) == root]) == 1
    assert len(vrail) == 2                                          # boundary label to R2 kept
    assert all(round(value / 1.27, 4).is_integer() for wire in graph["wires"]
               for value in wire["start"] + wire["end"])


@pytest.mark.kicad
def test_label_join_keeps_the_presentation_group_complete(tmp_path: Path) -> None:
    """A join after the presentation transaction updates the block's native group in-batch."""
    from kicad_auto_mcp.sch.block_geometry import resolve_rigid_block_scope
    from kicad_auto_mcp.sch.blocks import scoped_block_operations
    from kicad_auto_mcp.tools.schematic_block_label_join_tools import join_block_local_labels

    schematic = tmp_path / "grouped-label-join.kicad_sch"
    create_schematic_file(schematic, "Grouped block label join")
    _add_symbol(schematic, "Connector_Generic:Conn_01x02", "U1", [76.2, 76.2])
    _add_symbol(schematic, "Device:R", "R1", [55.88, 60.96])
    pins = _pins(schematic)
    for key in (("U1", "1"), ("R1", "2")):
        _label(schematic, "VRAIL", pins[key]["position"])
    apply_operations(schematic, scoped_block_operations(
        schematic, "block.u1", "U1", ["U1", "R1"], style="group_only")["operations"], dry_run=False)

    preview = join_block_local_labels(str(schematic), [{"block_members": ["U1", "R1"], "net": "VRAIL"}],
                                      dry_run=True)
    assert preview["success"] is True, preview.get("message")
    applied = join_block_local_labels(str(schematic), plan_id=preview["plan_id"], dry_run=False)
    assert applied["success"] is True, applied.get("message")

    graph = read_graph(schematic)
    scope = resolve_rigid_block_scope(schematic, ["U1", "R1"], block_id="block.u1")
    expected = {item["uuid"] for item in scope["movable_symbols"]}.union(
        *[set(scope["selectors"][kind]) for kind in ("wires", "labels", "junctions", "no_connects")])
    (group,) = graph["groups"]
    assert set(group["members"]) == expected
    assert {wire["uuid"] for wire in graph["wires"]} <= set(group["members"])
