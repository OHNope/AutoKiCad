"""A stored plan stays applicable only while nothing within its rules' reach has changed."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_plan_region import (neighbourhood_digest, object_bbox,
                                                 plan_fits_candidate, plan_neighbourhood)

TRACK = [{"op": "add_track", "arguments": {"net": 1, "layer": "F.Cu", "width_mm": 0.2,
                                           "start": [0, 0], "end": [10, 0]}}]


def _foreign_via_at(y: float) -> dict:
    return {"objects": {"vias": [{"object_id": "via:foreign", "net": 2, "size_mm": 0.6,
                                  "position": {"x_mm": 5.0, "y_mm": y}}]}}


def test_a_foreign_via_moving_within_the_clearance_reach_invalidates_the_plan() -> None:
    region = plan_neighbourhood(TRACK, _foreign_via_at(7.0), reach_mm=5.0)
    assert neighbourhood_digest(_foreign_via_at(7.0), region) != \
        neighbourhood_digest(_foreign_via_at(3.0), region)
    assert neighbourhood_digest(_foreign_via_at(20.0), region) == \
        neighbourhood_digest(_foreign_via_at(16.0), region)


def test_a_plan_without_a_stamped_reach_is_bound_to_its_exact_board(tmp_path: Path) -> None:
    plan = {"context": {"board_hash": "sha256:" + "0" * 64}, "operations": TRACK}
    assert plan_fits_candidate(tmp_path, plan, tmp_path / "candidate.kicad_pcb") is False


def test_an_arc_box_reaches_the_extreme_inside_its_sweep() -> None:
    rise = 2.5 * math.sqrt(3)
    arc = {"start": {"x_mm": 5.0, "y_mm": 0.0}, "mid": {"x_mm": 2.5, "y_mm": rise},
           "end": {"x_mm": -2.5, "y_mm": rise}, "width_mm": 0.0}
    assert object_bbox("arcs", arc)[3] == pytest.approx(5.0)
