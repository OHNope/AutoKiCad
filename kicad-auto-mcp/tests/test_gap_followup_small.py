"""Small follow-up gap fixes: JSON-safe schema-validation errors and plane fan-out keepout nets
resolved like the routers' (names, codes, globs; unmatched fails closed)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from kicad_auto_mcp.runtime.mcp_responses import _schema_validation_detail
from kicad_auto_mcp.runtime.projection import error_envelope
from kicad_auto_mcp.pcb.pcb_contracts import PcbUuidTarget
from kicad_auto_mcp.pcb.pcb_plane_fanout import plan_plane_fanout
from board_fixtures import PLANE_FANOUT_RULES, gnd_plane_four_layer_board, pad_grid_footprint


def test_model_validator_value_error_yields_json_serializable_detail() -> None:
    with pytest.raises(ValidationError) as caught:
        PcbUuidTarget.model_validate({})
    detail = _schema_validation_detail("apply_pcb_placement_patch", {}, caught.value)
    decoded = json.loads(json.dumps(error_envelope(detail)))
    assert decoded["error_code"] == "invalid_tool_input"
    assert "target requires kicad_uuid or reference" in decoded["message"]
    assert isinstance(decoded["reason"]["validation_errors"][0]["ctx"]["error"], str)


def _hs_board(tmp_path: Path) -> Path:
    pair = '(segment (start 2.6 5) (end 2.6 15) (width 0.2) (layer "F.Cu") (net 5) (uuid "t-hs"))'
    return gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("R1", 1.0, 10, [("2", 0, 0, 1, "GND")]),
                  pad_grid_footprint("J9", 18.0, 18.0, [("1", 0, 0, 5, "MIPI_P")]), pair)


def test_plane_fanout_keepout_nets_accept_globs_and_codes(tmp_path: Path) -> None:
    board = _hs_board(tmp_path)
    for spec in (["MIPI_*"], ["net:5"], [5]):
        plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES, high_speed_keepout_nets=spec,
                                 high_speed_keepout_exempt_nets=[])
        assert plan["high_speed_keepout"]["nets"] == ["MIPI_P"]
        assert plan["high_speed_keepout"]["applied"] is True


def test_plane_fanout_keepout_unmatched_net_fails_closed(tmp_path: Path) -> None:
    board = _hs_board(tmp_path)
    with pytest.raises(ValueError, match="no net on this board matches"):
        plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES, high_speed_keepout_nets=["/CSI_*"])
