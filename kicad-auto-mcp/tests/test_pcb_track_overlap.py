"""Same-net collinear track overlap: commit-time skip/trim, report and cleanup (sc035hgs rework)."""

from __future__ import annotations

from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from board_fixtures import board_text
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.pcb.pcb_track_overlap import (collinear_overlap_report,
                                              plan_collinear_overlap_cleanup)
from kicad_auto_mcp.tools.pcb_workspace_tools import cleanup_pcb_workspace_track_overlaps
from kicad_auto_mcp.tools.pcb_read_tools import evaluate_pcb_track_overlaps

NETS = {9: "/CSI_DATA1N", 16: "/PWDN_CTRL_3V3", 17: "/SCL_1V8", 20: "/SDA_3V3", 3: "/1V8_DOVDD"}


def segment_id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, "kicad-auto-test-track:" + name))


def segment(uuid: str, net: int, start: tuple[float, float], end: tuple[float, float],
            width: float = 0.2, locked: bool = False) -> str:
    lock = " (locked yes)" if locked else ""
    return (f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width {width}){lock} '
            f'(layer "F.Cu") (net {net}) (uuid "{segment_id(uuid)}"))')


# Pre-fix geometry from the sc035hgs board.
CSI = [segment("dad47bff", 9, (129.2855, 84.2), (129.2855, 59.96775), 0.2258),
       segment("7a6e2b29", 9, (129.2855, 83.858523), (129.2855, 59.96775), 0.2258),
       segment("dd67baaa", 9, (129.2855, 84.2), (129.2855, 83.858523), 0.2258)]
OTHERS = [segment("e00c415b", 17, (126.75, 59.15), (126.75, 61.775)),
          segment("e4bae19a", 17, (126.75, 59.15), (126.75, 60.4)),
          segment("7ece1096", 16, (124.3, 77.925), (124.3, 75.9375)),
          segment("ffb6c330", 16, (124.3, 76.6), (124.3, 75.9375)),
          segment("25067b2f", 20, (139.5, 81.95), (140.25, 81.2)),
          segment("b3f58718", 20, (140.125, 81.325), (140.25, 81.2)),
          segment("cfc72c0d", 3, (142.1625, 74.8), (141.25, 75.7125), 0.25),
          segment("418bdaab", 3, (142.1625, 74.8), (142.1375, 74.825), 0.25)]


def write(tmp_path: Path, body: list[str]) -> Path:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(board_text(NETS, "\n  ".join(body), width=200, height=120), encoding="utf-8")
    return path


def tracks(board: Path) -> list[dict]:
    return read_pcb_graph(board)["objects"]["tracks"]


def add(net: int, start: list[float], end: list[float], width: float = 0.2, **extra) -> dict:
    return {"op": "add_track", "arguments": {"net": net, "layer": "F.Cu", "start": start,
                                             "end": end, "width_mm": width, **extra}}


def test_report_gives_summed_vs_union_length_for_the_sc035hgs_pairs(tmp_path: Path) -> None:
    report = collinear_overlap_report(tracks(write(tmp_path, CSI + OTHERS)))
    by_name = {net["net_name"]: net for net in report["nets"]}
    csi = by_name["/CSI_DATA1N"]
    assert csi["summed_length_mm"] == 48.4645 and csi["union_length_mm"] == 24.23225
    assert by_name["/SCL_1V8"]["overlap_mm"] == 1.25
    assert by_name["/1V8_DOVDD"]["overlap_mm"] == 0.035355
    assert set(by_name) == {"/CSI_DATA1N", "/SCL_1V8", "/PWDN_CTRL_3V3", "/SDA_3V3", "/1V8_DOVDD"}
    covered = {item["object_id"] for group in report["groups"] for item in group["covered"]}
    assert {f"segment:{segment_id(name)}" for name in
            ("e4bae19a", "ffb6c330", "b3f58718", "418bdaab", "7a6e2b29")} <= covered


def test_commit_skips_trims_and_splits_against_existing_copper(tmp_path: Path) -> None:
    board = write(tmp_path, [CSI[1]])  # 7a6e2b29 only
    result = write_board_operations(board, [
        add(9, [129.2855, 84.2], [129.2855, 59.96775], 0.2258),     # dad47bff: trim to the stub
        add(9, [129.2855, 70.0], [129.2855, 65.0], 0.2258),         # inside: skipped
        add(9, [129.2855, 70.0], [129.2855, 60.0], 0.3),            # wider: kept, reported
        add(17, [126.75, 59.15], [126.75, 60.4]),                   # SCL stem pair in one batch
        add(17, [126.75, 59.15], [126.75, 61.775]),
    ])
    assert result[0]["trimmed"]["pieces"] == [[[129.2855, 84.2], [129.2855, 83.858523]]]
    assert result[1]["outcome"] == "covered" and result[1]["covered_by"]
    assert "trimmed" not in result[2] and result[2]["overlaps_narrower_copper"]
    assert "trimmed" not in result[3]
    assert result[4]["trimmed"]["pieces"] == [[[126.75, 60.4], [126.75, 61.775]]]
    lengths = {net["net_name"]: net for net in collinear_overlap_report(
        [t for t in tracks(board) if t["width_mm"] < 0.3])["nets"]}
    assert lengths == {}  # same-width copper is exactly the union
    csi = sorted((t["start"]["y_mm"], t["end"]["y_mm"]) for t in tracks(board)
                 if t["net_name"] == "/CSI_DATA1N" and t["width_mm"] < 0.3)
    assert csi == [(83.858523, 59.96775), (84.2, 83.858523)]


def test_commit_splits_around_inner_copper_and_ignores_copper_removed_in_batch(tmp_path: Path) -> None:
    board = write(tmp_path, [segment("inner", 17, (0.0, 2.0), (0.0, 3.0)),
                             segment("doomed", 17, (5.0, 0.0), (5.0, 9.0)),
                             segment("fixed", 17, (8.0, 0.0), (8.0, 9.0), locked=False)])
    result = write_board_operations(board, [
        add(17, [0.0, 0.0], [0.0, 5.0]),
        add(17, [5.0, 1.0], [5.0, 4.0]),
        {"op": "remove_track", "target": {"kicad_uuid": segment_id("doomed")}},
        add(17, [8.0, 1.0], [8.0, 4.0], locked=True),               # locked is never absorbed
    ])
    assert result[0]["trimmed"]["pieces"] == [[[0.0, 0.0], [0.0, 2.0]], [[0.0, 3.0], [0.0, 5.0]]]
    assert len(result[0]["additional_object_ids"]) == 1
    assert "trimmed" not in result[1] and "skipped" not in result[1]
    assert "skipped" not in result[3]


def test_cleanup_plan_collapses_csi_to_union_and_keeps_locked(tmp_path: Path) -> None:
    locked = [segment("lockA", 20, (10.0, 0.0), (10.0, 5.0), locked=True),
              segment("lockB", 20, (10.0, 1.0), (10.0, 2.0), locked=True)]
    board = write(tmp_path, CSI + locked)
    plan = plan_collinear_overlap_cleanup(tracks(board))
    removed = {op["target"]["object_id"] for op in plan["operations"] if op["op"] == "remove_track"}
    assert removed == {f"segment:{segment_id(name)}" for name in ("7a6e2b29", "dd67baaa")}
    assert not [op for op in plan["operations"] if op["op"] == "add_track"]
    write_board_operations(board, plan["operations"])
    report = collinear_overlap_report(tracks(board))
    assert [net["net_name"] for net in report["nets"]] == ["/SDA_3V3"]  # the locked pair only


def test_locked_cover_keeps_an_existing_branch_node_on_write(tmp_path: Path) -> None:
    board = write(tmp_path, [segment("locked", 17, (10, 10), (20, 10), locked=True),
                             segment("other", 17, (10, 10), (18, 10)),
                             segment("anchor", 17, (10, 10), (15, 10)),
                             segment("branch", 17, (15, 10), (15, 14))])
    write_board_operations(board, plan_collinear_overlap_cleanup(tracks(board))["operations"])
    ids = {row["kicad_uuid"] for row in tracks(board)}
    assert ids == {segment_id(key) for key in ("locked", "anchor", "branch")}


def test_overlap_tools_report_and_clean_a_workspace(tmp_path: Path) -> None:
    from board_fixtures import clean_drc, workspace_candidate
    from kicad_auto_mcp.pcb.pcb_generation import create_workspace

    # A branch lands at the shorter stem's endpoint, midway along the covering track.
    branch = segment("branch", 17, (125.75, 60.4), (126.75, 60.4))
    board = write(tmp_path, CSI + OTHERS[:2] + [branch])
    report = evaluate_pcb_track_overlaps(str(board), max_groups=1)
    assert report["success"] and report["summary"]["overlap_group_count"] == 2
    assert report["groups_truncated"] == 1
    workspace = Path(create_workspace(board, tmp_path / "runs", "overlap")["workspace"])
    with clean_drc():
        preview = cleanup_pcb_workspace_track_overlaps(str(workspace), nets=["/SCL_1V8"])
        assert preview["success"] and preview["applied"] is False
        applied = cleanup_pcb_workspace_track_overlaps(str(workspace), nets=["/SCL_1V8"],
                                                       dry_run=False, response_profile="full")
    assert applied["success"] and applied["applied"] is True
    remaining = tracks(workspace_candidate(workspace))
    junction = {"x_mm": 126.75, "y_mm": 60.4}
    assert sum(junction in (track["start"], track["end"]) for track in remaining) == 3
    left = collinear_overlap_report(remaining)
    assert [net["net_name"] for net in left["nets"]] == ["/CSI_DATA1N"]
