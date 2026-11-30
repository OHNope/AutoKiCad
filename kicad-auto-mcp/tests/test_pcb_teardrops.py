"""Native copper saved by the workspace teardrop operation."""
from pathlib import Path

import pytest

from board_fixtures import create_zones, pad_footprint, track, with_project, workspace_candidate, write_board
from kicad_auto_mcp.core.geometry import point_in_polygon, polygon_edges, polygon_points, segment_box_distance
from kicad_auto_mcp.core.zone_fill import fill_pcb_zones
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_contracts import FillZonesArguments, FillZonesOperation
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.tools.pcb_workspace_tools import apply_pcb_workspace_patch


@pytest.mark.kicad
def test_pad_and_via_teardrops_fit_the_rule_and_follow_the_pour(tmp_path: Path) -> None:
    # The narrow track clears B at its full width. An unrestricted fillet at J1 would hit B.
    board = write_board(tmp_path, {0: "", 1: "A", 2: "B"}, "\n".join([
        pad_footprint("a1", "J1", 3, 7, 1, "A", size=1.6),
        pad_footprint("a2", "J2", 17, 7, 1, "A", size=1.6, layers="B.Cu"),
        pad_footprint("b1", "J3", 4.24, 7.56, 2, "B", size=0.18),
        track(1, "F.Cu", (3, 7), (10, 7)),
        '(via (at 10 7) (size 0.9) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))',
        track(1, "B.Cu", (10, 7), (17, 7)),
    ]), height=15)
    with_project(board, {})
    board.with_suffix(".kicad_dru").write_text('''(version 1)
(rule "A to B" (condition "(A.NetName == 'A' && B.NetName == 'B') || (A.NetName == 'B' && B.NetName == 'A')")
 (constraint clearance (min 0.30mm)))''')
    workspace = Path(create_workspace(board, tmp_path / "runs", "test")["workspace"])
    candidate = workspace_candidate(workspace)

    def switch(enabled: bool) -> dict:
        op = FillZonesOperation(op="fill_zones", arguments=FillZonesArguments(teardrops=enabled))
        result = apply_pcb_workspace_patch(str(workspace), [op], dry_run=False, run_drc=False)
        assert result["status"] == "committed", result
        assert result["validation"]["checks"]["drc"]["status"] == "verified"
        return result["detail"]["zone_fill"]

    assert switch(True)["filled_teardrop_count"] == 4
    zones = read_pcb_graph(candidate)["objects"]["zones"]
    assert sorted(z["layer"] for z in zones if z.get("teardrop_type") == "padvia") == [
        "B.Cu", "B.Cu", "F.Cu", "F.Cu"]
    for zone in (z for z in zones if z["layer"] == "F.Cu"):
        for fill in zone["filled_polygons"]:
            outline = polygon_points(fill["outline"])
            assert not point_in_polygon((4.24, 7.56), outline, include_boundary=True)
            assert min(segment_box_distance(a, b, (4.15, 7.47, 4.33, 7.65))
                       for a, b in polygon_edges(outline)) >= 0.30

    # J1 now connects directly to the new solid pour. Its old top-side contour must disappear.
    result = create_zones(workspace, [{"net_name": "A", "layer": "F.Cu", "pad_connection": "solid"}],
                          dry_run=False, run_drc=False)
    assert result.status == "committed"
    zones = read_pcb_graph(candidate)["objects"]["zones"]
    drops = [z for z in zones if z.get("teardrop_type")]
    assert sum(z["layer"] == "B.Cu" for z in drops) == 2
    assert all(p["x_mm"] > 6 for z in drops if z["layer"] == "F.Cu" for p in z["outline"])
    plane, = (z for z in zones if not z.get("teardrop_type"))
    assert switch(False)["teardrop_count"] == 0
    remaining, = read_pcb_graph(candidate)["objects"]["zones"]
    assert remaining["kicad_uuid"] == plane["kicad_uuid"] and remaining["filled"]


@pytest.mark.kicad
def test_project_track_end_teardrop_on_plain_refill(tmp_path: Path) -> None:
    board = write_board(tmp_path, {1: "A"}, "\n".join([
        track(1, "F.Cu", (2, 5), (8, 5), width=0.8), track(1, "F.Cu", (8, 5), (17, 5))]))
    with_project(board, {"board": {"design_settings": {"teardrop_parameters": [
        {"td_target_name": "td_track_end", "td_enabled": True}]}}})
    receipt = fill_pcb_zones(board)
    assert receipt["filled_teardrop_count"] == 1
    assert receipt["zones"][0]["teardrop_type"] == "track_end"
