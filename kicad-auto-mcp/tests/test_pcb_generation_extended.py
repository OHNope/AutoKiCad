from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.pcb.pcb_review_policy import review_dependencies
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_lifecycle import (checkpoint_workspace, inspect_workspace,
                                          publish_candidate_to_active,
                                          publish_generation_bundle)
from kicad_auto_mcp.pcb.pcb_postfill import analyze_postfill
from kicad_auto_mcp.pcb.pcb_special_routing import plan_special_routes
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint

from board_fixtures import record_board_outline, confirm_publication, workspace_candidate
from board_fixtures import routing_rules


def extended_board(*, filled: bool = False) -> str:
    filled_polygon = '''
      (zone (net 2) (net_name "GND") (layer "B.Cu") (uuid "94ded71c-c5df-54a2-b2ed-7bac453fbdc8")
        (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2)
        (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
        (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10)))
        (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10))))''' if filled else ""
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (2 "In1.Cu" signal) (4 "In2.Cu" signal) (31 "B.Cu" signal)
              (44 "Edge.Cuts" user))
      (net 0 "") (net 1 "SIG") (net 2 "GND")
      (footprint "Test:A" (layer "F.Cu") (uuid "f0e385e5-5c19-58c1-8556-108ef67956ce") (at 2 5)
        (property "Reference" "J1")
        (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5)
          (layers "*.Cu") (net 2 "GND") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))
      (footprint "Test:B" (layer "F.Cu") (uuid "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e") (at 3 2)
        (property "Reference" "J2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))
      (footprint "Test:C" (layer "F.Cu") (uuid "74a093ab-9824-58ea-ad0d-7511ead7b406") (at 17 2)
        (property "Reference" "J3")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "f8c5a365-9d24-5137-9e3b-fb791001604a")))
      {filled_polygon}
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def review_manifest(board_sha256: str, candidate: Path, *, release_allowed: bool = True) -> dict:
    """Build a pcb_review.v1 manifest in the shape skills/pcb-review actually publishes."""
    return {
        "schema_version": "pcb_review.v1",
        "gate_result": {
            "status": "pass" if release_allowed else "fail",
            "release_allowed": release_allowed,
            "generation_iteration_allowed": True,
            "input_hashes": {"board": board_sha256,
                             "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate),
            "required_check_coverage": 1.0,
        },
    }


def test_extended_mutations_and_workspace_checkpoint_smoke(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(extended_board(), encoding="utf-8")
    graph = read_pcb_graph(active)
    assert graph["board"]["copper_layers"] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    planned = write_board_operations(active, [
        {"op": "add_via", "arguments": {"at": [5, 5], "size_mm": 0.4,
         "drill_mm": 0.2, "layers": ["F.Cu", "In1.Cu"],
         "via_type": "microvia", "net": 1}},
        {"op": "add_arc_track", "arguments": {"start": [2, 2], "mid": [3, 3],
         "end": [4, 2], "width_mm": 0.2, "layer": "In1.Cu", "net": 1}},
    ])
    assert len(planned) == 2
    record_board_outline(active)
    created = create_workspace(active, tmp_path / "runs", "extended")
    assert created["manifest"]["predecessor"] is None
    workspace = Path(created['workspace'])
    assert inspect_workspace(workspace)["resumable"]
    checkpoint = checkpoint_workspace(workspace, "cp-1", dry_run=False, operation_id="op-test")
    assert Path(checkpoint["snapshot_path"]).is_file()
    assert checkpoint["snapshot"]["review_vector_status"] == "unknown"
    assert checkpoint["snapshot"]["review_vector"]["drc_count"] is None
    board_hash = file_sha256(active)
    review = tmp_path / "pcb-review.json"
    review.write_text(json.dumps(review_manifest(board_hash, workspace_candidate(workspace))), encoding="utf-8")
    published = publish_generation_bundle(workspace, review, board_hash, dry_run=False, operation_id="op-test")
    assert published["success"] and Path(published["publication"]["path"]).is_dir()
    with patch("kicad_auto_mcp.pcb.pcb_lifecycle.run_pcb_drc",
               return_value={"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}}):
        active_publish = publish_candidate_to_active(
            workspace, review, board_hash, board_hash, confirm_publication(workspace, review),
            dry_run=False,
        )
    assert active_publish["success"] and active_publish["audit"]["roundtrip"]
    # The next workspace names the one that published the board it starts from, and its bundle.
    successor = create_workspace(active, tmp_path / "runs", "extended-2")["manifest"]
    bundle_file = Path(published["publication"]["path"]) / "pcb_generation_bundle.json"
    assert successor["predecessor"]["generation_id"] == "extended"
    assert successor["predecessor"]["active_board_unchanged"]
    assert successor["predecessor"]["bundle"] == {
        "publication_id": published["publication"]["publication_id"],
        "path": str(bundle_file), "sha256": file_sha256(bundle_file)}


def _publication_workspace(tmp_path: Path) -> tuple[Path, str]:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(extended_board(), encoding="utf-8")
    record_board_outline(active)
    workspace = Path(create_workspace(active, tmp_path / "runs", "gate")["workspace"])
    return workspace, file_sha256(active)


def test_publication_rejects_a_review_of_another_board(tmp_path: Path) -> None:
    workspace, board_hash = _publication_workspace(tmp_path)
    review = tmp_path / "other-board-review.json"
    review.write_text(json.dumps(review_manifest("sha256:" + "f" * 64, workspace_candidate(workspace))), encoding="utf-8")
    with pytest.raises(ValueError, match="different board"):
        publish_generation_bundle(workspace, review, board_hash, dry_run=True, operation_id="op-test")
    with pytest.raises(ValueError, match="different board"):
        publish_candidate_to_active(workspace, review, board_hash, board_hash, dry_run=True)


def test_publication_rejects_a_review_without_a_bound_board_hash(tmp_path: Path) -> None:
    workspace, board_hash = _publication_workspace(tmp_path)
    review = tmp_path / "unbound-review.json"
    review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
        "status": "pass", "release_allowed": True}}), encoding="utf-8")
    with pytest.raises(ValueError, match="reviewed board hash"):
        publish_generation_bundle(workspace, review, board_hash, dry_run=True, operation_id="op-test")


def test_release_allowed_is_the_published_review_gate_field(tmp_path: Path) -> None:
    workspace, board_hash = _publication_workspace(tmp_path)
    granted = tmp_path / "granted.json"
    granted.write_text(json.dumps(review_manifest(board_hash, workspace_candidate(workspace))), encoding="utf-8")
    assert publish_generation_bundle(workspace, granted, board_hash,
                                     dry_run=True, operation_id="op-test")["plan"]["release_ready"]
    refused = tmp_path / "refused.json"
    refused.write_text(json.dumps(review_manifest(board_hash, workspace_candidate(workspace), release_allowed=False)),
                       encoding="utf-8")
    assert not publish_generation_bundle(workspace, refused, board_hash,
                                         dry_run=True, operation_id="op-test")["plan"]["release_ready"]
    with pytest.raises(ValueError, match="has not granted release"):
        publish_candidate_to_active(workspace, refused, board_hash, board_hash, dry_run=True)


def test_publication_self_verifies_without_a_relayed_hash(tmp_path: Path) -> None:
    """Publish accepts a missing expected hash and re-hashes the candidate itself.

    The workspace manifest records the candidate board hash; when the caller omits
    ``expected_candidate_sha256`` the server verifies the on-disk candidate against the
    manifest, so the model never has to relay a hash back to publish.
    """
    workspace, board_hash = _publication_workspace(tmp_path)
    review = tmp_path / "granted.json"
    review.write_text(json.dumps(review_manifest(board_hash, workspace_candidate(workspace))), encoding="utf-8")
    published = publish_generation_bundle(workspace, review, None, dry_run=True, operation_id="op-test")
    assert published["success"] and published["plan"]["release_ready"]



def test_publication_self_verification_rejects_a_tampered_candidate(tmp_path: Path) -> None:
    """With no relayed hash, publish still fails when the candidate file moved on disk."""
    workspace, board_hash = _publication_workspace(tmp_path)
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]
    candidate.write_bytes(candidate.read_bytes() + b"\n")
    review = tmp_path / "granted.json"
    review.write_text(json.dumps(review_manifest(board_hash, workspace_candidate(workspace))), encoding="utf-8")
    with pytest.raises(ValueError, match="candidate hash does not match publication precondition"):
        publish_generation_bundle(workspace, review, None, dry_run=True, operation_id="op-test")


def test_postfill_analysis_reads_persisted_polygon(tmp_path: Path) -> None:
    board = tmp_path / "filled.kicad_pcb"
    board.write_text(extended_board(filled=True), encoding="utf-8")
    result = analyze_postfill(board)
    assert result["success"] and result["filled_polygon_count"] == 1
    assert result["connectivity"]["served_pad_count"] == 1
    # The fields an agent needs to aim a stitching via into a pour pocket without
    # parsing the board: the filled rectangle is (0,0)-(20,10).
    polygon = result["polygons"][0]
    assert polygon["centroid_mm"] == {"x_mm": 10.0, "y_mm": 5.0}
    assert polygon["bounds_mm"] == {"min_x_mm": 0.0, "min_y_mm": 0.0,
                                    "max_x_mm": 20.0, "max_y_mm": 10.0}
    assert len(polygon["outline"]) == 4
    updated = write_board_operations(board, [{"op": "update_zone",
        "target": {"kicad_uuid": "94ded71c-c5df-54a2-b2ed-7bac453fbdc8"},
        "arguments": {"min_thickness_mm": 0.25}}])
    assert updated[0]["fill_invalidated"]


def test_special_router_requires_sourced_profile(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    board.write_text(extended_board(), encoding="utf-8")
    with pytest.raises(ValueError, match="evidence_refs"):
        plan_special_routes(board, {"schema_version": "special_routing_profile.v1",
                                    "profile_id": "rf-test", "kind": "rf", "evidence_refs": [],
                                    "maximum_length_mm": 10},
                            [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"]], routing_rules(board, 0.2, 0.15))
    planned = plan_special_routes(
        board, {"schema_version": "special_routing_profile.v1", "profile_id": "rf-test",
                "kind": "rf", "evidence_refs": [{"source": "fixture"}],
                "maximum_length_mm": 100, "maximum_vias": 2},
        [["pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "pad:f8c5a365-9d24-5137-9e3b-fb791001604a"]], routing_rules(board, 0.2, 0.15), grid_mm=0.5, layer="F.Cu", allow_vias=False,
    )
    assert planned["success"] and planned


def test_post_publication_drc_blocks_on_errors_only(tmp_path: Path) -> None:
    """Warnings never block active publication; an error fails with an actionable summary."""
    from kicad_auto_mcp.pcb.pcb_lifecycle import PostPublicationDrcError
    from kicad_auto_mcp.runtime.server_core import error_response

    workspace, board_hash = _publication_workspace(tmp_path)
    review = tmp_path / "granted.json"
    review.write_text(json.dumps(review_manifest(board_hash, workspace_candidate(workspace))), encoding="utf-8")
    warning = {"type": "silk_overlap", "severity": "warning", "description": "silk",
               "items": [{"uuid": "f0e385e5-5c19-58c1-8556-108ef67956ce", "pos": {"x": 2, "y": 5}}]}
    warnings_only = {"success": True, "clean": False,
                     "report": {"violations": [warning] * 3, "unconnected_items": []}}
    with patch("kicad_auto_mcp.pcb.pcb_lifecycle.run_pcb_drc", return_value=warnings_only):
        published = publish_candidate_to_active(workspace, review, None, None,
                                                confirm_publication(workspace, review),
                                                dry_run=False)
    assert published["success"]
    assert published["audit"]["drc_summary"]["warning_count"] == 3
    assert published["audit"]["drc_summary"]["error_count"] == 0

    active = Path(json.loads((workspace / "workspace.json").read_text())["active_board"]["path"])
    before = active.read_bytes()
    error = {"type": "clearance", "severity": "error", "description": "Clearance violation",
             "items": [{"uuid": "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "pos": {"x": 3, "y": 2}}]}
    failing = {"success": True, "clean": False,
               "report": {"violations": [warning, error], "unconnected_items": []}}
    with patch("kicad_auto_mcp.pcb.pcb_lifecycle.run_pcb_drc", return_value=failing), \
            pytest.raises(PostPublicationDrcError) as raised:
        publish_candidate_to_active(workspace, review, None, None,
                                    confirm_publication(workspace, review), dry_run=False)
    assert active.read_bytes() == before
    payload = error_response(raised.value)
    assert payload["error_code"] == "post_publication_drc_failed"
    summary = payload["reason"]["drc_summary"]
    assert (summary["error_count"], summary["warning_count"], summary["unconnected_count"]) \
        == (1, 1, 0)
    assert summary["by_type"] == {"clearance": {"error": 1}, "silk_overlap": {"warning": 1}}
    assert summary["errors"][0]["type"] == "clearance"
    assert summary["errors"][0]["alias"] == "J2.1"
