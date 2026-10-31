from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph


def zone_board(zone_layers: str, keepout_layers: str = '(layer "F.Cu")') -> str:
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (net 0 "") (net 2 "GND")
      (zone (net 2) (net_name "GND") {zone_layers} (uuid "pour")
        (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5) (xy 0 5))))
      (zone (net 0) (net_name "") {keepout_layers} (uuid "block")
        (keepout (tracks not_allowed) (vias not_allowed) (pads allowed)
          (copperpour not_allowed) (footprints not_allowed))
        (polygon (pts (xy 8 0) (xy 9 0) (xy 9 1) (xy 8 1)))))'''


def _zone(board: Path, zone_layers: str) -> dict:
    board.write_text(zone_board(zone_layers), encoding="utf-8")
    return read_pcb_graph(board)["objects"]["zones"][0]


@pytest.mark.parametrize(("spelling", "expected"), [
    ('(layer "B.Cu")', ["B.Cu"]),
    ('(layers "F.Cu" "B.Cu")', ["F.Cu", "B.Cu"]),
    ('(layers "F.Cu")', ["F.Cu"]),
])
def test_zone_layers_cover_both_kicad_spellings(tmp_path: Path, spelling: str,
                                                expected: list[str]) -> None:
    zone = _zone(tmp_path / "zone.kicad_pcb", spelling)

    assert zone["layers"] == expected
    assert zone["layer"] == expected[0]


def test_wildcard_zone_expands_against_board_copper_stack(tmp_path: Path) -> None:
    zone = _zone(tmp_path / "zone.kicad_pcb", '(layers "*.Cu")')

    assert zone["layers"] == ["F.Cu", "In1.Cu", "B.Cu"]


def test_keepout_layers_resolve_through_the_same_path(tmp_path: Path) -> None:
    board = tmp_path / "keepout.kicad_pcb"
    board.write_text(zone_board('(layer "F.Cu")', keepout_layers='(layers "*.Cu")'),
                     encoding="utf-8")
    keepout = read_pcb_graph(board)["objects"]["keepouts"][0]

    assert keepout["layers"] == ["F.Cu", "In1.Cu", "B.Cu"]
    assert keepout["layer"] == "F.Cu"
    assert keepout["forbid"] == {"tracks": True, "vias": True, "pads": False,
                                 "copperpour": True, "footprints": True}
