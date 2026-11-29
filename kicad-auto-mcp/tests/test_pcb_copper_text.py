"""Board-level copper lettering must block a route on its own layer."""

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_routing_engine import check_copper
from kicad_auto_mcp.pcb.pcb_routing_rules import resolve_routing_rules
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_signal_route


@pytest.mark.kicad
def test_planning_and_copper_check_respect_copper_text(tmp_path: Path) -> None:
    board = tmp_path / "copper-text.kicad_pcb"
    board.write_text(
        '''(kicad_pcb (version 20240108) (generator pcbnew)
          (general (thickness 1.6))
          (layers (0 "F.Cu" signal "top_layer") (31 "B.Cu" signal))
          (setup (pad_to_mask_clearance 0))
          (net 0 "") (net 1 "SIG")
          (footprint "Test:P1" (layer "F.Cu") (at 2 5)
            (property "Reference" "J1") (property "Value" "P1")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
              (net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))
          (footprint "Test:P2" (layer "F.Cu") (at 18 5)
            (property "Reference" "J2") (property "Value" "P2")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
              (net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))
          (gr_text "I" (at 10 5 0) (layer "F.Cu")
            (effects (font (size 2 2) (thickness 0.3)))))''',
        encoding="utf-8",
    )
    graph = read_pcb_graph(board)
    rules = resolve_routing_rules(board, graph, track_width_mm=0.25, clearance_mm=0.25)
    crossing = {"start": [2, 5], "end": [18, 5], "width_mm": 0.25, "net": 1}
    for layer, clear in (("F.Cu", False), ("B.Cu", True)):
        result = check_copper(
            board, graph, [{"op": "add_track", "arguments": {**crossing, "layer": layer}}],
            rules=rules, timeout_s=20,
        )
        assert result["clear"] is clear

    planned = plan_pcb_signal_route(
        str(board), "J1.1", "J2.1", layer="F.Cu", allow_vias=False,
        rules={"track_width_mm": 0.25, "clearance_mm": 0.25}, response_profile="full",
    )
    assert planned["success"]
    assert check_copper(board, graph, planned["operations"], rules=rules, timeout_s=20)["clear"]
