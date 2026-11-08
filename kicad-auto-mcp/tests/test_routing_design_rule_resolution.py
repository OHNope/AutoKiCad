"""Routing dimensions resolve from the project netclass unless the caller states them, and every
ordinary routing tool shares the same via and layer defaults."""

from __future__ import annotations

import json
from pathlib import Path
from kicad_auto_mcp.pcb.pcb_design_rules import ROUTING_BUILTIN_DEFAULTS, resolve_design_rules
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_signal_route
from board_fixtures import routing_board


PROJECT = {
    "board": {"design_settings": {"rules": {"min_via_diameter": 0.5}}},
    "net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2,
                                  "via_diameter": 0.6, "via_drill": 0.3}]},
}


def _board_with_project(root: Path, name: str = "board") -> Path:
    board = root / f"{name}.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    (root / f"{name}.kicad_pro").write_text(json.dumps(PROJECT), encoding="utf-8")
    return board


def test_unpassed_dimensions_come_from_the_project_netclass(tmp_path: Path) -> None:
    """An omitted via_size must resolve to the project's 0.6/0.3, not the constant 0.8/0.4.

    The board's ``min_via_diameter`` is 0.5, so a 0.8 via is *larger* than the floor and
    trips no DRC rule at all -- the wrong number ships silently.
    """
    board = _board_with_project(tmp_path)
    resolved = resolve_design_rules(board, {"track_width_mm": None, "clearance_mm": None,
                                            "via_size_mm": None, "via_drill_mm": None})
    assert resolved["values"] == {"track_width_mm": 0.2, "clearance_mm": 0.2,
                                  "via_size_mm": 0.6, "via_drill_mm": 0.3}
    assert set(resolved["sources"].values()) == {"project_netclass"}
    assert resolved["netclass_name"] == "Default"


def test_explicit_dimensions_are_never_overridden_by_the_netclass(tmp_path: Path) -> None:
    board = _board_with_project(tmp_path)
    resolved = resolve_design_rules(board, {"via_size_mm": 0.8, "via_drill_mm": None,
                                            "clearance_mm": 0.35, "track_width_mm": None})
    assert resolved["values"]["via_size_mm"] == 0.8
    assert resolved["values"]["clearance_mm"] == 0.35
    assert resolved["sources"]["via_size_mm"] == "explicit"
    assert resolved["sources"]["clearance_mm"] == "explicit"
    # The ones the caller left out still come from the project.
    assert resolved["sources"]["via_drill_mm"] == "project_netclass"
    assert resolved["values"]["via_drill_mm"] == 0.3


def test_a_board_without_a_project_falls_back_to_the_builtin_constants(tmp_path: Path) -> None:
    board = tmp_path / "lonely.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    resolved = resolve_design_rules(board, dict.fromkeys(ROUTING_BUILTIN_DEFAULTS))
    assert resolved["values"] == ROUTING_BUILTIN_DEFAULTS
    assert set(resolved["sources"].values()) == {"builtin_default"}


def test_plan_pcb_signal_route_reports_its_resolved_dimensions(tmp_path: Path) -> None:
    board = _board_with_project(tmp_path)
    planned = plan_pcb_signal_route(str(board), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")
    assert planned["design_rules"]["values"]["via_size_mm"] == 0.6
    assert planned["design_rules"]["sources"]["via_size_mm"] == "project_netclass"


def test_ordinary_signal_routers_share_the_negotiated_via_defaults() -> None:
    """A single-layer default on a two-layer board is pathological, not conservative."""
    import inspect

    from kicad_auto_mcp.tools.pcb_route_execution_tools import plan_pcb_multi_pad_route
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes

    for tool in (plan_pcb_signal_route, plan_pcb_negotiated_routes, plan_pcb_multi_pad_route):
        parameters = inspect.signature(tool).parameters
        assert parameters["allow_vias"].default is True, tool.__name__
        assert parameters["layer"].default == "auto", tool.__name__
    parameters = inspect.signature(plan_pcb_negotiated_routes).parameters
    assert parameters["selected_layers"].default is None
    assert parameters["via_type"].default == "through"


def test_a_netclass_clearance_reaches_the_global_planner(tmp_path: Path) -> None:
    """A gap in an HV wall that the Default clearance passes is closed by the HV class clearance.

    The coarse planner used to plan every net at the scalar clearance, so it offered corridors
    the detailed router (and DRC) refuse.
    """
    from board_fixtures import pad_footprint, project_document, track, with_project, write_board
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_global_routes

    board = write_board(tmp_path, {1: "SIG", 2: "HV"}, "\n  ".join([
        pad_footprint("f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "U1", 1.0, 3.0, 1, "SIG", size=0.4),
        pad_footprint("31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "U2", 9.0, 3.0, 1, "SIG", size=0.4),
        track(2, "F.Cu", (5.0, 0.0), (5.0, 2.4), width=0.2, tag="lo"),
        track(2, "F.Cu", (5.0, 3.6), (5.0, 6.0), width=0.2, tag="hi"),
    ]), width=10, height=6)

    def plan(hv_clearance: float) -> dict:
        with_project(board, project_document(
            [{"name": "Default", "track_width": 0.2, "clearance": 0.2},
             {"name": "HV", "track_width": 0.2, "clearance": hv_clearance}], {"HV": "HV"}))
        return plan_pcb_global_routes(
            str(board), [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]], layers=["F.Cu"], allow_vias=False,
            search={"coarse_grid_mm": 0.5}, response_profile="full")

    assert plan(0.2)["success"] is True
    blocked = plan(0.6)
    assert blocked["success"] is not True
    assert blocked["design_rules"]["net_clearances"]["resolved_net_count"] == 1
