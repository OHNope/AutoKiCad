"""Incremental routing joins two copper islands at their cheapest ends, not their nearest pads.

sc035hgs 3V3 (2026-10-08): the J1 side ended in B.Cu at (153,109) and R28.2's island carried a
B.Cu stub to (156,108.408), three millimetres apart, yet the router re-drew the J1 path from the
J1.1 pad and dropped a via onto R28.2 because the nearest pad pair was always tried first.
"""

from __future__ import annotations

from pathlib import Path

from board_fixtures import pad_footprint, track, write_board
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes


def _via(x: float, y: float, tag: str) -> str:
    return (f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) '
            f'(uuid "{tag}"))')


def test_islands_join_through_their_own_copper_without_a_via(tmp_path: Path) -> None:
    body = "\n  ".join([
        pad_footprint("a", "J1", 2, 5, 1, "SIG"), pad_footprint("b", "J2", 18, 5, 1, "SIG"),
        track(1, "F.Cu", (2, 5), (3, 5), tag="a"), _via(3, 5, "va"),
        track(1, "B.Cu", (3, 5), (8, 5), tag="a"),
        track(1, "F.Cu", (18, 5), (17, 5), tag="b"), _via(17, 5, "vb"),
        track(1, "B.Cu", (17, 5), (12, 5), tag="b")])
    board = write_board(tmp_path, {1: "SIG"}, body)
    plan = plan_pcb_negotiated_routes(str(board), nets=["SIG"], response_profile="full",
                                      artifact_backed=False)
    assert plan["success"] is True, plan
    assert plan["metrics"]["via_count"] == 0
    added = [op["arguments"] for op in plan["operations"] if op["op"] == "add_track"]
    assert added and all(args["layer"] == "B.Cu" for args in added)
    xs = [point[0] for args in added for point in (args["start"], args["end"])]
    assert min(xs) >= 8.0 - 1e-6 and max(xs) <= 12.0 + 1e-6
    assert plan["routes"][0]["routed_connections"][0]["attach_to"]["kind"] == "track"
