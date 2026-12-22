"""A zone's thermal settings and a pad's own zone connection are read from the board."""

from __future__ import annotations

from pathlib import Path

from board_fixtures import pad_footprint, write_board
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph

NETS = {1: "GND"}
ZONE = '''(zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "z-gnd") (hatch edge 0.5)
    (connect_pads (clearance 0.2)) (min_thickness 0.2)
    (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
    (polygon (pts (xy 1 1) (xy 19 1) (xy 19 9) (xy 1 9))))'''
SOLID_PAD = ('(footprint "T:P" (layer "F.Cu") (uuid "fp-s") (at 3 8) (property "Reference" "C9")'
             ' (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND")'
             ' (zone_connect 2) (uuid "solid")))')


def _board(tmp_path: Path) -> Path:
    body = "\n  ".join([pad_footprint("g", "U5", 10, 5, 1, "GND"), SOLID_PAD, ZONE])
    return write_board(tmp_path, NETS, body)


def test_zone_thermal_settings_and_pad_overrides_are_parsed(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(tmp_path))
    zone = graph["objects"]["zones"][0]
    assert (zone["pad_connection"], zone["thermal_gap_mm"], zone["thermal_bridge_width_mm"]) == \
        ("thermal", 0.3, 0.3)
    solid = next(p for p in graph["objects"]["pads"] if p["kicad_uuid"] == "solid")
    assert solid["zone_connect"] == "solid"
