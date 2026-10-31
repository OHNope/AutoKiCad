"""Board-level rule areas (``add_keepout_area``): written as KiCad keepout zones, read back as
graph keepouts, enforced by KiCad's own DRC and removable by ``remove_zone``."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_pcb_operations

BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "SIG")
  (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''

AREA = {"outline": [[5, 2], [15, 2], [15, 8], [5, 8]], "layers": ["F.Cu"],
        "forbid": {"tracks": True, "vias": True, "footprints": True}, "name": "under-module"}


def _board(tmp_path: Path) -> Path:
    board = tmp_path / "keepout.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    return board


def test_keepout_area_reads_back_with_its_policy_and_is_removable(tmp_path: Path) -> None:
    board = _board(tmp_path)
    created = apply_pcb_operations(board, [{"op": "add_keepout_area", "arguments": AREA}],
                                   dry_run=False, run_drc=False)
    uuid = created["operations"][0]["kicad_uuid"]
    [keepout] = read_pcb_graph(board)["objects"]["keepouts"]
    assert keepout["kicad_uuid"] == uuid and keepout["layers"] == ["F.Cu"]
    assert keepout["forbid"] == {"tracks": True, "vias": True, "pads": False,
                                 "copperpour": False, "footprints": True}
    assert read_pcb_graph(board)["objects"]["zones"] == []
    apply_pcb_operations(board, [{"op": "remove_zone", "target": {"kicad_uuid": uuid}}],
                         dry_run=False, run_drc=False)
    assert read_pcb_graph(board)["objects"]["keepouts"] == []


@pytest.mark.parametrize("arguments,message", [
    ({**AREA, "forbid": {}}, "forbid at least one"),
    ({**AREA, "layers": ["In1.Cu"]}, "copper layers"),
])
def test_keepout_area_refuses_an_empty_policy_or_a_foreign_layer(
        tmp_path: Path, arguments: dict, message: str) -> None:
    with pytest.raises(Exception, match=message):
        apply_pcb_operations(_board(tmp_path), [{"op": "add_keepout_area", "arguments": arguments}],
                             dry_run=False, run_drc=False)


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")
def test_kicad_drc_enforces_the_written_keepout(tmp_path: Path) -> None:
    from kicad_auto_mcp.core.cli import run_pcb_drc

    board = _board(tmp_path)
    apply_pcb_operations(board, [
        {"op": "add_keepout_area", "arguments": AREA},
        {"op": "add_track", "arguments": {"start": [1, 5], "end": [19, 5], "width_mm": 0.2,
                                          "layer": "F.Cu", "net": 1}},
    ], dry_run=False, run_drc=False)
    report = run_pcb_drc(board)["report"]
    # KiCad 10 parses the area and reports the track crossing it as items_not_allowed.
    assert [item["type"] for item in report["violations"]
            if item["severity"] == "error"] == ["items_not_allowed"]
