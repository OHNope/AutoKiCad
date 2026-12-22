"""Point-to-point cover for the Python wiring of the retro routing fields (R1+R2).

Request forwarding (``mode``, ``local_clearance_regions``, ``topology_options``), the compact
enclosure / pin-field failure rows and publication of the candidate's project rules.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_review_policy import review_dependencies
from kicad_auto_mcp.pcb import pcb_lifecycle
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.pcb.pcb_lifecycle import (ReviewStaleError, publish_candidate_to_active,
                                          publish_generation_bundle)
from board_fixtures import apply_patch

from board_fixtures import (confirm_publication, courtyard_connector_workspace, workspace_candidate)
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.runtime.server_core import error_response


def _with_rule(tmp_path: Path) -> tuple[Path, Path]:
    workspace = courtyard_connector_workspace(tmp_path)
    apply_patch(workspace, [{"op": "add_local_clearance_rule", "arguments": {
        "footprint": "J2", "clearance_mm": 0.1, "scope": {"nets": ["SIG"]}}}],
        dry_run=False, run_drc=False)
    return workspace, workspace_candidate(workspace)


@pytest.mark.kicad
def test_publication_carries_the_kicad_dru_rule_only_on_opt_in(
        tmp_path: Path, monkeypatch) -> None:
    workspace, candidate = _with_rule(tmp_path)
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    active = Path(manifest["active_board"]["path"])
    review = tmp_path / "review.json"
    review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
        "status": "pass", "release_allowed": True,
        "input_hashes": {"board": file_sha256(candidate),
                         "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate)}}),
        encoding="utf-8")
    monkeypatch.setattr(pcb_lifecycle, "run_pcb_drc", lambda _board: {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}})

    preview = publish_candidate_to_active(workspace, review)
    diff = preview["plan"]["project_rules_diff"]["kicad_dru"]
    assert diff["changed"] is True
    assert diff["local_clearance_rules"] == ["kicad_auto_local_clearance:J2"]
    assert not active.with_suffix(".kicad_dru").exists()

    published = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    assert "kicad_auto_local_clearance:J2" in active.with_suffix(".kicad_dru").read_text(
        encoding="utf-8")
    written = published["audit"]["project_rules_written"]
    assert [record["suffix"] for record in written] == [".kicad_dru"]


@pytest.mark.kicad
def test_a_kicad_dru_rule_written_after_the_review_refuses_publication(
        tmp_path: Path, monkeypatch) -> None:
    """The rule write leaves the board hash alone; the review's rules fingerprint catches it."""
    workspace = courtyard_connector_workspace(tmp_path)
    candidate = workspace_candidate(workspace)
    active = Path(json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
                  ["active_board"]["path"])
    review = tmp_path / "review.json"

    def write_review() -> None:
        review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
            "status": "pass", "release_allowed": True,
            "input_hashes": {"board": file_sha256(candidate),
                             "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate)}}),
            encoding="utf-8")

    monkeypatch.setattr(pcb_lifecycle, "run_pcb_drc", lambda _board: {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}})
    write_review()
    board_hash = file_sha256(candidate)
    apply_patch(workspace, [{"op": "add_local_clearance_rule", "arguments": {
        "footprint": "J2", "clearance_mm": 0.1, "scope": {"nets": ["SIG"]}}}],
        dry_run=False, run_drc=False)
    assert file_sha256(candidate) == board_hash

    with pytest.raises(ReviewStaleError) as refused:
        publish_candidate_to_active(
            workspace, review, confirmation_id=confirm_publication(workspace, review, True),
            dry_run=False, include_project_rules=True)
    assert error_response(refused.value)["error_code"] == "review_stale"
    assert not active.with_suffix(".kicad_dru").exists()
    with pytest.raises(ReviewStaleError):
        publish_generation_bundle(workspace, review, operation_id="op-test")

    write_review()
    publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    assert "kicad_auto_local_clearance:J2" in active.with_suffix(".kicad_dru").read_text(
        encoding="utf-8")
