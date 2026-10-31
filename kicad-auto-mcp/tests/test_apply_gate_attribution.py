"""Apply gates judge only what the apply itself introduced.

The DRC delta is taken against the board immediately before the apply (a prior
patch's recorded after-state, or one pre-apply DRC), warnings never block, and a
rolled-back apply never reports ``changed: true``.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

from kicad_auto_mcp.pcb.pcb_drc_phase import assess_drc_phase, drc_delta_blocks
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_gated_patch, apply_workspace_patch
from kicad_auto_mcp.pcb.pcb_special_routing import route_workspace_special
from kicad_auto_mcp.pcb.response_profiles import pcb_mutation_response, persist_json_artifact
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.core.hash_utils import file_sha256


BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "SIG"))'''

# A placement-era error the first patch introduces, then silk warnings and a
# genuinely new clearance error for the second.
PLACEMENT_ERROR = {"type": "clearance", "severity": "error", "description": "placement",
                   "items": [{"uuid": "fp-a"}, {"uuid": "fp-b"}]}
SILK_WARNING = {"type": "silk_over_copper", "severity": "warning", "description": "silk",
                "items": [{"uuid": "fp-a-ref"}]}
NEW_ERROR = {"type": "clearance", "severity": "error", "description": "new copper",
             "items": [{"uuid": "trk-1"}, {"uuid": "fp-b"}]}


def _track(index: int) -> list[dict]:
    return [{"op": "add_track", "arguments": {
        "start": [1, 1 + index], "end": [2, 1 + index], "width_mm": 0.25,
        "layer": "F.Cu", "net": 1,
    }}]


def _fake_drc(states: dict[int, list[dict]], calls: list[str]):
    def run(board: Path, **kwargs: object) -> dict:
        text = Path(board).read_text(encoding="utf-8")
        segments = text.count("(segment")
        calls.append(f"{Path(board).name}:{segments}")
        return {"success": True, "clean": not states[segments],
                "report": {"violations": list(states[segments]), "unconnected_items": []}}
    return run


def _workspace(tmp_path: Path, name: str) -> Path:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    return Path(create_workspace(active, tmp_path / "runs", name)["workspace"])


def test_warnings_only_delta_does_not_reject() -> None:
    delta = {"newly_introduced_identity_count": 2,
             "newly_introduced_violations": [SILK_WARNING,
                                             {**SILK_WARNING, "type": "isolated_copper"}]}
    assessed = assess_drc_phase(delta, {"report": {}}, {"objects": {}}, _track(0))
    assert assessed["newly_introduced_warning_count"] == 2
    assert assessed["blocking_newly_introduced_identity_count"] == 0
    assert drc_delta_blocks(assessed) is False


def test_new_error_or_selected_net_open_rejects() -> None:
    delta = {"newly_introduced_identity_count": 2,
             "newly_introduced_violations": [SILK_WARNING, NEW_ERROR]}
    assessed = assess_drc_phase(delta, {"report": {}}, {"objects": {}}, _track(0))
    assert assessed["newly_introduced_error_count"] == 1
    assert drc_delta_blocks(assessed) is True

    graph = {"objects": {"nets": [{"code": 1, "name": "SIG"}, {"code": 2, "name": "OTHER"}]}}
    opened = assess_drc_phase({"newly_introduced_identity_count": 0,
                               "unconnected_increase_by_net": {"SIG": 1, "OTHER": 3}},
                              {"report": {}}, graph, _track(0))
    # Only the net this apply writes counts; OTHER's opens are not attributable to it.
    assert opened["blocking_unconnected_increase_nets"] == ["SIG"]
    assert drc_delta_blocks(opened) is True


def test_delta_baseline_is_pre_apply_state_not_entry(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, "attr-baseline")
    calls: list[str] = []
    states = {0: [], 1: [PLACEMENT_ERROR], 2: [PLACEMENT_ERROR, SILK_WARNING],
              3: [PLACEMENT_ERROR, SILK_WARNING, NEW_ERROR]}
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=_fake_drc(states, calls)):
        first = apply_workspace_patch(workspace, _track(0), dry_run=False)
        # Relative to the board before it (one pre-apply DRC) the placement error is new.
        assert drc_delta_blocks(first["drc_delta"]) is True
        # Force the recorded-prior-patch path (the receipt's DRC artifact).
        shutil.rmtree(workspace / ".kicad-auto" / "drc-state")
        second = apply_workspace_patch(workspace, _track(1), dry_run=False)
        delta = second["drc_delta"]
        assert delta["baseline_source"] == "previous_patch_after"
        assert delta["before_count"] == 1
        assert delta["newly_introduced_error_count"] == 0
        assert delta["newly_introduced_warning_count"] == 1
        assert drc_delta_blocks(delta) is False
        third = apply_workspace_patch(workspace, _track(2), dry_run=False)
        assert third["drc_delta"]["baseline_source"] == "drc_state_cache"
        assert third["drc_delta"]["newly_introduced_error_count"] == 1
        assert drc_delta_blocks(third["drc_delta"]) is True
    # Only the first apply paid for a pre-apply DRC; every later reference was recorded.
    assert [call for call in calls if call.endswith(":0")] == ["candidate.kicad_pcb:0"]


def test_unrecorded_pre_apply_state_runs_one_drc(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, "attr-pre-apply")
    calls: list[str] = []
    states = {0: [], 1: [PLACEMENT_ERROR], 2: [PLACEMENT_ERROR, SILK_WARNING]}
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=_fake_drc(states, calls)):
        apply_workspace_patch(workspace, _track(0), dry_run=False, run_drc=False)
        applied = apply_workspace_patch(workspace, _track(1), dry_run=False)
    delta = applied["drc_delta"]
    assert delta["baseline_source"] == "pre_apply_drc"
    assert drc_delta_blocks(delta) is False
    assert calls.count("candidate.kicad_pcb:1") == 1


def _pair_board() -> str:
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "D_P") (net 2 "D_N")
      (footprint "Test:Pair" (layer "F.Cu") (uuid "fp-pair")
        (property "Reference" "J1")
        (pad "1" smd rect (at 5 4.5) (size 0.3 0.3) (layers "F.Cu") (net 1 "D_P") (uuid "pos-a"))
        (pad "2" smd rect (at 15 4.5) (size 0.3 0.3) (layers "F.Cu") (net 1 "D_P") (uuid "pos-b"))
        (pad "3" smd rect (at 5 5.5) (size 0.3 0.3) (layers "F.Cu") (net 2 "D_N") (uuid "neg-a"))
        (pad "4" smd rect (at 15 5.5) (size 0.3 0.3) (layers "F.Cu") (net 2 "D_N") (uuid "neg-b"))))'''


def test_rolled_back_special_apply_reports_changed_false(monkeypatch, tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_pair_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "attr-rollback")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    board_hash = file_sha256(candidate)
    profile = {"schema_version": "special_routing_profile.v1", "profile_id": "pair",
               "kind": "differential_pair", "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1, "max_skew_mm": 0.1}
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    plan = {"success": True, "schema_version": "pcb_special_route_plan.v1",
            "kind": "differential_pair", "profile": profile,
            "context": {"board_hash": board_hash,
                    "design_rules_sha256": design_rules_fingerprint(candidate)}, "net_pad_groups": groups,
            "operations": _track(0)}
    reference = persist_json_artifact(workspace, "pcb-special-route-plan", plan)
    before = candidate.read_bytes()

    def fake_apply(root, operations, dry_run=True, run_drc=True):
        candidate.write_bytes(before + b"\n")
        return {"success": True, "dry_run": False,
                "result": {"before_hash": "a", "after_hash": "b", "changed": True,
                           "checks": {"drc": {"success": True, "clean": False}}},
                "drc_delta": {"newly_introduced_count": 1,
                              "blocking_newly_introduced_identity_count": 1},
                "manifest": {"patches": []}}

    monkeypatch.setattr("kicad_auto_mcp.pcb.pcb_workspace_tx.apply_workspace_patch", fake_apply)
    result = route_workspace_special(workspace, reference["artifact_id"], reference["sha256"],
                                     dry_run=False, run_drc=True)
    assert result["status"] == "drc_rejected"
    assert (result["changed"], result["applied"], result["rolled_back"]) == (False, False, True)
    assert candidate.read_bytes() == before
    compact = pcb_mutation_response(result, workspace, "compact", False,
                                    kind="pcb-special-route")
    assert compact["changed"] is False
    assert compact["applied"] is False
    assert compact["rolled_back"] is True
    assert json.dumps(compact)  # stays serializable


def test_a_plane_fanout_apply_that_introduces_a_drc_error_is_rolled_back(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_plan_apply import persist_plan
    from kicad_auto_mcp.tools.pcb_workspace_tools import fanout_pcb_workspace_plane_vias

    workspace = _workspace(tmp_path, "fanout-rollback")
    candidate = workspace / "candidate.kicad_pcb"
    plan = {"success": True, "operations": _track(0),
            "context": {"board_hash": file_sha256(candidate),
                        "design_rules_sha256": design_rules_fingerprint(candidate)}}
    reference = persist_plan(candidate, "pcb-plane-fanout-plan", plan)
    board_before = candidate.read_bytes()
    manifest_before = (workspace / "workspace.json").read_bytes()
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc",
               side_effect=_fake_drc({0: [], 1: [NEW_ERROR]}, [])):
        result = fanout_pcb_workspace_plane_vias(
            str(workspace), reference["artifact_id"], expected_plan_sha256=reference["sha256"],
            dry_run=False, run_drc=True)
    assert (result["applied"], result["rolled_back"]) == (False, True), result
    assert candidate.read_bytes() == board_before
    assert (workspace / "workspace.json").read_bytes() == manifest_before


def test_a_routing_apply_that_keeps_its_copper_reports_no_blocking_findings(
        tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, "attr-routing-gate")
    candidate = workspace / "candidate.kicad_pcb"
    states = {0: [], 1: [], 2: [NEW_ERROR]}
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc",
               side_effect=_fake_drc(states, [])):
        kept, _, rejected = apply_gated_patch(workspace, _track(0), dry_run=False, run_drc=True)
        assert rejected is None
        assert kept["drc_delta"]["blocking_newly_introduced_identity_count"] == 0
        board_before = candidate.read_bytes()
        manifest_before = (workspace / "workspace.json").read_bytes()
        _, _, rejected = apply_gated_patch(workspace, _track(1), dry_run=False, run_drc=True)
    # A blocking count never travels with copper that stayed: the apply was undone.
    assert rejected["drc_delta"]["blocking_newly_introduced_identity_count"] == 1
    assert candidate.read_bytes() == board_before
    assert (workspace / "workspace.json").read_bytes() == manifest_before
    assert not (workspace / "patch-0002.json").exists()
    compact = pcb_mutation_response(rejected, workspace, "compact", False,
                                    kind="pcb-negotiated-route")
    assert (compact["applied"], compact["rolled_back"], compact["status"]) == (
        False, True, "drc_rejected")
