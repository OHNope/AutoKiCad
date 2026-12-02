"""Manual copper: hand-drawn copper reaches a candidate only under a recorded justification.

Premises (routing.md "Manual copper", user decision 2026-11-17): the justification cites stored
planner refusals or unmet stitching targets; a patch that adds copper without one is refused; hand copper stays on the
justified nets inside the justified region, is written locked, and pcb-review finds it on the
board through the record.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from board_fixtures import clean_drc, fixture_uuid, pad_footprint, routing_board, workspace_candidate
from kicad_auto_mcp.app.pcb_manual_copper import ManualCopperLadder, _net_pairs, manual_copper_spans
from kicad_auto_mcp.app.pcb_plans import store_plan
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.tools.pcb_route_execution_tools import (list_pcb_manual_copper,
                                                            record_pcb_manual_copper_justification)
from kicad_auto_mcp.tools.pcb_workspace_tools import apply_pcb_workspace_patch

_SKIP = {"status": "not_applicable", "reason": "fixture"}
LADDER = ManualCopperLadder.model_validate({step: _SKIP for step in ManualCopperLadder.model_fields})

#: SIG runs J1 (2, 5) -> J2 (18, 5) around the BLOCK pad at (10, 5): two tracks and an arc.
DETOUR = [
    {"op": "add_track", "arguments": {"start": [2, 5], "end": [6, 1.5], "width_mm": 0.25,
                                      "layer": "F.Cu", "net_name": "SIG"}},
    {"op": "add_arc_track", "arguments": {"start": [6, 1.5], "mid": [10, 1], "end": [14, 1.5],
                                          "width_mm": 0.25, "layer": "F.Cu", "net_name": "SIG"}},
    {"op": "add_track", "arguments": {"start": [14, 1.5], "end": [18, 5], "width_mm": 0.25,
                                      "layer": "F.Cu", "net_name": "SIG"}},
]


def _connectivity(_board, pairs, board_graph):
    """Routing-review stand-in: SIG's pads are joined once the board carries SIG copper."""
    joined = any(item["net_name"] == "SIG" for kind in ("tracks", "arcs")
                 for item in board_graph["objects"][kind])
    return [{"connected": joined} for _ in pairs]


def _record(workspace: Path, render: Path, plan_ids: list[str], region: list[float]) -> dict:
    return record_pcb_manual_copper_justification(
        str(workspace), nets=["SIG"], region_mm=region, intent="other",
        evidence=[{"kind": "routing_plan", "plan_id": pid} for pid in plan_ids], ladder=LADDER,
        geometry_facts=["BLOCK pad spans y 3..7 at x 10; free F.Cu above it"],
        render_path=str(render), reason="fixture planner refusal",
        judgement="a detour above BLOCK joins J1 and J2")


def test_hand_copper_needs_a_justification_and_stays_inside_it(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    gnd_pad = pad_footprint(fixture_uuid("manual-copper-gnd"), "TP1", 18, 9, 3, "GND")
    board.write_text(routing_board().replace(
        '(net 2 "BLOCK")', f'(net 2 "BLOCK") (net 3 "GND")\n{gnd_pad}', 1), encoding="utf-8")
    workspace = Path(create_workspace(board, tmp_path / "runs", "manual")["workspace"])
    candidate = workspace_candidate(workspace)
    render = tmp_path / "region.png"
    render.write_bytes(b"png")
    failed = store_plan(candidate, "plan_pcb_signal_route", {
        "success": False, "failure_kind": "geometry", "operations": [],
        "unrouted_connections": [{"net_name": "SIG", "failure_kind": "geometry",
                                  "start_pad_id": "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1",
                                  "end_pad_id": "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"}]}).plan_id
    # Neither open endpoint is inside this region.
    refused = _record(workspace, render, [failed], [5, 3, 12, 8])
    assert refused["error_code"] == "invalid_manual_copper_justification"

    before = candidate.read_bytes()
    unjustified = apply_pcb_workspace_patch(str(workspace), DETOUR, dry_run=False)
    assert unjustified["error_code"] == "manual_copper_justification_required"

    narrow = _record(workspace, render, [failed], [0, 0, 10, 10])["justification_id"]
    outside = apply_pcb_workspace_patch(str(workspace), DETOUR, dry_run=False,
                                        manual_copper_id=narrow)
    assert outside["error_code"] == "manual_copper_outside_justification"
    assert candidate.read_bytes() == before

    justified = _record(workspace, render, [failed], [0, 0, 20, 10])["justification_id"]
    with clean_drc(), patch("kicad_auto_mcp.app.pcb_manual_copper.check_pad_connectivity_many",
                            side_effect=_connectivity):
        applied = apply_pcb_workspace_patch(str(workspace), DETOUR, dry_run=False,
                                            manual_copper_id=justified)
    assert applied["status"] == "committed", applied

    graph = read_pcb_graph(candidate)
    copper = [item for kind in ("tracks", "arcs") for item in graph["objects"][kind]]
    assert len(copper) == 3 and all(item.get("locked") for item in copper)
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    created = sorted(str(item["kicad_uuid"]) for item in copper)
    assert manifest["patches"][-1]["manual_copper"]["objects"] == created

    [span] = manual_copper_spans(candidate, graph)
    assert span["justification_id"] == justified and span["objects_on_board"] == created
    assert span["evidence"] == [{"kind": "routing_plan", "plan_id": failed}]

    # A planner can complete and still leave a return target unmet.
    target = "pcb.reference_plane.transition.via:clk.B.Cu-F.Cu"
    plan = store_plan(candidate, "plan_pcb_stitching_vias", {
        "success": True, "net_name": "GND", "operations": [],
        "unserved_layer_changes": [{"target_id": target, "net": "SIG", "position": [7, 4],
                                    "reason": "no_legal_site_within_radius"}]})
    record = record_pcb_manual_copper_justification(
        str(workspace), ["GND"], [6, 3, 8, 5], "return_via",
        evidence=[{"kind": "plan_unmet_targets", "plan_id": plan.plan_id, "target_ids": [target]}],
        geometry_facts=["Clear site beside SIG"], render_path=str(render),
        reason="Stitching left the transition unserved", judgement="Join the two GND fills")
    jid = record["justification_id"]
    via = {"op": "add_via", "arguments": {"at": [7, 4], "size_mm": .6, "drill_mm": .3,
                                          "net_name": "GND", "layers": ["F.Cu", "B.Cu"]}}
    forbidden_track = {"op": "add_track", "arguments": {"start": [7, 4], "end": [8, 4],
                                                         "width_mm": .25, "net_name": "GND",
                                                         "layer": "F.Cu"}}
    assert apply_pcb_workspace_patch(str(workspace), [forbidden_track], dry_run=False,
                                     manual_copper_id=jid)["error_code"] == "invalid_manual_copper_justification"
    with clean_drc(), patch("kicad_auto_mcp.app.pcb_manual_copper.check_pad_connectivity_many",
                            side_effect=_connectivity):
        assert apply_pcb_workspace_patch(str(workspace), [via], dry_run=False,
                                         manual_copper_id=jid)["status"] == "committed"
    [placed] = list_pcb_manual_copper(str(workspace), jid)["objects"]
    assert placed["type"] == "via" and placed["net_name"] == "GND" and placed["locked"]
    assert [placed["position"][k] for k in ("x_mm", "y_mm")] == [7, 4]


def test_manual_copper_audit_covers_all_pads_regardless_of_uuid_order() -> None:
    pads = [{"net_name": "SIG", "object_id": key} for key in ("pad:z", "pad:a", "pad:d")]
    pairs = _net_pairs({"objects": {"pads": pads}}, {"SIG"})
    assert all(left != right for left, right in pairs)
    assert {end for pair in pairs for end in pair} == {pad["object_id"] for pad in pads}
