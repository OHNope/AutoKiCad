"""Point-to-point cover for the sc035hgs retro contract fixes (api-gaps §2 C1-C14, §4 P0/P1).

Each test pins one model-facing contract: one canonical plan-side ``unrouted_connections``
list, a transport-bounded ``time_budget_ms`` and a typed refusal for a failed plan.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_route_responses import routing_plan_response
from kicad_auto_mcp.pcb.pcb_routing_policy import require_time_budget_within_transport
from kicad_auto_mcp.app.pcb_plans import store_plan
from kicad_auto_mcp.pcb.response_profiles import pcb_route_plan_response

from board_fixtures import routing_board
from kicad_auto_mcp.core.hash_utils import file_sha256


def _three_pad_board(tmp_path: Path) -> Path:
    third = '''(footprint "Test:P3" (layer "F.Cu") (uuid "74a093ab-9824-58ea-ad0d-7511ead7b406") (at 10 8)
        (property "Reference" "J3") (property "Value" "P3")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "f8c5a365-9d24-5137-9e3b-fb791001604a")))'''
    text = routing_board()
    start = text.index('(footprint "Test:Obstacle"')
    end = text.index("(gr_line", start)
    board = tmp_path / "three.kicad_pcb"
    board.write_text(text[:start] + third + "\n      " + text[end:], encoding="utf-8")
    return board


_OPEN_EDGE = {"start_pad_id": "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "end_pad_id": "pad:f8c5a365-9d24-5137-9e3b-fb791001604a", "status": "not_found",
              "failure_kind": "geometry"}


def _converged_plan() -> dict:
    """Open edge only in ``expected_open_connections`` and per-net ``routes`` (C3)."""
    return {"success": True, "status": "routable",
            "routes": [{"net": 1, "unrouted_connections": [_OPEN_EDGE]}],
            "expected_open_connections": [_OPEN_EDGE],
            "routed_connections": [{"start_pad_id": "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "end_pad_id": "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"}]}


def _salvage_plan() -> dict:
    return {"success": False, "status": "partially_routed", "partial": True,
            "unrouted_connections": [{**_OPEN_EDGE, "net": 1}],
            "partial_routes": [{"net": 1, "unrouted_connections": [_OPEN_EDGE]}]}


# --- C3/C4: canonical plan-side unrouted list ----------------------------------------


@pytest.mark.parametrize("plan", [_converged_plan(), _salvage_plan()],
                         ids=["converged_expected_open", "salvage"])
def test_plan_response_carries_one_canonical_unrouted_list(tmp_path: Path, plan: dict) -> None:
    compact = pcb_route_plan_response(plan, tmp_path, "compact")
    assert compact["unrouted_connection_count"] == 1
    assert compact["unrouted_connections"][0]["failure_kind"] == "geometry"

    aliased = routing_plan_response(_three_pad_board(tmp_path), plan, "compact",
                                     kind="pcb-negotiated-route-plan")
    [entry] = aliased["unrouted_connections"]
    assert (entry["start_pad_id"], entry["end_pad_id"], entry["net_name"]) == \
        ("J2.1", "J3.1", "SIG")
    # Both footprints own an endpoint of the same open pair.
    summary = aliased["unrouted_footprints"]
    assert {row["reference"]: row["connections"] for row in summary["top"]} == {"J2": 1, "J3": 1}
    assert summary["connections_touching_top"] == 1


# --- C5: time budget bounded by the transport ----------------------------------------


def test_time_budget_over_the_transport_timeout_is_rejected(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes

    monkeypatch.delenv("KICAD_AUTO_ROUTING_TIMEOUT_S", raising=False)
    require_time_budget_within_transport(100_000)
    board = tmp_path / "b.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    refused = plan_pcb_negotiated_routes(str(board), nets=["SIG"], time_budget_ms=300_000)
    assert refused["success"] is False
    assert refused["error_code"] == "time_budget_exceeds_transport_timeout"
    assert "KICAD_AUTO_ROUTING_TIMEOUT_S" in refused["message"]

    monkeypatch.setenv("KICAD_AUTO_ROUTING_TIMEOUT_S", "400")
    require_time_budget_within_transport(300_000)


# --- C2: a failed plan is refused with a typed code -----------------------------------


def test_applying_a_failed_special_plan_is_plan_not_applicable(tmp_path: Path) -> None:
    from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_special

    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "failed-special")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]
    plan = {"success": False, "status": "constraint_not_met", "failure_kind": "constraint",
            "context": {"board_hash": file_sha256(candidate)}}
    stored = store_plan(candidate, "plan_pcb_special_routes", plan)
    refused = route_pcb_workspace_special(str(workspace), stored.plan_id, dry_run=False)
    assert refused["success"] is False and refused["applied"] is False
    assert refused["error_code"] == "plan_not_applicable"
    assert refused["reason"]["plan_status"] == "constraint_not_met"
