from __future__ import annotations

import json
from pathlib import Path

import jsonschema

import pytest

from board_fixtures import crossing_board, project_document, routing_board, with_project
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph

from kicad_auto_mcp.pcb.pcb_repair import _uncaptured_incident_nets, plan_local_displacement
from kicad_auto_mcp.tools.pcb_routing_plan_tools import explain_pcb_obstacle
from kicad_auto_mcp.pcb.pcb_routing_rules import RoutingRules

RULES = RoutingRules(track_width_mm=0.25, clearance_mm=0.2, via_size_mm=0.8, via_drill_mm=0.0)


def test_preboard_local_displacement_keeps_relative_geometry_checks(tmp_path: Path) -> None:
    board = tmp_path / "preboard-displacement.kicad_pcb"
    board.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (net 0 "") (net 1 "SIG")
      (footprint "Test:P" (layer "F.Cu") (uuid "f0e385e5-5c19-58c1-8556-108ef67956ce") (at 2 5)
        (property "Reference" "J1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))
      (footprint "Test:P" (layer "F.Cu") (uuid "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e") (at 10 5)
        (property "Reference" "J2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"))))''', encoding="utf-8")
    feedback = {"schema_version": "pcb_layout_feedback.v1", "required": False,
                "reason": None, "pad_escape_deficits": [], "channel_overflow": [],
                "blocking_clusters": [], "feedback_resource_count": 0}
    plan = plan_local_displacement(
        board, feedback, [], RULES, grid_mm=0.5, trust_region_mm=2.0,
        max_candidates=8, footprint_ids=["footprint:f0e385e5-5c19-58c1-8556-108ef67956ce"],
        placement_constraints=[{
            "kind": "proximity", "constraint_id": "near-j2",
            "source_object_id": "footprint:f0e385e5-5c19-58c1-8556-108ef67956ce", "target_object_id": "footprint:9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e",
            "target_distance_mm": 2.0, "weight": 1.0,
        }],
    )
    assert plan["success"]
    assert plan["selected"]["to"][0] > plan["selected"]["from"][0]


def test_local_displacement_carries_exact_incident_copper_closure(tmp_path: Path) -> None:
    board = tmp_path / "local-displacement.kicad_pcb"
    board.write_text(crossing_board().replace(
        '(gr_line (start 0 0)',
        '(segment (start 10 2) (end 10 4) (width 0.25) (layer "F.Cu") '
        '(net 2) (uuid "afd87e1a-2d94-5126-8365-b4883931617f"))\n      (gr_line (start 0 0)',
    ), encoding="utf-8")
    feedback = {
        "schema_version": "pcb_layout_feedback.v1", "required": True,
        "reason": "persistent_channel_overflow", "pad_escape_deficits": [],
        "channel_overflow": [{"overflow": 1}], "blocking_clusters": [],
        "feedback_resource_count": 1,
    }
    plan = plan_local_displacement(
        board, feedback,
        [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"], ["pad:f8c5a365-9d24-5137-9e3b-fb791001604a", "pad:50a27729-7097-5fff-8cfe-875f4daa6f5f"]],
        RULES, max_candidates=8, footprint_ids=["footprint:74a093ab-9824-58ea-ad0d-7511ead7b406"],
    )
    assert plan["success"] and plan["selected"]["footprint_id"] == "footprint:74a093ab-9824-58ea-ad0d-7511ead7b406"
    assert plan["blast_radius"] == {
        "footprint_ids": ["footprint:74a093ab-9824-58ea-ad0d-7511ead7b406"], "incident_nets": [2],
        "removed_copper_count": 1,
    }
    assert plan["operations"][0] == {"op": "remove_track", "target": {
        "object_id": "segment:afd87e1a-2d94-5126-8365-b4883931617f", "kicad_uuid": "afd87e1a-2d94-5126-8365-b4883931617f",
    }}
    assert plan["operations"][-1]["op"] == "move_footprint"
    assert plan["affected_net_pad_groups"] == [["pad:f8c5a365-9d24-5137-9e3b-fb791001604a", "pad:50a27729-7097-5fff-8cfe-875f4daa6f5f"]]
    schema = json.loads((Path(__file__).parents[2] /
                         "docs/contracts/pcb-generation/schemas/pcb_local_displacement_plan.v1.schema.json"
                         ).read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(plan)


def test_repair_strategy_factors_price_travel_and_destroyed_copper() -> None:
    from kicad_auto_mcp.pcb.pcb_repair import (
        _pour_connected_pad_ids,
        _repair_cost,
        _ripped_copper_mm,
    )
    from kicad_auto_mcp.pcb.pcb_style import compile_style_profile, profile_from_factors

    graph = {"objects": {
        "tracks": [{"object_id": "segment:a", "start": {"x_mm": 0.0, "y_mm": 0.0},
                    "end": {"x_mm": 3.0, "y_mm": 4.0}},
                   {"object_id": "segment:b", "start": {"x_mm": 0.0, "y_mm": 0.0},
                    "end": {"x_mm": 1.0, "y_mm": 0.0}}],
        "arcs": [],
    }}
    removals = [{"target": {"object_id": "segment:a"}}]
    # Vias carry no length, so only routed copper is priced.
    assert _ripped_copper_mm(graph, removals) == 5.0

    default = compile_style_profile()
    assert _repair_cost(default, 2.0, 5.0) > _repair_cost(default, 2.0, 0.0) > 0
    # Without a profile the tier is flat, which reproduces the pre-profile order.
    assert _repair_cost(None, 2.0, 5.0) == 0

    protective = compile_style_profile(profile_from_factors(
        {"preserve_good_routes": 10.0, "displacement_penalty": 0.0},
        "protective", "1.0.0", "organization_default", "targeted test"))
    mobile = compile_style_profile(profile_from_factors(
        {"preserve_good_routes": 0.0, "displacement_penalty": 10.0},
        "mobile", "1.0.0", "organization_default", "targeted test"))
    # A long move that saves copper and a short move that destroys it swap places
    # depending on which factor the project actually cares about.
    long_move_low_damage = (8.0, 0.5)
    short_move_high_damage = (0.5, 8.0)
    assert (_repair_cost(protective, *long_move_low_damage) <
            _repair_cost(protective, *short_move_high_damage))
    assert (_repair_cost(mobile, *long_move_low_damage) >
            _repair_cost(mobile, *short_move_high_damage))

    # Collateral grows with the tracks attached to the moved footprint: monotonic and linear.
    zero, one, five = (_repair_cost(default, 2.0, 0.0, n) for n in (0, 1, 5))
    assert zero < one < five
    assert five - one == 4 * (one - zero)
    # The incident_track_penalty factor override reaches the price.
    heavy = compile_style_profile(profile_from_factors(
        {"incident_track_penalty": 10.0}, "heavy", "1.0.0",
        "organization_default", "targeted test"))
    assert (_repair_cost(heavy, 2.0, 0.0, 5) - _repair_cost(heavy, 2.0, 0.0, 1) >
            five - one)

    # A pad sitting inside its own net's pour re-connects through the fill, so it is
    # excluded from the effective incident-track count.
    pour_graph = {"objects": {
        "pads": [
            {"object_id": "pad:gnd", "footprint_id": "fp:c",
             "position": {"x_mm": 0.0, "y_mm": 0.0},
             "size": {"x_mm": 1.0, "y_mm": 1.0}, "layers": ["B.Cu"], "net": 8},
            {"object_id": "pad:sig", "footprint_id": "fp:c",
             "position": {"x_mm": 2.0, "y_mm": 0.0},
             "size": {"x_mm": 1.0, "y_mm": 1.0}, "layers": ["F.Cu"], "net": 1},
        ],
        "tracks": [], "arcs": [], "vias": [],
        "zones": [{"net": 8, "layers": ["B.Cu"], "outline": [
            {"x_mm": -5.0, "y_mm": -5.0}, {"x_mm": 5.0, "y_mm": -5.0},
            {"x_mm": 5.0, "y_mm": 5.0}, {"x_mm": -5.0, "y_mm": 5.0}]}],
    }}
    assert _pour_connected_pad_ids(pour_graph) == {"pad:gnd"}


def test_power_and_ground_zone_closure_is_refilled_but_existing_copper_is_not_hidden() -> None:
    graph = {"objects": {
        "tracks": [], "arcs": [], "vias": [],
        "zones": [{"net": 1, "filled_polygons": [{"points": []}]}],
    }}
    assert _uncaptured_incident_nets(graph, [1], set()) == set()
    graph["objects"]["tracks"] = [{"net": 1}]
    assert _uncaptured_incident_nets(graph, [1], set()) == {1}


def test_explain_pcb_obstacle_reports_the_geometry_the_router_indexed(tmp_path: Path) -> None:
    """DRC gives a uuid and a position; the router gave neither its modelled rectangle nor
    the clearance it inflated by.  One call should answer both, from the engine that routes."""
    board = tmp_path / "obstacle.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")

    # U1's 4x4 pad is on net 2, so it is a foreign obstacle to a net-1 route.
    explained = explain_pcb_obstacle(str(board), "pad:8b229e20-fdc9-5d93-be89-d97fede7b391", track_width_mm=0.25,
                                     clearance_mm=0.2, net=1, layers=["F.Cu"])
    assert explained["success"] is True and explained["modelled"] is True
    rect = explained["shapes"][0]["blocked_rect_mm"]
    # 4 mm pad + 2 x (0.2 clearance + 0.125 half track width).
    assert abs(rect["width_mm"] - 4.65) < 1e-9
    assert abs(rect["height_mm"] - 4.65) < 1e-9
    assert explained["shapes"][0]["reference"] == "U1"
    assert explained["shapes"][0]["net"] == 2

    # Seen from its own net the same pad is not an obstacle at all, which is the
    # distinction that makes "why is this blocked" answerable.
    own = explain_pcb_obstacle(str(board), "pad:8b229e20-fdc9-5d93-be89-d97fede7b391", net=2, layers=["F.Cu"])
    assert own["modelled"] is False

    missing = explain_pcb_obstacle(str(board), "pad:not-a-real-id", net=1)
    assert missing["success"] is True and missing["modelled"] is False


@pytest.mark.parametrize("entry", ["local", "joint", "loop"])
def test_repair_reroutes_use_the_project_rules_the_router_gets(tmp_path: Path, monkeypatch,
                                                               entry: str) -> None:
    """Repair reroutes once passed only the caller's scalar width/clearance and fixed via sizes,
    so a netclass width, clearance, via class or edge floor was silently ignored.  The move
    planner's coarse feedback and the reroute run under the same project rules."""
    from kicad_auto_mcp.tools import pcb_placement_tools
    from kicad_auto_mcp.pcb import pcb_plan_apply
    from kicad_auto_mcp.pcb.pcb_generation import create_workspace

    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    with_project(active, project_document(
        classes=[{"name": "Default", "track_width": 0.25, "clearance": 0.2,
                  "via_diameter": 0.7, "via_drill": 0.35},
                 {"name": "Wide", "track_width": 0.4, "clearance": 0.3}],
        assignments={"SIG": "Wide"}))
    workspace = Path(create_workspace(active, tmp_path / "runs", "repair")["workspace"])
    candidate = str(workspace / "candidate.kicad_pcb")
    groups = [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]]
    rules = {"track_width_mm": 0.25, "clearance_mm": 0.2}
    stay = {"op": "move_footprint", "target": {"kicad_uuid": "f0e385e5-5c19-58c1-8556-108ef67956ce"}, "arguments": {"position": [2, 5]}}
    moved = {"success": True, "operations": [stay], "affected_net_pad_groups": groups}
    captured: dict = {}

    def router(board, net_groups, *, rules, **kwargs):
        captured["reroute"] = rules
        captured["reroute_net"] = str(next(pad["net"] for pad in read_pcb_graph(board)["objects"]["pads"]
                                           if pad["net_name"] == "SIG"))
        return {"success": False, "status": "stub"}

    def planner(*args, **kwargs):
        captured["moves"] = next(arg for arg in args if isinstance(arg, RoutingRules))
        return moved

    monkeypatch.setattr(pcb_plan_apply, "route_negotiated_signals", router)
    if entry == "local":
        monkeypatch.setattr(pcb_placement_tools, "plan_local_displacement", planner)
        result = pcb_placement_tools.plan_pcb_local_displacement(
            candidate, {}, groups, rules=rules)
    elif entry == "joint":
        monkeypatch.setattr(pcb_placement_tools, "plan_joint_displacement", planner)
        result = pcb_placement_tools.plan_pcb_joint_displacement(
            candidate, ["f0e385e5-5c19-58c1-8556-108ef67956ce"], groups, rules=rules)
    else:
        monkeypatch.setattr(pcb_placement_tools, "plan_placement_repair_loop", planner)
        result = pcb_placement_tools.plan_pcb_placement_repair_loop(candidate, groups, rules=rules)

    assert result["status"] == "reroute_failed"
    assert result["plan"]["applicable_when_planned"] is False
    net = str(read_pcb_graph(active)["objects"]["pads"][0]["net"])
    for rules, code in ((captured["moves"], net), (captured["reroute"], captured["reroute_net"])):
        assert rules.net_track_widths_mm == {code: 0.4}
        assert rules.net_clearances_mm == {code: 0.3}
        assert (rules.via_size_mm, rules.via_drill_mm) == (0.7, 0.35)
        assert rules.edge_clearance_mm >= 0.2
