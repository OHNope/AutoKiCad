"""``set_netclass_fields``: netclass edits of a generation workspace's candidate ``.kicad_pro``.

The op writes only the candidate project, refuses every value below its Board Setup floor,
records a ``rules-NNNN`` receipt, keeps the workspace fresh, invalidates route plans solved under
the old rules, and reaches the active project only through publication with project rules.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.pcb.pcb_review_policy import review_dependencies
from kicad_auto_mcp.pcb import pcb_lifecycle
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_lifecycle import inspect_workspace, publish_candidate_to_active
from kicad_auto_mcp.pcb.pcb_netclass_rules import NetclassRuleError
from kicad_auto_mcp.pcb.pcb_routing_rules import RoutingRules, rebind_routing_rules
from board_fixtures import apply_patch
from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_signal
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_signal_route
from kicad_auto_mcp.tools.pcb_workspace_tools import apply_pcb_workspace_patch

from board_fixtures import record_board_outline, confirm_publication, clean_drc, routing_board, workspace_candidate

#: The SC035HGS camera board's Board Setup floors (JLC04161H-7628 profile).
FLOORS = {"min_track_width": 0.09, "min_clearance": 0.09, "min_via_diameter": 0.25,
          "min_via_annular_width": 0.15, "min_through_hole_diameter": 0.3}


def test_scratch_net_renumbering_rebinds_per_net_rules_and_refuses_missing_net() -> None:
    source = {"objects": {"nets": [{"code": 1, "name": "SIG"}, {"code": 2, "name": "BLOCK"}]}}
    target = {"objects": {"nets": [{"code": 1, "name": "BLOCK"}, {"code": 2, "name": "SIG"}]}}
    rules = RoutingRules(0.2, 0.2, 0.6, 0.3, net_track_widths_mm={"1": 0.4},
                         net_clearances_mm={"1": 0.3}, net_vias_mm={"1": {"size_mm": 0.5, "drill_mm": 0.25}},
                         high_speed_keepout={"net_codes": [1], "exempt_net_codes": [2], "distance_mm": 1.0})
    rebound = rebind_routing_rules(rules, source, target)
    assert rebound.net_track_widths_mm == {"2": 0.4}
    assert rebound.net_clearances_mm == {"2": 0.3}
    assert rebound.net_vias_mm == {"2": {"size_mm": 0.5, "drill_mm": 0.25}}
    assert rebound.high_speed_keepout["net_codes"] == [2]
    assert rebound.high_speed_keepout["exempt_net_codes"] == [1]
    with pytest.raises(ValueError, match="missing after board normalization"):
        rebind_routing_rules(rules, source, {"objects": {"nets": [{"code": 1, "name": "BLOCK"}]}})


def _class(name: str, **values: float) -> dict:
    """An Espressif reference netclass: via 0.508/0.254 (annular 0.127 < 0.15)."""
    entry = {"name": name, "priority": -1, "clearance": 0.127, "track_width": 0.127,
             "via_diameter": 0.508, "via_drill": 0.254, "diff_pair_width": 0.1778,
             "diff_pair_gap": 0.1778, "diff_pair_via_gap": 0.1778, "microvia_diameter": 0.3,
             "microvia_drill": 0.1, "pcb_color": "rgba(0, 0, 0, 0.000)"}
    entry.update(values)
    return entry


def _project(rules: dict | None = None) -> dict:
    return {
        "board": {"design_settings": {
            "rules": dict(FLOORS if rules is None else rules),
            "track_widths": [0.0, 0.127, 0.1778, 0.635],
            "via_dimensions": [{"diameter": 0.0, "drill": 0.0},
                               {"diameter": 0.508, "drill": 0.254},
                               {"diameter": 0.762, "drill": 0.5}],
            "diff_pair_dimensions": [{"width": 0.0, "gap": 0.0, "via_gap": 0.0},
                                     {"width": 0.1778, "gap": 0.1778, "via_gap": 0.1778}]}},
        "meta": {"filename": "active.kicad_pro", "version": 3},
        "net_settings": {
            "classes": [_class("Default"), _class("CS_0"),
                        _class("DP_CSI_A_CLK", clearance=0.1778, track_width=0.1778),
                        _class("POWER", track_width=0.635, via_diameter=0.762, via_drill=0.5)],
            "netclass_patterns": [{"netclass": "DP_CSI_A_CLK", "pattern": "SIG"},
                                  {"netclass": "POWER", "pattern": "BLOCK"}]},
    }


def _workspace(tmp_path: Path, rules: dict | None = None) -> Path:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    active.with_suffix(".kicad_pro").write_text(json.dumps(_project(rules), indent=2),
                                                encoding="utf-8")
    record_board_outline(active)
    return Path(create_workspace(active, tmp_path / "runs", "netclass")["workspace"])


def _active_project(workspace: Path) -> Path:
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    return Path(manifest["active_board"]["path"]).with_suffix(".kicad_pro")


def _classes(project: Path) -> dict[str, dict]:
    document = json.loads(project.read_text(encoding="utf-8"))
    return {item["name"]: item for item in document["net_settings"]["classes"]}


def _set(netclass: str, **arguments) -> dict:
    return {"op": "set_netclass_fields", "arguments": {"netclass": netclass, **arguments}}


#: The SC035HGS fix: 100 ohm CSI geometry and every via up to the 0.15 mm annular floor.  Default
#: is split over two ops: the first alone (0.508/0.3, annular 0.104) is below the floor, and the
#: patch is judged on the final values.
CSI_FIX = [
    _set("DP_CSI_A_CLK", fields={"track_width": 0.2258, "diff_pair_width": 0.2258,
                                 "diff_pair_gap": 0.2032, "via_diameter": 0.6, "via_drill": 0.3}),
    _set("Default", fields={"via_drill": 0.3}),
    _set("Default", fields={"via_diameter": 0.6}),
    _set("CS_0", fields={"via_diameter": 0.6, "via_drill": 0.3}),
]


def test_dry_run_previews_the_candidate_change_without_writing(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    project = workspace_candidate(workspace).with_suffix(".kicad_pro")
    before = project.read_bytes()

    preview = apply_pcb_workspace_patch(str(workspace), CSI_FIX)

    assert preview["success"] is True and preview["applied"] is False
    assert preview["detail"]["project_rules_changed"] is True
    detail = json.loads((workspace / preview["detail_artifact"].removeprefix("artifact:")).read_text())["detail"]
    rules = detail["candidate_rules"]
    assert rules["invalidates_stored_route_plans"] is True
    assert rules["kicad_pro"]["netclasses"] == ["DP_CSI_A_CLK", "Default", "CS_0"]
    receipt = detail["macro_receipts"][0]
    assert receipt["fields"]["diff_pair_gap"] == {"before": 0.1778, "after": 0.2032}
    assert project.read_bytes() == before
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert "candidate_rule_changes" not in manifest


def test_apply_writes_only_the_candidate_project_and_records_a_receipt(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    candidate = workspace_candidate(workspace)
    project = candidate.with_suffix(".kicad_pro")
    active_project = _active_project(workspace)
    active_before = active_project.read_bytes()
    entry_before = (workspace / "entry.kicad_pro").read_bytes()

    result = apply_patch(workspace, CSI_FIX, dry_run=False, run_drc=False)

    assert result.status == "committed"
    assert result.detail["project_rules_changed"] is True
    classes = _classes(project)
    assert {key: classes["DP_CSI_A_CLK"][key] for key in
            ("track_width", "diff_pair_width", "diff_pair_gap", "via_diameter", "via_drill")} == {
        "track_width": 0.2258, "diff_pair_width": 0.2258, "diff_pair_gap": 0.2032,
        "via_diameter": 0.6, "via_drill": 0.3}
    for name in ("Default", "CS_0"):
        assert (classes[name]["via_diameter"], classes[name]["via_drill"]) == (0.6, 0.3)
    # Unstated fields, including ones the op cannot set, are kept.
    assert classes["DP_CSI_A_CLK"]["microvia_drill"] == 0.1
    assert active_project.read_bytes() == active_before
    assert (workspace / "entry.kicad_pro").read_bytes() == entry_before

    summary = result.detail["candidate_rules"]["kicad_pro"]
    # POWER was not touched: its 0.762/0.5 via (annular 0.131) is reported, not refused.
    assert [(item["netclass"], item["field"]) for item in summary["below_floor"]] == [
        ("POWER", "via_annular_width")]
    assert summary["presets_added"] == {
        "track_widths": [0.2258],
        "via_dimensions": [{"diameter": 0.6, "drill": 0.3}],
        "diff_pair_dimensions": [{"width": 0.2258, "gap": 0.2032, "via_gap": 0.1778}]}

    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    change = manifest["candidate_rule_changes"][0]
    assert (change["change_id"], change["patch_id"]) == ("rules-0001", "patch-0001")
    assert change["netclasses"] == ["DP_CSI_A_CLK", "Default", "CS_0"]
    assert change["files"][".kicad_pro"]["after_sha256"] == file_sha256(project)
    receipt = workspace / change["receipt"]["path"]
    assert change["receipt"]["sha256"] == file_sha256(receipt)
    document = json.loads(receipt.read_text(encoding="utf-8"))
    assert document["schema_version"] == "pcb_candidate_rules_receipt.v1"
    # The candidate board itself is untouched, so the manifest's board binding still holds.
    assert manifest["candidate_board"]["sha256"] == file_sha256(candidate)


def test_values_below_board_setup_floors_are_refused_together(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    project = workspace_candidate(workspace).with_suffix(".kicad_pro")
    before = project.read_bytes()
    operations = [
        _set("DP_CSI_A_CLK", fields={"track_width": 0.05}),
        _set("CS_0", fields={"clearance": 0.05}),
        _set("Default", fields={"via_drill": 0.254}),
        _set("POWER", fields={"via_diameter": 0.2}),
    ]
    for dry_run in (True, False):
        refused = apply_pcb_workspace_patch(str(workspace), operations, dry_run=dry_run,
                                            run_drc=False)
        assert refused["success"] is False
        assert refused["error_code"] == "netclass_below_fab_floor"
        assert {(item["netclass"], item["field"], item["floor"]) for item in refused["reason"]["received"]} == {
            ("DP_CSI_A_CLK", "track_width", "min_track_width"),
            ("CS_0", "clearance", "min_clearance"),
            ("Default", "via_drill", "min_through_hole_diameter"),
            ("Default", "via_annular_width", "min_via_annular_width"),
            ("POWER", "via_diameter", "min_via_diameter"),
            ("POWER", "via_annular_width", "min_via_annular_width"),
        }
    assert project.read_bytes() == before


def test_unknown_floors_classes_and_fields_fail_closed(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, rules={**FLOORS, "min_via_annular_width": 0.0})

    def refused(*operations: dict) -> str:
        with pytest.raises(NetclassRuleError) as raised:
            apply_patch(workspace, list(operations), dry_run=False, run_drc=False)
        return raised.value.code

    # A zero floor is KiCad's "unset", so the annular check has nothing to check against.
    assert refused(_set("Default", fields={"via_diameter": 0.6})) == "netclass_floor_unknown"
    assert refused(_set("DP_CSI_B_CLK", fields={"track_width": 0.2})) == "netclass_not_found"
    assert refused(_set("CS_0", create=True)) == "netclass_exists"
    assert refused(_set("NEW", create=True, copy_from="MISSING")) == "netclass_not_found"
    assert refused(_set("CS_0", copy_from="Default", fields={"track_width": 0.2})) == \
        "invalid_request"
    assert refused(_set("CS_0", fields={"microvia_drill": 0.2})) == "netclass_field_unsupported"
    assert refused(_set("CS_0")) == "invalid_request"
    # Fields with a known floor are still accepted.
    applied = apply_patch(workspace, [_set("CS_0", fields={"track_width": 0.2})],
                                      dry_run=False, run_drc=False)
    assert applied.detail["project_rules_changed"] is True


def test_create_class_and_assign_patterns(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    project = workspace_candidate(workspace).with_suffix(".kicad_pro")

    result = apply_patch(workspace, [
        _set("SIG_FAST", create=True, fields={"track_width": 0.2},
             patterns=["SIG", "NOPE*"]),
    ], dry_run=False, run_drc=False)

    receipt = result.detail["macro_receipts"][0]
    assert receipt["created"] is True and receipt["copied_from"] == "Default"
    assert receipt["patterns"][0] == {"pattern": "SIG", "status": "reassigned",
                                      "reassigned_from": ["DP_CSI_A_CLK"],
                                      "matched_net_count": 1, "matched_nets": ["SIG"]}
    assert receipt["patterns"][1]["matched_net_count"] == 0
    created = _classes(project)["SIG_FAST"]
    assert created["track_width"] == 0.2 and created["priority"] == 0
    assert created["via_diameter"] == 0.508  # inherited, so reported rather than refused
    below = {item["netclass"] for item in result.detail["candidate_rules"]["kicad_pro"]["below_floor"]}
    assert "SIG_FAST" in below
    patterns = json.loads(project.read_text(encoding="utf-8"))["net_settings"]["netclass_patterns"]
    assert {"netclass": "SIG_FAST", "pattern": "SIG"} in patterns
    assert not any(item["pattern"] == "SIG" and item["netclass"] != "SIG_FAST"
                   for item in patterns)

    again = apply_patch(workspace, [_set("SIG_FAST", patterns=["SIG"])],
                                    dry_run=False, run_drc=False)
    assert again.status == "no_change"
    assert again.detail["macro_receipts"][0]["patterns"][0]["status"] == "already_assigned"


def test_rules_change_keeps_the_workspace_fresh_and_refuses_older_route_plans(
        tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    candidate = workspace_candidate(workspace)
    planned = plan_pcb_signal_route(str(candidate), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                    rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
    stale_plan = planned["plan"]["plan_id"]

    apply_patch(workspace, CSI_FIX, dry_run=False, run_drc=False)

    status = inspect_workspace(workspace)
    assert status["resumable"] is True
    assert status["freshness"] == {"candidate": True, "active": True, "input_closure": True,
                                   "closure_issues": []}
    with clean_drc():
        refused = route_pcb_workspace_signal(str(workspace), stale_plan, dry_run=False)
        assert refused["error_code"] == "plan_stale"
        replanned = plan_pcb_signal_route(str(candidate), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                          rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
        applied = route_pcb_workspace_signal(
            str(workspace), replanned["plan"]["plan_id"], dry_run=False)
    assert applied["status"] == "committed"


def test_a_stale_workspace_or_a_project_outside_it_is_refused(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    candidate_project = workspace_candidate(workspace).with_suffix(".kicad_pro")
    active_project = _active_project(workspace)

    # A candidate .kicad_pro that resolves to the active project is never written.
    saved = candidate_project.read_bytes()
    candidate_project.unlink()
    candidate_project.symlink_to(active_project)
    with pytest.raises(NetclassRuleError) as raised:
        apply_patch(workspace, CSI_FIX, dry_run=False, run_drc=False)
    assert raised.value.code == "not_a_candidate_project"
    candidate_project.unlink()
    candidate_project.write_bytes(saved)

    # A rules-only patch gets the same freshness checks as a board patch.
    document = json.loads(active_project.read_text(encoding="utf-8"))
    document["board"]["design_settings"]["rules"]["min_clearance"] = 0.1
    active_project.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(KicadAutoError, match="workspace is stale"):
        apply_patch(workspace, CSI_FIX, dry_run=True, run_drc=False)
    assert candidate_project.read_bytes() == saved


def test_publication_carries_the_netclass_change_on_opt_in(tmp_path: Path, monkeypatch) -> None:
    workspace = _workspace(tmp_path)
    candidate = workspace_candidate(workspace)
    active_project = _active_project(workspace)
    apply_patch(workspace, CSI_FIX, dry_run=False, run_drc=False)
    review = tmp_path / "review.json"
    review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
        "status": "pass", "release_allowed": True,
        "input_hashes": {"board": file_sha256(candidate),
                         "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate)}}),
        encoding="utf-8")
    monkeypatch.setattr(pcb_lifecycle, "run_pcb_drc", lambda _board: {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}})

    preview = publish_candidate_to_active(workspace, review)
    changes = preview["plan"]["project_rules_diff"]["kicad_pro"]["changes"]
    assert {"path": "net_settings.classes[DP_CSI_A_CLK].diff_pair_gap", "before": 0.1778,
            "after": 0.2032} in changes["netclasses"]
    assert any(item["path"] == "board.design_settings.via_dimensions"
               for item in changes["presets"])
    assert _classes(active_project)["Default"]["via_drill"] == 0.254

    published = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    assert [record["suffix"] for record in published["audit"]["project_rules_written"]] == [
        ".kicad_pro"]
    classes = _classes(active_project)
    assert classes["DP_CSI_A_CLK"]["track_width"] == 0.2258
    assert (classes["Default"]["via_diameter"], classes["Default"]["via_drill"]) == (0.6, 0.3)


def _counting_drc(calls: list[str]):
    def run(board: Path, **kwargs: object) -> dict:
        calls.append(Path(board).name)
        return {"success": True, "clean": True,
                "report": {"violations": [], "unconnected_items": []}}
    return run


def _track(index: int) -> list[dict]:
    return [{"op": "add_track", "arguments": {
        "start": [1, 1 + 0.5 * index], "end": [2, 1 + 0.5 * index], "width_mm": 0.2,
        "layer": "F.Cu", "net": 1}}]


def _delta(outcome) -> dict:
    return outcome.validation.entries["drc"].evidence.detail["drc_delta"]


def test_drc_delta_reference_follows_the_rules_not_just_the_board(tmp_path: Path) -> None:
    """A rules change keeps the board hash, so the DRC recorded for that board under the old
    rules is not the reference for the next apply."""
    workspace = _workspace(tmp_path)
    calls: list[str] = []
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=_counting_drc(calls)):
        apply_patch(workspace, _track(0), dry_run=False)
        apply_patch(workspace, [_set("CS_0", fields={"track_width": 0.2})],
                                dry_run=False, run_drc=False)
        second = apply_patch(workspace, _track(1), dry_run=False)
        assert _delta(second)["baseline_source"] == "pre_apply_drc"
        # With run_drc the rules patch records the board under the new rules itself.
        apply_patch(workspace, [_set("CS_0", fields={"track_width": 0.25})],
                                dry_run=False, run_drc=True)
        third = apply_patch(workspace, _track(2), dry_run=False)
        assert _delta(third)["baseline_source"] == "drc_state_cache"
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert [item["change_id"] for item in manifest["candidate_rule_changes"]] == [
        "rules-0001", "rules-0002"]
    assert manifest["patches"][-1]["design_rules_sha256"] == \
        manifest["candidate_rule_changes"][-1]["design_rules_sha256"]["after"]


def test_rules_and_board_ops_share_one_transaction(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    project = workspace_candidate(workspace).with_suffix(".kicad_pro")
    before = project.read_bytes()
    missing = {"op": "remove_track", "target": {"object_id": "track:not-on-board"}}
    with clean_drc(), pytest.raises(ValueError):
        apply_patch(workspace, [CSI_FIX[0], missing], dry_run=False)
    # The board op failed after the rules were written: both are rolled back, nothing recorded.
    assert project.read_bytes() == before
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert "candidate_rule_changes" not in manifest and manifest["patches"] == []

    with clean_drc():
        result = apply_patch(workspace, [CSI_FIX[0], *_track(0)], dry_run=False)
    assert result.detail["project_rules_changed"] is True
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    change = manifest["candidate_rule_changes"][0]
    assert change["patch_id"] == manifest["patches"][0]["patch_id"] == "patch-0001"
    # The board patch ran (and is recorded) under the new rules.
    assert manifest["patches"][0]["design_rules_sha256"] == change["design_rules_sha256"]["after"]
