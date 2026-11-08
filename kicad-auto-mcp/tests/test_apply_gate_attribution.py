"""Apply gates judge only what the apply itself introduced.

The DRC delta is taken against the board immediately before the apply (a prior
patch's recorded after-state, or one pre-apply DRC) and warnings never block.  Rollback
of a rejected apply is covered by ``test_apply_outcome_policy``.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import patch

from kicad_auto_mcp.app.context import new_context
from kicad_auto_mcp.app.pcb_apply import apply_staged
from kicad_auto_mcp.app.policies import EDIT_APPLY
from kicad_auto_mcp.pcb.pcb_drc_phase import assess_drc_phase, drc_delta_blocks
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_workspace_tx import StagedApply


BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "SIG"))'''

# A placement-era error the first patch introduces, then silk warnings and a
# genuinely new clearance error for the second.
PLACEMENT_ERROR = {"type": "clearance", "severity": "error", "description": "placement",
                   "items": [{"uuid": "f0e385e5-5c19-58c1-8556-108ef67956ce"}, {"uuid": "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e"}]}
SILK_WARNING = {"type": "silk_over_copper", "severity": "warning", "description": "silk",
                "items": [{"uuid": "fp-a-ref"}]}
NEW_ERROR = {"type": "clearance", "severity": "error", "description": "new copper",
             "items": [{"uuid": "trk-1"}, {"uuid": "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e"}]}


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


def _apply(workspace: Path, index: int, *, run_drc: bool = True) -> dict:
    """Commit one track under advisory DRC and return the DRC delta it was judged on."""
    outcome = apply_staged(new_context(), workspace, operation="test_apply", policy=EDIT_APPLY,
                           prepare=lambda *_args: StagedApply(operations=_track(index)),
                           dry_run=False, not_requested=set() if run_drc else {"drc"})
    assert outcome.status == "committed", outcome
    entry = outcome.validation.entries.get("drc")
    return entry.evidence.detail["drc_delta"] if entry and entry.evidence else {}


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
        # Relative to the board before it (one pre-apply DRC) the placement error is new.
        assert drc_delta_blocks(_apply(workspace, 0)) is True
        # Force the recorded-prior-patch path (the receipt's DRC artifact).
        shutil.rmtree(workspace / ".kicad-auto" / "drc-state")
        delta = _apply(workspace, 1)
        assert delta["baseline_source"] == "previous_patch_after"
        assert delta["newly_introduced_error_count"] == 0
        assert delta["newly_introduced_warning_count"] == 1
        assert drc_delta_blocks(delta) is False
        third = _apply(workspace, 2)
        assert third["baseline_source"] == "drc_state_cache"
        assert third["newly_introduced_error_count"] == 1
        assert drc_delta_blocks(third) is True
    # Only the first apply paid for a pre-apply DRC; every later reference was recorded.
    assert [call for call in calls if call.endswith(":0")] == ["candidate.kicad_pcb:0"]


def test_unrecorded_pre_apply_state_runs_one_drc(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, "attr-pre-apply")
    calls: list[str] = []
    states = {0: [], 1: [PLACEMENT_ERROR], 2: [PLACEMENT_ERROR, SILK_WARNING]}
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=_fake_drc(states, calls)):
        _apply(workspace, 0, run_drc=False)
        delta = _apply(workspace, 1)
    assert delta["baseline_source"] == "pre_apply_drc"
    assert drc_delta_blocks(delta) is False
    assert calls.count("candidate.kicad_pcb:1") == 1
