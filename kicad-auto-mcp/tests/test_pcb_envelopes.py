from __future__ import annotations

import json
import math
from pathlib import Path

import jsonschema
import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.pcb.pcb_placement_geometry import (_envelope_inside_board, _envelope_polygons,
                                                   _envelopes_collide)
from kicad_auto_mcp.pcb.pcb_placement_constraints import _pad_position
from kicad_auto_mcp.pcb.pcb_layout import plan_pcb_layout
from kicad_auto_mcp.core.geometry import polygons_bbox


T_COURTYARD_LINES = """
        (fp_line (start -24 -27.75) (end -24 -6.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start -24 -6.75) (end -9.75 -6.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start -9.75 13.45) (end -9.75 -6.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start -9.75 13.45) (end 9.75 13.45) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start 9.75 -6.75) (end 9.75 13.45) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start 9.75 -6.75) (end 24 -6.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start 24 -27.75) (end -24 -27.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start 24 -6.75) (end 24 -27.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
"""


def envelope_board(courtyard: str = T_COURTYARD_LINES, rotation: int = 0,
                   include_fab: bool = True, include_pads: bool = True) -> str:
    fab = ('(fp_rect (start -9 -6) (end 9 13) (stroke (width 0.05) (type solid)) '
           '(fill none) (layer "F.Fab"))') if include_fab else ""
    pads = ('(pad "1" smd rect (at -8 0) (size 1 2) (layers "F.Cu") (net 1 "SIG"))\n'
            '        (pad "2" smd rect (at 8 0) (size 1 2) (layers "F.Cu") (net 1 "SIG"))') if include_pads else ""
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "SIG")
      (footprint "RF_Module:ESP32-S3-WROOM-1" (layer "F.Cu") (uuid "68029418-8ce2-5c4e-8030-ee7cb562b837") (at 50 50 {rotation})
        (property "Reference" "U1") (property "Value" "ESP32-S3-WROOM-1")
        {courtyard}
        {fab}
        {pads})
      (gr_line (start 0 0) (end 100 0) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
      (gr_line (start 100 0) (end 100 100) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
      (gr_line (start 100 100) (end 0 100) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
      (gr_line (start 0 100) (end 0 0) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts")))'''


def embedded_keepout_board() -> str:
    zone = '''        (zone
          (layers "F.Cu" "B.Cu")
          (uuid "e22fcffa-7b01-5547-8eca-85045f27e805")
          (hatch edge 0.508)
          (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed)
                   (copperpour not_allowed) (footprints not_allowed))
          (polygon (pts (xy 48 49) (xy 52 49) (xy 52 51) (xy 48 51))))'''
    needle = '        (pad "2" smd rect (at 8 0) (size 1 2) (layers "F.Cu") (net 1 "SIG"))'
    return envelope_board().replace(needle, needle + "\n" + zone)


def _footprint(graph: dict) -> dict:
    return graph["objects"]["footprints"][0]


def _area(points: list[dict[str, float]]) -> float:
    return abs(sum(points[index]["x_mm"] * points[(index + 1) % len(points)]["y_mm"] -
                   points[(index + 1) % len(points)]["x_mm"] * points[index]["y_mm"]
                   for index in range(len(points)))) / 2


def test_esp32_s3_wroom_t_courtyard_remains_concave(tmp_path: Path) -> None:
    board = tmp_path / "esp32.kicad_pcb"
    board.write_text(envelope_board(), encoding="utf-8")
    footprint = _footprint(read_pcb_graph(board))
    courtyard = footprint["envelopes"]["courtyard"]

    assert courtyard["status"] == "exact"
    assert courtyard["provenance"]["fact_domain"] == "footprint_file"
    assert footprint["envelopes"]["semantic_keepouts"] == []
    assert courtyard["local_bbox"] == {
        "min_x_mm": -24.0, "min_y_mm": -27.75, "max_x_mm": 24.0, "max_y_mm": 13.45,
    }
    polygon = courtyard["geometry"]["polygons"][0]
    assert len(polygon) == 8
    assert _area(polygon) == pytest.approx(48 * 21 + 19.5 * 20.2)
    assert _area(polygon) < 48 * 41.2


@pytest.mark.parametrize("rotation", [90, 270])
def test_courtyard_polygon_rotates_into_board_coordinates(tmp_path: Path, rotation: int) -> None:
    board = tmp_path / f"rotated-{rotation}.kicad_pcb"
    board.write_text(envelope_board(rotation=rotation), encoding="utf-8")
    courtyard = _footprint(read_pcb_graph(board))["envelopes"]["courtyard"]
    local = courtyard["geometry"]["polygons"][0]
    placed = courtyard["placed_geometry"]["polygons"][0]
    # KiCad angles are counter-clockwise as drawn and board files store y downwards, so the
    # stored angle turns clockwise in file coordinates.
    radians = math.radians(-rotation)
    expected = (50 + local[0]["x_mm"] * math.cos(radians) - local[0]["y_mm"] * math.sin(radians),
                50 + local[0]["x_mm"] * math.sin(radians) + local[0]["y_mm"] * math.cos(radians))
    assert (placed[0]["x_mm"], placed[0]["y_mm"]) == pytest.approx(expected)
    width = courtyard["bbox"]["max_x_mm"] - courtyard["bbox"]["min_x_mm"]
    height = courtyard["bbox"]["max_y_mm"] - courtyard["bbox"]["min_y_mm"]
    assert (width, height) == pytest.approx((48, 41.2) if rotation % 180 == 0 else (41.2, 48))


def test_embedded_footprint_keepout_is_local_and_follows_pose_mutation(tmp_path: Path) -> None:
    board = tmp_path / "embedded-keepout.kicad_pcb"
    board.write_text(embedded_keepout_board(), encoding="utf-8")
    graph = read_pcb_graph(board)
    footprint = _footprint(graph)
    assert len(footprint["footprint_keepouts"]) == 1
    keepout = footprint["footprint_keepouts"][0]
    assert keepout["coordinate_system"] == "footprint_local"
    assert keepout["outline"][0] == pytest.approx({"x_mm": -2.0, "y_mm": -1.0})
    assert keepout["placed_outline"][0] == pytest.approx({"x_mm": 48.0, "y_mm": 49.0})

    write_board_operations(board, [{"op": "rotate_footprint",
                                  "target": {"kicad_uuid": "68029418-8ce2-5c4e-8030-ee7cb562b837"},
                                  "arguments": {"rotation_deg": 90}}])
    rotated = _footprint(read_pcb_graph(board))["footprint_keepouts"][0]
    assert rotated["outline"][0] == pytest.approx({"x_mm": -2.0, "y_mm": -1.0})
    assert rotated["placed_outline"][0] == pytest.approx({"x_mm": 49.0, "y_mm": 52.0})


def test_rectangle_fab_and_pad_fallbacks_remain_available(tmp_path: Path) -> None:
    fab_board = tmp_path / "fab.kicad_pcb"
    fab_board.write_text(envelope_board(courtyard=""), encoding="utf-8")
    fab = _footprint(read_pcb_graph(fab_board))
    assert fab["placement_envelope"]["source"] == "fab"
    assert fab["placement_envelope"]["status"] == "exact"
    assert len(fab["placement_envelope"]["geometry"]["polygons"][0]) == 4

    pad_board = tmp_path / "pads.kicad_pcb"
    pad_board.write_text(envelope_board(courtyard="", include_fab=False), encoding="utf-8")
    pads = _footprint(read_pcb_graph(pad_board))
    assert pads["placement_envelope"]["source"] == "pad_envelope"
    assert pads["envelopes"]["land_pattern"]["status"] == "exact"
    assert len(pads["placement_envelope"]["geometry"]["polygons"]) == 2

    rectangle = ('(fp_rect (start -2 -1.5) (end 2 1.5) (stroke (width 0.05) (type solid)) '
                 '(fill none) (layer "F.CrtYd"))')
    rect_board = tmp_path / "rectangle.kicad_pcb"
    rect_board.write_text(envelope_board(courtyard=rectangle), encoding="utf-8")
    rect = _footprint(read_pcb_graph(rect_board))
    courtyard = rect["envelopes"]["courtyard"]
    assert rect["placement_envelope"]["source"] == "courtyard"
    assert courtyard["status"] == "exact"
    assert len(courtyard["geometry"]["polygons"]) == 1
    assert _area(courtyard["geometry"]["polygons"][0]) == pytest.approx(12.0)


def test_footprint_rotation_places_pads_clockwise_in_file_coordinates(tmp_path: Path) -> None:
    """A pad 8mm to the left of a footprint rotated 90 degrees sits 8mm *below* its origin.

    KiCad rotates counter-clockwise as drawn while the file's y axis points down. Applying the
    stored angle as a positive rotation mirrors pads about the footprint origin, which real
    boards expose as phantom disconnections on nets KiCad reports as fully routed.
    """
    board = tmp_path / "rotated.kicad_pcb"
    board.write_text(envelope_board(courtyard="", include_fab=False, rotation=90), encoding="utf-8")
    pads = {pad["number"]: pad for pad in read_pcb_graph(board)["objects"]["pads"]}
    assert pads["1"]["position"] == pytest.approx({"x_mm": 50.0, "y_mm": 58.0})
    assert pads["2"]["position"] == pytest.approx({"x_mm": 50.0, "y_mm": 42.0})


def test_layout_planner_places_geometry_where_the_graph_does(tmp_path: Path) -> None:
    """The planner legalizes its own transform of local geometry, then writes a pose to KiCad.

    If it disagrees with the graph's placed geometry, every rotated footprint is legalized as a
    mirrored copy of itself and the saved board looks nothing like what was checked.
    """
    board = tmp_path / "rotated.kicad_pcb"
    board.write_text(envelope_board(rotation=90), encoding="utf-8")
    graph = read_pcb_graph(board)
    footprint = _footprint(graph)
    pose = {"x_mm": footprint["position"]["x_mm"], "y_mm": footprint["position"]["y_mm"],
            "rotation_deg": footprint["rotation_deg"]}
    planner = _envelope_polygons(pose, footprint)
    placed = footprint["placement_envelope"]["placed_geometry"]["polygons"]
    assert [[pytest.approx((point["x_mm"], point["y_mm"])) for point in polygon]
            for polygon in placed] == planner
    for pad in graph["objects"]["pads"]:
        assert _pad_position(pad, pose) == pytest.approx(
            (pad["position"]["x_mm"], pad["position"]["y_mm"]))


def test_board_file_pad_angle_is_absolute_and_not_rotated_twice(tmp_path: Path) -> None:
    """KiCad writes board pad angles already rotated with the footprint.

    A 1x2 pad on a footprint placed at 90 degrees is stored as (at ... 90); its placed land
    pattern must measure 2mm along x and 1mm along y. Treating the stored angle as a local
    angle rotates it again to 180 degrees and silently restores the unrotated 1x2 extent.
    """
    board = tmp_path / "rotated_pads.kicad_pcb"
    board.write_text(envelope_board(courtyard="", include_fab=False, rotation=90)
                     .replace('(at -8 0) (size 1 2)', '(at -8 0 90) (size 1 2)')
                     .replace('(at 8 0) (size 1 2)', '(at 8 0 90) (size 1 2)'), encoding="utf-8")
    graph = read_pcb_graph(board)
    pad = graph["objects"]["pads"][0]
    assert pad["rotation_deg"] == 90 and pad["local_rotation_deg"] == 0
    polygon = _footprint(graph)["envelopes"]["land_pattern"]["placed_geometry"]["polygons"][0]
    width = max(point["x_mm"] for point in polygon) - min(point["x_mm"] for point in polygon)
    height = max(point["y_mm"] for point in polygon) - min(point["y_mm"] for point in polygon)
    assert (round(width, 6), round(height, 6)) == (2.0, 1.0)


def test_bbox_is_only_broad_phase_for_concave_collision() -> None:
    t_polygon = [[(-24, -27.75), (-24, -6.75), (-9.75, -6.75), (-9.75, 13.45),
                  (9.75, 13.45), (9.75, -6.75), (24, -6.75), (24, -27.75)]]
    in_bbox_gap = [[(15, 0), (18, 0), (18, 3), (15, 3)]]
    in_antenna = [[(15, -12), (18, -12), (18, -9), (15, -9)]]

    assert polygons_bbox(t_polygon) == (-24, -27.75, 24, 13.45)
    assert polygons_bbox(in_bbox_gap) == (15, 0, 18, 3)
    assert not _envelopes_collide(t_polygon, in_bbox_gap)
    assert _envelopes_collide(t_polygon, in_antenna)


def test_exact_concave_envelope_can_fit_matching_concave_board() -> None:
    polygon = [(-24, -27.75), (-24, -6.75), (-9.75, -6.75), (-9.75, 13.45),
               (9.75, 13.45), (9.75, -6.75), (24, -6.75), (24, -27.75)]
    board_bbox = {"min_x_mm": -24, "min_y_mm": -27.75, "max_x_mm": 24, "max_y_mm": 13.45}
    assert _envelope_inside_board([polygon], board_bbox, polygon, clearance=0)


@pytest.mark.parametrize("bad_courtyard, expected_status", [
    # A degenerate arc cannot be sampled at all, so its geometry is unreadable.
    ('(fp_arc (start 0 0) (mid 0 0) (end 0 0) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))',
     "unsupported"),
    # A single arc samples into an open contour: readable, but not a usable closed courtyard.
    ('(fp_arc (start 0 0) (mid 1 1) (end 2 0) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))',
     "degraded"),
    ('(fp_line (start 0 0) (end 2 0) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))',
     "degraded"),
])
def test_complex_courtyard_is_explicit_and_layout_fails_closed(
        tmp_path: Path, bad_courtyard: str, expected_status: str) -> None:
    board = tmp_path / "unsupported.kicad_pcb"
    board.write_text(envelope_board(courtyard=bad_courtyard), encoding="utf-8")
    footprint = _footprint(read_pcb_graph(board))
    assert footprint["placement_envelope"]["source"] == "courtyard"
    assert footprint["placement_envelope"]["status"] == expected_status
    assert footprint["placement_envelope"]["geometry"] is None
    with pytest.raises(ValueError, match="unsupported courtyard geometry"):
        plan_pcb_layout(board, force_iterations=0, anneal_iterations=0, board_outline_source="existing_saved_edge_cuts")


def test_pcb_graph_serialization_roundtrip_and_schema_validation(tmp_path: Path) -> None:
    board = tmp_path / "schema.kicad_pcb"
    board.write_text(envelope_board(), encoding="utf-8")
    graph = read_pcb_graph(board)
    roundtripped = json.loads(json.dumps(graph, sort_keys=True))
    assert roundtripped == graph

    schema_path = (Path(__file__).parents[2] / "docs/contracts/pcb-generation/schemas/pcb_graph.v1.schema.json")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(roundtripped)


def test_a_round_courtyard_is_laid_out_as_its_polygon(tmp_path: Path) -> None:
    # MountingHole_3mm: a circular courtyard, polygonized within a stated tolerance.
    board = tmp_path / "round.kicad_pcb"
    board.write_text(envelope_board(
        courtyard='(fp_circle (center 0 0) (end 3.25 0) (stroke (width 0.05) (type solid)) '
                  '(fill none) (layer "F.CrtYd"))', include_fab=False, include_pads=False),
        encoding="utf-8")
    assert _footprint(read_pcb_graph(board))["placement_envelope"]["status"] == "degraded"

    plan = plan_pcb_layout(board, force_iterations=0, anneal_iterations=0,
                           board_outline_source="existing_saved_edge_cuts")

    assert plan["success"], plan
