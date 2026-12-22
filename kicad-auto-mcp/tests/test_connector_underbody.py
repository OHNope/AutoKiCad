"""Copper under a connector body (user rule 2026-10-31): reported at ``should``, never blocking."""

from __future__ import annotations

from pathlib import Path

from kicad_auto_mcp.pcb.pcb_connector_underbody import detect_connector_underbody
from kicad_auto_mcp.tools import pcb_routing_review_tools
from board_fixtures import gnd_plane_four_layer_board, pad_grid_footprint


def _segment(uuid: str, a: tuple[float, float], b: tuple[float, float], layer: str, net: int) -> str:
    return (f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.2) (layer "{layer}") '
            f'(net {net}) (uuid "{uuid}"))')


def _board_with_crossing(tmp_path: Path) -> Path:
    connector = pad_grid_footprint("J1", 10, 10, [("1", -1.0, 0, 2, "SIG1"), ("2", 1.0, 0, 3, "SIG2")])
    connector = connector[:-1] + ' (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "fab")))'
    return gnd_plane_four_layer_board(tmp_path, connector,
                                      _segment("t-front", (6, 11.5), (14, 11.5), "F.Cu", 4))


def test_component_side_copper_under_a_connector_body_is_reported_by_net(tmp_path: Path) -> None:
    # J1: two SMD pads in a 4 x 4 mm F.Fab body.  +3V3 crosses the body on F.Cu (another net:
    # reported) and on B.Cu (not a pair: fine); SIG1 leaves its pad backwards under the body.
    connector = pad_grid_footprint("J1", 10, 10, [("1", -1.0, 0, 2, "SIG1"), ("2", 1.0, 0, 3, "SIG2")])
    connector = connector[:-1] + ' (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "fab")))'
    board = gnd_plane_four_layer_board(
        tmp_path, connector,
        _segment("t-front", (6, 11.5), (14, 11.5), "F.Cu", 4),
        _segment("t-back", (6, 11.0), (14, 11.0), "B.Cu", 4),
        _segment("t-own", (9, 10), (9, 6), "F.Cu", 2))

    assert detect_connector_underbody(board, None, set())["evidence"].status == "unavailable"
    report = detect_connector_underbody(board, ["J1"], set())
    rows = {(row["net_name"], row["layer"]): row for row in report["findings"]}
    assert set(rows) == {("+3V3", "F.Cu"), ("SIG1", "F.Cu")}
    assert rows[("+3V3", "F.Cu")]["own_net"] is False and rows[("SIG1", "F.Cu")]["own_net"] is True
    # SIG1 counts only from its pad field's edge (pad top 9.7 - 0.25 margin) to the body edge (8).
    assert abs(rows[("SIG1", "F.Cu")]["length_mm"] - 1.45) < 0.06
    assert all(row["severity"] == "should" for row in report["findings"])


def test_route_quality_reports_the_underbody_verdict_for_the_board_it_read(tmp_path: Path,
                                                                           monkeypatch) -> None:
    # rec11/rec12: the tool judged the evidence against an empty state, so a board-bound
    # finding always read unavailable / evidence_stale.
    board = _board_with_crossing(tmp_path)
    monkeypatch.setattr(pcb_routing_review_tools, "evaluate_route_quality",
                        lambda *args, **kwargs: {"success": True, "schema_version": "stub"})
    monkeypatch.setattr(pcb_routing_review_tools, "board_connector_underbody",
                        lambda path, pairs=None: detect_connector_underbody(path, ["J1"], set()))
    result = pcb_routing_review_tools.evaluate_pcb_route_quality(
        str(board), response_profile="full", artifact_backed=False)
    assert result["validation"]["checks"]["connector_underbody"]["status"] == "rejected"
