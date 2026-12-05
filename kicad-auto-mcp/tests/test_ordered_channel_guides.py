import math
from pathlib import Path
from runpy import run_path

import pytest

from kicad_auto_mcp.pcb.pcb_route_guides import guides_request
from kicad_auto_mcp.pcb.pcb_tool_params import RouteGuides


def test_ordered_channel_keeps_pitch_through_a_turn_and_refuses_a_narrow_entrance():
    script = Path(__file__).parents[2] / "benchmarks/routing/ordered_guides.py"
    build = run_path(str(script))["ordered_guides"]
    args = (["A", "B", "C"], [(0, 0), (4, 0), (7, 3)], "F.Cu", 0.20, 0.15, 0.15)
    # Three tracks, two lane gaps, and clearance to copper at both walls.
    with pytest.raises(ValueError, match="between obstacles"):
        build(*args, 1.19, 0.10)
    guides = build(*args, 1.20, 0.10)
    graph = {"objects": {"nets": [{"code": i, "name": n} for i, n in enumerate(args[0], 1)]}}
    request = guides_request(graph, RouteGuides(**guides).model_dump(), set())
    lanes = {row["net"]: row["polyline_mm"] for row in request["corridors"]}
    for left, right in ((lanes[1], lanes[2]), (lanes[2], lanes[3])):
        for segment, (nx, ny) in enumerate(((0, 1), (-math.sqrt(0.5), math.sqrt(0.5)))):
            for start, end in zip(left[segment:segment + 2], right[segment:segment + 2]):
                pitch = (end[0] - start[0]) * nx + (end[1] - start[1]) * ny
                assert pitch == pytest.approx(0.35, abs=1e-6)
