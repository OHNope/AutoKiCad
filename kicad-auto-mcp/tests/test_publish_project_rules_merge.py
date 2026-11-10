"""Publication merges the candidate's project rules by JSON path (base = workspace entry).

Regression for the sc035hgs publish that dropped the 0.25 mm track-width preset written by
``apply_pcb_power_distribution_rules``: only a hand-kept list of netclass keys was copied.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from board_fixtures import record_board_outline, confirm_publication
from kicad_auto_mcp.pcb.pcb_review_policy import review_dependencies
from kicad_auto_mcp.pcb import pcb_lifecycle
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_layer_roles import default_four_layer_board_text
from kicad_auto_mcp.pcb.pcb_lifecycle import ReviewStaleError, publish_candidate_to_active
from kicad_auto_mcp.pcb.pcb_input_equivalence import board_content_difference
from board_fixtures import apply_patch
from kicad_auto_mcp.tools.pcb_power_sizing_tools import (apply_pcb_power_distribution_rules,
                                                   plan_pcb_power_distribution)
from kicad_auto_mcp.pcb.pcb_project_rules import ProjectRulesConflictError
from kicad_auto_mcp.runtime.server_core import error_response
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_workspace_tx import design_rules_freshness

RAIL = {"net_name": "VCC", "continuous_current_a": 1.0, "max_voltage_drop_mv": 50,
        "worst_case_length_mm": 30, "current_basis": "user_confirmed", "layers": ["F.Cu"],
        "evidence_refs": ["test"]}
_EDGES = "".join(
    f'  (gr_line (start {a}) (end {b}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e{i}"))\n'
    for i, (a, b) in enumerate((("0 0", "80 0"), ("80 0", "80 60"), ("80 60", "0 60"), ("0 60", "0 0"))))


def _sha(path: Path) -> str:
    return file_sha256(path)


def _project(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _setup(tmp_path: Path, monkeypatch, *, move_board: bool = True):
    """Active project + workspace whose candidate carries power rules (and, optionally, a via)."""
    active = tmp_path / "proj" / "power.kicad_pcb"
    active.parent.mkdir()
    text = default_four_layer_board_text().rstrip()
    active.write_text(text[:-1] + '\n  (net 0 "") (net 1 "VCC")\n' + _EDGES + ")\n",
                      encoding="utf-8")
    active.with_suffix(".kicad_pro").write_text(json.dumps({
        "meta": {"filename": "power.kicad_pro", "version": 3},
        "board": {"design_settings": {"track_widths": [0.0, 0.2],
                                      "via_dimensions": [{"diameter": 0.0, "drill": 0.0}]}},
        "net_settings": {"classes": [{"name": "Default", "track_width": 0.2, "clearance": 0.2,
                                      "via_diameter": 0.6, "via_drill": 0.3}],
                         "netclass_patterns": []}}, indent=2), encoding="utf-8")
    record_board_outline(active)
    workspace = Path(create_workspace(active, tmp_path / "runs", "g")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    if move_board:
        apply_patch(workspace, [{"op": "add_via", "arguments": {
            "at": [5, 5], "size_mm": 0.6, "drill_mm": 0.3, "layers": ["F.Cu", "B.Cu"],
            "net": 1}}], dry_run=False, run_drc=False)
    calculated = plan_pcb_power_distribution(str(candidate), [RAIL])
    plan = plan_pcb_power_distribution(
        str(candidate), [RAIL],
        width_overrides_mm={"VCC": 0.25 + calculated["rails"][0]["netclass_track_width_mm"]})
    applied = apply_pcb_power_distribution_rules(
        str(candidate), plan["plan"]["plan_id"], dry_run=False)
    assert applied["status"] == "committed"
    review = tmp_path / "review.json"
    review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
        "status": "pass", "release_allowed": True,
        "input_hashes": {"board": _sha(candidate),
                         "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate)}}),
        encoding="utf-8")
    monkeypatch.setattr(pcb_lifecycle, "run_pcb_drc", lambda _board: {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}})
    return workspace, candidate, active, review


def test_publish_merges_every_candidate_path_and_keeps_active_edits(
        tmp_path: Path, monkeypatch) -> None:
    workspace, candidate, active, review = _setup(tmp_path, monkeypatch)
    project = active.with_suffix(".kicad_pro")
    edited = _project(project)
    edited["text_variables"] = {"REV": "B"}  # the user's independent change, another path
    project.write_text(json.dumps(edited, indent=2), encoding="utf-8")

    preview = publish_candidate_to_active(workspace, review)
    diff = preview["plan"]["project_rules_diff"]["kicad_pro"]
    paths = {row["path"] for rows in diff["changes"].values() for row in rows}
    assert "board.design_settings.track_widths" in paths
    assert "board.design_settings.via_dimensions" in paths
    assert any(path.startswith("net_settings.classes[PWR_VCC]") for path in paths)
    assert not any(path.startswith("text_variables") for path in paths)
    assert preview["plan"]["board_already_published"] is False
    assert preview["plan"]["board_changed"] is True
    assert preview["plan"]["project_rules_changed"] is False  # include_project_rules=False

    published = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    after, source = _project(project), _project(candidate.with_suffix(".kicad_pro"))
    for key in ("track_widths", "via_dimensions"):
        assert after["board"]["design_settings"][key] == source["board"]["design_settings"][key]
    assert after["net_settings"] == source["net_settings"]
    assert after["text_variables"] == {"REV": "B"}
    assert after["meta"]["filename"] == "power.kicad_pro"
    assert board_content_difference(active.read_bytes(), candidate.read_bytes()) is None
    written = published["audit"]["project_rules_written"]
    assert written[0]["suffix"] == ".kicad_pro"
    assert "board.design_settings.track_widths" in written[0]["paths"]


def test_same_path_conflict_fails_closed_and_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    workspace, candidate, active, review = _setup(tmp_path, monkeypatch)
    project = active.with_suffix(".kicad_pro")
    for path, value in ((candidate.with_suffix(".kicad_pro"), 0.15), (project, 0.12)):
        edited = _project(path)
        edited["board"]["design_settings"]["rules"] = {"min_clearance": value}
        path.write_text(json.dumps(edited, indent=2), encoding="utf-8")
    document = _project(review)
    document["gate_result"]["input_hashes"]["design_rules"] = design_rules_fingerprint(candidate)
    document["gate_result"]["dependencies"] = review_dependencies(candidate)
    review.write_text(json.dumps(document), encoding="utf-8")
    before = (active.read_bytes(), project.read_bytes())

    with pytest.raises(ProjectRulesConflictError) as raised:
        publish_candidate_to_active(
            workspace, review, confirmation_id=confirm_publication(workspace, review, True),
            dry_run=False, include_project_rules=True)
    payload = error_response(raised.value)
    assert payload["error_code"] == "project_rules_conflict"
    assert payload["reason"]["conflicts"] == ["board.design_settings.rules.min_clearance"]
    assert (active.read_bytes(), project.read_bytes()) == before


def test_rules_only_republish_applies_the_missing_preset(tmp_path: Path, monkeypatch) -> None:
    workspace, candidate, active, review = _setup(tmp_path, monkeypatch, move_board=False)
    project = active.with_suffix(".kicad_pro")
    # An earlier publication that carried the board but not the rules.
    first = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review), dry_run=False)
    assert first["audit"]["project_rules_written"] == []
    assert _project(project)["board"]["design_settings"]["track_widths"] == [0.0, 0.2]

    again = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    audit = again["audit"]
    assert audit["board_already_published"] is True
    assert (audit["board_changed"], audit["project_rules_changed"]) == (False, True)
    assert Path(audit["backup"]).is_file()
    source = _project(candidate.with_suffix(".kicad_pro"))
    assert (_project(project)["board"]["design_settings"]["track_widths"]
            == source["board"]["design_settings"]["track_widths"])
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    bound = next(item for item in manifest["design_rules"]["files"]
                 if item["suffix"] == ".kicad_pro")
    assert bound["sha256"] == _sha(project)
    # A third call has nothing left to write.
    third = publish_candidate_to_active(workspace, review, include_project_rules=True)
    assert third["plan"]["project_rules_diff"]["changed_any"] is False


def test_power_rules_applied_after_the_review_refuse_publication(
        tmp_path: Path, monkeypatch) -> None:
    workspace, candidate, active, review = _setup(tmp_path, monkeypatch, move_board=False)
    project = active.with_suffix(".kicad_pro")

    def write_review() -> None:
        review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
            "status": "pass", "release_allowed": True,
            "input_hashes": {"board": _sha(candidate),
                             "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate)}}),
            encoding="utf-8")

    write_review()
    calculated = plan_pcb_power_distribution(str(candidate), [RAIL])
    plan = plan_pcb_power_distribution(
        str(candidate), [RAIL],
        width_overrides_mm={"VCC": 0.5 + calculated["rails"][0]["netclass_track_width_mm"]})
    applied = apply_pcb_power_distribution_rules(
        str(candidate), plan["plan"]["plan_id"], dry_run=False)
    assert applied["status"] == "committed" and set(applied["effects"]["written"]) == {"project_rules"}
    before = project.read_bytes()
    with pytest.raises(ReviewStaleError) as refused:
        publish_candidate_to_active(
            workspace, review, confirmation_id=confirm_publication(workspace, review, True),
            dry_run=False, include_project_rules=True)
    assert error_response(refused.value)["error_code"] == "review_stale"
    assert "design_rules" in refused.value.drift
    assert project.read_bytes() == before

    write_review()
    # KiCad rewrites meta whenever it opens the project; that is not a rule change.
    opened = _project(candidate.with_suffix(".kicad_pro"))
    opened["meta"]["version"] = 99
    candidate.with_suffix(".kicad_pro").write_text(json.dumps(opened), encoding="utf-8")
    published = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    assert published["audit"]["project_rules_changed"] is True
    assert (_project(project)["net_settings"]
            == _project(candidate.with_suffix(".kicad_pro"))["net_settings"])


def test_opening_the_project_after_a_rules_publication_keeps_the_workspace_fresh(
        tmp_path: Path, monkeypatch) -> None:
    """rec11: the publish re-bound the sha but kept the pre-publish entry copy, and KiCad then
    added its ``erc``/``schematic`` sections on open; the workspace refused every later patch."""
    workspace, _candidate, active, review = _setup(tmp_path, monkeypatch, move_board=False)
    publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    project = active.with_suffix(".kicad_pro")
    opened = _project(project)
    opened["erc"] = {"meta": {"version": 1}, "pin_map": [[0]]}
    opened["schematic"] = {"legacy_lib_dir": ""}
    project.write_text(json.dumps(opened, indent=2), encoding="utf-8")
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert design_rules_freshness(manifest, workspace) == []

    opened["net_settings"]["classes"][0]["clearance"] = 0.3
    project.write_text(json.dumps(opened, indent=2), encoding="utf-8")
    assert design_rules_freshness(manifest, workspace) == [".kicad_pro"]
