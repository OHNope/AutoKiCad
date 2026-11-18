"""High-speed via keepout and name/glob net references for per-net clearances."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb import pcb_routing_engine
from kicad_auto_mcp.pcb.pcb_routing import route_negotiated_signals
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_design_rules import resolve_net_clearances
from kicad_auto_mcp.pcb.pcb_routing_policy import resolve_high_speed_keepout

from board_fixtures import crossing_board  # net 1 HORIZONTAL, net 2 VERTICAL
from board_fixtures import routing_rules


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


def test_high_speed_keepout_resolves_codes_default_distance_and_exemptions(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(tmp_path))
    request, report = resolve_high_speed_keepout(graph, ["VERT*"], None, None)
    # No GND on this board: the default exemption is dropped, not an error.
    assert request == {"net_codes": [2], "distance_mm": pytest.approx(0.6), "exempt_net_codes": []}
    assert report["nets"] == ["VERTICAL"] and report["distance_source"] == "3x_widest_track"
    request, report = resolve_high_speed_keepout(graph, ["VERTICAL"], 1.5, ["HORIZONTAL"])
    assert request["distance_mm"] == 1.5 and request["exempt_net_codes"] == [1]
    assert resolve_high_speed_keepout(graph, None, None, None) == (None, None)
    with pytest.raises(ValueError):
        resolve_high_speed_keepout(graph, ["/CSI_*"], None, None)


def test_high_speed_keepout_reaches_the_engine_request(tmp_path: Path, monkeypatch) -> None:
    board = _board(tmp_path)
    seen: dict = {}

    def fake(method, params, *, timeout_s):
        seen.update(params)
        return {"success": False, "status": "stub", "operations": [], "nets": [], "metrics": {}}

    monkeypatch.setattr(pcb_routing_engine, "call", fake)
    keepout = {"net_codes": [2], "distance_mm": 1.0, "exempt_net_codes": []}
    route_negotiated_signals(board, [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]],
                             rules=routing_rules(board, 0.25, 0.2, high_speed_keepout=keepout))
    assert seen["rules"]["high_speed_keepout"] == keepout
