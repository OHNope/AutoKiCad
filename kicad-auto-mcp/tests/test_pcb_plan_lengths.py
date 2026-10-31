"""Per-connection routed-vs-straight length projected from a negotiated plan.

The negotiated apply receipt now carries ``connection_lengths`` so a RUN.md table no
longer has to be assembled by re-reading the plan artifact.  This module tests the
projection that produces those numbers and the compact-receipt surfacing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_plan_lengths import project_connection_lengths
from kicad_auto_mcp.pcb.response_profiles import _pcb_compact

from board_fixtures import crossing_board, routing_board
from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_negotiated
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes


def _board(tmp_path: Path) -> Path:
    board = tmp_path / "board.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    return board


def _plan(*nets: dict) -> dict:
    """A top-level negotiated plan with ``routes`` (per-net results) as given."""
    return {"routed_connections": [
        conn for net in nets for conn in (net.get("routed_connections") or [])
    ], "routes": list(nets)}


def test_projection_joins_routed_connections_to_lengths(tmp_path: Path) -> None:
    board = _board(tmp_path)
    plan = _plan({
        "net": 1, "net_name": "SIG",
        "routed_connections": [{"start_pad_id": "pad:pad-a", "end_pad_id": "pad:pad-b"}],
        "routes": [{"start_pad_id": "pad:pad-a", "end_pad_id": "pad:pad-b",
                    "metrics": {"length_mm": 18.0, "straight_line_mm": 16.0}}],
    })
    lengths = project_connection_lengths(plan, board_path=board)
    assert len(lengths) == 1
    entry = lengths[0]
    assert entry["start_pad_alias"] == "J1.1"
    assert entry["end_pad_alias"] == "J2.1"
    assert entry["net"] == 1 and entry["net_name"] == "SIG"
    assert entry["routed_mm"] == 18.0
    assert entry["straight_mm"] == 16.0
    assert entry["detour_ratio"] == 18.0 / 16.0


def test_projection_requires_a_board_source_only_when_something_routed() -> None:
    plan = _plan({
        "net": 1, "net_name": "SIG",
        "routed_connections": [{"start_pad_id": "pad:pad-a", "end_pad_id": "pad:pad-b"}],
        "routes": [{"start_pad_id": "pad:pad-a", "end_pad_id": "pad:pad-b",
                    "metrics": {"length_mm": 18.0, "straight_line_mm": 16.0}}],
    })
    try:
        project_connection_lengths(plan)
        assert False, "expected ValueError for a missing board source"
    except ValueError as exc:
        assert "board_graph or board_path" in str(exc)

    # A plan with no routed copper is empty and never needs a board source.
    assert project_connection_lengths({}) == []
    assert project_connection_lengths({"routes": []}) == []
    assert project_connection_lengths({"routes": [{"routed_connections": [],
                                                   "routes": []}]}) == []


def test_apply_receipt_surfaces_connection_lengths_in_gate(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.response_profiles import _ROUTE_PLAN_MAX_ITEMS
    many = [
        {"start_pad_alias": f"J{i}.1", "end_pad_alias": f"J{i + 1}.1",
         "routed_mm": float(i + 10), "straight_mm": 8.0, "detour_ratio": 1.25}
        for i in range(_ROUTE_PLAN_MAX_ITEMS + 5)
    ]
    compact = _pcb_compact({
        "success": True, "dry_run": False, "connected": True,
        "connection_lengths": many,
    }, tmp_path)
    gate = compact["gate"]
    assert gate["connected"] is True
    assert len(gate["connection_lengths"]) == _ROUTE_PLAN_MAX_ITEMS
    assert gate["connection_lengths_truncated"] == len(many)


@pytest.mark.slow
def test_negotiated_apply_receipt_carries_connection_lengths(tmp_path: Path) -> None:
    """The MCP negotiated apply surfaces per-connection lengths in the compact gate."""
    from kicad_auto_mcp.pcb.pcb_generation import create_workspace

    active = tmp_path / "active.kicad_pcb"
    active.write_text(crossing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "len")["workspace"])
    planned = plan_pcb_negotiated_routes(
        str(workspace / "candidate.kicad_pcb"), nets=["HORIZONTAL", "VERTICAL"],
        rules={"track_width_mm": 0.25, "clearance_mm": 0.2}, layer="F.Cu", allow_vias=False,
    )
    result = route_pcb_workspace_negotiated(
        str(workspace), planned["plan_artifact"]["artifact_id"], dry_run=False, run_drc=False,
    )
    assert result["success"], result
    gate = result.get("gate") or {}
    assert "connection_lengths" in gate, gate
    assert gate["connection_lengths"], "both two-pad nets should have routed"
    for entry in gate["connection_lengths"]:
        assert entry["routed_mm"] is not None
        assert entry["straight_mm"] is not None
        assert entry["detour_ratio"] >= 1.0
        assert entry["start_pad_alias"] and entry["end_pad_alias"]
    # The durable workspace record also carries the projection.
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    negotiated = manifest["patches"][-1]["negotiated_routing"]
    assert "connection_lengths" in negotiated
    assert len(negotiated["connection_lengths"]) == len(gate["connection_lengths"])
