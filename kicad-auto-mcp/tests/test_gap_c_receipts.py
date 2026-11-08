"""Gap C: compact receipts for preview/postfill, filled-copper connectivity, scoped DRC cross-check."""

from __future__ import annotations

import json
from pathlib import Path

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_postfill import analyze_postfill
from kicad_auto_mcp.pcb.pcb_routing_gates import record_drc_evidence
from kicad_auto_mcp.pcb.response_profiles import postfill_response
from board_fixtures import PLACEMENT_BOARD
from kicad_auto_mcp.tools.pcb_connectivity_tools import check_pcb_target_pad_connectivity, report_pcb_open_connections
from kicad_auto_mcp.tools.pcb_displacement_tools import preview_pcb_placement


def _pad(uuid: str, ref: str, x: float, y: float, net: int, name: str) -> str:
    return (f'(footprint "T:P" (layer "F.Cu") (uuid "fp-{uuid}") (at {x} {y})'
            f' (property "Reference" "{ref}")'
            f' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net {net} "{name}")'
            f' (uuid "{uuid}")))')


def _zone(uuid: str, net: int, name: str, layer: str, box: tuple[float, float, float, float]) -> str:
    x0, y0, x1, y1 = box
    pts = f"(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))"
    return (f'(zone (net {net}) (net_name "{name}") (layer "{layer}") (uuid "{uuid}")'
            f' (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2)'
            f' (fill yes) (polygon {pts}) (filled_polygon (layer "{layer}") {pts}))')


def _four_layer_board(tmp_path: Path, *, plane: bool = True) -> Path:
    """+3V3 pads reach an In2.Cu plane only through F.Cu stubs and through vias.

    GND has a via-stitched In1.Cu pour (no pad centre inside it), an F.Cu strip that
    touches a GND pad only by its edge, and one genuinely isolated In1.Cu scrap.
    """
    body = [
        _pad("p1", "C1", 5, 5, 1, "+3V3"), _pad("p2", "C2", 15, 5, 1, "+3V3"),
        '(segment (start 5 5) (end 5 7) (width 0.25) (layer "F.Cu") (net 1) (uuid "s1"))',
        '(segment (start 15 5) (end 15 7) (width 0.25) (layer "F.Cu") (net 1) (uuid "s2"))',
        '(via (at 5 7) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v1"))',
        '(via (at 15 7) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v2"))',
        _pad("g1", "C3", 10, 2, 2, "GND"),
        '(via (at 10 8) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "v3"))',
        _zone("z-gnd-in1", 2, "GND", "In1.Cu", (2, 6, 18, 9)),
        _zone("z-gnd-strip", 2, "GND", "F.Cu", (10.5, 1.8, 13, 2.2)),
        _zone("z-gnd-scrap", 2, "GND", "In1.Cu", (15, 1, 17, 2)),
        _pad("s1", "J1", 3, 3, 3, "SIG"), _pad("s2", "J2", 17, 3, 3, "SIG"),
    ]
    if plane:
        body.append(_zone("z-3v3", 1, "+3V3", "In2.Cu", (2, 6, 18, 9)))
    text = f'''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (2 "In1.Cu" signal) (4 "In2.Cu" signal) (31 "B.Cu" signal)
          (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "+3V3") (net 2 "GND") (net 3 "SIG")
  {chr(10).join(body)}
  (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''
    path = tmp_path / "candidate.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return path


def test_inner_plane_vias_join_pad_components(tmp_path: Path) -> None:
    board = _four_layer_board(tmp_path)
    result = report_pcb_open_connections(str(board), artifact_backed=False)
    assert "+3V3" not in {row["net_name"] for row in result["by_net"]}
    assert check_pcb_target_pad_connectivity(str(board), "C1.1", "C2.1")["connected"] is True

    (tmp_path / "bare").mkdir()
    without_plane = _four_layer_board(tmp_path / "bare", plane=False)
    bare = report_pcb_open_connections(str(without_plane), nets=["+3V3"],
                                              artifact_backed=False)
    assert bare["open_connection_count"] == 1


def test_filtered_cross_check_ignores_drc_opens_outside_the_filter(tmp_path: Path) -> None:
    board = _four_layer_board(tmp_path)
    board_hash = str(read_pcb_graph(board)["source"]["sha256"])
    record_drc_evidence(board.parent, board_hash, [{"netname": "SIG"}, {"netname": "OTHER"}])
    filtered = report_pcb_open_connections(str(board), nets=["SIG"], artifact_backed=False)
    assert filtered["drc_cross_check"]["status"] == "agree"
    unfiltered = report_pcb_open_connections(str(board), artifact_backed=False)
    assert unfiltered["drc_cross_check"]["status"] == "disagree"
    assert unfiltered["drc_cross_check"]["drc_only_nets"] == ["OTHER"]


def test_postfill_island_means_no_electrical_contact_and_compact_drops_outlines(
        tmp_path: Path) -> None:
    board = _four_layer_board(tmp_path)
    full = analyze_postfill(board, "GND")
    islands = {(item["layer"], item["area_mm2"]) for item in full["polygons"] if item["island"]}
    # Via-stitched In1.Cu pour and the edge-touching F.Cu strip are connected; only the scrap is not.
    assert islands == {("In1.Cu", 2.0)}
    assert full["findings"]["island_count"] == 1

    compact = postfill_response(full, "compact")
    assert set(compact["polygons"][0]) >= {"layer", "zone_alias", "area_mm2", "island",
                                           "served_pad_count", "min_neck_mm"}
    assert all("outline" not in row for row in compact["polygons"])
    assert "return_paths" not in compact
    # Return coverage is judged for signal nets only; the +3V3 stubs are power.
    assert not compact.get("return_paths_by_net")
    assert compact["findings"] == full["findings"]


def test_preview_compact_is_small_and_uses_project_netclass_width(tmp_path: Path) -> None:
    board = tmp_path / "candidate.kicad_pcb"
    board.write_text(PLACEMENT_BOARD, encoding="utf-8")
    project = {"net_settings": {"classes": [{"name": "Default", "track_width": 0.3,
                                             "clearance": 0.2}]}}
    # Two projects in the directory: the dot-prefixed projection cannot guess its sibling.
    for name in ("candidate.kicad_pro", "entry.kicad_pro"):
        (tmp_path / name).write_text(json.dumps(project), encoding="utf-8")
    operations = [
        {"op": "move_footprint", "target": {"kicad_uuid": "d1cced84-70ae-538d-b309-025ef509282c"}, "arguments": {"position": [6, 20]}},
        {"op": "rotate_footprint", "target": {"kicad_uuid": "d1cced84-70ae-538d-b309-025ef509282c"}, "arguments": {"rotation_deg": 90}},
    ]
    compact = preview_pcb_placement(str(board), operations, clearance_mm=0.25)
    full = preview_pcb_placement(str(board), operations, clearance_mm=0.25,
                                        response_profile="full")
    assert compact["response_profile"] == "compact"
    assert {"verdict", "gate", "collisions", "fanout_sealed", "distance",
            "moved_footprints"} <= set(compact)
    assert "placement_validation" not in compact
    assert compact["collisions"] and {"first", "second", "shortfall_mm"} <= set(compact["collisions"][0])
    moved = compact["moved_footprints"][0]
    assert moved["reference"] == "U1" and "pads_before" not in moved and moved["pads_after"]
    assert len(json.dumps(compact)) < len(json.dumps(full)) / 2
    assert compact["fanout_sealed"]["scalar_track_width_source"] == "project_netclass"
    assert "pads_before" in full["moved_footprints"][0]
