from pathlib import Path
from runpy import run_path

from board_fixtures import board_text, track
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph


def test_coldfire_score_exposes_a_right_angle_between_on_axis_tracks(tmp_path):
    score_script = Path(__file__).parents[2] / "benchmarks/routing/coldfire_score.py"
    copper_metrics = run_path(str(score_script))["copper_metrics"]
    board = tmp_path / "corner.kicad_pcb"
    board.write_text(board_text({1: "signal"}, "\n".join((
        track(1, "F.Cu", (2, 2), (6, 2)),
        track(1, "F.Cu", (6, 2), (6, 6)),
    ))))
    metrics = copper_metrics(read_pcb_graph(board), check_junctions=True)
    assert metrics["off_angle_segments"] == 0
    gate = metrics["routing_style_gate"]
    assert gate["status"] == "fail"
    assert [corner["at"] for corner in gate["right_angle_bend"]] == [[6, 2]]
