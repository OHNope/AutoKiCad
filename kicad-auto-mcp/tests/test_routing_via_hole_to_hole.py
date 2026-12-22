"""Via hole rules and net references: Python-side resolution.

* ``routing_design_rules`` carries Board Setup ``min_hole_to_hole`` and
  ``min_hole_clearance`` as two separate values, ``0.0`` (disabled) when absent.
* ``resolve_net_codes`` expands net names / ``net:<code>`` / bare codes to codes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_net_selection import resolve_net_codes
from kicad_auto_mcp.pcb.pcb_routing_rules import routing_design_rules


def _write(tmp_path: Path, body: str, name: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def test_routing_rules_carries_both_board_setup_hole_rules(tmp_path: Path) -> None:
    board = _write(tmp_path, "(kicad_pcb (version 20240108))", "board.kicad_pcb")
    _write(tmp_path, json.dumps({"board": {"design_settings": {"rules": {
        "min_hole_to_hole": 0.25, "min_hole_clearance": 0.2}}}}), "board.kicad_pro")
    rules = routing_design_rules(board)
    assert (rules["values"]["min_hole_to_hole_mm"], rules["values"]["min_hole_clearance_mm"]) \
        == (0.25, 0.2)
    assert rules["sources"]["min_hole_clearance_mm"] == "project_board_setup"

    _write(tmp_path, json.dumps({"board": {"design_settings": {"rules": {}}}}),
           "board.kicad_pro")
    values = routing_design_rules(board)["values"]
    assert (values["min_hole_to_hole_mm"], values["min_hole_clearance_mm"]) == (0.0, 0.0)


def test_resolve_net_codes_expands_names_references_and_codes(tmp_path: Path) -> None:
    # A minimal S-expr board: two pads on net 1 ("+3V3") and one on net 2 ("/usb_p").
    body = '''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "+3V3") (net 2 "/usb_p")
      (footprint "Test:P1" (layer "F.Cu") (uuid "f0e385e5-5c19-58c1-8556-108ef67956ce") (at 2 5)
        (property "Reference" "U1") (property "Value" "P1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"))
        (pad "2" smd rect (at 0 1) (size 1 1) (layers "F.Cu") (net 1 "+3V3") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))
      (footprint "Test:P2" (layer "F.Cu") (uuid "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e") (at 18 5)
        (property "Reference" "J1") (property "Value" "P2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "/usb_p") (uuid "f8c5a365-9d24-5137-9e3b-fb791001604a"))))'''
    board = tmp_path / "t.kicad_pcb"
    board.write_text(body, encoding="utf-8")
    assert resolve_net_codes(board, ["+3V3", "2", "net:2"]) == [1, 2]
    with pytest.raises(ValueError, match="no net on this board matches"):
        resolve_net_codes(board, ["not-a-net"])
