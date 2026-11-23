"""DRC counts only under custom rules KiCad actually loaded.

KiCad 10.0.5 ``kicad-cli pcb drc`` drops every ``.kicad_dru`` rule when one constraint name is
misspelled -- exit 0, nothing on stderr, a report that looks authoritative.  These run KiCad's own
IPC rule parser and kicad-cli.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.core.kicad_ipc import kicad_runtime_identity
from kicad_auto_mcp.core.errors import ProviderUnavailable
from kicad_auto_mcp.pcb.pcb_artifacts import read_artifact
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.tools.pcb_workspace_tools import apply_pcb_workspace_patch

from board_fixtures import courtyard_connector_workspace, workspace_candidate, write_board
from kicad_auto_mcp.core.kicad_install import kicad_available


def _require_kicad_ipc() -> None:
    try:
        kicad_runtime_identity()
    except ProviderUnavailable:
        pytest.skip("needs KiCad 11 or 10.99")


VALID = ('(version 1)\n\n(rule "keep_clear"\n  (constraint clearance (min 0.2mm))\n'
         "  (condition \"A.NetName == 'SIG'\"))\n")
TYPO = VALID.replace("constraint clearance", "constraint clearnce")  # line 4
#: Any DRC-checked patch will do; a rule area is not hand copper, so it needs no justification.
KEEPOUT = [{"op": "add_keepout_area", "arguments": {
    "outline": [[2, 2], [8, 2], [8, 4]], "layers": ["F.Cu"], "forbid": {"tracks": True}}}]


def test_a_rule_file_kicad_rejects_fails_the_workspace_drc_gate_closed(tmp_path: Path) -> None:
    _require_kicad_ipc()
    if not kicad_available():
        pytest.skip("needs KiCad")
    active = write_board(tmp_path, {0: "", 1: "SIG"}, "", name="active.kicad_pcb")
    active.with_suffix(".kicad_dru").write_text(TYPO, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "rules")["workspace"])
    candidate = workspace_candidate(workspace)
    before = candidate.read_bytes()

    refused = apply_pcb_workspace_patch(str(workspace), KEEPOUT, dry_run=False, run_drc=True)

    assert refused["success"] is False
    assert refused["error_code"] == "drc_custom_rules_not_loaded"
    error = refused["reason"]["drc_custom_rules"]["parse_error"]
    assert "clearnce" in error["message"] and error["line"] == 4
    assert candidate.read_bytes() == before
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert manifest["patches"] == []

    # The same apply under rules KiCad loads goes through and its DRC carries the proof.
    candidate.with_suffix(".kicad_dru").write_text(VALID, encoding="utf-8")
    applied = apply_pcb_workspace_patch(str(workspace), KEEPOUT, dry_run=False, run_drc=True)
    assert applied["success"] is True, applied
    drc = read_artifact(workspace, applied["receipt"], "/drc_artifact/artifact_id")["value"]
    rules = read_artifact(workspace, drc, "/custom_rules")["value"]
    assert rules["status"] == "loaded" and rules["kicad_dru"].endswith(".kicad_dru")


def test_a_rule_write_kicad_would_not_load_is_refused_and_nothing_written(tmp_path: Path) -> None:
    _require_kicad_ipc()
    workspace = courtyard_connector_workspace(tmp_path)
    dru = workspace_candidate(workspace).with_suffix(".kicad_dru")
    dru.write_text(TYPO, encoding="utf-8")  # a user typo the courtyard rule would be appended to
    operation = [{"op": "add_local_clearance_rule",
                  "arguments": {"footprint": "J2", "clearance_mm": 0.1,
                                "scope": {"net": "SIG", "items": "zone"}}}]

    for dry_run in (True, False):
        refused = apply_pcb_workspace_patch(str(workspace), operation, dry_run=dry_run,
                                            run_drc=False)
        assert refused["success"] is False
        assert refused["error_code"] == "drc_custom_rules_not_loaded"
        assert dru.read_text(encoding="utf-8") == TYPO

    dru.write_text(VALID, encoding="utf-8")
    written = apply_pcb_workspace_patch(str(workspace), operation, dry_run=False, run_drc=False)
    assert written["success"] is True
    assert written["detail"]["candidate_rules"]["kicad_dru"]["custom_rules"]["status"] == "loaded"
    assert "kicad_auto_local_clearance:J2" in dru.read_text(encoding="utf-8")
