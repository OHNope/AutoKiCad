"""Route quality reports broadside-parallel runs across adjacent layers, never a crossing."""

from __future__ import annotations

from pathlib import Path

from kicad_auto_mcp.pcb.pcb_routing_review import evaluate_route_quality

from board_fixtures import routing_board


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
    assert result["metrics"]["cross_layer_parallel_count"] >= 1


def test_quality_gate_reports_nothing_for_orthogonal_crossing(tmp_path: Path) -> None:
    board = _write_board(tmp_path, "orthogonal", [
        {"start": [5.0, 2.0], "end": [5.0, 8.0], "layer": "F.Cu", "net": 1, "uuid": "t-f"},
        {"start": [2.0, 5.0], "end": [8.0, 5.0], "layer": "B.Cu", "net": 2, "uuid": "t-b"},
    ])
    result = evaluate_route_quality(board)
    assert result["cross_layer_parallel"]["cross_layer_parallel_count"] == 0


# --- default routing is byte-identical -------------------------------------
