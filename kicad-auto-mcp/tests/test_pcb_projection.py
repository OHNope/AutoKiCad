"""PCB semantic diff: board-term changes are reported, re-save and re-segmentation noise is not."""

from __future__ import annotations

import subprocess
from pathlib import Path

from board_fixtures import board_text, pad_footprint, track
from kicad_auto_mcp.pcb.pcb_projection import diff_pcb_projections, pcb_projection
from kicad_auto_mcp.tools.pcb_read_tools import diff_pcb_boards


def _board(tmp_path: Path, name: str, nets: dict[int, str], body: list[str],
           setup: str = "(setup (pad_to_mask_clearance 0))") -> Path:
    path = tmp_path / name / "board.kicad_pcb"
    path.parent.mkdir(exist_ok=True)
    text = board_text(nets, "\n  ".join(body), width=20, height=10)
    path.write_text(text.replace("(setup (pad_to_mask_clearance 0))", setup), encoding="utf-8")
    return path


def _footprints(r5_y: float) -> list[str]:
    return [pad_footprint("p1", "R1", 2, 2, 1, "A"), pad_footprint("p2", "R2", 8, 2, 1, "A"),
            pad_footprint("p3", "R3", 2, 6, 2, "B"), pad_footprint("p4", "R4", 8, 6, 2, "B"),
            pad_footprint("p5", "R5", 14, r5_y, 3, "C"), pad_footprint("p6", "R6", 16, 8, 3, "C")]


def test_diff_reports_board_changes_and_ignores_resegmentation(tmp_path: Path) -> None:
    before = _board(tmp_path, "before", {1: "A", 2: "B", 3: "C"}, [
        *_footprints(2),
        track(1, "F.Cu", (2, 2), (5, 2)), track(1, "F.Cu", (5, 2), (8, 2))])
    after = _board(tmp_path, "after", {1: "A", 2: "B", 3: "CTRL"}, [
        *[item.replace('"C")', '"CTRL")') for item in _footprints(5)],
        track(1, "F.Cu", (2, 2), (8, 2)), track(2, "F.Cu", (2, 6), (8, 6))])

    diff = diff_pcb_projections(pcb_projection(before), pcb_projection(after))

    assert diff["electrical_equivalent"] is False and diff["routing_equivalent"] is False
    assert diff["netlist"] == {"nets_renamed": {"count": 1, "items": [
        {"before": "C", "after": "CTRL"}]}}
    assert diff["placement"]["changed"]["items"] == [
        {"ref": "R5", "position": [[14.0, 2.0], [14.0, 5.0]], "distance_mm": 3.0}]
    assert diff["routing"]["nets"]["items"] == [
        {"net": "B", "open": [1, 0], "joined": [["R3.1", "R4.1"]]}]
    # Net A's run went from two collinear pieces to one: not a copper change.
    assert diff["copper"]["nets"]["items"] == [
        {"net": "B", "length_mm": {"F.Cu": [0.0, 6.0]}, "region": [2.0, 6.0, 8.0, 6.0]}]


def test_kicad_upgrade_defaults_and_regenerated_teardrops_are_not_changes(tmp_path: Path) -> None:
    def teardrop(uuid: str, extra: str = "") -> str:
        return (f'(zone (net 1) (net_name "A") (layer "F.Cu") (uuid "{uuid}") '
                f'(name "$teardrop_padvia$") (attr (teardrop (type padvia))) '
                f'(fill yes (thermal_gap 0.5){extra}) '
                '(polygon (pts (xy 1 1) (xy 2 1) (xy 2 2))))')

    before = _board(tmp_path, "kicad9", {1: "A"}, [
        pad_footprint("p1", "R1", 2, 2, 1, "A"), teardrop("old"),
        '(zone (net 1) (net_name "A") (layer "B.Cu") (uuid "z1") (filled_areas_thickness no) '
        '(fill (thermal_gap 0.5) (island_removal_mode 1) (island_area_min 10)) '
        '(polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10))))'],
        setup="(setup (pad_to_mask_clearance 0) (tenting front back))")
    after = _board(tmp_path, "kicad10", {1: "A"}, [
        pad_footprint("p1", "R1", 2, 2, 1, "A"),
        teardrop("regenerated", " (island_removal_mode 0)"),
        '(zone (net 1) (net_name "A") (layer "B.Cu") (uuid "z1") '
        '(fill (thermal_gap 0.5) (island_removal_mode 1)) '
        '(polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10))))'],
        setup="(setup (pad_to_mask_clearance 0) (tenting (front yes) (back yes)) "
              "(covering (front no) (back no)) (capping no))")

    diff = diff_pcb_projections(pcb_projection(before), pcb_projection(after))
    assert diff["changed_layers"] == []


def test_diff_tool_reads_the_before_board_from_git(tmp_path: Path) -> None:
    board = _board(tmp_path, "project", {1: "A", 2: "B", 3: "C"}, _footprints(2))
    git = ["git", "-C", str(board.parent), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "board.kicad_pcb"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "placed"], check=True)
    board.write_text(board.read_text(encoding="utf-8").replace("(at 14 2)", "(at 14 4)"),
                     encoding="utf-8")

    result = diff_pcb_boards(str(board), before_git_ref="HEAD")

    assert result["success"] and result["before"] == "HEAD:board.kicad_pcb"
    assert result["changed_layers"] == ["placement"]
    assert result["placement"]["changed"]["items"][0]["ref"] == "R5"
    assert diff_pcb_boards(str(board))["success"] is False
