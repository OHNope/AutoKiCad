"""Graph facts the routers and checkers trust: a custom pad's full copper (extent and primitives),
and the layer of a single-layer keepout embedded in a footprint."""

from __future__ import annotations

from pathlib import Path

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_connectivity_analysis import open_connection_report
from kicad_auto_mcp.pcb.pcb_routing_review import check_pad_connectivity

# A KiCad solder jumper: the (size 1 0.5) anchor plus rounded primitives 1.5 mm tall, and a
# DM3D-style footprint keepout written with (layer "F.Cu") rather than (layers ...).
BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "A") (net 2 "B")
  (footprint "Jumper:SolderJumper-2_P1.3mm_Open_RoundedPad1.0x1.5mm" (layer "F.Cu") (uuid "fp-jp") (at 10 10)
    (property "Reference" "JP1")
    (pad "1" smd custom (at -0.65 0) (size 1 0.5) (layers "F.Cu" "F.Mask") (net 1 "A")
      (options (clearance outline) (anchor rect))
      (primitives
        (gr_circle (center 0 0.25) (end 0.5 0.25) (width 0) (fill yes))
        (gr_circle (center 0 -0.25) (end 0.5 -0.25) (width 0) (fill yes))
        (gr_poly (pts (xy 0.5 0.75) (xy 0 0.75) (xy 0 -0.75) (xy 0.5 -0.75)) (width 0) (fill yes)))
      (uuid "pad-jp1")))
  (footprint "Connector_Card:Socket" (layer "F.Cu") (uuid "fp-sd") (at 30 10)
    (property "Reference" "J2")
    (pad "1" smd rect (at 0 3) (size 0.8 1.5) (layers "F.Cu" "F.Mask") (net 2 "B") (uuid "pad-sd1"))
    (zone (layer "F.Cu") (uuid "ko-1") (hatch full 0.508) (connect_pads (clearance 0))
      (min_thickness 0.254)
      (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed)
        (footprints not_allowed))
      (fill (thermal_gap 0.508) (thermal_bridge_width 0.508))
      (polygon (pts (xy 28 8) (xy 32 8) (xy 32 9) (xy 28 9))))))'''


def test_custom_pad_size_covers_its_primitives_and_keeps_the_anchor(tmp_path: Path) -> None:
    board = tmp_path / "custom.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    [pad] = [item for item in read_pcb_graph(board)["objects"]["pads"] if item["reference"] == "JP1"]
    assert pad["size"] == {"x_mm": 1.0, "y_mm": 1.5}
    assert pad["anchor_size"] == {"x_mm": 1.0, "y_mm": 0.5}


def test_single_layer_footprint_keepout_reports_its_layer(tmp_path: Path) -> None:
    board = tmp_path / "custom.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    [socket] = [item for item in read_pcb_graph(board)["objects"]["footprints"]
                if item["reference"] == "J2"]
    [keepout] = socket["footprint_keepouts"]
    assert keepout["layers"] == ["F.Cu"]
    assert keepout["forbid"]["tracks"] and keepout["forbid"]["vias"]


def test_a_track_ending_on_primitive_copper_off_the_anchor_is_connected(tmp_path: Path) -> None:
    """rec11 r3: a track ended inside JP1.2's rounded half-pad but off its 1 x 0.5 anchor; KiCad
    DRC saw it connected while both checkers read the pad as its anchor and called it open, so
    pcb-review blocked with ``pcb.connectivity.provider_conflict``."""
    # Pad-local (0.45, 0.7) lies only in JP1.1's polygon primitive: above the anchor and outside
    # both discs (0.636 mm from the upper centre), with the 0.2 mm track's end cap clear of both.
    resistor = ('  (footprint "R" (layer "F.Cu") (uuid "fp-r") (at 9.8 14) (property "Reference" "R8")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "A") (uuid "pad-r1")))\n'
                '  (segment (start 9.8 14) (end 9.8 10.7) (width 0.2) (layer "F.Cu") (net 1) (uuid "t1"))\n')
    board = tmp_path / "custom.kicad_pcb"
    board.write_text(BOARD[:-1] + resistor + ")", encoding="utf-8")
    graph = read_pcb_graph(board)
    pads = {item["reference"] + "." + item["number"]: item["object_id"]
            for item in graph["objects"]["pads"]}
    assert check_pad_connectivity(board, pads["R8.1"], pads["JP1.1"])["connected"]
    _, by_net = open_connection_report(graph)
    assert not [item for item in by_net if item["net_name"] == "A"]
