from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.sch.reroute import reroute

pytestmark = pytest.mark.slow
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.core.cli import generate_netlist, schematic_format_version
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.library import (symbol_definition, symbol_info,
                                    validate_symbol_footprint_contract)
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.presentation import lint_schematic_presentation
from kicad_auto_mcp.sch.review import (_flow_through_same_net_findings, map_erc_objects,
                                   static_schematic_checks)
from kicad_auto_mcp.core.cli import run_erc
from kicad_auto_mcp.sch.blocks import (scoped_block_operations, validate_block_regions,
                                   constrained_block_plan, layout_operations, unused_pin_plan)
from kicad_auto_mcp.sch.schematic import load
from kicad_auto_mcp.core.sexpr_lite import child as _first, children as _children


def schematic() -> str:
    return '''(kicad_sch
      (version 20231120)
      (generator eeschema)
      (wire (pts (xy 10 10) (xy 20 20)) (stroke (width 0) (type default)) (uuid "fdd9a21c-0892-579b-9754-9b03ef441a36"))
      (label "SIG" (at 10 10 0) (effects (font (size 1.27 1.27))) (uuid "1070a1c4-705f-5c69-afe9-fbfd9fc1b829"))
      (sheet_instances (path "/" (page "1"))))'''


def test_read_and_reroute(tmp_path: Path) -> None:
    path = tmp_path / "smoke.kicad_sch"
    path.write_text(schematic(), encoding="utf-8")
    graph = read_graph(path)
    assert graph["counts"]["wires"] == 1

    scope = {"wires": [{"start": [10, 10], "end": [20, 20]}]}
    preview = reroute(path, scope)
    assert preview["success"] and preview["dry_run"] and preview["changed"]
    assert read_graph(path)["counts"]["wires"] == 1

    applied = reroute(path, scope, dry_run=False)
    assert applied["success"]
    wires = read_graph(path)["wires"]
    assert len(wires) == 2
    assert all(wire["start"][0] == wire["end"][0] or wire["start"][1] == wire["end"][1] for wire in wires)


def test_create_add_embed_annotate_autoplace_delete(tmp_path: Path) -> None:
    path = tmp_path / "authoring.kicad_sch"
    create_schematic_file(path, "Authoring")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R?", "position": [50.8, 50.8], "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    text = path.read_text(encoding="utf-8")
    assert 'lib_symbols' in text and 'Device:R' in text
    root = load(path)
    assert int(_first(root, "version")[1]) == schematic_format_version()
    placed = list(_children(root, "symbol"))[0]
    assert _first(placed, "lib_name") is None
    changes = apply_operations(path, [{"op": "annotate_symbols"}, {"op": "autoplace_fields"}], dry_run=False)
    assert any(item["locator"].get("reference") == "R1" for item in changes["changed_refs"])
    assert read_graph(path)["symbols"][0]["reference"] == "R1"
    apply_operations(path, [{"op": "delete_symbol", "target": {"locator": {"reference": "R1"}}}], dry_run=False)
    assert read_graph(path)["counts"]["symbols"] == 0


def test_symbol_footprint_contract() -> None:
    contract = validate_symbol_footprint_contract("Device:R", "Resistor_SMD:R_0603_1608Metric")
    assert contract["valid"]
    assert contract["symbol_pin_numbers"] == ["1", "2"]


def test_symbol_footprint_contract_blocks_unsupported_symbol_semantics() -> None:
    symbol = {
        "extends": None, "pins": [
            {"number": "1", "unit": 1, "type": "input", "hidden": False},
            {"number": "2", "unit": 2, "type": "power_in", "hidden": True},
        ],
    }
    footprint = {"pads": [{"number": "1"}, {"number": "2"}]}
    with patch("kicad_auto_mcp.sch.library.symbol_info", return_value=symbol), patch(
        "kicad_auto_mcp.sch.library.footprint_info", return_value=footprint,
    ):
        contract = validate_symbol_footprint_contract("Test:Derived", "Test:Package")
    assert not contract["valid"]
    assert {issue["code"] for issue in contract["issues"]} >= {
        "multi_unit_symbol_unsupported",
        "hidden_power_pins_unsupported",
    }


def test_inherited_symbol_is_flattened_and_exports_real_netlist(tmp_path: Path) -> None:
    lib_id = "Amplifier_Buffer:BUF634AxD"
    info = symbol_info(lib_id)
    definition = symbol_definition(lib_id)
    assert info["inheritance_expanded"]
    assert info["inheritance_chain"] == ["BUF634U", "BUF634AxD"]
    assert {pin["number"] for pin in info["pins"]} == {"1", "2", "3", "4", "5", "6", "7", "8"}
    assert not any(isinstance(item, list) and item and str(item[0]) == "extends" for item in definition)

    path = tmp_path / "inherited.kicad_sch"
    create_schematic_file(path, "Inherited")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": lib_id, "reference": "U1", "position": [50.8, 50.8],
        "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "properties": {},
        "unit": 1, "angle": 0,
    }}], dry_run=False)
    assert len(read_graph(path)["symbols"]) == 1
    assert len(generate_netlist(path)["topology"]["components"]) == 1


def test_symbol_footprint_contract_requires_explicit_extra_pad_allowance() -> None:
    symbol = {"extends": None, "pins": [
        {"number": "1", "unit": 1, "type": "passive", "hidden": False},
    ]}
    footprint = {"pads": [{"number": "1"}, {"number": "MP"}, {"number": "MP"}]}
    with patch("kicad_auto_mcp.sch.library.symbol_info", return_value=symbol), patch(
        "kicad_auto_mcp.sch.library.footprint_info", return_value=footprint,
    ):
        blocked = validate_symbol_footprint_contract("Test:S", "Test:F")
        allowed = validate_symbol_footprint_contract("Test:S", "Test:F", ["MP"])
    assert not blocked["valid"]
    assert allowed["valid"]
    assert any(issue["code"] == "duplicate_pad_numbers" for issue in allowed["issues"])


def test_review_static_checks_and_erc_object_mapping(tmp_path: Path) -> None:
    path = tmp_path / "review.kicad_sch"
    create_schematic_file(path, "Review")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }}, {"op": "add_wire", "arguments": {"start": [10, 10], "end": [20, 10]}},
        {"op": "add_label", "arguments": {"text": "FLOAT", "position": [30, 30]}},
        {"op": "add_label", "arguments": {"text": "FLOAT", "position": [30, 30]}}], dry_run=False)
    static = static_schematic_checks(path)
    assert static["counts"] == {"orphan_wire_endpoint": 1, "floating_label": 2,
                                "off_grid_object": 4}

    mapped = map_erc_objects(path, run_erc(path))
    pin_violations = [item for item in mapped["violations"] if item["erc_code"] == "pin_not_connected"]
    assert len(pin_violations) == 2
    assert all(item["object_refs"] and item["object_refs"][0]["kind"] == "pin" for item in pin_violations)


def test_flow_through_same_net_static_check_requires_opposite_passive_pin_pair(
    tmp_path: Path,
) -> None:
    path = tmp_path / "flow-through.kicad_sch"
    path.write_text("snapshot", encoding="utf-8")
    symbol_ref = {"kind": "symbol", "locator": {"reference": "U1"}}
    graph = {"symbols": [{"reference": "U1", "mcp_ref": symbol_ref}]}
    pins = [
        {"reference": "U1", "number": "1", "name": "I/O", "type": "passive",
         "position": [10, 20], "outward_angle": 180,
         "mcp_ref": {"kind": "pin", "locator": {"reference": "U1", "pin_number": "1"}}},
        {"reference": "U1", "number": "2", "name": "I/O", "type": "passive",
         "position": [20, 20], "outward_angle": 0,
         "mcp_ref": {"kind": "pin", "locator": {"reference": "U1", "pin_number": "2"}}},
    ]
    same_net = {"success": True, "topology": {"nets": [{
        "name": "USB_D", "nodes": [{"reference": "U1", "pin": "1"},
                                      {"reference": "U1", "pin": "2"}],
    }]}}
    with patch("kicad_auto_mcp.sch.review.generate_netlist", return_value=same_net):
        findings = _flow_through_same_net_findings(path, graph, pins)
    assert len(findings) == 1
    assert findings[0]["code"] == "flow_through_same_net"
    assert findings[0]["blocking"] is True
    assert findings[0]["pins"] == ["1", "2"]

    pins[1]["position"] = pins[0]["position"]
    with patch("kicad_auto_mcp.sch.review.generate_netlist", return_value=same_net):
        assert _flow_through_same_net_findings(path, graph, pins) == []

    pins[1]["position"] = [20, 20]
    pins.append({**pins[0], "number": "3", "name": "GND",
                 "mcp_ref": {"kind": "pin", "locator": {"reference": "U1", "pin_number": "3"}}})
    with patch("kicad_auto_mcp.sch.review.generate_netlist", return_value=same_net):
        assert _flow_through_same_net_findings(path, graph, pins) == []


def test_static_review_blocks_a_placed_symbol_with_no_footprint(tmp_path: Path) -> None:
    path = tmp_path / "missing-footprint.kicad_sch"
    create_schematic_file(path, "Missing footprint")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    static = static_schematic_checks(path)
    missing = [item for item in static["findings"] if item["code"] == "missing_footprint"]
    assert len(missing) == 1
    assert missing[0]["blocking"] is True
    assert missing[0]["reference"] == "R1"


def test_presentation_lint_reports_advisory_and_hard_geometry_findings(tmp_path: Path) -> None:
    diagonal = tmp_path / "diagonal.kicad_sch"
    diagonal.write_text(schematic(), encoding="utf-8")
    advisory = lint_schematic_presentation(diagonal)
    assert advisory["counts"] == {"diagonal_wire": 1}
    assert advisory["presentation_hard_constraints_ok"]

    overlap = tmp_path / "overlap.kicad_sch"
    create_schematic_file(overlap, "Overlap")
    apply_operations(overlap, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": [50.8, 50.8], "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }} for reference in ("R1", "R2")], dry_run=False)
    hard = lint_schematic_presentation(overlap)
    # Stacked symbols are reported from their library graphics, but only as advisories.
    assert {"symbol_body_overlap", "text_overlap"} <= set(hard["counts"])
    assert not any(item["blocking"] for item in hard["findings"])
    assert hard["presentation_hard_constraints_ok"]

    framed = tmp_path / "frame_wire.kicad_sch"
    framed.write_text('''(kicad_sch
      (version 20231120) (generator eeschema)
      (wire (pts (xy 5.08 12.7) (xy 25.4 12.7)) (stroke (width 0) (type default)) (uuid "aea601b7-03c5-5201-974f-58b770b87a7f"))
      (rectangle (start 10.16 7.62) (end 20.32 17.78)
        (stroke (width 0) (type default)) (fill (type none)) (uuid "f7bd00fd-f879-5e27-8eb3-87bd8b58f092"))
      (sheet_instances (path "/" (page "1"))))''', encoding="utf-8")
    frame_lint = lint_schematic_presentation(framed)
    assert frame_lint["counts"] == {}


def test_block_graphics_layout_and_kicad_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "blocks.kicad_sch"
    create_schematic_file(path, "Blocks")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": position, "value": "5.1k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 90,
    }} for reference, position in [("R1", [50.8, 50.8]), ("R2", [76.2, 63.5])]], dry_run=False)

    apply_operations(path, layout_operations(path, ["R1", "R2"], "top_to_bottom", [50.8, 50.8], 12.7), dry_run=False)
    apply_operations(path, scoped_block_operations(path, "block.cc", "USB-C CC", ["R1", "R2"])["operations"],
                     dry_run=False)
    graph = read_graph(path)
    assert [item["position"] for item in graph["symbols"]] == [[50.8, 50.8], [50.8, 63.5]]
    assert graph["counts"]["rectangles"] == 1
    assert graph["counts"]["texts"] == 1
    assert graph["texts"][0]["text"] == "USB-C CC"
    assert '(group "block.cc"' in path.read_text(encoding="utf-8")
    assert generate_netlist(path)["success"]


def test_unused_pin_plan_requires_connected_required_pin(tmp_path: Path) -> None:
    path = tmp_path / "unused.kicad_sch"
    create_schematic_file(path, "Unused")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8], "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    try:
        unused_pin_plan(path, [{"reference": "R1", "pin": "1"}], ["R1"])
    except ValueError as exc:
        assert "required_pin_not_connected" in str(exc)
    else:
        raise AssertionError("unconnected required pin was accepted")


def test_unused_pin_plan_rejects_nc_as_required_pin_connection_evidence(
    tmp_path: Path,
) -> None:
    path = tmp_path / "required_nc.kicad_sch"
    create_schematic_file(path, "Required pin NC")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8], "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    pin = next(item for item in list_pin_locations(path, "R1") if item["number"] == "1")
    apply_operations(path, [{"op": "add_no_connect", "arguments": {
        "position": pin["position"],
    }}], dry_run=False)

    try:
        unused_pin_plan(path, [{"reference": "R1", "pin": "1"}], ["R1"])
    except ValueError as exc:
        assert "required_pin_has_no_connect" in str(exc)
    else:
        raise AssertionError("NC marker was accepted as positive required-pin evidence")


def test_unused_pin_plan_reports_stacked_hidden_pin_connection_mode(tmp_path: Path) -> None:
    graph = {
        "wires": [],
        "labels": [{"position": [10.16, 10.16]}],
        "no_connects": [],
        "symbols": [{"reference": "U1", "lib_id": "MCU:Stacked"}],
    }
    pins = [
        {"reference": "U1", "number": "1", "name": "VDD", "position": [10.16, 10.16],
         "hidden": True, "type": "power_in"},
        {"reference": "U1", "number": "2", "name": "VDD2", "position": [10.16, 10.16],
         "hidden": True, "type": "power_in"},
    ]
    with (
        patch("kicad_auto_mcp.sch.blocks.read_sheet_graph", return_value=graph),
        patch("kicad_auto_mcp.sch.blocks.list_sheet_pin_locations", return_value=pins),
    ):
        plan = unused_pin_plan(
            tmp_path / "stacked.kicad_sch",
            [{"reference": "U1", "pin": "1"}],
            ["U1"],
        )

    proof = plan["required_pins_connection_proof"][0]
    assert proof["connected"] is True
    assert proof["connection_mode"] == "stacked_label_terminal"
    assert proof["stacked_pin_count"] == 2
    assert proof["hidden"] is True


def test_unused_pin_plan_accepts_directly_attached_power_symbol(tmp_path: Path) -> None:
    graph = {
        "wires": [],
        "labels": [],
        "no_connects": [],
        "symbols": [{"reference": "J1", "lib_id": "Connector:USB_C_Receptacle_USB2.0_16P"},
                    {"reference": "#PWR01", "lib_id": "power:GND"}],
    }
    pins = [
        {"reference": "J1", "number": "A1", "name": "GND", "position": [10.16, 10.16],
         "hidden": False, "type": "passive"},
        {"reference": "#PWR01", "number": "1", "name": "GND", "position": [10.16, 10.16],
         "hidden": False, "type": "power_in"},
    ]
    with (
        patch("kicad_auto_mcp.sch.blocks.read_sheet_graph", return_value=graph),
        patch("kicad_auto_mcp.sch.blocks.list_sheet_pin_locations", return_value=pins),
    ):
        plan = unused_pin_plan(
            tmp_path / "power.kicad_sch", [{"reference": "J1", "pin": "A1"}], ["J1"],
        )

    proof = plan["required_pins_connection_proof"][0]
    assert proof["connected"] is True
    assert proof["evidence"] == ["power_symbol_direct_attachment"]
    assert plan["operations"] == []


def test_bulk_no_connect_excludes_passive_components(tmp_path: Path) -> None:
    path = tmp_path / "unused_erc.kicad_sch"
    create_schematic_file(path, "Unused ERC")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8], "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    plan = unused_pin_plan(path, [], ["R1"])
    assert plan["operations"] == []
    assert len(plan["component_class_exclusions"]) == 2
    assert {item["reason"] for item in plan["skipped"]} == {"component_class_excluded"}


def test_block_frame_allows_overlap_and_region_layout_preserves_positions(tmp_path: Path) -> None:
    path = tmp_path / "packed.kicad_sch"
    create_schematic_file(path, "Packed")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": position, "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }} for reference, position in [("R1", [50.8, 50.8]), ("R2", [55.88, 50.8]),
                                   ("R3", [76.2, 50.8])]], dry_run=False)
    apply_operations(path, scoped_block_operations(path, "block.a", "A", ["R1", "R2"])["operations"], dry_run=False)
    apply_operations(path, scoped_block_operations(path, "block.b", "B", ["R3"])["operations"], dry_run=False)
    assert read_graph(path)["counts"]["rectangles"] == 2

    clean = tmp_path / "regions.kicad_sch"
    create_schematic_file(clean, "Regions")
    apply_operations(clean, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": position, "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }} for reference, position in [("R1", [50.8, 50.8]), ("R2", [55.88, 50.8]),
                                   ("R3", [76.2, 50.8])]], dry_run=False)
    placements = validate_block_regions(clean, [
        {"block_id": "a", "members": ["R1", "R2"]}, {"block_id": "b", "members": ["R3"]},
    ])
    assert [item["block_id"] for item in placements] == ["a", "b"]
    with pytest.raises(ValueError, match="only one packed block"):
        validate_block_regions(clean, [{"block_id": "a", "members": ["R1"]},
                                       {"block_id": "b", "members": ["R1"]}])

    r1_pin = next(pin for pin in list_pin_locations(clean)
                  if pin["reference"] == "R1" and pin["number"] == "1")
    apply_operations(clean, [{"op": "add_label", "arguments": {
        "text": "ATTACHED", "position": r1_pin["position"],
    }}], dry_run=False)
    assert validate_block_regions(clean, [{"block_id": "a", "members": ["R1", "R2"]}])


def test_constrained_block_plan_places_dependents_and_routes_multi_terminal_net(tmp_path: Path) -> None:
    path = tmp_path / "constrained.kicad_sch"
    create_schematic_file(path, "Constrained")
    symbols = [
        ("R1", [76.2, 76.2], 90),
        ("R2", [50.8, 50.8], 0),
        ("R3", [63.5, 50.8], 0),
    ]
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": ref, "position": pos, "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": angle,
    }} for ref, pos, angle in symbols], dry_run=False)
    plan = constrained_block_plan(
        path,
        {"reference": "R1", "pin": "1"},
        [
            {"reference": "R2", "terminal_pin": "2", "side": "left", "order": 0},
            {"reference": "R3", "terminal_pin": "2", "side": "below", "order": 0},
        ],
        [{"net": "EN", "terminals": [
            {"reference": "R1", "pin": "1"},
            {"reference": "R2", "pin": "2"},
            {"reference": "R3", "pin": "2"},
        ]}],
        replace_local_labels=False,
    )
    assert len([op for op in plan["operations"] if op["op"] == "transform_symbol"]) == 2
    wires = [op["arguments"] for op in plan["operations"] if op["op"] == "add_wire"]
    assert wires
    assert all(wire["start"][0] == wire["end"][0] or wire["start"][1] == wire["end"][1] for wire in wires)
    assert plan["routes"][0]["net"] == "EN"
