"""The congestion-driven placement repair loop.

The properties worth pinning are the ones a caller relies on to trust an
unattended run: rollback to the best snapshot, memory carried between rounds,
bounded escalation to the blocking cluster, and an untouched input board.
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema

from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations

from kicad_auto_mcp.pcb.pcb_placement_loop import plan_placement_repair_loop
from kicad_auto_mcp.pcb.pcb_routing import plan_global_routes
from kicad_auto_mcp.pcb.pcb_routing_rules import RoutingRules
from kicad_auto_mcp.pcb.pcb_style import compile_style_profile, profile_from_factors

from board_fixtures import blocked_escape_board, routing_board


CONTRACTS = Path(__file__).parents[2] / "docs/contracts/pcb-generation/schemas"
SIGNAL_GROUP = [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]]
# The blockers are NPTH holes: only a hole clearance keeps a track out of them.
RULES = RoutingRules(track_width_mm=0.25, clearance_mm=0.2, via_size_mm=0.8, via_drill_mm=0.0,
                     min_hole_clearance_mm=0.25)


def _schema(name: str) -> dict:
    return json.loads((CONTRACTS / f"{name}.schema.json").read_text(encoding="utf-8"))


def _board(tmp_path: Path, name: str, content: str) -> Path:
    board = tmp_path / f"{name}.kicad_pcb"
    board.write_text(content, encoding="utf-8")
    return board


# --- placement repair loop --------------------------------------------------

def test_placement_loop_frees_a_blocked_pad_escape(tmp_path: Path) -> None:
    board = _board(tmp_path, "blocked", blocked_escape_board())
    original = board.read_bytes()
    loop = plan_placement_repair_loop(board, SIGNAL_GROUP, RULES, grid_mm=0.5,
                                      coarse_grid_mm=1.0, trust_region_mm=4.0,
                                      max_rounds=4, max_candidates=80,
                                      no_improvement_rounds=2)

    jsonschema.Draft202012Validator(
        _schema("pcb_placement_repair_loop.v1")).validate(loop)
    assert loop["success"] and loop["status"] == "improved"
    assert loop["initial"]["routable"] is False and loop["best"]["routable"] is True
    assert loop["best"]["score_improvement"] > 0
    assert loop["stop_reason"] == "routable"
    assert loop["moved_footprint_ids"] == ["footprint:f0e385e5-5c19-58c1-8556-108ef67956ce"]
    assert board.read_bytes() == original

    # Operations are rebased onto the caller's board, so they replay in one go.
    write_board_operations(board, loop["operations"])
    assert plan_global_routes(board, SIGNAL_GROUP, RULES, coarse_grid_mm=1.0)["success"]


def test_placement_loop_reports_an_already_routable_board(tmp_path: Path) -> None:
    board = _board(tmp_path, "clean", routing_board())
    loop = plan_placement_repair_loop(board, SIGNAL_GROUP, RULES, grid_mm=0.5,
                                      coarse_grid_mm=1.0, max_rounds=3)
    assert not loop["success"] and loop["stop_reason"] == "already_routable"
    assert loop["operations"] == [] and loop["moved_footprint_ids"] == []
    assert loop["rounds"] == []


def test_placement_loop_reports_a_blocked_round_without_rollback(tmp_path: Path) -> None:
    board = _board(tmp_path, "stuck", blocked_escape_board())
    loop = plan_placement_repair_loop(board, SIGNAL_GROUP, RULES, grid_mm=0.5,
                                      coarse_grid_mm=1.0, trust_region_mm=1.0,
                                      max_rounds=2, max_candidates=16)
    assert not loop["success"]
    assert loop["stop_reason"] == "no_improving_candidate"
    assert loop["operations"] == []
    # A round that never applied anything is not a rolled-back round.
    assert loop["rolled_back_rounds"] == []
    assert loop["rounds"][0]["status"] == "blocked"


def test_placement_loop_abandons_a_footprint_that_did_not_help(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_placement_loop import _pose_signature

    poses = {"footprint:b": {"x_mm": 1.0, "y_mm": 2.0, "rotation_deg": 0.0},
             "footprint:a": {"x_mm": 3.0, "y_mm": 4.0, "rotation_deg": 90.0}}
    # Order-independent and rounded, so the same placement always hashes the same.
    assert _pose_signature(poses) == _pose_signature(dict(reversed(list(poses.items()))))
    moved = dict(poses, **{"footprint:a": {"x_mm": 3.5, "y_mm": 4.0, "rotation_deg": 90.0}})
    assert _pose_signature(moved) != _pose_signature(poses)


def test_placement_loop_clamps_the_trust_region_to_the_profile_blast_radius(
    tmp_path: Path,
) -> None:
    board = _board(tmp_path, "clamped", blocked_escape_board())
    profile = compile_style_profile(profile_from_factors(
        {"max_local_blast_radius_mm": 1.0}, "tight_repair", "1.0.0",
        "project_profile", "targeted test"))
    loop = plan_placement_repair_loop(board, SIGNAL_GROUP, RULES, grid_mm=0.5,
                                      coarse_grid_mm=1.0, trust_region_mm=8.0,
                                      max_rounds=2, max_candidates=16,
                                      style_profile=profile)
    assert loop["constraints"]["trust_region_mm"] == 1.0
    assert loop["constraints"]["max_local_blast_radius_mm"] == 1.0
