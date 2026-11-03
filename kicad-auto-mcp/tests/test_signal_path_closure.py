"""Two-sided closure of declared signal paths, on the sch-semantic-analysis v3 example."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from semantic_fixtures import EXAMPLE_INTENT, EXAMPLE_NETS
from kicad_auto_mcp.sch.signal_paths import signal_path_closure

EXAMPLE = (Path(__file__).resolve().parents[2] / "skills" / "sch-semantic-analysis" / "references"
           / "examples" / "pcb_guidance.json")
ROLES = {"schema_version": "component_roles.v1", "analysis_id": "sem-example", "items": [
    {"reference": reference, "object_ref_id": f"object.{reference}", "role": "passive",
     "description": "resistor", "sources": [{"kind": "ai_judgement", "reasoning": "example"}]}
    for reference in ("R1", "R5", "R9")]}


def closure(edit=None) -> dict:
    guidance = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    if edit is not None:
        edit(guidance)
    return signal_path_closure(guidance, EXAMPLE_INTENT, ROLES, EXAMPLE_NETS, {"+3V3", "GND"})


def test_example_paths_close_with_a_direct_sd_dat0_path() -> None:
    result = closure()
    assert result["status"] == "pass", result


def test_an_undeclared_series_part_does_not_close() -> None:
    result = closure(lambda guidance: guidance["signal_paths"][0].update(series_elements=[]))
    assert not result["closed"]
    assert ("suspect_passive_undeclared", "R1") in {(item["code"], item["subject"])
                                                    for item in result["unknown"]}


def test_a_deleted_direct_path_is_unknown_not_a_pass() -> None:
    result = closure(lambda guidance: guidance["signal_paths"].pop(1))
    assert result["status"] == "unknown"
    assert [(item["code"], item["subject"]) for item in result["unknown"]] == [
        ("interface_signal_undeclared", "microsd.SD_DAT0")]


@pytest.mark.parametrize("edit, code", [
    pytest.param(lambda guidance: guidance["signal_paths"][0]["series_elements"][0].update(
        ref="R9", driver_side_pin="1"), "series_chain_broken", id="series_part_of_another_circuit"),
    pytest.param(lambda guidance: guidance["signal_paths"][0].update(receivers=["J2.99"]),
                 "unresolved_pin", id="unknown_receiver"),
])
def test_a_path_that_does_not_resolve_fails(edit, code: str) -> None:
    result = closure(edit)
    assert result["status"] == "fail"
    assert code in {item["code"] for item in result["errors"]}
