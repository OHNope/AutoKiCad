"""Assembly attributes (DNP / BOM / position files) and documentation cleanup ops.

``set_schematic_symbol_attributes`` and ``set_footprint_attributes`` keep a part's assembly flags
in step across schematic and board; ``remove_footprint`` and ``remove_board_graphics`` clear
imported documentation (dimension holders, drill charts) without touching fabrication layers.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.pcb.pcb_contracts import (RemoveBoardGraphicsArguments,
                                          SetFootprintAttributesArguments)
from kicad_auto_mcp.sch.schematic import load


def _symbol_flags(root: list[object], reference: str) -> dict[str, str]:
    for symbol in root[1:]:
        if not isinstance(symbol, list) or not symbol or str(symbol[0]) != "symbol":
            continue
        if any(isinstance(item, list) and len(item) >= 3 and str(item[0]) == "property"
               and item[1] == "Reference" and item[2] == reference for item in symbol):
            return {str(item[0]): str(item[1]) for item in symbol
                    if isinstance(item, list) and len(item) == 2}
    raise AssertionError(f"missing {reference}")


@pytest.mark.kicad
def test_symbol_attributes_set_dnp_and_bom_in_place(tmp_path: Path) -> None:
    schematic = tmp_path / "dnp.kicad_sch"
    create_schematic_file(schematic, "DNP")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:C", "reference": "C1", "position": [50.8, 50.8],
        "value": "100n", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    assert _symbol_flags(load(schematic), "C1")["dnp"] == "no"

    apply_operations(schematic, [{"op": "set_symbol_attributes", "target": {
        "locator": {"reference": "C1"}}, "arguments": {"attributes": {"dnp": True, "in_bom": False}}}],
        dry_run=False)
    flags = _symbol_flags(load(schematic), "C1")
    assert flags["dnp"] == "yes" and flags["in_bom"] == "no" and flags["on_board"] == "yes"

    with pytest.raises(ValueError, match="unsupported symbol attribute"):
        apply_operations(schematic, [{"op": "set_symbol_attributes", "target": {
            "locator": {"reference": "C1"}}, "arguments": {"attributes": {"on_board": False}}}],
            dry_run=False)


@pytest.mark.kicad
def test_mounting_hole_inherits_library_flags_with_explicit_override(tmp_path: Path) -> None:
    schematic = tmp_path / "holes.kicad_sch"
    create_schematic_file(schematic)
    footprint = "MountingHole:MountingHole_3.2mm_M3"
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Mechanical:MountingHole", "reference": ref, "position": [x, 50.8],
        "footprint": footprint, **override}}
        for ref, x, override in [("H1", 50.8, {}), ("H2", 76.2, {"in_bom": True})]], dry_run=False)
    root = load(schematic)
    assert (_symbol_flags(root, "H1")["in_bom"], _symbol_flags(root, "H1")["in_pos_files"]) == ("no", "no")
    assert (_symbol_flags(root, "H2")["in_bom"], _symbol_flags(root, "H2")["in_pos_files"]) == ("yes", "no")


BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (44 "Edge.Cuts" user)
          (49 "F.Fab" user) (50 "User.1" user) (51 "User.2" user))
  (net 0 "")
  (footprint "Test:C" (layer "F.Cu") (uuid "0e1bd0d6-1b16-5d43-a6db-4b932fac80c3") (at 5 5)
    (property "Reference" "C1" (at 0 -1 0) (layer "F.SilkS") (uuid "3f3df8a5-927e-5e1a-bb1c-7007c0dbdaac"))
    (attr smd)
    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (uuid "5ca005d6-bc83-52f3-b4ba-a9f2ffc1eb41")))
  (footprint "Test:Bare" (layer "F.Cu") (uuid "9f526375-b839-5428-b7c4-c28cdbf5ee99") (at 8 5)
    (property "Reference" "C2" (at 0 -1 0) (layer "F.SilkS") (uuid "ae157ca5-885b-54eb-8e90-ba624f98bcba")))
  (footprint "Imported:DIM" (layer "F.Cu") (uuid "8c57a1b5-fbec-5fd0-8dc0-7f2a77289bb4") (at 0 0)
    (property "Reference" "MECH1" (at 0 0 0) (layer "F.SilkS") (uuid "eaf66f6e-b823-5ba0-9e1b-3cee2ea876cb"))
    (attr board_only exclude_from_pos_files exclude_from_bom)
    (fp_line (start 0 0) (end 32 0) (stroke (width 0.1) (type solid)) (layer "User.1") (uuid "4010e417-0717-5dba-a259-80b91bab3812")))
  (gr_line (start 10 40) (end 20 40) (stroke (width 0.1) (type solid)) (layer "User.2") (uuid "044492d2-263d-5934-b549-063b07953262"))
  (gr_line (start 10 50) (end 20 50) (stroke (width 0.1) (type solid)) (layer "User.2") (uuid "7eaccb5e-9180-5f29-afb0-9221f8c28b75"))
  (gr_text "QTY" (at 15 45 0) (layer "User.2") (uuid "83b77e38-1814-5c57-9ffd-9bf3ece37977") (effects (font (size 1 1))))
  (gr_line (start 0 0) (end 30 0) (stroke (width 0.1) (type solid)) (layer "F.SilkS") (uuid "9bb4cdb4-34ab-562a-8dbd-5c4e18d2d585"))
  (gr_circle (center 30 0) (end 30.05 0) (stroke (width 0.1) (type solid)) (fill no) (layer "F.SilkS") (uuid "239cd4aa-3682-5dce-9c3c-be77dea0ace7"))
  (group "DRILL_LEGEND" (uuid "61a08016-5e10-51af-887c-1660dfee9fc8") (members "044492d2-263d-5934-b549-063b07953262" "7eaccb5e-9180-5f29-afb0-9221f8c28b75" "83b77e38-1814-5c57-9ffd-9bf3ece37977"))
  (group "MIXED" (uuid "3512c85e-0720-5949-b5dc-6b9778da83a1") (members "8c57a1b5-fbec-5fd0-8dc0-7f2a77289bb4" "0e1bd0d6-1b16-5d43-a6db-4b932fac80c3")))'''


def _board(tmp_path: Path) -> Path:
    board = tmp_path / "cleanup.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    return board


def test_footprint_attributes_write_kicad_attr_flags(tmp_path: Path) -> None:
    board = _board(tmp_path)
    result = write_board_operations(board, [
        {"op": "set_footprint_attributes", "target": {"kicad_uuid": "0e1bd0d6-1b16-5d43-a6db-4b932fac80c3"},
         "arguments": {"dnp": True, "exclude_from_bom": True}},
        {"op": "set_footprint_attributes", "target": {"kicad_uuid": "9f526375-b839-5428-b7c4-c28cdbf5ee99"},
         "arguments": {"dnp": True}},
    ])
    assert [item["operation"] for item in result] == ["set_footprint_attributes"] * 2
    text = board.read_text(encoding="utf-8")
    # KiCad's writer order: type, then exclude_from_bom before dnp.
    assert "(attr smd exclude_from_bom dnp)" in text
    assert "(attr dnp)" in text

    write_board_operations(board, [{"op": "set_footprint_attributes", "target": {"kicad_uuid": "0e1bd0d6-1b16-5d43-a6db-4b932fac80c3"},
                                  "arguments": {"dnp": False}}])
    assert "(attr smd exclude_from_bom)" in board.read_text(encoding="utf-8")


def test_remove_footprint_takes_board_only_footprints_and_prunes_groups(tmp_path: Path) -> None:
    board = _board(tmp_path)
    with pytest.raises(ValueError, match="C1 has a schematic symbol"):
        write_board_operations(board, [{"op": "remove_footprint", "target": {"kicad_uuid": "0e1bd0d6-1b16-5d43-a6db-4b932fac80c3"}}])
    result = write_board_operations(board, [{"op": "remove_footprint",
                                           "target": {"kicad_uuid": "8c57a1b5-fbec-5fd0-8dc0-7f2a77289bb4"}}])
    assert result[0]["reference"] == "MECH1"
    text = board.read_text(encoding="utf-8")
    assert "MECH1" not in text
    # The mixed group keeps its surviving member; nothing points at the removed footprint.
    assert '(members "0e1bd0d6-1b16-5d43-a6db-4b932fac80c3")' in text and "8c57a1b5-fbec-5fd0-8dc0-7f2a77289bb4" not in text


def test_remove_board_graphics_clears_a_drill_chart_and_its_group(tmp_path: Path) -> None:
    board = _board(tmp_path)
    window = write_board_operations(board, [{"op": "remove_board_graphics", "arguments": {
        "layers": ["User.2"], "within_mm": [5, 35, 25, 42]}}])
    assert window[0]["removed_count"] == 1
    assert "044492d2-263d-5934-b549-063b07953262" not in board.read_text(encoding="utf-8")

    result = write_board_operations(board, [{"op": "remove_board_graphics",
                                           "arguments": {"layers": ["User.2"]}}])
    operation = result[0]
    assert operation["removed_by_kind"] == {"gr_line": 1, "gr_text": 1}
    assert operation["removed_groups"] == ["61a08016-5e10-51af-887c-1660dfee9fc8"]
    text = board.read_text(encoding="utf-8")
    assert "DRILL_LEGEND" not in text and '(layer "User.2")' not in text
    # Silkscreen on the same board is untouched.
    assert "9bb4cdb4-34ab-562a-8dbd-5c4e18d2d585" in text
    assert read_pcb_graph(board)["objects"]["footprints"]

    with pytest.raises(ValueError, match="found no graphics"):
        write_board_operations(board, [{"op": "remove_board_graphics",
                                      "arguments": {"layers": ["User.2"]}}])


def test_cleanup_contracts_refuse_fabrication_layers_and_empty_updates() -> None:
    with pytest.raises(ValidationError, match="documentation layers only"):
        RemoveBoardGraphicsArguments(layers=["F.SilkS"])
    with pytest.raises(ValidationError, match="documentation layers only"):
        RemoveBoardGraphicsArguments(layers=["User.2", "Edge.Cuts"])
    assert RemoveBoardGraphicsArguments(layers=["User.2", "Cmts.User", "F.Fab"]).layers
    with pytest.raises(ValidationError, match="needs dnp"):
        SetFootprintAttributesArguments()


def test_remove_board_graphics_refuses_fabrication_layers_without_the_contract(tmp_path: Path) -> None:
    board = _board(tmp_path)
    with pytest.raises(ValueError, match="documentation layers only"):
        write_board_operations(board, [{"op": "remove_board_graphics",
                                      "arguments": {"layers": ["F.SilkS"]}}])
    assert "9bb4cdb4-34ab-562a-8dbd-5c4e18d2d585" in board.read_text(encoding="utf-8")


def test_remove_board_graphics_takes_silkscreen_only_by_exact_uuid(tmp_path: Path) -> None:

    board = _board(tmp_path)
    # Every listed UUID must be found on the given layers; nothing is removed otherwise.
    with pytest.raises(ValueError, match="did not find"):
        write_board_operations(board, [{"op": "remove_board_graphics", "arguments": {
            "layers": ["F.SilkS"], "kicad_uuids": ["239cd4aa-3682-5dce-9c3c-be77dea0ace7", "044492d2-263d-5934-b549-063b07953262"]}}])
    assert "239cd4aa-3682-5dce-9c3c-be77dea0ace7" in board.read_text(encoding="utf-8")

    result = write_board_operations(board, [{"op": "remove_board_graphics", "arguments": {
        "layers": ["F.SilkS"], "kicad_uuids": ["239cd4aa-3682-5dce-9c3c-be77dea0ace7"]}}])
    assert result[0]["removed_by_kind"] == {"gr_circle": 1}
    text = board.read_text(encoding="utf-8")
    assert "239cd4aa-3682-5dce-9c3c-be77dea0ace7" not in text and "9bb4cdb4-34ab-562a-8dbd-5c4e18d2d585" in text
