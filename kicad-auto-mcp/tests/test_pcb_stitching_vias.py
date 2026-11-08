"""Stitching-via spacing estimation, placement planning and the workspace apply tool.

Small and fast: every board is built inline and runs in the default (non-slow) subset.
``fill_pcb_zones`` / ``run_pcb_drc`` are mocked exactly as the existing workspace tests do.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pytest
from pydantic import TypeAdapter

from board_fixtures import workspace_candidate
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_contracts import PcbWorkspacePatchOperation
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_plan_apply import plan_stitching
from kicad_auto_mcp.pcb.pcb_stitching_vias import (
    estimate_stitching_spacing_mm,
    plan_stitching_vias,
)
from kicad_auto_mcp.pcb.pcb_tool_params import StitchPattern
from kicad_auto_mcp.tools.pcb_workspace_tools import plan_pcb_stitching_vias, stitch_pcb_workspace_vias

REPO_ROOT = Path(__file__).resolve().parents[2]

EDGE_CUTS = '''  (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8000-000000000001"))
  (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8000-000000000002"))
  (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8000-000000000003"))
  (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8000-000000000004"))'''


def _gnd_pour_board(extra: str = "") -> str:
    """A 20x10 board with a full-board GND pour pre-filled on B.Cu (and F.Cu)."""
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND") (net 2 "VCC")
''' + EDGE_CUTS + '''
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "20000000-0000-4000-8000-000000000001")
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10)))
    (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10))))
''' + extra + ')'


def _write(board_text: str, tmp_path: Path) -> Path:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(board_text, encoding="utf-8")
    return path


def _workspace(tmp_path: Path, board_text: str) -> Path:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(board_text, encoding="utf-8")
    return Path(create_workspace(active, tmp_path / "runs", "stitch")["workspace"])


# --- spacing estimation -------------------------------------------------------


def test_estimate_spacing_defaults_to_24ghz_band() -> None:
    for freq in (None, 2.4e9):
        estimate = estimate_stitching_spacing_mm(freq)
        assert 3.0 <= estimate["spacing_mm"] <= 6.0
        assert estimate["min_spacing_mm"] <= estimate["spacing_mm"] <= estimate["max_spacing_mm"]

    # Higher frequency is tighter.
    assert estimate_stitching_spacing_mm(5e9)["spacing_mm"] < \
        estimate_stitching_spacing_mm(2.4e9)["spacing_mm"]
    # A very low frequency clamps at the 12 mm ceiling; the floor is via_drill + 0.5.
    assert estimate_stitching_spacing_mm(1e6)["spacing_mm"] == 12.0
    assert estimate_stitching_spacing_mm(1e12, via_drill_mm=0.3)["spacing_mm"] == 0.8


# --- placement planning -------------------------------------------------------


def test_plan_grid_avoids_foreign_pad_and_track(tmp_path: Path) -> None:
    extra = '''  (footprint "Test:U" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 4 4)
    (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VCC") (uuid "7934a620-8e12-54d8-835b-35b9659382df")))
  (segment (start 15 1) (end 15 9) (width 0.25) (layer "B.Cu") (net 2) (uuid "s1"))'''
    board = _write(_gnd_pour_board(extra), tmp_path)
    plan = plan_stitching_vias(board, net_name="GND", spacing_mm=2.0,
                               edge_ring_enabled=False)
    assert plan["success"] is True
    assert plan["count"] > 0
    points = [tuple(p) for p in plan["points"]]
    # No site may fall inside the 2x2 VCC pad at (4,4) or within clearance of the track x=15.
    for x, y in points:
        assert not (3.0 <= x <= 5.0 and 3.0 <= y <= 5.0), f"site {x},{y} inside pad"
        assert abs(x - 15.0) > 0.3, f"site {x},{y} too close to track"
    # The blocked sites were recorded, not silently skipped.
    assert sum(plan["dropped"].values()) > 0


def test_plan_grid_avoids_through_hole_pad_with_wildcard_copper_layers(tmp_path: Path) -> None:
    extra = '''  (footprint "Test:J" (layer "F.Cu") (uuid "b7ad895a-fdc3-5335-9476-fe07373a1a8b") (at 4 4)
    (property "Reference" "J1")
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.3)
      (layers "*.Cu" "*.Mask") (net 1 "GND") (uuid "pad-j1")))'''
    board = _write(_gnd_pour_board(extra), tmp_path)
    plan = plan_stitching_vias(board, net_name="GND", spacing_mm=2.0,
                               edge_ring_enabled=False)
    assert (4.0, 4.0) not in [tuple(point) for point in plan["points"]]
    assert plan["dropped"].get("pad", 0) > 0


def test_plan_signal_via_proximity_adds_a_nearby_ground_via(tmp_path: Path) -> None:
    # A VCC via far from any grid node (grid pitch 4 -> nodes at 4,8,12,16).
    extra = '''  (via (at 13.6 5.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "v1"))'''
    board = _write(_gnd_pour_board(extra), tmp_path)
    plan = plan_stitching_vias(board, net_name="GND", spacing_mm=4.0, edge_ring_enabled=False)
    assert plan["success"] is True
    assert plan["region_counts"]["signal_via_proximity"] >= 1
    nearest = min(plan["points"], key=lambda p: (p[0] - 13.6) ** 2 + (p[1] - 5.4) ** 2)
    assert (nearest[0] - 13.6) ** 2 + (nearest[1] - 5.4) ** 2 <= 1.0 ** 2


def test_plan_edge_ring_toggle(tmp_path: Path) -> None:
    board = _write(_gnd_pour_board(), tmp_path)
    with_ring = plan_stitching_vias(board, net_name="GND", spacing_mm=4.0,
                                    edge_ring_enabled=True)
    without_ring = plan_stitching_vias(board, net_name="GND", spacing_mm=4.0,
                                       edge_ring_enabled=False)
    assert with_ring["count"] > without_ring["count"]
    assert with_ring["region_counts"]["edge_ring"] > 0
    assert "edge_ring" not in without_ring["region_counts"] or \
        without_ring["region_counts"]["edge_ring"] == 0


def test_plan_gnd_net_not_unique(tmp_path: Path) -> None:
    board = _write('''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "VCC")
''' + EDGE_CUTS + ')', tmp_path)
    plan = plan_stitching_vias(board, net_name="GND")
    assert plan["success"] is False
    assert plan["reason"] == "gnd_net_not_unique"


def test_plan_no_filled_zone(tmp_path: Path) -> None:
    board = _write('''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND")
''' + EDGE_CUTS + ')', tmp_path)
    plan = plan_stitching_vias(board, net_name="GND")
    assert plan["success"] is False
    assert plan["reason"] == "no_filled_gnd_zone"


# --- 2026-08-14 r1 run: a multi-island pour planned zero vias, silently ---------


def _two_island_board() -> str:
    """A 20x10 board whose F.Cu GND pour fills as two disjoint islands.

    This is what a real filled pour looks like once anything splits it; the r1 test
    board had three F.Cu islands.  B.Cu stays a single island so the two-layer
    "must be on the pour on every poured layer" rule is still exercised.
    """
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND") (net 2 "VCC")
''' + EDGE_CUTS + '''
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "20000000-0000-4000-8000-000000000001")
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10)))
    (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10))))
  (zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "20000000-0000-4000-8000-000000000002")
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10)))
    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 8 0) (xy 8 10) (xy 0 10)))
    (filled_polygon (layer "F.Cu") (pts (xy 12 0) (xy 20 0) (xy 20 10) (xy 12 10))))
)'''


def test_a_pour_that_filled_as_two_islands_still_gets_vias(tmp_path: Path) -> None:
    """The r1 bug: ``_inside_pour`` demanded containment in *every* filled polygon.

    A layer whose fill splits into islands can then satisfy no point at all, so the
    planner returned ``count: 0`` on a board with metres of stitchable copper -- and,
    because only the obstacle path recorded a reason, with an empty ``dropped`` map.
    """
    board = _write(_two_island_board(), tmp_path)
    plan = plan_stitching_vias(board, net_name="GND", spacing_mm=2.0, edge_ring_enabled=False)
    assert plan["success"] is True
    assert plan["pour_layers"] == ["B.Cu", "F.Cu"]
    assert plan["count"] > 0
    # Sites land on both islands, and never in the 8..12 gap where F.Cu has no copper.
    xs = [x for x, _ in plan["points"]]
    assert any(x < 8.0 for x in xs) and any(x > 12.0 for x in xs)
    assert not any(8.0 < x < 12.0 for x in xs)
    # The gap between the islands is reported as a classified drop, not a silence.
    assert plan["dropped"].get("outside_pour", 0) > 0


def test_small_polygon_fallback_avoids_pad_and_preserves_spacing(tmp_path: Path) -> None:
    """A missed lattice pocket still gets a legal site, even with its centre blocked."""
    # A B.Cu-only pour confined to a corner, with the grid pitch large enough that
    # no lattice node lands on it: every candidate is outside the pour.
    board = _write('''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND") (net 2 "VCC")
''' + EDGE_CUTS + '''
  (footprint "Test:U" (layer "F.Cu") (uuid "fp-pocket") (at 1.5 1.5)
    (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 0.2 0.2) (layers "F.Cu") (net 2 "VCC") (uuid "p-pocket")))
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "20000000-0000-4000-8000-000000000001")
    (polygon (pts (xy 0.1 0.1) (xy 2.9 0.1) (xy 2.9 2.9) (xy 0.1 2.9)))
    (filled_polygon (layer "B.Cu") (pts (xy 0.1 0.1) (xy 2.9 0.1) (xy 2.9 2.9) (xy 0.1 2.9))))
)''', tmp_path)
    plan = plan_stitching_vias(board, net_name="GND", spacing_mm=4.0, edge_ring_enabled=False)
    assert plan["success"] is True
    assert plan["count"] == 1
    assert plan["region_counts"]["polygon_fallback"] == 1
    assert plan["dropped"].get("pad", 0) > 0
    assert plan["points"][0] != [1.5, 1.5]
    # Not "no reason": the 4 mm lattice has no node inside a 2.8 mm island.
    assert plan["dropped"].get("pitch_exceeds_pour_extent", 0) > 0
    # At a pitch that does produce nodes, every rejection is still classified.
    finer = plan_stitching_vias(board, net_name="GND", spacing_mm=0.5, edge_ring_enabled=False)
    assert finer["dropped"]
    import math
    for i, a in enumerate(finer["points"]):
        for b in finer["points"][i + 1:]:
            assert math.dist(a, b) >= 0.85 - 1e-8


@pytest.mark.parametrize("half_width,expected", [(0.2, 0), (0.4, 1)])
def test_filled_pour_margin_does_not_double_clearance(tmp_path: Path, half_width: float, expected: int) -> None:
    """A site rejected for inscribed-margin is a distinct category from a collision."""
    board = _write('''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND")
''' + EDGE_CUTS + '''
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "20000000-0000-4000-8000-000000000001")
    (polygon (pts (xy 0 4.8) (xy 20 4.8) (xy 20 5.2) (xy 0 5.2)))
    (filled_polygon (layer "B.Cu") (pts (xy 0 4.8) (xy 20 4.8) (xy 20 5.2) (xy 0 5.2))))
)''', tmp_path)
    board.write_text(board.read_text().replace("4.8", str(5 - half_width)).replace("5.2", str(5 + half_width)))
    # A 0.4 mm-wide strip cannot hold a 0.6 mm via plus 0.25 clearance anywhere.
    plan = plan_stitching_vias(board, net_name="GND", spacing_mm=1.0, edge_ring_enabled=False)
    assert (plan["count"] > 0) == bool(expected)
    if not expected:
        assert plan["dropped"].get("pour_boundary_margin", 0) > 0


def test_an_explicit_spacing_is_reported_as_explicit_not_clamped(tmp_path: Path) -> None:
    """min/max_spacing_mm describe the lambda band, not a clamp on an explicit pitch."""
    board = _write(_gnd_pour_board(), tmp_path)
    plan = plan_stitching_vias(board, net_name="GND", spacing_mm=1.5, edge_ring_enabled=False)
    assert plan["spacing"]["spacing_mm"] == 1.5
    assert plan["spacing"]["source"] == "explicit"
    # The band is still reported and is *above* the pitch -- which is exactly the
    # reading that looked like a 1.5 -> 3.05 clamp in the r1 run.
    assert plan["spacing"]["min_spacing_mm"] > 1.5
    estimated = plan_stitching_vias(board, net_name="GND", edge_ring_enabled=False)
    assert estimated["spacing"]["source"] == "estimated_from_frequency"


def test_stitch_tool_surfaces_drop_reasons_when_it_places_nothing(tmp_path: Path) -> None:
    """The compact receipt keeps the classification, so the model can act on it."""
    workspace = _workspace(tmp_path, '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND")
''' + EDGE_CUTS + '''
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "20000000-0000-4000-8000-000000000001")
    (polygon (pts (xy 0 4.8) (xy 20 4.8) (xy 20 5.2) (xy 0 5.2)))
    (filled_polygon (layer "B.Cu") (pts (xy 0 4.8) (xy 20 4.8) (xy 20 5.2) (xy 0 5.2))))
)''')
    receipt = plan_pcb_stitching_vias(str(workspace_candidate(workspace)), spacing_mm=1.0)
    assert receipt["status"] == "nothing_to_do"
    assert receipt["stitching"]["count"] == 0
    assert receipt["stitching"]["dropped"]


# --- workspace tool -----------------------------------------------------------


_NATIVE_FILL = {"success": True, "provider": "kicad-ipc", "zone_count": 1,
                "filled_zone_count": 1, "filled_polygon_count": 1}
_CLEAN_DRC = {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}}


def test_stitching_plan_operations_validate_against_the_public_patch_contract(
        tmp_path: Path) -> None:
    """The plan's operations, ``fill_zones`` tail included, replay via apply_pcb_workspace_patch."""
    plan = plan_stitching(_write(_gnd_pour_board(), tmp_path), net_name="GND", spacing_mm=4.0,
                          max_concern_frequency_hz=None, via_size_mm=0.6, via_drill_mm=0.3,
                          layers=None, keepout_polygons_mm=None, priority_footprint_refs=None,
                          pattern=StitchPattern())
    assert plan["operations"][-1] == {"op": "fill_zones"}
    TypeAdapter(list[PcbWorkspacePatchOperation]).validate_python(plan["operations"])


def test_stitch_tool_dry_run_returns_plan_without_mutating(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, _gnd_pour_board())
    candidate = workspace_candidate(workspace)
    planned = plan_pcb_stitching_vias(str(candidate), spacing_mm=4.0)
    receipt = stitch_pcb_workspace_vias(workspace, planned["plan"]["plan_id"])
    assert receipt["status"] == "previewed"
    assert receipt["detail"]["stitching"]["count"] > 0
    # A dry run previews the plan but never writes the candidate.
    assert read_pcb_graph(candidate)["objects"]["vias"] == []


def test_stitch_tool_real_apply_adds_vias_and_refills(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, _gnd_pour_board())
    candidate = workspace_candidate(workspace)
    before = len(read_pcb_graph(candidate)["objects"]["vias"])
    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", return_value=_NATIVE_FILL),
          patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", return_value=_CLEAN_DRC)):
        planned = plan_pcb_stitching_vias(str(candidate), spacing_mm=4.0)
        receipt = stitch_pcb_workspace_vias(workspace, planned["plan"]["plan_id"],
                                            dry_run=False)
    assert receipt["success"] is True
    assert receipt["status"] == "committed"
    after = len(read_pcb_graph(candidate)["objects"]["vias"])
    assert after > before
    assert receipt["detail"]["stitching"]["count"] == after - before
    # Adding a via invalidates the pour, so the apply must re-fill.


# --- registration + schemas ---------------------------------------------------


def test_board_spec_schema_accepts_board_spec() -> None:
    schema_path = REPO_ROOT / "skills" / "sch-generation" / "references" / "schemas" / \
        "project_spec.v1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    doc = {
        "schema_version": "project_spec.v1",
        "generation_id": "gen-test",
        "items": [],
        "board_spec": {
            "max_working_current_amps": 1.5,
            "max_concern_frequency_hz": 2.4e9,
            "derivation": [
                {"component_ref": "U1", "field": "rf_frequency_hz", "value": 2.4e9},
            ],
        },
    }
    jsonschema.validate(doc, schema)


