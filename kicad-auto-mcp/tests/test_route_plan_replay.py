"""A stored route plan is replayed by plan_id and bound to its board and pads by hash, so an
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
from kicad_auto_mcp.pcb.response_profiles import (plan_artifact_ref, pcb_route_plan_response,
                                              persist_json_artifact)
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
        planned = plan_pcb_signal_route(str(candidate), "pad:pad-a", "pad:pad-b",
                                        rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
        artifact = planned["plan_artifact"]
        mismatch = route_pcb_workspace_signal(
            str(workspace), artifact["artifact_id"], expected_plan_sha256="sha256:deadbeef")
        applied = route_pcb_workspace_signal(str(workspace), artifact["artifact_id"],
                                             dry_run=False)
    assert mismatch["success"] is False and "plan artifact hash mismatch" in mismatch["message"]
    assert applied["success"] is True


def test_a_stored_plan_is_refused_after_the_project_rules_change(tmp_path: Path) -> None:
    """A replay applies the plan's copper without re-solving, so a netclass change made after
    planning must invalidate the plan instead of being silently ignored."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "sig-rules")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]
    planned = plan_pcb_signal_route(str(candidate), "pad:pad-a", "pad:pad-b",
                                    rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
    with_project(candidate, project_document(
        classes=[{"name": "Default", "track_width": 0.25, "clearance": 0.2},
                 {"name": "Wide", "track_width": 0.6, "clearance": 0.2}],
        assignments={"SIG": "Wide"}))

    refused = route_pcb_workspace_signal(str(workspace),
                                         planned["plan_artifact"]["artifact_id"])
    assert refused["success"] is False
    assert "different project design rules" in refused["message"]


def test_an_apply_refuses_a_plan_from_another_planner(tmp_path: Path) -> None:
    """The apply no longer names its pads, so the planner kind is what binds a plan to it."""
    from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_net

    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "sig-kind")["workspace"])
    planned = plan_pcb_signal_route(str(workspace / "candidate.kicad_pcb"), "pad:pad-a",
                                    "pad:pad-b",
                                    rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
    refused = route_pcb_workspace_net(str(workspace), planned["plan_artifact"]["artifact_id"])
    assert refused["success"] is False
    assert "plan_pcb_multi_pad_route" in refused["message"]


def test_a_plan_listing_routed_connections_says_it_is_not_connectivity(tmp_path: Path) -> None:
    payload = {"success": False, "status": "partially_routed", "partial": True,
               "routed_connections": [{"start_pad_id": "pad:a", "end_pad_id": "pad:b"}],
               "unrouted_connections": [], "operations": []}
    for profile in ("compact", "summary", "full"):
        result = pcb_route_plan_response(payload, tmp_path, profile, False)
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
            str(workspace), planned["plan_artifact"]["artifact_id"], dry_run=False,
            response_profile="full")

    assert applied["success"] is True
    assert applied["status"] == "routed"
    # The gate ran over the plan's own pads, not over nothing.
    assert applied["connectivity"]["per_net"] == [
        {"root_pad_id": "pad:pad-a", "pad_count": 2, "checked_connections": 1, "connected": True}]


def test_compact_plan_receipt_carries_the_expected_plan_sha256(tmp_path: Path) -> None:
    """The apply's required ``expected_plan_sha256`` must be readable off the plan receipt.

    In the r1 run the compact receipt carried no hash at all, so the only way to learn the
    value was to make a deliberately wrong call and read it out of the error message.  The
    value is *not* the sha256 of the artifact file (it is written with a trailing newline);
    it is the hash of the canonical body, which the ``artifact_id`` filename embeds a 20-hex
    prefix of.
    """
    from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_negotiated
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes

    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "plan-sha")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]

    with clean_drc():
        planned = plan_pcb_negotiated_routes(str(candidate), nets=["SIG"],
                                             rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
        reference = planned["plan_artifact"]
        assert reference["sha256"].startswith("sha256:")
        assert len(reference["sha256"]) == len("sha256:") + 64
        # The artifact_id filename embeds the same digest, which is how the r1 run
        # eventually recovered it; both must agree.
        assert reference["sha256"][len("sha256:"):][:20] in reference["artifact_id"]

        # And it is accepted verbatim by the apply that requires it.
        applied = route_pcb_workspace_negotiated(
            str(workspace), reference["artifact_id"], dry_run=False,
            expected_plan_sha256=reference["sha256"])
    assert applied["success"] is True


def test_a_wrong_expected_plan_sha256_still_names_the_right_one(tmp_path: Path) -> None:
    """The benign failure path is load-bearing; it must not be lost to the new field."""
    from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_negotiated
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes

    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "plan-sha-bad")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]

    with clean_drc():
        planned = plan_pcb_negotiated_routes(str(candidate), nets=["SIG"],
                                             rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
        failed = route_pcb_workspace_negotiated(
            str(workspace), planned["plan_artifact"]["artifact_id"],
            expected_plan_sha256="sha256:" + "0" * 64)
    assert failed["success"] is False
    assert planned["plan_artifact"]["sha256"] in failed["message"]


def test_the_plan_sha256_survives_the_mcp_transport_projection(tmp_path: Path) -> None:
    """The envelope shaping pass strips hashes everywhere else; this one is the exception."""
    from kicad_auto_mcp.runtime import mcp_responses

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "workspace.json").write_text("{}", encoding="utf-8")
    reference = persist_json_artifact(workspace, "pcb-negotiated-route-plan", {"success": True})
    projected = mcp_responses._project_model_response({
        "success": True, "response_profile": "compact",
        "plan_artifact": plan_artifact_ref(reference),
    })
    assert projected["plan_artifact"]["sha256"] == reference["sha256"]
    assert projected["plan_artifact"]["artifact_id"] == reference["artifact_id"]
    # The absolute path is still backend-only.
    assert "path" not in projected["plan_artifact"]


# --- partial negotiated plans: one apply contract for every envelope -----------------


_STUB = {"op": "add_track", "arguments": {
    "start": [2, 5], "end": [6, 5], "width_mm": 0.2, "layer": "F.Cu", "net": 1}}


def _routing_active(tmp_path: Path) -> Path:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    return active


def _three_pad_workspace(tmp_path: Path, name: str) -> tuple[Path, Path]:
    third = '''(footprint "Test:P3" (layer "F.Cu") (uuid "fp-c") (at 10 8)
        (property "Reference" "J3") (property "Value" "P3")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-c")))'''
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
    open_edge = {"start_pad_id": "pad:pad-b", "end_pad_id": "pad:pad-c", "status": "not_found",
                 "failure_kind": "no_neck_fits_layer_required", "pre_classified": True}
    return {
        "success": True, "status": "routable", "planner": "negotiated_detailed_grid",
        "operations": [track], "ripup_operations": [],
        "routes": [{"net": 1, "success": True, "partial": True,
                    "pad_ids": ["pad:pad-a", "pad:pad-b", "pad:pad-c"],
                    "routed_connections": [{"start_pad_id": "pad:pad-a",
                                            "end_pad_id": "pad:pad-b"}],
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
    return planned["plan_artifact"]["artifact_id"]


def _replay(workspace: Path, plan_id: str) -> dict:
    return route_pcb_workspace_negotiated(str(workspace), plan_id, dry_run=False, run_drc=False,
                                          response_profile="full")


def test_expected_open_partial_plan_commits_only_under_partial_ok(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.response_profiles import pcb_mutation_response

    workspace, candidate = _three_pad_workspace(tmp_path, "expected-open")
    before = file_sha256(candidate)
    groups = [["pad:pad-a", "pad:pad-b", "pad:pad-c"]]
    strict = _planned(candidate, groups, _expected_open_plan())
    salvage = _planned(candidate, groups, _expected_open_plan(), partial_ok=True)

    refused = _replay(workspace, strict)
    assert refused["success"] is False and refused["applied"] is False
    assert refused["status"] == "not_applied" and refused["reason"] == "partial_ok_required"
    assert file_sha256(candidate) == before
    assert json.loads((workspace / "workspace.json").read_text())["patches"] == []

    result = _replay(workspace, salvage)
    assert result["success"] is True and result["applied"] is True
    assert result["status"] == "partially_routed" and result["complete"] is False
    assert result["completion_gate"]["unrouted_connection_count"] == 1
    assert [(item["start_pad_id"], item["end_pad_id"], item["net_name"])
            for item in result["unrouted_connections"]] == [("pad:pad-b", "pad:pad-c", "SIG")]
    assert result["connectivity"]["routed_connections_connected"] is True
    manifest = json.loads((workspace / "workspace.json").read_text())
    assert manifest["state"] == "candidate_ready"
    assert manifest["candidate_board"]["sha256"] == file_sha256(candidate) != before
    record = manifest["patches"][0]["negotiated_routing"]
    assert record["partial"] is True and record["complete"] is False
    assert [item["end_pad_id"] for item in record["unrouted_connections"]] == ["pad:pad-c"]

    compact = pcb_mutation_response(result, workspace, "compact", False,
                                    kind="pcb-negotiated-route")
    assert compact["success"] is True and compact["changed"] is True
    assert compact["complete"] is False and len(compact["unrouted_connections"]) == 1


@pytest.mark.slow
def test_partial_plan_replay_uses_the_plans_own_partial_ok(tmp_path: Path) -> None:
    """A plan_id replay commits a partial_ok plan's routed subset without the caller
    repeating partial_ok, and refuses (writing nothing) a partial plan solved without it."""
    active = tmp_path / "partial.kicad_pcb"
    active.write_text(partial_net_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "partial-replay")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    groups = [["pad:pad-a", "pad:pad-b", "pad:pad-x"]]
    params = {"rules": {"track_width_mm": 0.25, "clearance_mm": 0.2}, "layer": "F.Cu",
              "allow_vias": False, "search": {"max_expansions_per_connection": 60000}}
    strict = plan_pcb_negotiated_routes(str(candidate), groups, **params)
    salvage = plan_pcb_negotiated_routes(str(candidate), groups, partial_ok=True, **params)
    assert salvage["status"] == "partially_routed"
    before = file_sha256(candidate)

    refused = _replay(workspace, strict["plan_artifact"]["artifact_id"])
    assert refused["success"] is False and refused["applied"] is False
    assert file_sha256(candidate) == before

    applied = route_pcb_workspace_negotiated(
        str(workspace), salvage["plan_artifact"]["artifact_id"],
        expected_plan_sha256=salvage["plan_artifact"]["sha256"], dry_run=False, run_drc=False,
        response_profile="full")
    assert applied["success"] is True and applied["status"] == "partially_routed"
    assert applied["complete"] is False and applied["unrouted_connections"]
    assert applied["completion_gate"]["partial_ok"] is True
    patches = json.loads((workspace / "workspace.json").read_text())["patches"]
    assert len(patches) == 1 and patches[0]["negotiated_routing"]["partial"] is True


def test_partial_replay_records_unclassified_unrouted_connections(tmp_path: Path) -> None:
    """An unrouted entry without status/failure_kind must not strand an applied patch.

    The manifest record is built after the copper is already on the candidate board, so a
    planner entry that carries only the pad identity has to degrade to an "unknown"
    classification instead of raising and leaving workspace.json describing the old board.
    """
    workspace = Path(create_workspace(_routing_active(tmp_path), tmp_path / "runs",
                                      "partial")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    plan_id = _planned(candidate, [["pad:pad-a", "pad:pad-b"]], {
        "success": False, "partial": True, "status": "partially_routed",
        "failure_kind": "geometry", "planner": "negotiated_detailed_grid",
        # A stub track that lands copper without closing the connection: the patch is
        # committed, the net stays open.
        "operations": [_STUB],
        "routed_connections": [],
        # The shape some planner paths emit: pad identity only, no classification.
        "unrouted_connections": [{"net": 1, "net_name": "SIG",
                                  "start_pad_id": "pad:pad-a", "end_pad_id": "pad:pad-b"}],
        "metrics": {"detailed_iterations": 1, "ripup_object_count": 0,
                    "requested_connection_count": 2, "routed_connection_count": 1,
                    "unrouted_connection_count": 1},
    }, partial_ok=True)

    result = _replay(workspace, plan_id)

    # The transaction committed; the incompleteness is carried by status/complete.
    assert result["success"] is True
    assert result["status"] == "partially_routed" and result["complete"] is False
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
    plan_id = _planned(candidate, [["pad:pad-a", "pad:pad-b"]], {
        "success": True, "partial": False, "status": "routable",
        "failure_kind": "none", "planner": "negotiated_detailed_grid",
        "operations": [_STUB], "routed_connections": [], "unrouted_connections": [],
        "metrics": {"detailed_iterations": 1, "ripup_object_count": 0},
    })
    board_before = candidate.read_bytes()
    manifest_before = (workspace / "workspace.json").read_bytes()

    with patch("kicad_auto_mcp.pcb.pcb_workspace_operations.check_pad_connectivity_many",
               side_effect=RuntimeError("connectivity probe exploded")):
        result = _replay(workspace, plan_id)

    assert result["success"] is False and "connectivity probe exploded" in result["message"]
    assert candidate.read_bytes() == board_before
    assert (workspace / "workspace.json").read_bytes() == manifest_before
