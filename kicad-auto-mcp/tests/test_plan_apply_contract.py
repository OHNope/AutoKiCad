"""One plan/apply contract for every PCB workspace mutation: the planner owns every planning
argument and persists the plan; the apply takes only the plan reference and replays it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from kicad_auto_mcp.tools import pcb_placement_tools
from kicad_auto_mcp.tools.pcb_capabilities import pcb_generation_capabilities
from kicad_auto_mcp.tools.pcb_displacement_tools import (plan_pcb_pad_distance_refinement,
                                                   refine_pcb_workspace_pad_distance)
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_plan_apply import PLAN_BINDINGS
from kicad_auto_mcp.tools.pcb_route_execution_tools import (plan_pcb_multi_pad_route,
                                                      route_pcb_workspace_multilayer_signal,
                                                      route_pcb_workspace_net)
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_multilayer_signal_route
from kicad_auto_mcp.server import mcp

from board_fixtures import (PLACEMENT_BOARD, board_text, clean_drc, fixture_uuid, pad_footprint,
                            routing_board)

#: Everything an apply may take besides the plan reference: target, snapshot check, transaction
#: and response shaping, and the layout operation receipt.
APPLY_ONLY = {"workspace_path", "board_path", "plan_id", "expected_plan_sha256", "dry_run",
              "run_drc", "response_profile", "artifact_backed", "operation_id",
              "max_runtime_ms"}
RULES = {"track_width_mm": 0.25, "clearance_mm": 0.2}


def _workspace(tmp_path: Path, name: str, board: str) -> tuple[Path, str]:
    active = tmp_path / f"{name}.kicad_pcb"
    active.write_text(board, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", name)["workspace"])
    return workspace, str(workspace / "candidate.kicad_pcb")


def test_every_apply_takes_only_its_plan_reference() -> None:
    tools = {tool.name: tool.inputSchema for tool in asyncio.run(mcp.list_tools())}
    for apply, binding in PLAN_BINDINGS.items():
        assert binding.planner in tools, binding.planner
        schema = tools[apply]
        assert set(schema["properties"]) <= APPLY_ONLY, (apply, set(schema["properties"]) - APPLY_ONLY)
        assert "plan_id" in schema["required"], apply


def test_capabilities_derive_their_pairs_from_the_registry() -> None:
    from kicad_auto_mcp.app.pcb_schematic_update import KIND as schematic_update
    from kicad_auto_mcp.tools.jlcpcb_order_tools import ORDER_PLAN_KIND as order

    full = pcb_generation_capabilities(response_profile="full")
    registered = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert full["plan_apply"]["pairs"] == {
        **{apply: binding.planner for apply, binding in PLAN_BINDINGS.items()},
        schematic_update.apply_operation: schematic_update.planner,
        order.apply_operation: order.planner,
    }
    # Every PCB tool that takes a plan_id is a registered plan kind's apply.
    assert set(full["routing"]["plan_id_binding"]) == set(full["plan_apply"]["pairs"])
    assert "route_pcb_workspace_negotiated" not in full["routing"]["copper_mode"]["accepted_by"]
    named = {full[section]["planner"] for section in ("special_routing", "multilayer_routing")}
    named |= {full["layout"]["repair_loop"]["workspace_apply"],
              full["pad_distance_displacement"]["planner"]}
    assert named <= registered
    assert set().union(*full["tools"].values()) <= registered


def test_net_and_multilayer_plans_replay_by_plan_id(tmp_path: Path) -> None:
    workspace, candidate = _workspace(tmp_path, "net", routing_board())
    with clean_drc():
        multilayer = plan_pcb_multilayer_signal_route(candidate, "J1.1", "J2.1",
                                                      ["F.Cu", "B.Cu"], rules=RULES)
        preview = route_pcb_workspace_multilayer_signal(
            str(workspace), multilayer["plan"]["plan_id"])
        net = plan_pcb_multi_pad_route(candidate, ["J1.1", "J2.1"], rules=RULES)
        applied = route_pcb_workspace_net(str(workspace), net["plan"]["plan_id"],
                                          dry_run=False, response_profile="full")
        stale = route_pcb_workspace_multilayer_signal(
            str(workspace), multilayer["plan"]["plan_id"])

    assert preview["status"] == "previewed"
    assert applied["status"] == "committed"
    assert applied["validation"]["checks"]["connectivity"]["status"] == "verified"
    patch = json.loads((workspace / "workspace.json").read_text())["patches"][-1]
    assert patch["target_connectivity"]["connected"] is True
    # The apply moved the candidate, so the earlier plan no longer describes it.
    assert stale["error_code"] == "plan_stale"


def test_a_plan_survives_an_apply_elsewhere_but_not_one_beside_it(tmp_path: Path) -> None:
    """Every apply used to stale every other open plan, forcing one plan->apply at a time.
    C's pads straddle A's path, so C's planned copper crosses A's once A is applied."""
    def native_pad(name: str, reference: str, x: float, y: float, net: int, net_name: str) -> str:
        return (pad_footprint(name, reference, x, y, net, net_name)
                .replace(f'(uuid "fp-{name}")', f'(uuid "{fixture_uuid("fp-" + name)}")')
                .replace(f'(uuid "{name}")', f'(uuid "{fixture_uuid("pad-" + name)}")'))

    body = "".join([native_pad("a1", "A1", 5, 3, 1, "A"), native_pad("a2", "A2", 15, 3, 1, "A"),
                    native_pad("b1", "B1", 45, 3, 2, "B"), native_pad("b2", "B2", 55, 3, 2, "B"),
                    native_pad("c1", "C1", 10, 1, 3, "C"), native_pad("c2", "C2", 10, 5, 3, "C")])
    board = board_text({1: "A", 2: "B", 3: "C"}, body, width=60)
    for index in range(1, 5):
        board = board.replace(f'(uuid "e{index}")', f'(uuid "{fixture_uuid(f"edge-{index}")}")')
    workspace, candidate = _workspace(tmp_path, "regions", board)
    with clean_drc():
        plans = {net: plan_pcb_multi_pad_route(candidate, [f"{net}1.1", f"{net}2.1"],
                                               rules=RULES)["plan"]["plan_id"]
                 for net in "ABC"}
        first = route_pcb_workspace_net(str(workspace), plans["A"], dry_run=False)
        far = route_pcb_workspace_net(str(workspace), plans["B"], dry_run=False)
        near = route_pcb_workspace_net(str(workspace), plans["C"])
    assert (first["status"], far["status"]) == ("committed", "committed"), far
    assert near["error_code"] == "plan_stale"


def test_repair_plan_carries_its_reroute_and_replays_it(tmp_path: Path, monkeypatch) -> None:
    """The repair apply used to re-plan the move and reroute; now the plan holds both."""
    workspace, candidate = _workspace(tmp_path, "repair", routing_board())
    groups = [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]]
    stay = {"op": "move_footprint", "target": {"kicad_uuid": "f0e385e5-5c19-58c1-8556-108ef67956ce"},
            "arguments": {"position": [2, 5]}}
    monkeypatch.setattr(pcb_placement_tools, "plan_local_displacement", lambda *args, **kwargs: {
        "success": True, "status": "planned", "operations": [stay],
        "affected_net_pad_groups": groups, "blast_radius": {"footprint_ids": ["footprint:f0e385e5-5c19-58c1-8556-108ef67956ce"]}})

    with clean_drc():
        planned = pcb_placement_tools.plan_pcb_local_displacement(candidate, {}, groups,
                                                                  rules=RULES)
        applied = pcb_placement_tools.repair_pcb_workspace_local_displacement(
            str(workspace), planned["plan"]["plan_id"], dry_run=False,
            response_profile="full")

    assert planned["success"] is True
    assert [item["op"] for item in planned["operations"]] == ["move_footprint"]
    assert planned["routing"]["success"] is True and planned["routing"]["counts"]["operations"]
    assert applied["status"] == "committed"
    assert applied["validation"]["checks"]["connectivity"]["status"] == "verified"
    tracks = read_pcb_graph(Path(candidate))["objects"]["tracks"]
    assert tracks and {track["net_name"] for track in tracks} == {"SIG"}
    patch = json.loads((workspace / "workspace.json").read_text())["patches"][-1]
    assert patch["local_displacement"]["plan_id"] == planned["plan"]["plan_id"]


def test_pad_distance_plan_replays_and_reports_before_and_after(tmp_path: Path) -> None:
    workspace, candidate = _workspace(tmp_path, "pad-distance", PLACEMENT_BOARD)
    planned = plan_pcb_pad_distance_refinement(candidate, 0.25, search={"trust_region_mm": 6.0})
    result = refine_pcb_workspace_pad_distance(
        str(workspace), planned["plan"]["plan_id"], dry_run=False, run_drc=False,
        response_profile="full")

    detail = result["detail"]
    assert planned["moved_footprints"] and result["status"] == "committed"
    assert detail["distance_report_after"]["summary"]["total_signal_distance_mm"] < \
        detail["distance_report_before"]["summary"]["total_signal_distance_mm"]
    assert (workspace / "pad-distance-report.json").is_file()
