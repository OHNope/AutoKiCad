from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file

pytestmark = pytest.mark.slow
from kicad_auto_mcp.sch.block_geometry import resolve_rigid_block_scope
from kicad_auto_mcp.sch.blocks import scoped_block_operations, wired_block_region_layout_plan
from kicad_auto_mcp.core.cli import generate_netlist
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.presentation_tools import _block_presentation_preflight, resolve_schematic_block_scope


def _make_resistors(path: Path, placements: list[tuple[str, list[float]]]) -> None:
    create_schematic_file(path, "Presentation")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": position, "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }} for reference, position in placements], dry_run=False)


def _pin(path: Path, reference: str, number: str) -> list[float]:
    return next(item["position"] for item in list_pin_locations(path)
                if item["reference"] == reference and item["number"] == number)


def test_rigid_scope_moves_wired_geometry_and_preserves_topology(tmp_path: Path) -> None:
    path = tmp_path / "rigid.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [63.5, 50.8])])
    start, end = _pin(path, "R1", "2"), _pin(path, "R2", "1")
    boundary = _pin(path, "R1", "1")
    ground_pin = _pin(path, "R2", "2")
    apply_operations(path, [
        {"op": "add_wire", "arguments": {"start": start, "end": end}},
        {"op": "add_symbol", "arguments": {
            "lib_id": "power:GND", "reference": "#PWR01", "position": ground_pin,
            "value": "GND", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
        }},
        {"op": "add_label", "arguments": {"text": "BLOCK_IN", "position": boundary}},
        {"op": "add_junction", "arguments": {"position": start}},
        {"op": "add_no_connect", "arguments": {"position": boundary}},
    ], dry_run=False)
    before_topology = generate_netlist(path)["topology_fingerprint"]
    before = read_graph(path)
    scope = resolve_rigid_block_scope(path, ["R1", "R2"], block_id="analog")
    # A power symbol attached directly to a member pin moves with the block.
    assert "#PWR01" in scope["movable_references"]
    apply_operations(path, [{"op": "translate_schematic_objects", "arguments": {
        "selectors": scope["selectors"], "delta": [25.4, 12.7], "block_id": "analog",
    }}], dry_run=False)
    after = read_graph(path)
    assert after["symbols"][0]["position"] == pytest.approx([
        before["symbols"][0]["position"][0] + 25.4, before["symbols"][0]["position"][1] + 12.7,
    ])
    assert after["wires"][0]["start"] == pytest.approx([
        before["wires"][0]["start"][0] + 25.4, before["wires"][0]["start"][1] + 12.7,
    ])
    assert after["labels"][0]["position"] == pytest.approx([boundary[0] + 25.4, boundary[1] + 12.7])
    assert after["junctions"][0]["position"] == pytest.approx([start[0] + 25.4, start[1] + 12.7])
    assert after["no_connects"][0]["position"] == pytest.approx([boundary[0] + 25.4, boundary[1] + 12.7])
    power = next(item for item in after["symbols"] if item["reference"] == "#PWR01")
    assert power["position"] == pytest.approx([ground_pin[0] + 25.4, ground_pin[1] + 12.7])
    assert generate_netlist(path)["topology_fingerprint"] == before_topology


def test_rigid_scope_records_direct_wire_as_an_unowned_boundary(tmp_path: Path) -> None:
    path = tmp_path / "boundary.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [63.5, 50.8])])
    apply_operations(path, [{"op": "add_wire", "arguments": {
        "start": _pin(path, "R1", "2"), "end": _pin(path, "R2", "1"),
    }}], dry_run=False)
    scope = resolve_rigid_block_scope(path, ["R1"], block_id="left")
    assert scope["selectors"]["wires"] == []
    assert scope["conflicts"][0]["code"] == "direct_cross_block_wire"
    assert scope["boundary_ports"][0]["reference"] == "R1"


def test_rigid_scope_reports_local_labels_that_continue_outside_as_boundary(
        tmp_path: Path) -> None:
    path = tmp_path / "local-boundary.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [63.5, 50.8]), ("R3", [101.6, 50.8])])
    apply_operations(path, [
        {"op": "add_wire", "arguments": {"start": _pin(path, "R1", "2"), "end": _pin(path, "R2", "1")}},
        {"op": "add_label", "arguments": {"text": "NET_A", "position": _pin(path, "R1", "2")}},
        {"op": "add_label", "arguments": {"text": "NET_A", "position": _pin(path, "R3", "1")}},
        {"op": "add_label", "arguments": {"text": "LOCAL_ONLY", "position": _pin(path, "R1", "1")}},
    ], dry_run=False)
    scope = resolve_rigid_block_scope(path, ["R1", "R2"], block_id="pair")
    # NET_A leaves the block through R3's label; only the pins on its own wire carry it.
    assert [(port["reference"], port["pin"], port["net_names"]) for port in scope["boundary_ports"]] == [
        ("R1", "2", ["NET_A"]), ("R2", "1", ["NET_A"])]
    assert [net["name"] for net in scope["boundary_nets"]] == ["NET_A"]


def test_scoped_block_group_contains_complete_rigid_geometry(tmp_path: Path) -> None:
    path = tmp_path / "scoped-group.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [63.5, 50.8])])
    apply_operations(path, [
        {"op": "add_wire", "arguments": {
            "start": _pin(path, "R1", "2"), "end": _pin(path, "R2", "1"),
        }},
        {"op": "add_label", "arguments": {"text": "LOCAL", "position": _pin(path, "R1", "2")}},
        {"op": "add_junction", "arguments": {"position": _pin(path, "R1", "2")}},
        {"op": "add_no_connect", "arguments": {"position": _pin(path, "R1", "1")}},
        {"op": "add_text", "arguments": {"text": "scope note", "position": [55.88, 45.72]}},
    ], dry_run=False)
    compiled = scoped_block_operations(
        path, "block.scope", "Scope", ["R1", "R2"], style="group_only",
    )
    scope = compiled["scope"]

    assert scope["counts"]["symbols"] == 2
    assert scope["counts"]["wires"] == 1
    assert scope["counts"]["labels"] == 1
    assert scope["counts"]["junctions"] == 1
    assert scope["counts"]["no_connects"] == 1
    assert scope["counts"]["texts"] == 1
    expected_members = (scope["counts"]["symbols"] + scope["counts"]["wires"] +
                        scope["counts"]["labels"] + scope["counts"]["junctions"] + scope["counts"]["no_connects"] +
                        scope["counts"]["texts"])
    assert len(compiled["group_member_uuids"]) == expected_members
    apply_operations(path, compiled["operations"], dry_run=False)
    assert '(group "block.scope"' in path.read_text(encoding="utf-8")


def test_global_label_is_boundary_without_absorbing_remote_block(tmp_path: Path) -> None:
    path = tmp_path / "global-boundary.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [101.6, 50.8])])
    apply_operations(path, [
        {"op": "add_label", "arguments": {"text": "USB_D+", "position": _pin(path, "R1", "2"), "label_type": "global_label"}},
        {"op": "add_label", "arguments": {"text": "USB_D+", "position": _pin(path, "R2", "1"), "label_type": "global_label"}},
    ], dry_run=False)
    left = resolve_rigid_block_scope(path, ["R1"], block_id="usb")
    right = resolve_rigid_block_scope(path, ["R2"], block_id="mcu")
    assert left["movable_references"] == ["R1"]
    assert right["movable_references"] == ["R2"]
    assert left["boundary_nets"][0]["name"] == "USB_D+"
    assert left["owned_labels"][0]["uuid"] != right["owned_labels"][0]["uuid"]

    # The public tool returns the same closure plus a move-safety verdict.
    public = resolve_schematic_block_scope(str(path), "block.usb", ["R1"])
    assert public["success"] is True
    assert public["move_safe"] is True
    assert public["scope"]["owned_labels"]
    assert public["scope"]["boundary_nets"][0]["name"] == "USB_D+"


def test_scope_group_is_idempotent_and_frame_covers_label_and_nc(tmp_path: Path) -> None:
    path = tmp_path / "idempotent-frame.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [63.5, 50.8])])
    start, end = _pin(path, "R1", "2"), _pin(path, "R2", "1")
    apply_operations(path, [
        {"op": "add_wire", "arguments": {"start": start, "end": end}},
        {"op": "add_label", "arguments": {"text": "LONG_LABEL", "position": end}},
        {"op": "add_no_connect", "arguments": {"position": _pin(path, "R1", "1")}},
    ], dry_run=False)
    first = scoped_block_operations(path, "block.frame", "Frame", ["R1", "R2"], style="frame")
    apply_operations(path, first["operations"], dry_run=False)
    second = scoped_block_operations(path, "block.frame", "Frame", ["R1", "R2"], style="frame")
    assert second["operations"] == [] and second["idempotent"] is True
    frame = read_graph(path)["rectangles"][0]
    graph = read_graph(path)
    for point in [graph["labels"][0]["position"], graph["no_connects"][0]["position"]]:
        assert frame["start"][0] <= point[0] <= frame["end"][0]
        assert frame["start"][1] <= point[1] <= frame["end"][1]


def test_frame_preflight_treats_label_only_local_net_as_advisory(tmp_path: Path) -> None:
    path = tmp_path / "frame-preflight.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [76.2, 50.8])])
    apply_operations(path, [
        {"op": "add_label", "arguments": {"text": "USB_D+", "position": _pin(path, "R1", "2")}},
        {"op": "add_label", "arguments": {"text": "USB_D+", "position": _pin(path, "R2", "1")}},
    ], dry_run=False)
    framed = scoped_block_operations(path, "usb", "USB", ["R1", "R2"], style="frame")
    grouped = scoped_block_operations(path, "usb", "USB", ["R1", "R2"], style="group_only")

    frame_preflight = _block_presentation_preflight(path, framed["operations"], "frame")
    group_preflight = _block_presentation_preflight(path, grouped["operations"], "group_only")

    # Same-name labels inside a frame are a wiring suggestion, not a blocker: the label join
    # tool decides whether to draw the connection.
    assert frame_preflight["passed"]
    assert frame_preflight["introduced_blockers"] == []
    assert group_preflight["passed"]


def test_wired_reflow_wraps_rows_when_no_block_declares_one(tmp_path: Path) -> None:
    path = tmp_path / "reflow-wrap.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [76.2, 50.8]), ("R3", [101.6, 50.8])])
    blocks = [{"block_id": f"block.r{index}", "members": [f"R{index}"]} for index in (1, 2, 3)]
    bounds = [25.4, 25.4, 60.96, 152.4]       # room for two narrow blocks per row

    plan = wired_block_region_layout_plan(path, blocks, origin=[25.4, 25.4], sheet_bounds=bounds)

    assert plan["row_mode"] == "auto_wrap"
    assert [item["row"] for item in plan["placements"]] == [0, 0, 1]
    explicit = wired_block_region_layout_plan(
        path, [{**block, "row": 0, "order": index} for index, block in enumerate(blocks)],
        origin=[25.4, 25.4],
    )
    assert explicit["row_mode"] == "explicit"
    assert {item["row"] for item in explicit["placements"]} == {0}
    with pytest.raises(ValueError, match="exceeds sheet_bounds"):
        wired_block_region_layout_plan(
            path, [{**block, "row": 0} for block in blocks], origin=[25.4, 25.4], sheet_bounds=bounds)


def test_reflow_block_items_publish_a_closed_schema() -> None:
    import asyncio

    from kicad_auto_mcp.server import mcp

    tool = next(item for item in asyncio.run(mcp.list_tools()) if item.name == "reflow_schematic_blocks")
    block = tool.inputSchema["$defs"]["ReflowBlock"]
    assert block["additionalProperties"] is False
    assert set(block["required"]) == {"block_id", "members"}
    assert {"row", "order", "title", "padding", "block_level", "parent_block_id"} <= set(block["properties"])


def test_wired_reflow_packs_explicit_rigid_blocks_without_topology_change(tmp_path: Path) -> None:
    path = tmp_path / "reflow.kicad_sch"
    _make_resistors(path, [("R1", [50.8, 50.8]), ("R2", [63.5, 50.8]),
                           ("R3", [101.6, 25.4])])
    apply_operations(path, [{"op": "add_wire", "arguments": {
        "start": _pin(path, "R1", "2"), "end": _pin(path, "R2", "1"),
    }}], dry_run=False)
    plan = wired_block_region_layout_plan(
        path, [{"block_id": "pair", "members": ["R1", "R2"], "row": 0, "order": 0},
               {"block_id": "single", "members": ["R3"], "row": 1, "order": 0}],
        origin=[25.4, 25.4],
    )
    placement = plan["placements"][0]
    assert placement["delta"] != [0.0, 0.0]
    before_topology = generate_netlist(path)["topology_fingerprint"]
    apply_operations(path, plan["operations"], dry_run=False)
    assert generate_netlist(path)["topology_fingerprint"] == before_topology
