import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from kicad_auto_mcp.core.errors import KicadAutoError
import kicad_auto_mcp.sch.review as review
from kicad_auto_mcp.sch.review import (review_evidence_slice, review_evidence_summary,
                                   roundtrip_check_summary, schematic_graph_summary)


def evidence_fixture() -> dict:
    symbol = lambda reference: {
        "kind": "symbol", "reference": reference,
        "mcp_ref": {"kind": "symbol", "locator": {"reference": reference}},
    }
    return {
        "success": True,
        "provider": {"name": "kicad-auto-mcp", "version": "test"},
        "snapshot": {"path": "/tmp/test.kicad_sch", "sha256": "abc"},
        "graph": {
            "counts": {"symbols": 3, "wires": 0, "labels": 0, "no_connects": 0,
                       "texts": 0, "rectangles": 0},
            "symbols": [symbol("C1"), symbol("U1"), symbol("R1")],
            "wires": [], "labels": [], "no_connects": [], "texts": [], "rectangles": [],
            "unsupported_features": [],
        },
        "refs": {"count": 3},
        "pins": {"count": 3, "pins": [
            {"kind": "pin", "reference": "C1", "number": "1"},
            {"kind": "pin", "reference": "U1", "number": "2"},
            {"kind": "pin", "reference": "R1", "number": "1"},
        ]},
        "netlist": {"success": True, "topology_fingerprint": "topology", "topology": {
            "components": [{"reference": item} for item in ("C1", "U1", "R1")],
            "nets": [
                {"name": "/VCC", "nodes": [{"reference": "C1", "pin": "1"},
                                               {"reference": "U1", "pin": "2"}]},
                {"name": "/OTHER", "nodes": [{"reference": "R1", "pin": "1"}]},
            ],
        }},
        "erc": {"success": True},
        "mapped_erc": {"count": 1, "violations": [
            {"erc_code": "pin_not_connected", "rule_id": "pin_not_connected",
             "object_refs": [{"kind": "pin", "locator": {"reference": "R1"}}]},
        ]},
        "static_checks": {"success": True, "counts": {}},
        "presentation_lint": {"success": True, "counts": {}, "score": 100,
                              "presentation_hard_constraints_ok": True},
    }


def test_summary_is_small_and_omits_full_object_arrays() -> None:
    summary = review_evidence_summary(evidence_fixture())
    encoded = json.dumps(summary)
    assert len(encoded) < 16_384
    assert summary["counts"]["symbols"] == 3
    assert summary["topology_fingerprint"] == "topology"
    assert all(key not in summary for key in ("graph", "refs", "pins", "netlist"))


def test_slice_requires_scope_and_checks_snapshot() -> None:
    evidence = evidence_fixture()
    with pytest.raises(KicadAutoError) as missing:
        review_evidence_slice(evidence)
    assert missing.value.code == "scope_required"
    with pytest.raises(KicadAutoError) as stale:
        review_evidence_slice(evidence, references=["C1"], expected_snapshot_ref="old")
    assert stale.value.code == "stale_snapshot"


def test_slice_by_reference_includes_only_related_net_objects() -> None:
    result = review_evidence_slice(evidence_fixture(), references=["C1"])
    assert result["success"] and not result["truncated"]
    assert {item["reference"] for item in result["items"]["symbols"]} == {"C1", "U1"}
    assert {item["reference"] for item in result["items"]["pins"]} == {"C1", "U1"}
    assert [item["name"] for item in result["items"]["nets"]] == ["/VCC"]
    assert result["items"]["violations"] == []


def test_slice_enforces_global_item_budget() -> None:
    result = review_evidence_slice(evidence_fixture(), kinds=["symbol"], max_items=2)
    assert result["truncated"]
    assert result["returned_count"] == 2


def test_graph_summary_omits_object_arrays() -> None:
    summary = schematic_graph_summary(evidence_fixture()["graph"] | {
        "success": True, "schematic_path": "/tmp/test.kicad_sch", "file_sha256": "abc",
        "single_sheet_supported": True,
    })
    assert summary["counts"]["symbols"] == 3
    assert summary["full_graph_omitted"]
    assert "symbols" not in summary


def test_roundtrip_summary_reports_topology_and_check_deltas_without_full_graph() -> None:
    evidence = evidence_fixture()
    evidence["static_checks"]["findings"] = [{"code": "floating_label"}]
    evidence["presentation_lint"]["findings"] = []
    erc = {**evidence["erc"], "mapped": evidence["mapped_erc"]}
    result = roundtrip_check_summary(
        evidence["graph"] | {"success": True, "schematic_path": "/tmp/test.kicad_sch",
                             "file_sha256": "abc"},
        evidence["netlist"], erc, evidence["static_checks"], evidence["presentation_lint"],
        changed_refs=[{"kind": "symbol", "locator": {"reference": "C1"}}],
        affected_nets=["VCC"], previous_topology_fingerprint="old",
        previous_check_counts={"erc_violations": 2, "static_findings": 0,
                               "presentation_findings": 0},
    )
    assert result["topology"]["changed"] is True
    assert result["check_count_delta"] == {
        "erc_violations": -1, "static_findings": 1, "presentation_findings": 0,
    }
    assert result["recommended_scopes"]["nets"] == ["VCC"]
    assert "stages" not in result and len(json.dumps(result)) < 16_384


def test_review_collection_runs_netlist_and_erc_once_when_roundtrip_view_is_requested(
    tmp_path: Path, monkeypatch,
) -> None:
    schematic = tmp_path / "review.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    fixture = evidence_fixture()
    graph = fixture["graph"] | {
        "success": True, "schematic_path": str(schematic), "file_sha256": "sha256:snapshot",
        "junctions": [],
    }
    netlist = Mock(return_value=fixture["netlist"])
    erc = Mock(return_value={"success": True, "report": {"sheets": []}})
    monkeypatch.setattr(review, "read_graph", lambda path: graph)
    monkeypatch.setattr(review, "list_pin_locations", lambda path: fixture["pins"]["pins"])
    monkeypatch.setattr(review, "generate_netlist", netlist)
    monkeypatch.setattr(review, "run_erc", erc)
    monkeypatch.setattr(review, "map_erc_objects", lambda path, result: {"success": True,
                                                                        "count": 0,
                                                                        "violations": []})
    monkeypatch.setattr(review, "static_schematic_checks",
                        lambda path, expected_nc_pins: {"success": True, "findings": [],
                                                        "counts": {}})
    monkeypatch.setattr(review, "lint_schematic_presentation",
                        lambda path, graph=None: fixture["presentation_lint"])

    result = review.collect_review_evidence(schematic, include_roundtrip=True)

    assert result["roundtrip"]["stages"]["erc"]["success"] is True
    assert netlist.call_count == 1
    assert erc.call_count == 1


def test_scoped_read_explains_missing_scope_and_recovery() -> None:
    with pytest.raises(KicadAutoError) as refused:
        review_evidence_slice({
            "snapshot": {"sha256": "sha256:" + "0" * 64},
            "graph": {}, "pins": {}, "netlist": {}, "mapped_erc": {},
        })

    reason = refused.value.reason
    assert refused.value.code == "scope_required"
    assert reason["field_path"] == "scope"
    assert reason["current_snapshot"] == "sha256:" + "0" * 64
    assert reason["examples"]
