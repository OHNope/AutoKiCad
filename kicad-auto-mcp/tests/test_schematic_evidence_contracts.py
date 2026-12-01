"""Schematic evidence contracts: object bindings, source-evidence closure, the canonical edit
transaction receipt and the workflow snapshot refresh after a presentation rebind."""

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.core.hash_utils import file_sha256
from generation_workflow_support import fake_write
from kicad_auto_mcp.sch.object_binding import (enrich_bindings_from_schematic,
                                               normalize_binding_document)
from kicad_auto_mcp.tools.schematic_authoring_tools import apply_schematic_edit_transaction
from kicad_auto_mcp.sch.source_evidence import validate_source_evidence_closure_file
from kicad_auto_mcp.core.hash_utils import component_binding_key


def test_object_binding_rejects_map_key_guessing() -> None:
    rows = normalize_binding_document({
        "bindings": [{
            "object_ref_id": "object.c1", "binding_status": "unique",
            "mcp_ref": {"kind": "symbol"}, "uuid": "uuid-c1",
            "fingerprint": "sha256:" + "0" * 64,
        }],
    })
    assert rows[0]["fingerprint"] == "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="must contain bindings"):
        normalize_binding_document({"object.c1": {"uuid": "uuid-c1"}})


def test_object_binding_rebind_refreshes_position(monkeypatch, tmp_path: Path) -> None:
    import kicad_auto_mcp.sch.object_binding as module

    monkeypatch.setattr(module, "read_graph", lambda _path: {"symbols": [{
        "reference": "C1", "uuid": "new-c1", "sheet_path": "/", "position": [12.7, 25.4],
        "mcp_ref": {"kind": "symbol", "fingerprint": "sha256:" + "a" * 64},
    }]})
    rows = enrich_bindings_from_schematic(tmp_path / "design.kicad_sch", [{
        "object_ref_id": "object.c1", "binding_status": "unique",
        "uuid": "old-c1", "reference": "C1", "position": [1.27, 1.27],
    }])

    assert rows[0]["uuid"] == "new-c1"
    assert rows[0]["position"] == [12.7, 25.4]


def test_source_evidence_closure_binds_mpn_hash_and_artifact(tmp_path: Path) -> None:
    source = tmp_path / "datasheet.pdf"
    source.write_bytes(b"datasheet")
    result = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        source_refs=[{
            "source_id": "src.c1", "local_path": str(source),
            "sha256": file_sha256(source),
        }],
        component_refs=[{
            "object_ref_id": "object.c1", "exact_mpn": "MPN-C1",
            "source_refs": ["src.c1"],
        }],
    )
    assert result["gate_passed"] is True
    assert result["source_hashes"]["src.c1"].startswith("sha256:")

    mismatch = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        source_refs=[{
            "source_id": "src.c1", "local_path": str(source),
            "sha256": file_sha256(source), "mpn": "OTHER-MPN",
        }],
        component_refs=[{
            "object_ref_id": "object.c1", "exact_mpn": "MPN-C1",
            "source_refs": ["src.c1"],
        }],
    )
    assert mismatch["gate_passed"] is False
    assert any(item["error_code"] == "source_mpn_mismatch" for item in mismatch["findings"])


def test_semantic_evidence_binds_exact_mpn_symbol_and_footprint(tmp_path: Path) -> None:
    source = tmp_path / "datasheet.pdf"
    source.write_bytes(b"datasheet")
    binding = {
        "object_ref_id": "object.u1", "exact_mpn": "MPN-U1",
        "symbol_lib_id": "Vendor:U1", "footprint_lib_id": "Package:U1",
    }
    binding["binding_key"] = component_binding_key(
        binding["exact_mpn"], binding["symbol_lib_id"], binding["footprint_lib_id"],
    )
    result = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        source_refs=[{
            "source_id": "src.u1", "local_path": str(source),
            "sha256": file_sha256(source), "mpn": "MPN-U1",
        }],
        component_refs=[{**binding, "source_refs": ["src.u1"]}],
    )
    assert result["gate_passed"] is True
    assert result["component_bindings"] == [{
        "binding_key": binding["binding_key"], "exact_mpn": "MPN-U1",
        "symbol_lib_id": "Vendor:U1", "footprint_lib_id": "Package:U1",
    }]

    changed = {**binding, "footprint_lib_id": "Package:Changed", "source_refs": ["src.u1"]}
    stale = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        source_refs=[{
            "source_id": "src.u1", "local_path": str(source),
            "sha256": file_sha256(source), "mpn": "MPN-U1",
        }],
        component_refs=[changed],
    )
    assert stale["gate_passed"] is False
    assert any(item["error_code"] == "component_binding_key_mismatch"
               for item in stale["findings"])


def test_atomic_edit_transaction_emits_canonical_receipt(monkeypatch) -> None:
    import kicad_auto_mcp.tools.schematic_authoring_tools as module

    monkeypatch.setattr(module, "resolve_schematic_path", lambda value: Path(value))
    monkeypatch.setattr(module, "authorize_if_governed", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "_prepare_schematic_edit_transaction", lambda path, operations: [
        {"op": "add_no_connect", "arguments": {"position": [1.27, 1.27]}},
    ])
    monkeypatch.setattr(module, "write_schematic", lambda *args, **kwargs: fake_write(
        "committed", "sha256:" + "0" * 64))

    result = apply_schematic_edit_transaction(
        "design.kicad_sch", "sha256:" + "0" * 64,
        [{"kind": "add_no_connect", "position": [1.27, 1.27]}], dry_run=False,
    )

    assert result["schema_version"] == "schematic_edit_transaction.v2"
    assert result["status"] == "committed"
    assert result["before_snapshot"] == result["after_snapshot"] == "sha256:" + "0" * 64
    assert result["topology_fingerprint"] == "topology"


def test_presentation_rebind_refreshes_workflow_semantic_snapshot(tmp_path: Path) -> None:
    from kicad_auto_mcp.app.sch_workflow import (
        SCHEMA_VERSION, workflow_state_path, phase_token_sha256,
        rebind_phase_artifact, _write_state,
    )

    schematic = tmp_path / "design.kicad_sch"
    schematic.write_text("current schematic", encoding="utf-8")
    old_handoff = tmp_path / "old-handoff.json"
    new_handoff = tmp_path / "new-handoff.json"
    old_handoff.write_text("old", encoding="utf-8")
    new_handoff.write_text("new", encoding="utf-8")
    old_binding = {
        "kind": "semantic_analysis_handoff", "path": str(old_handoff),
        "sha256": file_sha256(old_handoff),
    }
    old_snapshot = {
        "schematic_sha256": "sha256:" + "0" * 64,
        "artifacts": [old_binding], "input_digest": "old",
    }
    state = {
        "schema_version": SCHEMA_VERSION,
        "schematic_path": str(schematic.resolve()), "status": "active",
        "phase": "presentation", "phase_token_sha256": phase_token_sha256("token"),
        "generation_staging": str(tmp_path / "staging"),
        "phase_input": old_snapshot,
        "receipts": [{
            "phase": "semantic_analysis", "sequence": 6,
            "output_snapshot": old_snapshot,
        }],
    }
    _write_state(workflow_state_path(schematic), state)

    rebound = rebind_phase_artifact(schematic, "token", {
        "kind": "semantic_analysis_handoff", "path": str(new_handoff),
        "sha256": file_sha256(new_handoff),
    })

    assert rebound["success"] is True
    assert rebound["before_snapshot"] == "sha256:" + "0" * 64
    assert rebound["after_snapshot"] == file_sha256(schematic)
    assert rebound["workflow"]["phase_input"]["schematic_sha256"] == file_sha256(schematic)


def _write_handoff(directory: Path, documents: dict[str, dict]) -> Path:
    import json

    artifacts = []
    for kind, document in documents.items():
        path = directory / f"{kind}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        artifacts.append({"kind": kind, "path": path.name, "sha256": file_sha256(path),
                          "schema_version": document["schema_version"]})
    handoff = directory / "handoff.json"
    handoff.write_text(json.dumps({"artifacts": artifacts}), encoding="utf-8")
    return handoff


def test_semantic_closure_resolves_mpn_evidence_and_exempts_generic_connector(
    tmp_path: Path,
) -> None:
    source = tmp_path / "ldo.pdf"
    source.write_bytes(b"ldo family datasheet")
    key = component_binding_key("LDO-28", "Vendor:LDO", "Package:SOT-23-5")
    footprint_row = {
        "object_ref_id": "core.U1", "reference": "U1", "exact_mpn": "LDO-28",
        "symbol_lib_id": "Vendor:LDO", "footprint_lib_id": "Package:SOT-23-5",
        "binding_key": key, "selected_footprint": "Package:SOT-23-5",
        # An evidence citation naming the MPN is not itself a component binding row.
        "package_evidence": {"exact_mpn": "LDO-28", "source_id": "src.ldo",
                             "datasheet_evidence_hash": file_sha256(source)},
    }
    generic_header = {"object_ref_id": "object.J3", "reference": "J3",
                      "symbol_lib_id": "Connector_Generic:Conn_01x03",
                      "footprint_lib_id": "Connector_PinHeader_2.54mm:PinHeader_1x03",
                      "binding_status": "unique", "variant_status": "generic"}
    documents = {
        "source_refs": {"schema_version": "semantic_source_refs.v1", "analysis_id": "sem-test", "items": [{
            "source_id": "src.ldo", "local_path": str(source), "sha256": file_sha256(source),
            "mpns": ["LDO-28", "LDO-18"],
        }]},
        "footprint_assignment": {"schema_version": "semantic_footprint_assignment.v1",
                                 "analysis_id": "sem-test",
                                 "items": [footprint_row, {
                                     "object_ref_id": generic_header["object_ref_id"],
                                     "reference": "J3",
                                     "selected_footprint": generic_header["footprint_lib_id"]}]},
    }
    result = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        semantic_handoff_path=_write_handoff(tmp_path, documents),
    )
    assert result["gate_passed"] is True, result["findings"]
    assert result["counts"]["components"] == 1
    assert [item["binding_key"] for item in result["component_bindings"]] == [key]

    # An MPN-bearing component without a matching source stays fail-closed, and so does a
    # "generic" row that actually names an MPN.
    other = tmp_path / "other"
    other.mkdir()
    documents["footprint_assignment"]["items"] = [
        {**footprint_row, "exact_mpn": "UNSOURCED-1",
         "binding_key": component_binding_key("UNSOURCED-1", "Vendor:LDO", "Package:SOT-23-5")},
    ]
    failed = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        semantic_handoff_path=_write_handoff(other, documents),
    )
    missing = [item["received"] for item in failed["findings"]
               if item["error_code"] == "datasheet_evidence_missing"]
    assert missing == ["UNSOURCED-1"]


def test_source_closure_accepts_project_relative_published_paths(tmp_path: Path) -> None:
    source = tmp_path / ".kicad-auto" / "sources" / "datasheet.pdf"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"datasheet")
    staging = tmp_path / ".kicad-auto" / "staging" / "gen-x"
    staging.mkdir(parents=True)
    refs = staging / "source_refs.json"
    refs.write_text(json.dumps({"items": [{
        "source_id": "src.c1", "local_path": ".kicad-auto/sources/datasheet.pdf",
        "sha256": file_sha256(source),
    }]}), encoding="utf-8")
    result = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch", source_refs_path=refs,
    )
    assert not any(item["error_code"] == "source_artifact_missing" for item in result["findings"])


def test_closure_matches_mpn_spellings_and_cites_sources_at_a_fragment(tmp_path: Path) -> None:
    # nose-camera 2026-10-15: the schematic says MCP2562-E/SN, the global library and the LCSC
    # datasheet say MCP2562-E-SN; and add-decoupling evidence cited "<source_id>#<locator>".
    source = tmp_path / "mcp2562.pdf"
    source.write_bytes(b"mcp2562 datasheet")
    symbol, footprint = "Interface_CAN_LIN:MCP2562-E-SN", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
    assert (component_binding_key("MCP2562-E/SN", symbol, footprint)
            == component_binding_key("mcp2562-e-sn", symbol, footprint))
    global_binding = {"exact_mpn": "MCP2562-E-SN", "symbol_lib_id": symbol,
                      "footprint_lib_id": footprint,
                      "binding_key": component_binding_key("MCP2562-E-SN", symbol, footprint)}
    documents = {
        "source_refs": {"schema_version": "semantic_source_refs.v1", "analysis_id": "sem-test", "items": [{
            "source_id": "source.datasheet.c36b", "local_path": str(source),
            "sha256": file_sha256(source), "mpn": "MCP2562-E-SN",
        }]},
        "footprint_assignment": {"schema_version": "semantic_footprint_assignment.v1",
                                 "analysis_id": "sem-test", "items": [{
            "object_ref_id": "object.U2", "reference": "U2", "exact_mpn": "MCP2562-E/SN",
            "symbol_lib_id": symbol, "footprint_lib_id": footprint,
            "selected_footprint": footprint, "binding_key": global_binding["binding_key"],
            "component_binding": global_binding,
        }]},
        "semantic_manifest": {"schema_version": "semantic_manifest.v1", "analysis_id": "sem-test",
                              "items": [{
            "relation_id": "relation.c5", "kind": "decoupling_service",
            "provider": {"component_ref": "object.C5", "power_pin": "1", "ground_pin": "2"},
            "consumer": {"component_ref": "object.U2", "power_pins": ["3"]},
            "rail": "+5V", "provenance": "sch_generation", "confidence": "high",
            "constraint_profile_id": "decoupling.default",
            "deferred_to_pcb": ["distance", "loop_area", "layer", "ground_via", "return_path"],
            "evidence_refs": ["source.datasheet.c36b#pins/VDD:0.1uF decoupling to VSS"],
        }]},
    }
    result = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        semantic_handoff_path=_write_handoff(tmp_path, documents),
    )
    assert result["gate_passed"] is True, result["findings"]

    documents["semantic_manifest"]["items"][0]["evidence_refs"] = ["source.missing#p3"]
    other = tmp_path / "other"
    other.mkdir()
    failed = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        semantic_handoff_path=_write_handoff(other, documents),
    )
    [finding] = failed["findings"]
    assert finding["error_code"] == "semantic_source_ref_unresolved"
    assert finding["field_path"] == "semantic_manifest.items[0].evidence_refs[0]"
    assert finding["received"] == "source.missing#p3"


def test_signal_intent_evidence_must_be_source_rows_listed_at_sources(tmp_path: Path) -> None:
    # rec10 2026-11-10: "prompt#can" passed the requirements receipt and the sources closure and
    # failed only at semantic publish, when the frozen intent could no longer change.
    from kicad_auto_mcp.sch.generation_artifact_schemas import semantic_artifact_schema_errors
    source = tmp_path / "mcp2562.pdf"
    source.write_bytes(b"mcp2562 datasheet")
    intent = {"schema_version": "signal_intent.v1", "generation_id": "gen-test", "interfaces": [{
        "interface_id": "can_logic", "host_refs": ["U1"], "device_refs": ["U3"],
        "signals": [{"signal": "CAN_TXD", "class": "low_speed", "direction": "unidirectional",
                     "driver_side": "host", "series_parts": []}],
        "match_groups": [], "evidence_refs": ["prompt#can"]}]}
    assert any("evidence_refs" in error for error in semantic_artifact_schema_errors("signal_intent", intent))
    intent["interfaces"][0]["evidence_refs"] = ["source.datasheet.unlisted#pins"]
    assert semantic_artifact_schema_errors("signal_intent", intent) == []
    path = tmp_path / "signal_intent.json"
    path.write_text(json.dumps(intent), encoding="utf-8")
    result = validate_source_evidence_closure_file(
        schematic_path=tmp_path / "design.kicad_sch",
        source_refs=[{"source_id": "source.datasheet.c36b", "local_path": str(source),
                      "sha256": file_sha256(source)}],
        signal_intent_path=path,
    )
    [finding] = result["findings"]
    assert finding["error_code"] == "semantic_source_ref_unresolved"
    assert finding["field_path"] == "signal_intent.interfaces[0].evidence_refs[0]"
