"""Escape-deficit classification and the escape-corridor hard constraint (A + B).

The coarse planner's ``pad_escape_deficits`` are a *capacity* signal, not a proven
geometric seal.  The regression this closes is the r2 R2.1 miss: a normal-pitch
0603 resistor pad whose escape is sealed by a *neighbouring* footprint's envelope
(cap 0 in all four directions) was skipped under the fine-pitch displacement
exception and carried to routing, where it failed exactly as the deficit predicted.

The fixture ``DEFICIT_BOARD`` reproduces that shape on purpose:

* ``J1`` is a 0.5 mm-pitch connector column whose middle pin (``J1.B``) is sealed
  by its own pin field -- the ``source_envelope`` case the skip exception covers.
* ``R1.1`` is a normal-pitch (1.0 mm) pad whose left escape is sealed by ``U2``'s
  envelope sitting 0.1 mm short of the required band.  ``fanout_feasibility``
  reports nothing (the perpendicular channel is open), so the placement gate
  *passes* without the coarse planner's feedback -- yet the coarse planner's
  ``pad_escape_deficits`` report capacity 0 in every direction, and the classified
  deficit is ``neighbor_envelope`` naming ``U2``.

So the classification and the gate fold-in are exactly the signal the routing
stage was missing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_placement_fanout import (PinClearance, DEFICIT_NEIGHBOR_ENVELOPE,
                                                 DEFICIT_SOURCE_ENVELOPE,
                                                 classify_pad_escape_deficits,
                                                 fanout_feasibility,
                                                 neighbor_envelope_blocking_findings)
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement


DEFICIT_BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "SIG") (net 2 "PWR") (net 3 "AUX")
  (footprint "Test:J" (layer "F.Cu") (uuid "b7ad895a-fdc3-5335-9476-fe07373a1a8b") (at 10 20 270)
    (property "Reference" "J1") (property "Value" "USBC")
    (fp_rect (start -3 -4) (end 4.755 4)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "A" smd rect (at -0.25 -3.68 270) (size 0.3 1.15) (layers "F.Cu" "F.Mask")
      (net 1 "SIG") (uuid "pad-j-a"))
    (pad "B" smd rect (at 0.25 -3.68 270) (size 0.3 1.15) (layers "F.Cu" "F.Mask")
      (net 2 "PWR") (uuid "pad-j-b"))
    (pad "C" smd rect (at 0.75 -3.68 270) (size 0.3 1.15) (layers "F.Cu" "F.Mask")
      (net 3 "AUX") (uuid "pad-j-c")))
  (footprint "Test:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 60 30)
    (property "Reference" "R1") (property "Value" "10k")
    (fp_rect (start -1 -0.5) (end 1 0.5)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -0.5 0) (size 0.8 0.6) (layers "F.Cu" "F.Mask")
      (net 1 "SIG") (uuid "fafbee8c-8210-5299-9251-e6b085b332a2"))
    (pad "2" smd rect (at 0.5 0) (size 0.8 0.6) (layers "F.Cu" "F.Mask")
      (net 0 "") (uuid "9b01995c-5f74-57e8-8de5-21ee82b91ee4")))
  (footprint "Test:U" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 55.5 30)
    (property "Reference" "U2") (property "Value" "BLOCK")
    (fp_rect (start -3 -3) (end 3 3)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")
      (net 0 "") (uuid "51272cfc-d01b-5380-9ef2-bf423a765152"))))'''


def _board(tmp_path: Path) -> Path:
    path = tmp_path / "deficits.kicad_pcb"
    path.write_text(DEFICIT_BOARD, encoding="utf-8")
    return path


def _zero_capacity_deficit(pad_id: str, reference: str, pad_number: str) -> dict:
    return {
        "pad_id": pad_id, "reference": reference, "pad_number": pad_number,
        "demand": 1, "capacity": 0, "deficit": 1,
        "directions": [
            {"direction": direction, "capacity": 0, "layers": ["F.Cu"]}
            for direction in ("left", "right", "up", "down")
        ],
    }


R1_DEFICIT = _zero_capacity_deficit("pad:fafbee8c-8210-5299-9251-e6b085b332a2", "R1", "1")
J1_B_DEFICIT = _zero_capacity_deficit("pad:pad-j-b", "J1", "B")


def test_fanout_does_not_flag_the_neighbor_blocked_pad(tmp_path: Path) -> None:
    """The gate passes without the coarse planner's feedback -- the r2 blind spot."""
    fanout = fanout_feasibility(read_pcb_graph(_board(tmp_path)),
                                track_width_mm=0.25, clearance=PinClearance(0.2))
    assert fanout["sealed_pad_count"] == 0
    gate = validate_placement(_board(tmp_path), clearance_mm=0.2, track_width_mm=0.25)
    assert gate["gate"]["passed"] is True

    # Without feedback there is nothing to fold into the escape-capacity gate.
    assert gate["gate"]["escape_capacity_blocked_count"] == 0
    assert gate["escape_capacity_findings"] == []


def test_classifier_marks_a_normal_pitch_pad_neighbor_envelope(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(tmp_path))
    analysis = classify_pad_escape_deficits(graph, [R1_DEFICIT, J1_B_DEFICIT], 0.25, PinClearance(0.2))

    by_ref = {item["reference"]: item for item in analysis}
    r1 = by_ref["R1"]
    assert r1["classification"] == DEFICIT_NEIGHBOR_ENVELOPE
    assert r1["pin_pitch_mm"] == pytest.approx(1.0)
    assert r1["blocker_references"] == ["U2"]
    assert r1["blocker_footprint_ids"] == ["footprint:d1cced84-70ae-538d-b309-025ef509282c"]

    j1 = by_ref["J1"]
    assert j1["classification"] == DEFICIT_SOURCE_ENVELOPE
    assert j1["pin_pitch_mm"] == pytest.approx(0.5)
    assert j1["blocker_references"] == []


def test_classifier_enriches_direction_causes(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(tmp_path))
    analysis = classify_pad_escape_deficits(graph, [R1_DEFICIT], 0.25, PinClearance(0.2))

    causes = {direction["direction"]: direction["cause"] for direction in analysis[0]["directions"]}
    assert causes["left"] == "foreign_envelope"
    # The pad's own field (R1.2 to the right) still seals right; up/down stay open
    # geometrically even though the coarse lanes report zero capacity.
    assert causes["right"] == "pin_field"
    assert causes["up"] == "open"


def test_neighbor_envelope_deficit_with_zero_capacity_is_blocking(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(tmp_path))
    findings = neighbor_envelope_blocking_findings(graph, [R1_DEFICIT, J1_B_DEFICIT], 0.25, PinClearance(0.2))

    assert len(findings) == 1
    finding = findings[0]
    assert finding["kind"] == "pad_escape_closed"
    assert finding["blocking"] is True
    assert finding["reference"] == "R1"
    assert finding["blocker_references"] == ["U2"]
    assert finding["classification"] == "geometry_single_moveable"


def test_gate_folds_neighbor_envelope_deficits_into_a_blocking_finding(tmp_path: Path) -> None:
    """Passing the coarse-plan feedback turns the r2 blind spot into a gate failure."""
    board = _board(tmp_path)
    layout_feedback = {
        "schema_version": "pcb_layout_feedback.v1",
        "required": True, "reason": None,
        "pad_escape_deficits": [R1_DEFICIT, J1_B_DEFICIT],
        "channel_overflow": [], "blocking_clusters": [], "feedback_resource_count": 0,
    }
    gate = validate_placement(board, clearance_mm=0.2, track_width_mm=0.25,
                              layout_feedback=layout_feedback)

    assert gate["gate"]["passed"] is False
    assert gate["gate"]["escape_capacity_blocked_count"] == 1
    assert gate["gate"]["fanout_sealed_count"] == 0
    assert len(gate["escape_capacity_findings"]) == 1
    finding = gate["escape_capacity_findings"][0]
    assert finding["reference"] == "R1"
    assert finding["blocker_references"] == ["U2"]
    assert "escape_capacity_neighbor_envelope" in gate["checks"]


