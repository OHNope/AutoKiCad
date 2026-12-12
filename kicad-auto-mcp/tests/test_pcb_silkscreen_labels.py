"""Planned silkscreen labels name the pad's own net, stay beside it and survive the write."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.core.sexpr_lite import children
from kicad_auto_mcp.pcb.pcb_board import load_board
from kicad_auto_mcp.pcb.pcb_contracts import (AddBoardTextOperation, SilkscreenConnectorLabels,
                                              SilkscreenTextBlock)
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.tools.pcb_silkscreen_labels import plan_silkscreen_labels

PINS = {"1": ("/CAN_H", 20.0), "2": ("/CAN_L", 22.5), "3": ("GND", 25.0)}


def _board(tmp_path: Path) -> Path:
    pads = "".join(
        f'    (pad "{number}" thru_hole circle (at {x - 20} 0) (size 1.7 1.7) (drill 0.95) (layers "*.Cu" "*.Mask")'
        f' (net {number} "{net}") (uuid "20000000-0000-4000-8000-00000000000{number}"))\n'
        for number, (net, x) in PINS.items())
    edges = "".join(
        f'  (gr_line (start {a}) (end {b}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts")'
        f' (uuid "20000000-0000-4000-8001-00000000000{i}"))\n'
        for i, (a, b) in enumerate((("0 0", "60 0"), ("60 0", "60 40"), ("60 40", "0 40"), ("0 40", "0 0"))))
    board = tmp_path / "labels.kicad_pcb"
    board.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (36 "B.SilkS" user) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "/CAN_H") (net 2 "/CAN_L") (net 3 "GND")
  (footprint "Test:XH" (layer "F.Cu") (uuid "20000000-0000-4000-8000-000000000000") (at 20 10)
    (property "Reference" "J3" (at -4 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "XH" (at 0 2) (layer "F.Fab"))
''' + pads + "  )\n" + edges + ")\n", encoding="utf-8")
    return board


def test_labels_name_their_pads_net_and_are_written_to_the_board(tmp_path: Path) -> None:
    board = _board(tmp_path)
    plan = plan_silkscreen_labels(
        board, [SilkscreenConnectorLabels(reference="J3", net_labels={"/CAN_H": "C_H"}, title="CAN")],
        [SilkscreenTextBlock(text="TASK-ID\nYOUR NAME")])
    pins = {pin["pad"]: pin for pin in plan["connectors"][0]["pins"]}
    assert {number: pin["label"] for number, pin in pins.items()} == {"1": "C_H", "2": "CAN_L", "3": "GND"}
    for number, pin in pins.items():
        nearest = min(PINS, key=lambda other: (pin["position"][0] - PINS[other][1]) ** 2)
        assert nearest == number
    write_board_operations(board, [AddBoardTextOperation(**operation).model_dump(exclude_none=True)
                                   for operation in plan["operations"]])
    assert sorted(str(node[1]) for node in children(load_board(board), "gr_text")) == sorted(
        ["C_H", "CAN_L", "GND", "CAN", "TASK-ID\nYOUR NAME"])


def test_a_label_for_a_net_the_connector_lacks_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="/CANH"):
        plan_silkscreen_labels(_board(tmp_path), [
            SilkscreenConnectorLabels(reference="J3", net_labels={"/CANH": "C_H"})], [])
