"""One plan/apply contract for every PCB workspace mutation: the planner owns every planning
argument and persists the plan; the apply takes only the plan reference and replays it."""

from __future__ import annotations

import asyncio
from pathlib import Path

from kicad_auto_mcp.tools.pcb_capabilities import pcb_generation_capabilities
from kicad_auto_mcp.tools.pcb_displacement_tools import (plan_pcb_pad_distance_refinement,
                                                   refine_pcb_workspace_pad_distance)
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_plan_apply import PLAN_BINDINGS
from kicad_auto_mcp.server import mcp

from board_fixtures import PLACEMENT_BOARD

#: Everything an apply may take besides the plan reference: target, snapshot check, transaction
#: and response shaping, and the layout operation receipt.
APPLY_ONLY = {"workspace_path", "board_path", "plan_id", "expected_plan_sha256", "dry_run",
              "run_drc", "response_profile", "artifact_backed", "operation_id",
              "max_runtime_ms"}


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
    assert full["pad_distance_displacement"]["planner"] in registered
    assert set().union(*full["tools"].values()) <= registered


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
