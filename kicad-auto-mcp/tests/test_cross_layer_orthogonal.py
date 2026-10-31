"""Cross-layer orthogonal (perpendicular-crossing) routing cost.

Verifies the registry surface, the always-on quality-gate audit, and the
default byte-identical guarantee:

(a) `cross_layer_parallel_cost` / `cross_layer_parallel_window_mm` register in
    the `local_routing_cost` tier, default to 0.0 / 0.5, and a positive cost
    requires a positive window.
(b) the quality-gate measurement (`cross_layer_parallel_count` /
    `cross_layer_parallel_runs` in `evaluate_route_quality`) reports
    broadside-parallel runs across adjacent layers even at the default cost
    0.0, and reports nothing for an orthogonal crossing.
(c) routing with the default profile is byte-identical to routing with an
    explicitly zeroed `cross_layer_parallel_cost` — the step term is gated on
    `cost > 0`, so the new factors never perturb existing routes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_routing_review import evaluate_route_quality
from kicad_auto_mcp.pcb.pcb_style import (FACTORS, compile_style_profile,
                                      profile_from_factors)

from board_fixtures import routing_board


def _profile(factors: dict, profile_id: str = "cross_layer_test") -> dict:
    return profile_from_factors(factors, profile_id, "1.0.0", "user_request",
                                "targeted cross-layer test")


# --- registry ---------------------------------------------------------------

def test_cross_layer_factors_registered_and_validated() -> None:
    cost = FACTORS["cross_layer_parallel_cost"]
    window = FACTORS["cross_layer_parallel_window_mm"]
    assert cost.tier == "local_routing_cost"
    assert cost.default == 0.0
    assert cost.kind == "number"
    assert window.tier == "local_routing_cost"
    assert window.default == 0.5
    # A positive cost requires a positive window (mirrors parallel_trace_cost).
    with pytest.raises(ValueError, match="cross_layer_parallel_cost"):
        compile_style_profile(_profile({"cross_layer_parallel_cost": 5.0,
                                        "cross_layer_parallel_window_mm": 0.0}))
    compiled = compile_style_profile(_profile({"cross_layer_parallel_cost": 5.0,
                                               "cross_layer_parallel_window_mm": 0.5}))
    assert compiled["local_routing_costs"]["cross_layer_parallel_cost"] == 5.0
    assert compiled["local_routing_costs"]["cross_layer_parallel_window_mm"] == 0.5


# --- quality-gate audit (always on) ----------------------------------------

def _board_with_tracks(tracks: list[dict]) -> str:
    body = routing_board()
    segs = "\n".join(
        f'(segment (start {t["start"][0]} {t["start"][1]}) '
        f'(end {t["end"][0]} {t["end"][1]}) (width 0.25) '
        f'(layer "{t["layer"]}") (net {t["net"]}) (uuid "{t["uuid"]}"))'
        for t in tracks
    )
    # Insert the tracks before the closing parenthesis of the top-level form.
    return body.rstrip()[:-1] + "\n" + segs + "\n)"


def _write_board(tmp_path: Path, name: str, tracks: list[dict]) -> Path:
    board = tmp_path / f"{name}.kicad_pcb"
    board.write_text(_board_with_tracks(tracks), encoding="utf-8")
    return board


def test_quality_gate_reports_cross_layer_parallel_runs(tmp_path: Path) -> None:
    board = _write_board(tmp_path, "parallel", [
        {"start": [2.0, 2.0], "end": [8.0, 2.0], "layer": "F.Cu", "net": 1, "uuid": "t-f"},
        {"start": [2.0, 2.0], "end": [8.0, 2.0], "layer": "B.Cu", "net": 2, "uuid": "t-b"},
    ])
    result = evaluate_route_quality(board)
    report = result["cross_layer_parallel"]
    assert report["cross_layer_parallel_count"] >= 1, report
    run = report["cross_layer_parallel_runs"][0]
    assert sorted(run["layers"]) == ["B.Cu", "F.Cu"]
    assert run["parallel_length_mm"] >= 5.999
    # The metric is always reported, even at default cost 0.0.
    assert result["metrics"]["cross_layer_parallel_count"] >= 1


def test_quality_gate_reports_nothing_for_orthogonal_crossing(tmp_path: Path) -> None:
    board = _write_board(tmp_path, "orthogonal", [
        {"start": [5.0, 2.0], "end": [5.0, 8.0], "layer": "F.Cu", "net": 1, "uuid": "t-f"},
        {"start": [2.0, 5.0], "end": [8.0, 5.0], "layer": "B.Cu", "net": 2, "uuid": "t-b"},
    ])
    result = evaluate_route_quality(board)
    assert result["cross_layer_parallel"]["cross_layer_parallel_count"] == 0


# --- default routing is byte-identical -------------------------------------

