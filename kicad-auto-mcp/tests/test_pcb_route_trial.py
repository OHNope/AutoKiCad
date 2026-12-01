"""A repair trial advances the requested pad pair only on its isolated candidate."""
from pathlib import Path

import pytest

from board_fixtures import gnd_plane_four_layer_board, pad_grid_footprint
from kicad_auto_mcp.core.kicad_install import kicad_available
from kicad_auto_mcp.runtime.pcb_route_trial import route_trial
from kicad_auto_mcp.server import _copper_call


@pytest.mark.slow
@pytest.mark.skipif(not kicad_available(), reason="requires KiCad zone refill and DRC")
def test_trial_rejects_unrelated_progress_then_keeps_verified_target(tmp_path: Path) -> None:
    pads = [("1", -1.5, 0, 1, "GND"), ("2", 0, 0, 2, "SIG1"), ("3", 1.5, 0, 3, "SIG2")]
    board = gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("J1", 5, 7, pads),
                                       pad_grid_footprint("J2", 15, 13, pads))
    original = board.read_bytes()

    def trial(net: str) -> dict:
        return route_trial(board, tmp_path / "trials", ["J1.2", "J2.2"], "Test the escape",
                           [{"nets": [net], "selected_layers": ["F.Cu", "B.Cu"]}], _copper_call)

    wrong = trial("SIG2")
    assert wrong["net_reduction"] > 0 and not wrong["accepted"] and wrong["next_board"] == str(board)
    right = trial("SIG1")
    assert right["accepted"] and right["target_connected_after"] and Path(right["next_board"]).is_file()
    assert right["workspace"] != wrong["workspace"] and board.read_bytes() == original
