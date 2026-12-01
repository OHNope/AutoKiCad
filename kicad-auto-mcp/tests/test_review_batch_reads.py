import json

from kicad_auto_mcp.sch.review_slices import review_evidence_slices
from kicad_auto_mcp.tools.verification_tools import _build_evidence_closure


def _evidence() -> dict:
    return {
        "success": True,
        "snapshot": {"path": "/tmp/board.kicad_sch", "sha256": "sha256:" + "a" * 64},
        "graph": {
            "symbols": [
                {"kind": "symbol", "reference": "U1", "mcp_ref": {"kind": "symbol"}},
                {"kind": "symbol", "reference": "R1", "mcp_ref": {"kind": "symbol"}},
            ],
            "wires": [], "labels": [], "no_connects": [], "texts": [], "rectangles": [],
            "groups": [],
        },
        "pins": {"pins": []},
        "netlist": {"topology": {"nets": []}},
        "mapped_erc": {"violations": []},
    }


def test_review_evidence_slices_projects_multiple_queries_from_one_snapshot() -> None:
    result = review_evidence_slices(
        _evidence(),
        [{"references": ["U1"], "max_items": 10},
         {"references": ["R1"], "max_items": 10}],
        expected_snapshot_ref="sha256:" + "a" * 64,
    )

    assert result["success"] is True
    assert result["provider_passes"] == 1
    assert result["query_count"] == 2
    assert result["slices"][0]["items"]["symbols"][0]["reference"] == "U1"
    assert result["slices"][1]["items"]["symbols"][0]["reference"] == "R1"


def test_evidence_closure_fails_closed_without_final_semantic_handoff(tmp_path) -> None:
    schematic = tmp_path / "candidate.kicad_sch"
    schematic.write_text("(kicad_sch (version 20231120))\n", encoding="utf-8")

    result = _build_evidence_closure(
        schematic,
        tmp_path / "missing-handoff.json",
        {"receipts": []},
    )

    assert result["status"] == "failed"
    assert result["gate_passed"] is False
    assert any(
        item.get("error_code") == "semantic_handoff_missing"
        for item in result["failure_reasons"]
    )


def test_evidence_closure_rejects_a_handoff_that_is_not_the_v1_schema(tmp_path) -> None:
    """An old ``state + coverage`` handoff once bypassed the closure; it must fail closed."""
    schematic = tmp_path / "candidate.kicad_sch"
    schematic.write_text("(kicad_sch (version 20231120))\n", encoding="utf-8")
    handoff = tmp_path / "handoff.json"
    handoff.write_text(json.dumps({"state": "ready", "coverage": {"status": "complete"}}),
                       encoding="utf-8")

    result = _build_evidence_closure(schematic, handoff, {"receipts": []})

    assert result["gate_passed"] is False
    assert [item["error_code"] for item in result["failure_reasons"]] == [
        "semantic_handoff_schema_invalid"]
