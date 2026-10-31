"""draw_pcb_workspace_board_outline(corner_radius_mm=...) on an axis-aligned rectangle."""

from __future__ import annotations

import math

import pytest

from kicad_auto_mcp.pcb.pcb_workspace_operations import _rounded_rectangle_operations


def test_rounded_rectangle_replaces_each_chamfer_with_a_tangent_arc() -> None:
    operations = _rounded_rectangle_operations([[0, 0], [60, 0], [60, 45], [0, 45]], 1.0, 0.05)

    octagon = operations[0]["arguments"]["outline"]
    removed = [op["target"]["kicad_uuid"] for op in operations if op["op"] == "remove_board_edge"]
    arcs = [op["arguments"] for op in operations if op["op"] == "add_board_outline_arc"]
    assert len(octagon) == 8 and len(arcs) == 4
    # Each removed edge is one of the drawn octagon's chamfers, and its arc keeps the same ends.
    uuids = operations[0]["arguments"]["uuids"]
    for index, arc in enumerate(arcs):
        edge = uuids.index(removed[index])
        assert [arc["start"], arc["end"]] == [octagon[edge], octagon[(edge + 1) % 8]]
    # The top-left arc bulges toward the corner at radius 1 from its centre (1, 1).
    mid = arcs[0]["mid"]
    assert math.isclose(math.dist(mid, (1, 1)), 1.0) and mid[0] < 1 and mid[1] < 1
    xs = [point[0] for point in octagon]
    ys = [point[1] for point in octagon]
    assert (min(xs), max(xs), min(ys), max(ys)) == (0, 60, 0, 45)


def test_rounded_corners_need_a_rectangle_that_fits_them() -> None:
    with pytest.raises(ValueError, match="axis-aligned rectangle"):
        _rounded_rectangle_operations([[0, 0], [60, 0], [50, 45], [0, 45]], 1.0, 0.05)
    with pytest.raises(ValueError, match="half the rectangle"):
        _rounded_rectangle_operations([[0, 0], [60, 0], [60, 4], [0, 4]], 3.0, 0.05)
