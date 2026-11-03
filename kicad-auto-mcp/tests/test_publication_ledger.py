"""Published project rules stay published.

Regression for the sc035hgs v1.0 release (and the upstream conversion on 2026-09-30): KiCad had the
project open while publication wrote new netclasses and size presets, and its next save wrote the
stale in-memory project back.  Every later workspace started from the reverted file, so the release
shipped the original rules.  Publication now refuses under an open project, records what it wrote,
and a new workspace puts reverted paths back into the candidate.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from board_fixtures import confirm_publication
from kicad_auto_mcp.pcb.pcb_review_policy import review_dependencies
from kicad_auto_mcp.tools import pcb_fabrication_tools
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_lifecycle import publish_candidate_to_active
from kicad_auto_mcp.pcb.pcb_project_rules import MISSING
from kicad_auto_mcp.tools.pcb_workspace_tools import publish_pcb_candidate_to_active
from kicad_auto_mcp.pcb.pcb_publication_ledger import (KiCadProjectOpenError,
                                                   PublicationConfirmationError, assign,
                                                   ledger_path, parse_path,
                                                   published_rules_status, resolve, same_value)
from test_publish_project_rules_merge import _project, _setup
from test_pcb_fabrication_profile_tools import _files, _profile


def _lock(path: Path) -> Path:
    lock = path.parent / f"~{path.name}.lck"
    lock.write_text('{"hostname": "test", "username": "test"}', encoding="utf-8")
    return lock


def test_publication_refuses_while_kicad_has_the_project_open(tmp_path: Path, monkeypatch) -> None:
    workspace, _, active, review = _setup(tmp_path, monkeypatch)
    project = active.with_suffix(".kicad_pro")
    lock = _lock(project)
    before = (active.read_bytes(), project.read_bytes())

    preview = publish_candidate_to_active(workspace, review, include_project_rules=True)
    assert preview["plan"]["kicad_open_lock_files"] == [lock.name]
    with pytest.raises(KiCadProjectOpenError, match="KiCad has this project open") as raised:
        publish_candidate_to_active(
            workspace, review, confirmation_id=confirm_publication(workspace, review, True),
            dry_run=False, include_project_rules=True)
    assert raised.value.code == "kicad_project_open"
    assert (active.read_bytes(), project.read_bytes()) == before
    assert not ledger_path(active).exists()

    lock.unlink()
    published = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    assert published["audit"]["project_rules_written"]


def test_publication_accepts_only_a_stored_confirmation_for_this_publication(
        tmp_path: Path, monkeypatch) -> None:
    workspace, _, active, review = _setup(tmp_path, monkeypatch)
    before = active.read_bytes()

    def publish(confirmation_id: str | None, rules: bool = False) -> dict:
        return publish_candidate_to_active(workspace, review, confirmation_id=confirmation_id,
                                           dry_run=False, include_project_rules=rules)

    for invented in (None, "conf.pcb.publish.20261010",
                     "pcb-publication-confirmation-" + "0" * 32):
        with pytest.raises(PublicationConfirmationError):
            publish(invented)
    board_only = confirm_publication(workspace, review)
    with pytest.raises(PublicationConfirmationError, match="include_project_rules"):
        publish(board_only, rules=True)
    assert active.read_bytes() == before and not ledger_path(active).exists()

    receipt = publish_pcb_candidate_to_active(str(workspace), str(review), board_only,
                                              dry_run=False)
    assert receipt["applied"] and receipt["confirmation_id"] == board_only
    assert receipt["active_after_sha256"] == file_sha256(active)
    assert receipt["post_publish_drc"]["error_count"] == 0
    assert Path(receipt["audit"]["path"]).is_file() and Path(receipt["backup"]).is_file()
    with pytest.raises(PublicationConfirmationError, match="different active_before_sha256"):
        publish(board_only)


def test_a_stale_kicad_save_is_detected_and_the_next_workspace_restores_it(
        tmp_path: Path, monkeypatch) -> None:
    workspace, candidate, active, review = _setup(tmp_path, monkeypatch)
    project = active.with_suffix(".kicad_pro")
    stale = project.read_bytes()  # what KiCad holds in memory before the publication
    publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    published = _project(project)
    ledger = json.loads(ledger_path(active).read_text(encoding="utf-8"))
    rows = ledger["publications"][-1]["project_rules"][".kicad_pro"]
    widths = next(row for row in rows if row["rendered"] == "board.design_settings.track_widths")
    assert widths["after"] == published["board"]["design_settings"]["track_widths"]
    assert widths["before"] == [0.0, 0.2]
    assert published_rules_status(active)["status"] == "consistent"

    project.write_bytes(stale)  # KiCad saves its stale copy
    status = published_rules_status(active)
    assert status["status"] == "reverted" and not status["changed"]
    assert "board.design_settings.track_widths" in {item["path"] for item in status["reverted"]}

    again = create_workspace(active, tmp_path / "runs", "g2")
    restored = again["manifest"]["published_project_rules"]
    assert restored["status"] == "reverted"
    assert set(restored["restored"]) == {item["path"] for item in status["reverted"]}
    workspace2 = Path(again["workspace"])
    candidate2 = _project(workspace2 / "candidate.kicad_pro")
    assert candidate2["net_settings"] == published["net_settings"]
    assert (candidate2["board"]["design_settings"]["track_widths"]
            == published["board"]["design_settings"]["track_widths"])

    review2 = tmp_path / "review2.json"
    review2.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
        "status": "pass", "release_allowed": True,
        "input_hashes": {"board": file_sha256(workspace2 / "candidate.kicad_pcb"),
                         "design_rules": design_rules_fingerprint(workspace2 / "candidate.kicad_pcb")}, "dependencies": review_dependencies(workspace2 / "candidate.kicad_pcb")}}),
        encoding="utf-8")
    publish_candidate_to_active(
        workspace2, review2, confirmation_id=confirm_publication(workspace2, review2, True),
        dry_run=False, include_project_rules=True)
    assert _project(project)["net_settings"] == published["net_settings"]
    assert published_rules_status(active)["status"] == "consistent"


def test_an_edit_after_publication_is_reported_not_overwritten(tmp_path: Path, monkeypatch) -> None:
    workspace, _, active, review = _setup(tmp_path, monkeypatch)
    project = active.with_suffix(".kicad_pro")
    publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    edited = _project(project)
    edited["board"]["design_settings"]["track_widths"] = [0.0, 0.2, 0.4]
    project.write_text(json.dumps(edited, indent=2), encoding="utf-8")

    status = published_rules_status(active)
    assert status["status"] == "changed" and not status["reverted"]
    again = create_workspace(active, tmp_path / "runs", "g2")
    assert again["manifest"]["published_project_rules"]["restored"] == []
    candidate2 = _project(Path(again["workspace"]) / "candidate.kicad_pro")
    assert candidate2["board"]["design_settings"]["track_widths"] == [0.0, 0.2, 0.4]


def test_fabrication_profile_write_refuses_while_kicad_has_the_project_open(tmp_path) -> None:
    board, project = _files(tmp_path)
    lock = _lock(board)
    before = (board.read_bytes(), project.read_bytes())
    preview = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), _profile())
    assert preview["success"] and preview["detail"]["kicad_open_lock_files"] == [lock.name]
    refused = pcb_fabrication_tools.apply_pcb_fabrication_profile(
        str(board), _profile(), file_sha256(board), file_sha256(project), dry_run=False)
    assert refused["success"] is False and refused["error_code"] == "kicad_project_open"
    assert (board.read_bytes(), project.read_bytes()) == before


def test_rule_paths_resolve_and_assign_through_keyed_lists() -> None:
    document = {"net_settings": {"classes": [{"name": "Default", "clearance": 0.2}],
                                 "netclass_patterns": [{"netclass": "P", "pattern": "VCC"}]}}
    parts = parse_path("net_settings.classes[Default].clearance")
    assert parts == ["net_settings", "classes", "[Default]", "clearance"]
    assert resolve(document, parts) == 0.2
    assert resolve(document, parse_path("net_settings.classes[PWR].clearance")) is MISSING
    assert assign(document, parse_path("net_settings.classes[PWR]"), {"name": "PWR", "clearance": 0.1})
    assert assign(document, parts, 0.15)
    assert assign(document, parse_path("net_settings.netclass_patterns[P:VCC]"), MISSING)
    assert document["net_settings"]["classes"] == [{"name": "Default", "clearance": 0.15},
                                                   {"name": "PWR", "clearance": 0.1}]
    assert document["net_settings"]["netclass_patterns"] == []
    # KiCad may add default fields to a class and re-round floats; neither is a change.
    assert same_value({"name": "PWR", "clearance": 0.1},
                      {"name": "PWR", "clearance": 0.1 + 1e-12, "tuning_profile": ""})
    assert not same_value({"clearance": 0.1}, {"clearance": 0.11})
