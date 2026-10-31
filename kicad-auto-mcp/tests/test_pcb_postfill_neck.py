"""Post-fill neck estimate: the narrowest copper passage, measured where the walls face.

Every ring here is written the way KiCad saves a filled polygon: one keyholed ring with the
copper on its left, holes walked clockwise and joined to the outline by a bridge whose two
walks sit 2 nm apart.
"""
from __future__ import annotations

import math
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_postfill import (NECK_TOLERANCE_MM, _copper_boundary, _estimated_neck,
                                         analyze_postfill)

NM = 0.000002

# 20 x 10 outline; hole A (2..4, 4.05..6) bridged left at y 4.05; hole B (10..12, 4..6)
# bridged left at y 4.0 -- that bridge runs 0.05 mm under hole A.  The narrowest real passage
# is hole A to the left board edge: 2.0 mm.
TWO_HOLES = [
    (0, 0), (20, 0), (20, 10), (0, 10),
    (0, 4.05 + NM), (2, 4.05 + NM), (2, 6), (4, 6), (4, 4.05), (2, 4.05), (0, 4.05),
    (0, 4 + NM), (10, 4 + NM), (10, 6), (12, 6), (12, 4), (10, 4), (0, 4),
]


def test_rounding_back_steps_merge_into_one_vertex() -> None:
    ring = [(0.0, 0.0), (5.0, 0.0), (5.0 - NM, 0.0), (10.0, 0.5), (10.0, 2.0), (0.0, 2.0)]
    assert len(_copper_boundary(ring)) == 5


def test_wedge_tip_is_not_a_passage() -> None:
    # A 37 degree spike off a 10 mm square: copper near its tip is thin, but it is a dead end.
    ring = [(0.0, 0.0), (10.0, 0.0), (10.0, 4.0), (13.0, 5.0), (10.0, 6.0),
            (10.0, 10.0), (0.0, 10.0)]
    neck, _ = _estimated_neck(ring)
    assert neck >= 2.0


def test_hole_corner_pinch_is_measured_from_the_corner() -> None:
    # A diamond hole whose lower corner sits 0.19 mm above the board edge.  Its own edges meet
    # the edge at 45 degrees; only the ray fanned from the corner measures the 0.19 mm pinch.
    ring = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0),
            (0.0, 0.19 + NM), (5.0, 0.19 + NM), (4.0, 1.19), (5.0, 2.19), (6.0, 1.19),
            (5.0, 0.19), (0.0, 0.19)]
    neck, (x, y) = _estimated_neck(ring)
    assert neck == pytest.approx(0.19, abs=1e-5)
    assert x == pytest.approx(5.0, abs=1e-6) and 0 < y < 0.19


def _board_with_fill(points: list[tuple[float, float]]) -> str:
    pts = " ".join(f"(xy {x} {y})" for x, y in points)
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (net 0 "") (net 1 "GND")
      (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-gnd")
        (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2)
        (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
        (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10)))
        (filled_polygon (layer "B.Cu") (pts {pts})))
      (via (at 15 8) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "via-gnd")))'''


def test_postfill_reports_neck_value_location_and_method(tmp_path: Path) -> None:
    board = tmp_path / "fill.kicad_pcb"
    board.write_text(_board_with_fill(TWO_HOLES), encoding="utf-8")
    result = analyze_postfill(board, "GND")
    polygon = result["polygons"][0]
    assert polygon["estimated_minimum_neck_mm"] == pytest.approx(2.0, abs=1e-6)
    assert 0 < polygon["minimum_neck_at_mm"]["x_mm"] < 2
    assert polygon["neck_below_requirement"] is False
    assert result["findings"]["neck_count"] == 0 and result["status"] == "pass"
    assert result["evidence_quality"]["neck"] == "boundary_normal_thickness"
    # The persisted report is bound to the copper it measured, so a review can tell it is stale.
    from kicad_auto_mcp.core.hash_utils import file_sha256
    assert result["board_hash"] == file_sha256(board)

    # Fracture bridges joining the holes to the outline are not copper boundary: 18 ring
    # edges less the four walks of two bridges.
    boundary = _copper_boundary([(float(x), float(y)) for x, y in TWO_HOLES])
    assert len(boundary) == 14
    assert not any(abs(first[1] - second[1]) < 1e-9 and min(first[0], second[0]) == 0
                   and max(first[0], second[0]) in (2, 10) for first, second in boundary)


def test_postfill_neck_threshold_allows_chord_flattening(tmp_path: Path) -> None:
    # A strip filled at exactly min_thickness reads a few microns thin once KiCad flattens
    # its arcs; that is the fill engine's own tolerance, not a neck.
    width = 0.2 - NECK_TOLERANCE_MM / 2
    strip = [(0.0, 0.0), (5.0, 0.0), (5.0, 5.0 - width / 2), (6.0, 5.0 - width / 2),
             (6.0, 0.0), (11.0, 0.0), (11.0, 10.0), (6.0, 10.0), (6.0, 5.0 + width / 2),
             (5.0, 5.0 + width / 2), (5.0, 10.0), (0.0, 10.0)]
    board = tmp_path / "strip.kicad_pcb"
    board.write_text(_board_with_fill(strip), encoding="utf-8")
    polygon = analyze_postfill(board, "GND")["polygons"][0]
    assert polygon["estimated_minimum_neck_mm"] == pytest.approx(width, abs=1e-6)
    assert polygon["neck_below_requirement"] is False
    assert math.isclose(polygon["minimum_neck_at_mm"]["y_mm"], 5.0, abs_tol=width)


def test_compact_row_locates_a_neck_below_requirement(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.response_profiles import postfill_response
    dumbbell = [(0.0, 0.0), (5.0, 0.0), (5.0, 4.925), (6.0, 4.925), (6.0, 0.0), (11.0, 0.0),
                (11.0, 10.0), (6.0, 10.0), (6.0, 5.075), (5.0, 5.075), (5.0, 10.0), (0.0, 10.0)]
    board = tmp_path / "dumbbell.kicad_pcb"
    board.write_text(_board_with_fill(dumbbell), encoding="utf-8")
    full = analyze_postfill(board, "GND")
    assert full["status"] == "fail" and full["findings"]["neck_count"] == 1
    row = postfill_response(full, "compact")["polygons"][0]
    assert row["neck_below_requirement"] is True
    assert row["min_neck_mm"] == pytest.approx(0.15, abs=1e-6)
    assert 5.0 <= row["min_neck_at_mm"]["x_mm"] <= 6.0
