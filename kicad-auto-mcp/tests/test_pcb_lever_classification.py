"""Regression coverage for the ``lever_analysis`` seal classification.

``explain_pcb_connection_spatial_context`` reports a sealed corridor but not the
repair lever that closes it, so a routing failure leaves the AI guessing between
neckdown / rip-up / displacement / "no lever".  This is the deterministic
priority classifier for a ``sealed`` verdict:

1. ``neckdown``  -- the measured window is narrower than the full-width band but
   a legal narrower track fits (``neck + 2*clearance <= window``).
2. ``rip_up``    -- a foreign copper trunk (track/via/zone) holds the channel, or
   a foreign pad on a trunk-carrying net; names the blocking nets and any layer
   handoff.
3. ``displacement`` -- ``placement_variable_hint``; names the footprint to move.
4. ``none``      -- a genuine seal with no legal lever.

``pass``/``tight`` verdicts carry ``lever_analysis: null`` -- no lever applies.
These tests use small synthetic boards (no ``real_board`` marker) so they run in
the default gated subset.
"""

from __future__ import annotations

import json
from pathlib import Path

from kicad_auto_mcp.tools.pcb_routing_plan_tools import explain_pcb_connection_spatial_context

_EDGE_CUTS = (
    "(gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e1"))\n'
    "(gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e2"))\n'
    "(gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e3"))\n'
    "(gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e4"))'
)


def _board(tmp_path: Path, name: str, nets: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        "  (general (thickness 1.6))\n"
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        "  (setup (pad_to_mask_clearance 0))\n"
        f"  {nets}\n"
        f"  {body}\n"
        f"  {_EDGE_CUTS}"
        ")",
        encoding="utf-8",
    )
    return path


def _rip_up_board(tmp_path: Path) -> Path:
    """A corridor sealed by a foreign Power track (Power-trunk style).

    J1.1/J2.1 (net SIG) at x=2/8, y=5; a PWR track crosses the centreline at
    x=5 (window 0.0 -> no neck), and PWR also carries a B.Cu trunk so a layer
    handoff exists for the ``layer_ripup_nets`` repair.
    """
    body = (
        '(footprint "Test:P1" (layer "F.Cu") (uuid "fp-j1") (at 2 5)\n'
        '  (property "Reference" "J1") (property "Value" "P1")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))\n'
        '(footprint "Test:P2" (layer "F.Cu") (uuid "fp-j2") (at 8 5)\n'
        '  (property "Reference" "J2") (property "Value" "P2")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))\n'
        '(segment (start 5 3) (end 5 7) (width 0.5) (layer "F.Cu") '
        '(net 2) (uuid "tr-pwr"))\n'
        '(segment (start 2 1) (end 8 1) (width 0.5) (layer "B.Cu") '
        '(net 2) (uuid "tr-pwr-b"))'
    )
    return _board(tmp_path, "rip_up.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "PWR")', body)


def _neckdown_board(tmp_path: Path) -> Path:
    """A between-pins fine-pitch escape where the window fits a neck.

    U1's PWR pads at (5, 5.53)/(5, 4.47) leave a 0.66 mm copper gap across the
    corridor's middle -- wider than ``2*clearance + 0.05`` but narrower than the
    required 0.75 mm band (verdict sealed), so a 0.16 mm neck closes it.
    """
    body = (
        '(footprint "Test:P1" (layer "F.Cu") (uuid "fp-j1") (at 2 5)\n'
        '  (property "Reference" "J1") (property "Value" "P1")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))\n'
        '(footprint "Test:P2" (layer "F.Cu") (uuid "fp-j2") (at 8 5)\n'
        '  (property "Reference" "J2") (property "Value" "P2")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))\n'
        '(footprint "Test:U" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 5 5)\n'
        '  (property "Reference" "U1") (property "Value" "U")\n'
        '  (pad "2" smd rect (at 0 0.53) (size 0.4 0.4) (layers "F.Cu") '
        '(net 2 "PWR") (uuid "51272cfc-d01b-5380-9ef2-bf423a765152"))\n'
        '  (pad "3" smd rect (at 0 -0.53) (size 0.4 0.4) (layers "F.Cu") '
        '(net 2 "PWR") (uuid "pad-u3")))'
    )
    return _board(tmp_path, "neckdown.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "PWR")', body)


def _displacement_board(tmp_path: Path) -> Path:
    """A corridor sealed by a foreign bare pad: the placement-variable case."""
    body = (
        '(footprint "Test:P1" (layer "F.Cu") (uuid "fp-j1") (at 5 5)\n'
        '  (property "Reference" "J1") (property "Value" "P1")\n'
        '  (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"))\n'
        '  (pad "2" smd rect (at 0.5 0) (size 0.4 0.4) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))\n'
        '(footprint "Test:Obstacle" (layer "F.Cu") (uuid "fp-u1") (at 5.25 5)\n'
        '  (property "Reference" "U1") (property "Value" "Obstacle")\n'
        '  (pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") '
        '(net 2 "BLOCK") (uuid "8b229e20-fdc9-5d93-be89-d97fede7b391")))'
    )
    return _board(tmp_path, "displacement.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "BLOCK")', body)


def _none_board(tmp_path: Path) -> Path:
    """A same-footprint fine-pitch bridge where even a 0.05 mm neck cannot fit.

    J1's SIG pads at 0/1.0 have a GND pin exactly between them (0.5 mm pitch);
    the required band is 0.75 mm, the window is 0.0, and no neck fits.  The
    blocker is owned by J1 (one of the connection footprints), so it is neither
    a placement variable nor rippable copper -> lever ``none``.
    """
    body = (
        '(footprint "Test:J" (layer "F.Cu") (uuid "b7ad895a-fdc3-5335-9476-fe07373a1a8b") (at 5 5)\n'
        '  (property "Reference" "J1") (property "Value" "J")\n'
        '  (pad "1" smd rect (at 0 0) (size 0.3 1.15) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"))\n'
        '  (pad "2" smd rect (at 0.5 0) (size 0.3 1.15) (layers "F.Cu") '
        '(net 2 "GND") (uuid "pad-mid"))\n'
        '  (pad "3" smd rect (at 1.0 0) (size 0.3 1.15) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))'
    )
    return _board(tmp_path, "none.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "GND")', body)


def _pass_board(tmp_path: Path) -> Path:
    """Two far-apart pads with nothing between them: verdict ``pass``."""
    body = (
        '(footprint "Test:P1" (layer "F.Cu") (uuid "fp-j1") (at 2 5)\n'
        '  (property "Reference" "J1") (property "Value" "P1")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))\n'
        '(footprint "Test:P2" (layer "F.Cu") (uuid "fp-j2") (at 8 5)\n'
        '  (property "Reference" "J2") (property "Value" "P2")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))'
    )
    return _board(tmp_path, "pass.kicad_pcb", '(net 0 "") (net 1 "SIG")', body)


def _tight_board(tmp_path: Path) -> Path:
    """A foreign pad on the straight line off the corridor's middle: verdict ``tight``."""
    body = (
        '(footprint "Test:P1" (layer "F.Cu") (uuid "fp-j1") (at 2 5)\n'
        '  (property "Reference" "J1") (property "Value" "P1")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))\n'
        '(footprint "Test:P2" (layer "F.Cu") (uuid "fp-j2") (at 8 5)\n'
        '  (property "Reference" "J2") (property "Value" "P2")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))\n'
        '(footprint "Test:U" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 3.5 5)\n'
        '  (property "Reference" "U1") (property "Value" "U")\n'
        '  (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") '
        '(net 2 "PWR") (uuid "7934a620-8e12-54d8-835b-35b9659382df")))'
    )
    return _board(tmp_path, "tight.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "PWR")', body)


def _lever(board: Path, start: str, end: str) -> dict:
    result = explain_pcb_connection_spatial_context(str(board), start, end)
    assert result["success"] is True
    return result["analysis"]["lever_analysis"]


def test_rip_up_names_the_foreign_power_trunk(tmp_path: Path) -> None:
    board = _rip_up_board(tmp_path)
    analysis = explain_pcb_connection_spatial_context(
        str(board), "J1.1", "J2.1")["analysis"]
    assert analysis["verdict"] == "sealed"
    lever = analysis["lever_analysis"]
    assert lever["recommended_lever"] == "rip_up"
    assert lever["evidence"]["blocking_nets"] == ["PWR"]
    # The blocking trunk is a compact copper id, never a raw uuid.
    assert any(str(bid).startswith("track:PWR:F.Cu") for bid in lever["evidence"]["blocker_ids"])
    # PWR carries copper on B.Cu as well, so a layer handoff is actionable.
    handoffs = lever["evidence"]["layer_handoff"]
    assert handoffs == [{"blocking_net": "PWR", "from_layer": "F.Cu", "to_layer": "B.Cu"}]


def test_neckdown_recommends_a_legal_neck(tmp_path: Path) -> None:
    board = _neckdown_board(tmp_path)
    analysis = explain_pcb_connection_spatial_context(
        str(board), "J1.1", "J2.1")["analysis"]
    assert analysis["verdict"] == "sealed"
    lever = analysis["lever_analysis"]
    assert lever["recommended_lever"] == "neckdown"
    evidence = lever["evidence"]
    neck = float(evidence["recommended_neck_mm"])
    window = float(evidence["window_mm"])
    # The neck is legal: at least the 0.05 mm floor, narrower than full width,
    # and leaves the 0.25 mm clearance on both sides inside the window.
    assert 0.05 <= neck < 0.25
    assert neck + 2.0 * 0.25 <= window + 1e-9
    assert evidence["required_full_width_mm"] == 0.75
    assert evidence["layer"] == "F.Cu"
    assert evidence["connection"] == ["J1.1", "J2.1"]
    # Neckdown wins over displacement even though a foreign footprint is present.
    assert analysis["placement_variable_hint"] is True


def test_displacement_names_the_blocking_footprint(tmp_path: Path) -> None:
    board = _displacement_board(tmp_path)
    analysis = explain_pcb_connection_spatial_context(
        str(board), "J1.1", "J1.2")["analysis"]
    assert analysis["verdict"] == "sealed"
    assert analysis["placement_variable_hint"] is True
    lever = analysis["lever_analysis"]
    assert lever["recommended_lever"] == "displacement"
    assert lever["evidence"]["blocking_footprint"] == "U1"


def test_none_when_no_legal_lever_fits(tmp_path: Path) -> None:
    board = _none_board(tmp_path)
    analysis = explain_pcb_connection_spatial_context(
        str(board), "J1.1", "J1.3")["analysis"]
    assert analysis["verdict"] == "sealed"
    assert analysis["placement_variable_hint"] is False
    lever = analysis["lever_analysis"]
    assert lever["recommended_lever"] == "none"
    assert isinstance(lever["evidence"]["reason"], str) and lever["evidence"]["reason"]


def test_pass_and_tight_carry_no_lever(tmp_path: Path) -> None:
    pass_board = _pass_board(tmp_path)
    pass_analysis = explain_pcb_connection_spatial_context(
        str(pass_board), "J1.1", "J2.1")["analysis"]
    assert pass_analysis["verdict"] == "pass"
    assert pass_analysis["lever_analysis"] is None

    tight_board = _tight_board(tmp_path)
    tight_analysis = explain_pcb_connection_spatial_context(
        str(tight_board), "J1.1", "J2.1")["analysis"]
    assert tight_analysis["verdict"] == "tight"
    assert tight_analysis["lever_analysis"] is None


def test_lever_analysis_never_leaks_raw_object_ids(tmp_path: Path) -> None:
    board = _rip_up_board(tmp_path)
    result = explain_pcb_connection_spatial_context(str(board), "J1.1", "J2.1")
    serialized = json.dumps(result)
    assert result["analysis"]["lever_analysis"]["recommended_lever"] == "rip_up"
    assert "pad:" not in serialized
    assert "segment:" not in serialized
    assert "footprint:" not in serialized
    assert "kicad_uuid" not in serialized
    for uuid in ("f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "tr-pwr", "tr-pwr-b", "fp-j1", "fp-j2"):
        assert uuid not in serialized
