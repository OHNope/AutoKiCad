"""KiCad's own re-save keeps every UUID on a board kicad-auto wrote.

KiCad 10.0.5 re-issues nothing when it loads and saves a board, not even duplicated UUIDs.
It only re-sorts each footprint's graphics by board position, so after a rotation a line diff
looks as if fp_line UUIDs changed.  What does change in the GUI is the UUID of a footprint's
four mandatory fields, because FOOTPRINT's copy constructor (undo/redo) gives them fresh ones;
kicad-auto addresses fields by reference and name, never by those UUIDs.
"""

from __future__ import annotations

import collections
import shutil
from pathlib import Path

import pytest

from kicad_auto_mcp.core.cli import resave_pcb_native
from kicad_auto_mcp.pcb.pcb_board import load_board, node_uuid, read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_pcb_operations
from kicad_auto_mcp.core.sexpr_lite import child as _child, children as _children

FIXTURE = Path(__file__).parent / "fixtures" / "tutorial-49f08751.kicad_pcb"


def _footprint_child_uuids(board: Path) -> dict[str, collections.Counter]:
    return {node_uuid(node): collections.Counter(node_uuid(child) for child in node[1:]
                                             if isinstance(child, list) and _child(child, "uuid"))
            for node in _children(load_board(board), "footprint")}


def _object_ids(board: Path) -> dict[str, set[str]]:
    objects = read_pcb_graph(board)["objects"]
    return {kind: {item["object_id"] for item in objects[kind]}
            for kind in ("footprints", "pads", "tracks", "vias", "zones")}


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")
def test_kicad_resave_keeps_the_uuids_of_a_board_kicad_auto_edited(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    shutil.copyfile(FIXTURE, board)
    by_reference = {item["reference"]: item["kicad_uuid"]
                    for item in read_pcb_graph(board)["objects"]["footprints"]}
    apply_pcb_operations(board, [
        {"op": "move_footprint", "target": {"kicad_uuid": by_reference["C2"]},
         "arguments": {"position": [124.0, 99.5]}},
        {"op": "rotate_footprint", "target": {"kicad_uuid": by_reference["C5"]},
         "arguments": {"rotation_deg": 180}},
        {"op": "move_footprint_field", "target": {"kicad_uuid": by_reference["R3"]},
         "arguments": {"field": "Reference", "position": [116.5, 108.3]}},
    ], dry_run=False, run_drc=False)
    resaved = tmp_path / "resaved.kicad_pcb"
    resaved.write_bytes(resave_pcb_native(board))

    assert _footprint_child_uuids(resaved) == _footprint_child_uuids(board)
    assert _object_ids(resaved) == _object_ids(board)
