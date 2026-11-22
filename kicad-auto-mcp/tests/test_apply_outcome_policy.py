"""An apply is judged on a staged copy by its policy; only an accepted board is committed."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.app.context import new_context
from kicad_auto_mcp.app.pcb_apply import apply_staged
from kicad_auto_mcp.app.policies import EDIT_APPLY, ROUTING_APPLY
from kicad_auto_mcp.core import transaction
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.core.outcome import CheckEvidence
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_workspace_tx import StagedApply
from kicad_auto_mcp.runtime.projection import apply_response

BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "SIG"))'''
TRACK = [{"op": "add_track", "arguments": {"start": [1, 1], "end": [2, 1], "width_mm": 0.25,
                                           "layer": "F.Cu", "net": 1}}]
NEW_ERROR = {"type": "clearance", "severity": "error", "description": "new copper",
             "items": [{"uuid": "trk-1"}, {"uuid": "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e"}]}
INTRINSIC = {"type": "clearance", "severity": "error", "description": "own pads",
             "items": [{"uuid": "pad-1"}, {"uuid": "pad-2"}]}


def _workspace(tmp_path: Path) -> Path:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    return Path(create_workspace(active, tmp_path / "runs", "policy")["workspace"])


def _drc(after: list[dict], owners: dict | None = None):
    def run(board: Path, **_kwargs: object) -> dict:
        found = after if "(segment" in Path(board).read_text(encoding="utf-8") else []
        return {"success": True, "clean": not found, "footprint_owners": owners or {},
                "report": {"violations": list(found), "unconnected_items": []}}
    return run


def _connectivity(status: str):
    def judge(staged: Path, _graph: dict) -> CheckEvidence:
        return CheckEvidence(check="connectivity", status=status,
                             subject={"board": file_sha256(staged)},
                             detail={"check_id": "test", "connected": status == "verified",
                                     "pad_checks": []})
    return judge


def _apply(workspace: Path, policy, connectivity: str = "verified", drc_after=(),
           owners=None, remaining=None):
    staged = StagedApply(operations=TRACK, judges={"connectivity": _connectivity(connectivity)},
                         remaining=remaining, complete=remaining is None)
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc",
               side_effect=_drc(list(drc_after), owners)):
        return apply_staged(new_context(), workspace, operation="test_apply", policy=policy,
                            prepare=lambda *_args: staged, dry_run=False)


@pytest.mark.parametrize("connectivity,drc_after,owners,status,check", [
    ("verified", [], None, "committed", None),
    ("verified", [NEW_ERROR], None, "rejected", "drc"),
    ("verified", [INTRINSIC], {"pad-1": {"reference": "U1", "pad": "1"},
                               "pad-2": {"reference": "U1", "pad": "2"}}, "committed", None),
    ("rejected", [], None, "rejected", "connectivity"),
    ("unavailable", [], None, "rejected", "connectivity"),
])
def test_routing_policy_matrix(tmp_path: Path, connectivity, drc_after, owners, status,
                               check) -> None:
    workspace = _workspace(tmp_path)
    candidate = workspace / "candidate.kicad_pcb"
    before = (candidate.read_bytes(), (workspace / "workspace.json").read_bytes())
    if connectivity == "unavailable":
        def judge(_staged: Path, _graph: dict) -> CheckEvidence:
            return CheckEvidence(check="connectivity", status="unavailable",
                                 reason_code="provider_failed")
        staged = StagedApply(operations=TRACK, judges={"connectivity": judge})
        with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=_drc([])):
            outcome = apply_staged(new_context(), workspace, operation="test_apply",
                                   policy=ROUTING_APPLY, prepare=lambda *_args: staged,
                                   dry_run=False)
    else:
        outcome = _apply(workspace, ROUTING_APPLY, connectivity, drc_after, owners)
    assert outcome.status == status
    if status == "rejected":
        assert outcome.rejection.check == check
        assert outcome.rejection.error_code == ("validation_unavailable"
                                                if connectivity == "unavailable"
                                                else "validation_rejected")
        # Nothing reached the workspace; the evidence is kept beside the operation.
        assert (candidate.read_bytes(), (workspace / "workspace.json").read_bytes()) == before
        assert (workspace / outcome.failure_evidence.path).is_file()
        wire = apply_response(outcome, artifact_root=workspace)
        assert wire["success"] is False and wire["error_code"] == outcome.rejection.error_code
    else:
        assert outcome.receipt is not None and file_sha256(candidate) == outcome.after.state["board"]


def test_a_committed_partial_lists_what_remains(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    outcome = _apply(workspace, ROUTING_APPLY,
                     remaining=[{"start_pad_id": "U1.1", "end_pad_id": "U2.1"}])
    assert (outcome.status, outcome.complete) == ("committed", False)
    assert apply_response(outcome, artifact_root=workspace)["remaining_count"] == 1


def test_an_edit_commits_under_advisory_drc(tmp_path: Path) -> None:
    outcome = _apply(_workspace(tmp_path), EDIT_APPLY, drc_after=[NEW_ERROR])
    assert outcome.status == "committed"
    assert outcome.validation.verdict == "not_requested"
    assert outcome.validation.entries["drc"].status == "rejected"


def test_a_failure_inside_the_commit_leaves_no_unjudged_copper(tmp_path: Path,
                                                                monkeypatch) -> None:
    """The old protocol wrote workspace.json before the connectivity gate ran; now every check runs
    on the stage, and a failure inside the commit puts the whole file set back."""
    workspace = _workspace(tmp_path)
    candidate = workspace / "candidate.kicad_pcb"
    before = (candidate.read_bytes(), (workspace / "workspace.json").read_bytes())
    real, calls = transaction.write_bytes_atomic, [0]

    def flaky(path: Path, data: bytes) -> None:
        calls[0] += 1
        if calls[0] == 2:
            raise OSError("disk full")
        real(path, data)

    monkeypatch.setattr(transaction, "write_bytes_atomic", flaky)
    with pytest.raises(KicadAutoError) as failed:
        _apply(workspace, ROUTING_APPLY)
    assert failed.value.code == "commit_failed"
    assert (candidate.read_bytes(), (workspace / "workspace.json").read_bytes()) == before
    assert not (workspace / ".txn" / "journal.json").exists()
