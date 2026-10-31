from __future__ import annotations

from pathlib import Path

from kicad_auto_mcp.pcb.pcb_routing_policy import with_guidance_usable
from kicad_auto_mcp.pcb.response_profiles import pcb_route_plan_response


def test_coarse_not_found_keeps_the_unreached_connection_in_compact(tmp_path: Path) -> None:
    """A coarse plan with no path for one connection (the engine's `not_found` shape) names that
    connection in the compact envelope: its pads in `failure_evidence`, its count in
    `layout_feedback`."""
    plan = {
        "success": False, "status": "not_found", "failure_kind": "geometry",
        "classification": "geometry", "iterations": 1,
        "failure_reason": "no coarse path for net /SDA_1V8 from pad:j2-5 to pad:u1-3 (exhausted)",
        "failure_evidence": {"net": 7, "start_pad_id": "pad:j2-5", "end_pad_id": "pad:u1-3",
                             "coarse_grid_mm": 0.25},
        "planner": "routing-engine.coarse",
        "layout_feedback": {
            "schema_version": "pcb_layout_feedback.v1", "required": True,
            "reason": "global_route_not_found", "failure_kind": "geometry",
            "pad_escape_deficits": [],
            "unreached_connections": [{"net": 7, "edge": ["pad:j2-5", "pad:u1-3"], "expanded": 412}],
            "channel_overflow": [], "blocking_clusters": [], "feedback_resource_count": 0,
        },
        "context": {"board_hash": "abc"},
    }
    board = tmp_path / "g.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (layers (0 \"F.Cu\" signal)))", encoding="utf-8")

    compact = pcb_route_plan_response(with_guidance_usable(plan), board, "compact", True,
                                      kind="pcb-global-route-plan")

    assert compact["guidance_usable"] is False
    assert compact["failure_kind"] == "geometry"
    assert compact["failure_evidence"] == {"net": 7, "start_pad_id": "pad:j2-5",
                                           "end_pad_id": "pad:u1-3", "coarse_grid_mm": 0.25}
    feedback = compact["layout_feedback"]
    assert feedback["reason"] == "global_route_not_found"
    assert feedback["unreached_connections_count"] == 1
    assert feedback["blocking_clusters_count"] == 0
