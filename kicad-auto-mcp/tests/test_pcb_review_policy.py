from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb import pcb_review_policy
from kicad_auto_mcp.pcb.pcb_review_policy import dependency_drift, review_dependencies

BOARD = Path(__file__).parent / "fixtures" / "tutorial-49f08751.kicad_pcb"


def test_threshold_change_moves_the_policy_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    before = review_dependencies(BOARD)
    monkeypatch.setitem(pcb_review_policy.CHECK_POLICY["pcb.reference_plane.via_slot"]["thresholds"],
                        "min_web_mm", 0.35)
    assert dependency_drift(before, review_dependencies(BOARD)) == ["policy"]


def test_signal_path_change_moves_the_input_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    path = {"path_id": "sd_clk", "class": "clock", "direction": "unidirectional",
            "driver": "U1.27", "receivers": ["J2.5"], "series_elements": [], "branches": [],
            "evidence_refs": []}
    documents = {"pcb_guidance": {"schema_version": "pcb_guidance.v3", "signal_paths": [path]}}
    monkeypatch.setattr(pcb_review_policy, "board_semantic_documents", lambda board: documents)
    before = review_dependencies(BOARD)
    documents["pcb_guidance"]["signal_paths"] = [{**path, "series_elements": [
        {"ref": "R1", "driver_side_pin": "1", "role": "source_termination",
         "placement": "near_driver"}]}]
    assert dependency_drift(before, review_dependencies(BOARD)) == ["semantic_handoff", "signal_paths"]
