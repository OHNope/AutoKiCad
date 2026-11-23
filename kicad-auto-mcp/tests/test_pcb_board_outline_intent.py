"""The user's board-size decision: its verdict, the publication gate, the draw refusal and entry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from board_fixtures import courtyard_connector_workspace, workspace_candidate
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_board_outline_intent import (BoardOutlineIntentError, intent_path,
                                                     load_intent, outline_verdict, record_intent)
from kicad_auto_mcp.tools.pcb_fabrication_tools import (check_pcb_board_outline_intent,
                                                  record_pcb_board_outline_intent)
from kicad_auto_mcp.pcb.pcb_lifecycle import confirm_active_publication, publish_generation_bundle
from kicad_auto_mcp.pcb.pcb_semantic_inputs import _closed_outline_evidence
from kicad_auto_mcp.tools.pcb_workspace_tools import draw_pcb_workspace_board_outline
from test_pcb_generation_extended import review_manifest


def _bbox(width: float, height: float) -> dict[str, float]:
    return {"min_x_mm": 0.0, "min_y_mm": 0.0, "max_x_mm": width, "max_y_mm": height}


def _intent(mode: str, width: float, height: float, **extra) -> dict:
    return {"mode": mode, "width_mm": width, "height_mm": height, "allow_rotation": True,
            "decided_by": "user_specified", "tolerance_mm": 0.1, **extra}


def test_verdict_modes() -> None:
    assert outline_verdict(None, _bbox(10, 10))["status"] == "board_outline_intent_missing"
    limit = _intent("max_envelope", 60, 45)
    assert outline_verdict(limit, None)["status"] == "board_outline_missing"
    assert outline_verdict(limit, _bbox(44, 60))["passed"]  # rotated fit
    assert not outline_verdict({**limit, "allow_rotation": False}, _bbox(44, 60))["passed"]
    assert outline_verdict(limit, _bbox(61, 30))["status"] == "outline_exceeds_max_envelope"
    fixed = _intent("fixed", 40, 24)
    assert outline_verdict(fixed, _bbox(40.05, 24))["passed"]
    assert outline_verdict(fixed, _bbox(38, 24))["status"] == "outline_dimensions_mismatch"


def _active(workspace: Path) -> Path:
    return Path(json.loads((workspace / "workspace.json").read_text())["active_board"]["path"])


def test_publication_fails_closed_without_a_decision_or_past_the_limit(tmp_path: Path) -> None:
    workspace = courtyard_connector_workspace(tmp_path)  # 30 x 20 mm outline
    active = _active(workspace)
    review = tmp_path / "review.json"
    candidate = workspace_candidate(workspace)
    review.write_text(json.dumps(review_manifest(file_sha256(candidate), candidate)))
    intent_path(active).unlink()
    with pytest.raises(BoardOutlineIntentError) as missing:
        confirm_active_publication(workspace, review, "ok")
    assert missing.value.code == "board_outline_intent_missing"
    record_intent(active, "max_envelope", 25, 25, "user_specified")
    with pytest.raises(BoardOutlineIntentError) as exceeded:
        confirm_active_publication(workspace, review, "ok")
    assert exceeded.value.code == "outline_exceeds_max_envelope"
    bundle = publish_generation_bundle(workspace, review, dry_run=True,
                                       operation_id="op-test")["plan"]
    assert bundle["release_ready"] is False
    assert bundle["board_outline"]["status"] == "outline_exceeds_max_envelope"


def test_draw_refuses_an_outline_past_the_limit_and_suggestion_fits(tmp_path: Path) -> None:
    workspace = courtyard_connector_workspace(tmp_path)
    receipt = record_pcb_board_outline_intent(str(_active(workspace)), "max_envelope", 28, 12,
                                              "user_confirmed_recommendation")
    assert receipt["success"] and receipt["intent"]["mode"] == "max_envelope"
    refused = draw_pcb_workspace_board_outline(
        str(workspace), [[0, 0], [30, 0], [30, 20], [0, 20]], replace_existing=True,
        dry_run=True, run_drc=False)
    assert refused["error_code"] == "outline_exceeds_max_envelope"
    check = check_pcb_board_outline_intent(str(workspace), edge_margin_mm=1.0)
    assert check["verdict"]["status"] == "outline_exceeds_max_envelope"
    # J1 pad at x=3 .. J3 pad at x=25, J2 courtyard y 9..11: content fits inside 28 x 12.
    assert check["suggestion"]["verdict"] == "pass"
    assert check["suggestion"]["size_mm"][0] <= 28 and check["suggestion"]["size_mm"][1] <= 12


def test_a_recorded_decision_closes_the_outline_blocker(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    board.write_text('(kicad_pcb (version 20240108) (generator pcbnew) (general (thickness 1.6))\n'
                     '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)))')
    assert _closed_outline_evidence(board) is None
    record_intent(board, "max_envelope", 60, 45, "user_specified")
    assert _closed_outline_evidence(board) == {"board_outline_intent": "max_envelope",
                                               "size_mm": [60.0, 45.0]}


def test_an_old_version_decision_is_refused(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108))")
    record_intent(board, "fixed", 72, 72, "user_specified")
    recorded = json.loads(intent_path(board).read_text())
    intent_path(board).write_text(json.dumps({**recorded, "schema_version":
                                              "pcb_board_outline_intent.v1"}))
    with pytest.raises(ValueError, match="pcb_board_outline_intent.v1"):
        load_intent(board)
