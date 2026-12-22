"""Name and glob net references for per-net clearances."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_design_rules import resolve_net_clearances

from board_fixtures import crossing_board  # net 1 HORIZONTAL, net 2 VERTICAL


def _board(tmp_path: Path) -> Path:
    board = tmp_path / "board.kicad_pcb"
    board.write_text(crossing_board(), encoding="utf-8")
    return board


def test_net_clearance_keys_resolve_names_and_globs_to_codes(tmp_path: Path) -> None:
    # A name key used to reach the sidecar verbatim, which only reads net codes, so the
    # rule was silently dropped.
    board = _board(tmp_path)
    resolved = resolve_net_clearances(board, 0.2, {"HORIZONTAL": 0.5, "VERT*": 0.4, "7": 0.9})
    assert resolved["net_clearances_mm"] == {"1": 0.5, "2": 0.4, "7": 0.9}
    with pytest.raises(ValueError, match="no net on this board matches"):
        resolve_net_clearances(board, 0.2, {"/CSI_*": 0.7})
