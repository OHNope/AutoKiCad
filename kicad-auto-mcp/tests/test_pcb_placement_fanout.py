"""Fan-out feasibility precheck: fine-pitch pins are caught at placement, not at the router.

The regression fixture is the routing-test template board ``49f08751…`` (13 footprints, 0 copper,
preboard).  Its J1 USB-C receptacle pins sit in a 0.5 mm-pitch column (0.3 mm pads, 0.2 mm gap).
At 0.2/0.2 every pin escapes axially -- the centreline channel is 0.1 mm -- and the J1 fan-out
does route (the old "envelope-closed" diagnosis was a sidecar pad-rotation bug).  An earlier
version of this precheck subtracted width and clearance twice and sealed ``/usb_m``, ``/usb_p``,
``Net-(J1-CC1)`` and ``Net-(J1-CC2)`` at 0.2/0.2 (retro sc035hgs A6).  At 0.35 mm, which truly
cannot leave a 0.3 mm pad at this pitch, exactly those four nets seal while ``/esp_usb_m``,
``/esp_usb_p``, ``/IO0``, ``Net-(U1-EN)`` and ``+3.3V`` stay open.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph

from kicad_auto_mcp.pcb.pcb_placement_fanout import (PinClearance, CLASSIFICATION_SOURCE_ENVELOPE, FANOUT_SCHEMA,
                                                 fanout_feasibility)
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement
from board_fixtures import PLACEMENT_BOARD

FIXTURE = Path(__file__).parent / "fixtures" / "tutorial-49f08751.kicad_pcb"

TEMPLATE_ROUTABLE_NETS = {"/esp_usb_m", "/esp_usb_p", "/IO0", "Net-(U1-EN)", "+3.3V"}
# The template's J1 pads are stored unrotated inside a 270-degree footprint, which is how KiCad and
# the router read them: they overlap each other (DRC shorting items), a malformed board rather than
# a pin-field escape seal.  The precheck once reported these nets sealed only because it turned
# J1's pads by the footprint rotation a second time.
TEMPLATE_J1_NETS = {"/usb_m", "/usb_p", "Net-(J1-CC1)", "Net-(J1-CC2)"}


def _sealed_net_names(fanout: dict) -> set[str]:
    return {item["net_name"] for item in fanout["findings"]}


@pytest.mark.real_board
def test_template_known_routable_nets_are_not_false_flagged() -> None:
    result = fanout_feasibility(read_pcb_graph(FIXTURE), track_width_mm=0.35, clearance=PinClearance(0.2))

    sealed = _sealed_net_names(result)
    assert not (TEMPLATE_ROUTABLE_NETS & sealed)
    assert not (TEMPLATE_J1_NETS & sealed)


def test_synthetic_fine_pitch_middle_pin_is_sealed(tmp_path: Path) -> None:
    # Three 0.5 mm-pitch pins, 0.3 x 1.15 mm pads rotated to a column.  At 0.2 mm every pin
    # escapes along the pad axis; at 0.35 mm only the flanked middle pin cannot (the end pins
    # leave through the open ends of the row).
    board = _board(SYNTHETIC_J1, tmp_path)
    assert fanout_feasibility(read_pcb_graph(board), track_width_mm=0.2,
                              clearance=PinClearance(0.2))["findings"] == []
    result = fanout_feasibility(read_pcb_graph(board), track_width_mm=0.35, clearance=PinClearance(0.2))

    assert result["schema_version"] == FANOUT_SCHEMA
    assert {item["net_name"] for item in result["findings"]} == {"SIG_B"}
    finding = next(item for item in result["findings"] if item["net_name"] == "SIG_B")
    assert finding["escape_band_mm"] == pytest.approx(-0.05)
    # The seal is the footprint's own pin field: reported, but no placement move can open it.
    assert finding["classification"] == CLASSIFICATION_SOURCE_ENVELOPE and finding["blocking"] is False
    assert finding["pin_pitch_mm"] == pytest.approx(0.5)


def test_footprint_scoping_limits_fanout_findings(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(SYNTHETIC_J1, tmp_path))
    full = fanout_feasibility(graph, track_width_mm=0.35, clearance=PinClearance(0.2))
    j1 = next(item for item in full["findings"] if item["reference"] == "J1")
    scoped = fanout_feasibility(graph, track_width_mm=0.35, clearance=PinClearance(0.2),
                                footprint_ids=[j1["footprint_id"]])
    elsewhere = fanout_feasibility(graph, track_width_mm=0.35, clearance=PinClearance(0.2),
                                   footprint_ids=["footprint:d1cced84-70ae-538d-b309-025ef509282c"])

    assert scoped["sealed_pad_count"] == full["sealed_pad_count"]
    assert {item["reference"] for item in scoped["findings"]} == {"J1"}
    assert elsewhere["sealed_pad_count"] == 0


def test_per_net_width_is_reported_and_does_not_invent_a_seal(tmp_path: Path) -> None:
    """A per-net width is applied per pad, and a 0.5 mm track out of a 0.6 mm pad is legal.

    On the synthetic BOARD fixture, VBUS_5V (net 2) sits in a 2.0 mm-pitch column of 0.6 mm
    pads.  An earlier version of this test asserted that a 0.5 mm Power track seals A4/A9 --
    that was the double-subtraction false positive (retro sc035hgs A6): the centreline channel
    is the full 0.6 mm pad span, so the pad escapes.  The per-net discrimination on a pin field
    that truly seals lives in ``test_retro_gates.py`` (FH12-like 0.5 mm pitch).
    """
    path = tmp_path / "active.kicad_pcb"
    path.write_text(PLACEMENT_BOARD, encoding="utf-8")
    graph = read_pcb_graph(path)

    scalar = fanout_feasibility(graph, track_width_mm=0.25, clearance=PinClearance(0.25))
    assert scalar["track_width_source"] == "scalar"
    assert scalar["required_track_band_mm"] == pytest.approx(0.75)

    per_net = fanout_feasibility(graph, track_width_mm=0.25, clearance=PinClearance(0.25),
                                 net_track_widths_mm={"2": 0.5})
    assert per_net["track_width_source"] == "per_net"
    # The summary still reports the scalar: it describes the default, not net 2.
    assert per_net["required_track_band_mm"] == pytest.approx(0.75)
    assert per_net["findings"] == []
    assert per_net["checked_pad_count"] == scalar["checked_pad_count"]

    gate = validate_placement(path, clearance_mm=0.25, track_width_mm=0.25,
                              net_track_widths_mm={"VBUS_5V": 0.5})
    assert gate["fanout_feasibility"]["track_width_source"] == "per_net"
    assert gate["fanout_feasibility"]["net_track_width_source"] == "explicit"
    assert gate["fanout_feasibility"]["track_width_mm"] == 0.25
    assert gate["gate"]["passed"] is True


    # Without a track width the precheck defaults to the clearance and says so.
    defaulted = validate_placement(path, clearance_mm=0.2)["fanout_feasibility"]
    assert (defaulted["track_width_mm"], defaulted["track_width_source"]) == (
        0.2, "defaulted_to_clearance")
    explicit = validate_placement(path, clearance_mm=0.2, track_width_mm=0.15)
    assert (explicit["fanout_feasibility"]["track_width_mm"],
            explicit["fanout_feasibility"]["track_width_source"]) == (0.15, "explicit")


def test_invalid_track_width_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "active.kicad_pcb"
    path.write_text(PLACEMENT_BOARD, encoding="utf-8")

    with pytest.raises(ValueError, match="track_width_mm"):
        validate_placement(path, clearance_mm=0.2, track_width_mm=0.0)
    with pytest.raises(ValueError, match="track_width_mm"):
        fanout_feasibility(read_pcb_graph(path), track_width_mm=-0.1, clearance=PinClearance(0.2))


def _board(text: str, tmp_path: Path) -> Path:
    path = tmp_path / "synth.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return path


# A compact synthetic stand-in for the J1 fan-out geometry: a fine-pitch column (0.5 mm pitch,
# 0.3 x 1.15 mm pads, footprint rotated 270 so the column runs along board-y) whose middle pin is
# flanked on both sides, plus a wide-pitch 2-pad resistor that must stay clear.
SYNTHETIC_J1 = """(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "SIG_A") (net 2 "SIG_B") (net 3 "SIG_C") (net 4 "WIDE")
  (footprint "Test:J" (layer "F.Cu") (uuid "b7ad895a-fdc3-5335-9476-fe07373a1a8b") (at 10 20 270)
    (property "Reference" "J1") (property "Value" "USBC")
    (fp_rect (start -3 -4) (end 4.755 4)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "A" smd rect (at -0.25 -3.68 270) (size 0.3 1.15) (layers "F.Cu" "F.Mask")
      (net 1 "SIG_A") (uuid "pad-j-a"))
    (pad "B" smd rect (at 0.25 -3.68 270) (size 0.3 1.15) (layers "F.Cu" "F.Mask")
      (net 2 "SIG_B") (uuid "pad-j-b"))
    (pad "C" smd rect (at 0.75 -3.68 270) (size 0.3 1.15) (layers "F.Cu" "F.Mask")
      (net 3 "SIG_C") (uuid "pad-j-c")))
  (footprint "Test:U" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 40 20)
    (property "Reference" "U1") (property "Value" "FAR")
    (fp_rect (start -3 -3) (end 3 3)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -1.5 0) (size 1 1) (layers "F.Cu" "F.Mask")
      (net 1 "SIG_A") (uuid "7934a620-8e12-54d8-835b-35b9659382df"))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")
      (net 2 "SIG_B") (uuid "51272cfc-d01b-5380-9ef2-bf423a765152"))
    (pad "3" smd rect (at 1.5 0) (size 1 1) (layers "F.Cu" "F.Mask")
      (net 3 "SIG_C") (uuid "pad-u3")))
  (footprint "Test:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 60 30)
    (property "Reference" "R1") (property "Value" "10k")
    (fp_rect (start -1.5 -0.75) (end 1.5 0.75)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -0.5 0) (size 0.8 0.6) (layers "F.Cu" "F.Mask")
      (net 4 "WIDE") (uuid "fafbee8c-8210-5299-9251-e6b085b332a2"))
    (pad "2" smd rect (at 0.5 0) (size 0.8 0.6) (layers "F.Cu" "F.Mask")
      (net 0 "") (uuid "9b01995c-5f74-57e8-8de5-21ee82b91ee4"))))"""
