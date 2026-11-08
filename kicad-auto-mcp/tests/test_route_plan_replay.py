"""A stored route plan is replayed by plan_id and bound to its board, rules and kind, so an
apply never re-solves into a different route; plan receipts say what they are not."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.tools.pcb_route_execution_tools import (route_pcb_workspace_negotiated,
                                                      route_pcb_workspace_signal)
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes, plan_pcb_signal_route
from kicad_auto_mcp.pcb.response_profiles import pcb_route_plan_response
from board_fixtures import (clean_drc, partial_net_board, project_document, routing_board,
                            with_project)
from kicad_auto_mcp.core.hash_utils import file_sha256


def test_signal_apply_consumes_a_stored_plan_by_plan_id(tmp_path: Path) -> None:
    """The single-signal apply gets the same hash binding the negotiated apply has."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "sig-bind")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]

    with clean_drc():
        planned = plan_pcb_signal_route(str(candidate), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                        rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
        applied = route_pcb_workspace_signal(str(workspace), planned["plan"]["plan_id"],
                                             dry_run=False)
    assert (applied["status"], applied["plan_id"]) == ("committed", planned["plan"]["plan_id"])


def test_a_stored_plan_is_refused_after_the_project_rules_change(tmp_path: Path) -> None:
    """A replay applies the plan's copper without re-solving, so a netclass change made after
    planning must invalidate the plan instead of being silently ignored."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "sig-rules")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]
    planned = plan_pcb_signal_route(str(candidate), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                    rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
    with_project(candidate, project_document(
        classes=[{"name": "Default", "track_width": 0.25, "clearance": 0.2},
                 {"name": "Wide", "track_width": 0.6, "clearance": 0.2}],
        assignments={"SIG": "Wide"}))

    refused = route_pcb_workspace_signal(str(workspace), planned["plan"]["plan_id"])
    assert refused["error_code"] == "plan_stale"


def test_an_apply_refuses_a_plan_from_another_planner(tmp_path: Path) -> None:
    """The apply no longer names its pads, so the planner kind is what binds a plan to it."""
    from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_net

    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "sig-kind")["workspace"])
    planned = plan_pcb_signal_route(str(workspace / "candidate.kicad_pcb"), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1",
                                    "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                    rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
    refused = route_pcb_workspace_net(str(workspace), planned["plan"]["plan_id"])
    assert refused["success"] is False
    assert "kind 'signal-route'" in refused["message"]


def test_a_plan_listing_routed_connections_says_it_is_not_connectivity(tmp_path: Path) -> None:
    payload = {"success": False, "status": "partially_routed", "partial": True,
               "routed_connections": [{"start_pad_id": "pad:a", "end_pad_id": "pad:b"}],
               "unrouted_connections": [], "operations": []}
    for profile in ("compact", "summary", "full"):
        result = pcb_route_plan_response(payload, tmp_path, profile)
        assert result["connectivity_verified"] is False, profile
        assert "per_net" in result["connectivity_evidence"]


def test_negotiated_apply_by_plan_id_needs_no_nets(tmp_path: Path) -> None:
    """Rule 5 promises the apply *consumes* the stored plan; asking for nets again broke that.

    The plan is the record of what was solved, so the replay reads its own pad groups off
    it -- and the post-apply connectivity gate still runs over exactly those pads rather
    than passing vacuously on an empty group list.
    """
    from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_negotiated
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes

    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "neg-replay")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]

    with clean_drc():
        planned = plan_pcb_negotiated_routes(str(candidate), nets=["SIG"],
                                             rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
        assert planned["success"] is True
        applied = route_pcb_workspace_negotiated(
            str(workspace), planned["plan"]["plan_id"], dry_run=False, response_profile="full")

    assert (applied["status"], applied["complete"]) == ("committed", True)
    # The gate ran over the plan's own pads, not over nothing.
    connectivity = applied["outcome"]["validation"]["entries"]["connectivity"]["evidence"]
    assert connectivity["status"] == "verified"
    assert [(check["start_pad_id"], check["end_pad_id"])
            for check in connectivity["detail"]["pad_checks"]] == [("pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")]


_STUB = {"op": "add_track", "arguments": {
    "start": [2, 5], "end": [6, 5], "width_mm": 0.2, "layer": "F.Cu", "net": 1}}


def _routing_active(tmp_path: Path) -> Path:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    return active


def _three_pad_workspace(tmp_path: Path, name: str) -> tuple[Path, Path]:
    third = '''(footprint "Test:P3" (layer "F.Cu") (uuid "74a093ab-9824-58ea-ad0d-7511ead7b406") (at 10 8)
        (property "Reference" "J3") (property "Value" "P3")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "f8c5a365-9d24-5137-9e3b-fb791001604a")))'''
    board = routing_board()
    start = board.index('(footprint "Test:Obstacle"')
    end = board.index("(gr_line", start)
    active = tmp_path / f"{name}.kicad_pcb"
    active.write_text(board[:start] + third + "\n      " + board[end:], encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", name)["workspace"])
    return workspace, workspace / "candidate.kicad_pcb"


def _expected_open_plan() -> dict:
    """A plan whose only open edge is in the per-net route: ``success: true``, no ``partial``
    key, no top-level ``unrouted_connections`` (the shape of the refused /SDA_1V8 apply)."""
    track = {"op": "add_track", "arguments": {
        "start": [2, 5], "end": [18, 5], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}
    open_edge = {"start_pad_id": "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "end_pad_id": "pad:f8c5a365-9d24-5137-9e3b-fb791001604a", "status": "not_found",
                 "failure_kind": "no_neck_fits_layer_required", "pre_classified": True}
    return {
        "success": True, "status": "routable", "planner": "negotiated_detailed_grid",
        "operations": [track], "ripup_operations": [],
        "routes": [{"net": 1, "success": True, "partial": True,
                    "pad_ids": ["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "pad:f8c5a365-9d24-5137-9e3b-fb791001604a"],
                    "routed_connections": [{"start_pad_id": "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1",
                                            "end_pad_id": "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"}],
                    "unrouted_connections": [open_edge], "operations": [track]}],
        "metrics": {"detailed_iterations": 1, "ripup_object_count": 0,
                    "negotiation_stop_reason": "converged", "requested_connection_count": 2,
                    "routed_connection_count": 1, "unrouted_connection_count": 1},
    }


def _planned(candidate: Path, groups: list[list[str]], sidecar_plan: dict, **kwargs) -> str:
    """Run the negotiated planner with the sidecar's answer fixed; return the stored plan id."""
    sidecar_plan = {**sidecar_plan, "context": {"board_hash": file_sha256(candidate)}}
    with patch("kicad_auto_mcp.tools.pcb_routing_plan_tools.route_negotiated_signals",
               return_value=sidecar_plan):
        planned = plan_pcb_negotiated_routes(str(candidate), groups,
                                             rules={"track_width_mm": 0.25, "clearance_mm": 0.2},
                                             **kwargs)
    return planned["plan"]["plan_id"]


def _replay(workspace: Path, plan_id: str) -> dict:
    with clean_drc():
        return route_pcb_workspace_negotiated(str(workspace), plan_id, dry_run=False,
                                              response_profile="full")


def _record(workspace: Path) -> dict:
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    return manifest["patches"][0]["negotiated_routing"]


def test_expected_open_partial_plan_commits_only_under_partial_ok(tmp_path: Path) -> None:
    workspace, candidate = _three_pad_workspace(tmp_path, "expected-open")
    before = file_sha256(candidate)
    groups = [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "pad:f8c5a365-9d24-5137-9e3b-fb791001604a"]]
    strict = _planned(candidate, groups, _expected_open_plan())
    salvage = _planned(candidate, groups, _expected_open_plan(), partial_ok=True)

    refused = _replay(workspace, strict)
    assert (refused["status"], refused["applied"]) == ("not_applicable", False)
    assert refused["error_code"] == "plan_not_applicable"
    assert refused["reason"]["reason"] == "partial_ok_required"
    assert file_sha256(candidate) == before
    assert json.loads((workspace / "workspace.json").read_text())["patches"] == []

    result = _replay(workspace, salvage)
    assert (result["status"], result["complete"]) == ("committed", False)
    assert result["detail"]["completion_gate"]["unrouted_connection_count"] == 1
    assert [(item["start_pad_id"], item["end_pad_id"], item["net_name"])
            for item in result["remaining"]] == [("pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "pad:f8c5a365-9d24-5137-9e3b-fb791001604a", "SIG")]
    manifest = json.loads((workspace / "workspace.json").read_text())
    assert manifest["state"] == "candidate_ready"
    assert manifest["candidate_board"]["sha256"] == file_sha256(candidate) != before
    record = _record(workspace)
    assert record["partial"] is True and record["complete"] is False
    assert [item["end_pad_id"] for item in record["unrouted_connections"]] == ["pad:f8c5a365-9d24-5137-9e3b-fb791001604a"]


@pytest.mark.slow
def test_partial_plan_replay_uses_the_plans_own_partial_ok(tmp_path: Path) -> None:
    """A plan_id replay commits a partial_ok plan's routed subset without the caller
    repeating partial_ok, and refuses (writing nothing) a partial plan solved without it."""
    active = tmp_path / "partial.kicad_pcb"
    active.write_text(partial_net_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "partial-replay")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    groups = [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "pad:bb3fc600-5a4a-5b6c-8f9a-dd35007d6224"]]
    params = {"rules": {"track_width_mm": 0.25, "clearance_mm": 0.2}, "layer": "F.Cu",
              "allow_vias": False, "search": {"max_expansions_per_connection": 60000}}
    strict = plan_pcb_negotiated_routes(str(candidate), groups, **params)
    salvage = plan_pcb_negotiated_routes(str(candidate), groups, partial_ok=True, **params)
    assert salvage["status"] == "partially_routed"
    before = file_sha256(candidate)

    refused = _replay(workspace, strict["plan"]["plan_id"])
    assert refused["success"] is False and refused["applied"] is False
    assert file_sha256(candidate) == before

    applied = _replay(workspace, salvage["plan"]["plan_id"])
    assert (applied["status"], applied["complete"]) == ("committed", False)
    assert applied["remaining"] and applied["detail"]["completion_gate"]["partial_ok"] is True
    assert _record(workspace)["partial"] is True


def test_partial_replay_records_unclassified_unrouted_connections(tmp_path: Path) -> None:
    """An unrouted entry without status/failure_kind must not strand an applied patch.

    The manifest record is built after the copper is already on the candidate board, so a
    planner entry that carries only the pad identity has to degrade to an "unknown"
    classification instead of raising and leaving workspace.json describing the old board.
    """
    workspace = Path(create_workspace(_routing_active(tmp_path), tmp_path / "runs",
                                      "partial")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    plan_id = _planned(candidate, [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]], {
        "success": False, "partial": True, "status": "partially_routed",
        "failure_kind": "geometry", "planner": "negotiated_detailed_grid",
        # A stub track that lands copper without closing the connection: the patch is
        # committed, the net stays open.
        "operations": [_STUB],
        "routed_connections": [],
        # The shape some planner paths emit: pad identity only, no classification.
        "unrouted_connections": [{"net": 1, "net_name": "SIG",
                                  "start_pad_id": "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "end_pad_id": "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"}],
        "metrics": {"detailed_iterations": 1, "ripup_object_count": 0,
                    "requested_connection_count": 2, "routed_connection_count": 1,
                    "unrouted_connection_count": 1},
    }, partial_ok=True)

    result = _replay(workspace, plan_id)

    # The transaction committed; the incompleteness is carried by complete.
    assert (result["status"], result["complete"]) == ("committed", False)
    on_disk = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert on_disk["state"] == "candidate_ready"
    assert len(on_disk["patches"]) == 1
    record = on_disk["patches"][0]["negotiated_routing"]
    assert record["partial"] is True
    entry, = record["unrouted_connections"]
    assert (entry["status"], entry["failure_kind"]) == ("unknown", "unknown")
    assert entry["blockers"] == []
    assert on_disk["candidate_board"]["sha256"] == file_sha256(candidate)


def test_replay_rolls_back_when_its_gate_cannot_run(tmp_path: Path) -> None:
    """A failure after the patch lands undoes the whole apply: no half-recorded copper."""
    workspace = Path(create_workspace(_routing_active(tmp_path), tmp_path / "runs",
                                      "raise")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    plan_id = _planned(candidate, [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]], {
        "success": True, "partial": False, "status": "routable",
        "failure_kind": "none", "planner": "negotiated_detailed_grid",
        "operations": [_STUB], "routed_connections": [], "unrouted_connections": [],
        "routes": [{"net": 1, "pad_ids": ["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]}],
        "metrics": {"detailed_iterations": 1, "ripup_object_count": 0},
    })
    board_before = candidate.read_bytes()
    manifest_before = (workspace / "workspace.json").read_bytes()

    with patch("kicad_auto_mcp.pcb.pcb_plan_apply.check_pad_connectivity_many",
               side_effect=RuntimeError("connectivity probe exploded")):
        result = _replay(workspace, plan_id)

    assert result["success"] is False and "connectivity probe exploded" in result["message"]
    assert candidate.read_bytes() == board_before
    assert (workspace / "workspace.json").read_bytes() == manifest_before
