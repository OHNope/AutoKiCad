"""Stage-4 placement: sheet-edge clearance, local-capacitor re-homing, incremental block members."""

from __future__ import annotations

import pytest
from pathlib import Path

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.library import symbol_info
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.sch.connectivity import net_partition as _net_partition
from kicad_auto_mcp.tools.schematic_block_planner import compile_block_attached_plan, place_block_attached_parts
from kicad_auto_mcp.sch.schematic_placement import (FRAME_MARGIN, MIN_FRAME_GAP,
                                                PIN_ATTACHMENT_CLEARANCE, SHEET_BOUNDS,
                                                preflight_initial_symbol_layout,
                                                symbol_half_extents)

_FRAME_LEFT = SHEET_BOUNDS[0]


def _symbol(lib_id: str, reference: str, position: list[float], value: str, angle: float = 0) -> dict:
    return {"op": "add_symbol", "arguments": {
        "lib_id": lib_id, "reference": reference, "position": position, "value": value,
        "footprint": "", "properties": {}, "unit": 1, "angle": angle}}


def _pin(path: Path, reference: str, number: str) -> dict:
    return next(pin for pin in list_pin_locations(path, reference) if pin["number"] == number)


@pytest.mark.kicad
def test_initial_layout_keeps_pin_tips_clear_of_the_sheet_frame() -> None:
    info = symbol_info("Connector_Generic:Conn_01x04")
    half_width, half_height = symbol_half_extents(info)
    item = {"reference": "J1", "half_width": half_width, "half_height": half_height,
            "pins": info["pins"], "placement_intent": {
                "block_id": "block.j1", "row": 0, "order": 0, "member_order": 0}}

    layout = preflight_initial_symbol_layout([item])["layout"]

    x, y = layout["placements"][0]["position"]
    tip_x = x + min(float(pin["x"]) for pin in info["pins"])
    assert tip_x - _FRAME_LEFT >= PIN_ATTACHMENT_CLEARANCE - 1e-6


@pytest.mark.kicad
def test_facing_blocks_in_one_row_leave_room_for_both_frames() -> None:
    """rec10: Stage 4 spaced blocks by body boxes only, so Stage 6 frames around two blocks whose
    pins face each other overlapped.  Each side's attachments reach PIN_ATTACHMENT_CLEARANCE past
    its pin tips, its frame adds FRAME_MARGIN, and frames keep MIN_FRAME_GAP apart."""
    info = symbol_info("Connector_Generic:Conn_01x04")
    items = []
    for order, (reference, angle) in enumerate((("J1", 180), ("J2", 0))):
        half_width, half_height = symbol_half_extents(info, angle)
        items.append({"reference": reference, "half_width": half_width, "half_height": half_height,
                      "pins": info["pins"], "angle": angle, "placement_intent": {
                          "block_id": f"block.{reference.lower()}", "row": 0, "order": order,
                          "member_order": 0}})

    placements = {item["reference"]: item["position"]
                  for item in preflight_initial_symbol_layout(items)["layout"]["placements"]}

    j1_tip = placements["J1"][0] - min(float(pin["x"]) for pin in info["pins"])
    j2_tip = placements["J2"][0] + min(float(pin["x"]) for pin in info["pins"])
    needed = 2 * (PIN_ATTACHMENT_CLEARANCE + FRAME_MARGIN) + MIN_FRAME_GAP
    assert j2_tip - j1_tip >= needed - 1e-6, (j1_tip, j2_tip)


def _edge_connector_board(path: Path) -> None:
    """J1's pins face the frame 6.35 mm away; C1 shares +5V with J1.1 through power symbols."""
    create_schematic_file(path, "edge")
    apply_operations(path, [
        _symbol("Connector_Generic:Conn_01x04", "J1", [24.13, 60.96], "Conn"),
        _symbol("Device:C", "C1", [63.5, 76.2], "10uF"),
        _symbol("Device:R", "R1", [101.6, 76.2], "10k"),
    ], dry_run=False)
    power = [("power:+5V", _pin(path, "J1", "1")), ("power:+5V", _pin(path, "C1", "1")),
             ("power:GND", _pin(path, "C1", "2")), ("power:+5V", _pin(path, "R1", "1")),
             ("power:GND", _pin(path, "R1", "2"))]
    apply_operations(path, [
        _symbol(lib_id, f"#PWR{index:03d}", pin["position"], lib_id.split(":")[1])
        for index, (lib_id, pin) in enumerate(power, start=1)
    ], dry_run=False)


@pytest.mark.kicad
def test_local_capacitor_stays_inside_the_sheet_frame(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _edge_connector_board(path)

    plan = compile_block_attached_plan(path, [
        {"part": "C1", "owner_pin": {"reference": "J1", "pin": "1"}, "role": "decoupling"}])

    decision = plan["decisions"][0]
    xs = [decision["position"][0], decision["near_terminal"][0],
          decision["far_attachment"]["position"][0] - 1.27,
          *(point[0] for segment in decision["wire_segments"] for point in segment)]
    assert min(xs) >= _FRAME_LEFT, decision


@pytest.mark.kicad
def test_a_capacitor_the_tool_wired_can_be_rehomed_to_another_owner(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _edge_connector_board(path)
    request = {"part": "C1", "owner_pin": {"reference": "J1", "pin": "1"}, "role": "decoupling"}
    first = place_block_attached_parts(
        str(path), [request], expected_snapshot_ref=file_sha256(path), dry_run=False)
    assert first["success"], first.get("message")
    before = _net_partition(read_graph(path), list_pin_locations(path))

    moved = place_block_attached_parts(
        str(path), [{**request, "owner_pin": {"reference": "R1", "pin": "1"}}],
        expected_snapshot_ref=file_sha256(path), dry_run=False, response_profile="full")

    assert moved["success"], moved.get("message")
    decision = moved["outcome"]["detail"]["checks"]["block_attached_parts"]["decisions"][0]
    assert decision["status"] == "planned" and decision["rehomed_from"] == {
        "reference": "J1", "pin": "1"}
    after = _net_partition(read_graph(path), list_pin_locations(path))
    assert after["signature"] == before["signature"]
    r1, c1 = _pin(path, "R1", "1")["position"], _pin(path, "C1", "1")["position"]
    assert abs(r1[0] - c1[0]) + abs(r1[1] - c1[1]) <= 20.32


@pytest.mark.kicad
def test_a_hand_wired_capacitor_is_still_refused(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _edge_connector_board(path)
    owner, rail = _pin(path, "R1", "1")["position"], _pin(path, "C1", "1")["position"]
    apply_operations(path, [{"op": "add_wire", "arguments": {
        "start": rail, "end": [rail[0], owner[1] - 5.08]}}], dry_run=False)
    # Not drawn by the tool: the wire does not even reach R1, it only dangles off C1.1.
    result = place_block_attached_parts(str(path), [
        {"part": "C1", "owner_pin": {"reference": "J1", "pin": "1"}, "role": "decoupling"}])
    assert result["success"]  # a bare stub on the rail pin is stripped like a label attachment

    apply_operations(path, [{"op": "add_wire", "arguments": {"start": rail, "end": owner}}]
                     if rail[1] == owner[1] else [
        {"op": "add_wire", "arguments": {"start": rail, "end": [rail[0], owner[1]]}},
        {"op": "add_wire", "arguments": {"start": [rail[0], owner[1]], "end": owner}}],
        dry_run=False)
    with pytest.raises(KicadAutoError) as refused:
        place_block_attached_parts(str(path), [
            {"part": "C1", "owner_pin": {"reference": "J1", "pin": "1"}, "role": "decoupling"}])
    assert refused.value.code == "near_pin_shared"


def test_an_incremental_member_lands_beside_its_existing_block() -> None:
    region = [203.2, 101.6, 264.16, 152.4]
    snapshot = {"paper": "A3", "snapshot_ref": "sha256:" + "0" * 64,
                "block_regions": [{"block_id": "block.u1", "row": 0, "order": 0, "bbox": region}],
                "obstacles": [{"kind": "functional_block_region", "block_id": "block.u1",
                               "bbox": region, "locked": True}]}
    item = {"reference": "TP4", "half_width": 5.08, "half_height": 5.08, "placement_intent": {
        "block_id": "block.u1", "row": 0, "order": 0, "member_order": 8}}

    report = preflight_initial_symbol_layout([item], existing_obstacles=snapshot)

    assert report["success"], report
    x, y = report["layout"]["placements"][0]["position"]
    gap_x = max(region[0] - (x + 5.08), (x - 5.08) - region[2], 0.0)
    gap_y = max(region[1] - (y + 5.08), (y - 5.08) - region[3], 0.0)
    assert max(gap_x, gap_y) <= 12.7 + 1e-6, (x, y)


@pytest.mark.kicad
def test_rehoming_returns_a_tapped_rail_symbol_to_the_previous_owner_pin(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _edge_connector_board(path)
    request = {"part": "C1", "owner_pin": {"reference": "J1", "pin": "1"}, "role": "decoupling"}
    assert place_block_attached_parts(
        str(path), [request], expected_snapshot_ref=file_sha256(path), dry_run=False)["success"]
    # Model the tap pose: J1.1's +5V sits on the capacitor end of the tool's wire, not the pin.
    rail = _pin(path, "C1", "1")["position"]
    apply_operations(path, [{"op": "delete_symbol", "target": {"locator": {"reference": "#PWR001"}}},
                            _symbol("power:+5V", "#PWR001", rail, "+5V")], dry_run=False)

    moved = place_block_attached_parts(
        str(path), [{**request, "owner_pin": {"reference": "R1", "pin": "1"}}],
        expected_snapshot_ref=file_sha256(path), dry_run=False, response_profile="full")

    assert moved["success"], moved.get("message")
    decision = moved["outcome"]["detail"]["checks"]["block_attached_parts"]["decisions"][0]
    assert [item["reference"] for item in decision["restored_previous_owner_power_symbols"]] == [
        "#PWR001"]
    tip = _pin(path, "J1", "1")["position"]
    assert _pin(path, "#PWR001", "1")["position"] == tip
