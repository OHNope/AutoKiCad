"""Schema-validation errors stay JSON-safe."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from kicad_auto_mcp.runtime.mcp_responses import _schema_validation_detail
from kicad_auto_mcp.runtime.projection import error_envelope
from kicad_auto_mcp.pcb.pcb_contracts import PcbUuidTarget


def test_model_validator_value_error_yields_json_serializable_detail() -> None:
    with pytest.raises(ValidationError) as caught:
        PcbUuidTarget.model_validate({})
    detail = _schema_validation_detail("apply_pcb_placement_patch", {}, caught.value)
    decoded = json.loads(json.dumps(error_envelope(detail)))
    assert decoded["error_code"] == "invalid_tool_input"
    assert "target requires kicad_uuid or reference" in decoded["message"]
    assert isinstance(decoded["reason"]["validation_errors"][0]["ctx"]["error"], str)
