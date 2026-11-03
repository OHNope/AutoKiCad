"""One object ID convention and one binding receipt from rebind to finalize."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.sch import library
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.library import (
    consume_footprint_resolution_receipt, create_footprint_resolution_receipt,
)
from kicad_auto_mcp.sch.object_aliases import alias_for_value, build_object_alias_registry
from kicad_auto_mcp.sch.object_binding import (
    object_binding_receipt, object_ref_id_for_reference, snapshot_object_refs,
)
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.workflow_tools import rebind_semantic_handoff
from semantic_fixtures import functional_block

FIXTURE = Path(__file__).parent / "fixtures" / "native_kicad10.kicad_sch"


def test_object_ref_id_keeps_the_reference_spelling() -> None:
    assert object_ref_id_for_reference("C1") == "object.C1"
    assert object_ref_id_for_reference(" U12 ") == "object.U12"
    for reference in ("", "#PWR01"):
        with pytest.raises(ValueError):
            object_ref_id_for_reference(reference)


def test_snapshot_object_refs_bind_every_placed_symbol(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_bytes(FIXTURE.read_bytes())
    rows = snapshot_object_refs(schematic)
    assert [row["object_ref_id"] for row in rows] == ["object.C1", "object.R1"]
    assert all(row["binding_status"] == "unique" and row["uuid"] and row["mcp_ref"]
               for row in rows)
    # The artifact ID is also a valid alias of the symbol in MCP responses and writes.
    registry = build_object_alias_registry(schematic)
    assert alias_for_value(registry, "object.C1") == "C1"
    assert alias_for_value(registry, "object.c1") == "C1"


def test_alias_registry_keeps_power_symbols_without_object_ids(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_bytes(FIXTURE.read_bytes())
    graph = read_graph(schematic)
    power_uuid = "0f0e0d0c-0b0a-4908-8706-050403020100"
    graph["symbols"] = [*graph["symbols"], {
        "kind": "symbol", "reference": "#PWR01", "lib_id": "power:GND",
        "is_power_symbol": True, "uuid": power_uuid,
    }]
    # A rigid block scope includes attached power symbols; building the registry for it
    # must not ask for an object ID that power symbols never have.
    registry = build_object_alias_registry(schematic, graph=graph)
    assert alias_for_value(registry, power_uuid) == "#PWR01"
    assert registry["by_alias"]["#PWR01"] == power_uuid
    assert not any(alias.startswith("object.#") for alias in registry["by_alias"])
    assert alias_for_value(registry, "object.C1") == "C1"


def _previous_handoff(tmp_path: Path, schematic: Path, manifest_refs: list[str]) -> Path:
    previous_dir = tmp_path / ".kicad-auto/design-data/semantics/sem-v1"
    previous_dir.mkdir(parents=True)
    documents = {
        "object_refs": {"schema_version": "semantic_object_refs.v1", "analysis_id": "sem-v1",
                        "items": [{"object_ref_id": "object.C1", "binding_status": "unique",
                                   "uuid": "old-uuid", "reference": "C1"}]},
        "semantic_manifest": {"schema_version": "semantic_manifest.v1", "analysis_id": "sem-v1",
                              "items": [functional_block("block.c1", manifest_refs)]},
    }
    artifacts = []
    for kind, document in documents.items():
        path = previous_dir / f"{kind}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        artifacts.append({"kind": kind, "path": path.name, "sha256": file_sha256(path),
                          "schema_version": document["schema_version"]})
    handoff = previous_dir / "handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1", "analysis_id": "sem-v1",
        "analysis_mode": "generated_compile", "state": "partial",
        "project": {"schematic_path": schematic.name, "schematic_sha256": "sha256:stale",
                    "semantic_core_schematic_sha256": "sha256:stale"},
        "artifacts": artifacts, "input_hashes": {}, "coverage": {"status": "partial"},
        "confirmation_state_sha256": "sha256:confirmation",
    }), encoding="utf-8")
    return handoff


def _rebind(previous: Path, schematic: Path, final_refs: Path) -> dict:
    with (
        patch("kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff",
              return_value={"success": True, "classification": "rebind_needed"}),
        patch("kicad_auto_mcp.tools.semantic_rebind.inspect_semantic_analysis_handoff",
              return_value={"analysis_id": "rebound"}),
    ):
        return rebind_semantic_handoff(str(previous), str(schematic), str(final_refs))


@pytest.mark.kicad
def test_rebind_returns_the_binding_receipt_finalize_needs(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_bytes(FIXTURE.read_bytes())
    previous = _previous_handoff(tmp_path, schematic, ["object.C1", "object.R1"])
    # bind-final's output for the provisional handoff is the rebind input.
    final_refs = tmp_path / ".kicad-auto/work/final-object-refs.json"
    final_refs.parent.mkdir(parents=True)
    provisional = object_binding_receipt(
        analysis_id="sem-v1", handoff_path=previous, schematic=schematic,
        rows=snapshot_object_refs(schematic), required_ids={"object.C1", "object.R1"},
    )
    final_refs.write_text(json.dumps(provisional), encoding="utf-8")

    result = _rebind(previous, schematic, final_refs)

    assert result["success"] is True, result
    rebound = Path(result["semantic_handoff_path"])
    receipt_path = Path(result["object_binding_receipt_path"])
    assert receipt_path == rebound.parent / "object_binding_receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    # Exactly the three identities bundle.py finalize compares.
    assert receipt["analysis_id"] == json.loads(rebound.read_text())["analysis_id"]
    assert receipt["analysis_id"] != provisional["analysis_id"]
    assert receipt["semantic_handoff_sha256"] == file_sha256(rebound)
    assert receipt["schematic_sha256"] == file_sha256(schematic)
    assert [item["object_ref_id"] for item in receipt["bindings"]] == ["object.C1", "object.R1"]
    assert all(item["binding_status"] == "unique" and item["uuid"] for item in receipt["bindings"])


@pytest.mark.kicad
def test_rebind_refuses_objects_spelled_outside_the_convention(tmp_path: Path) -> None:
    # The manifest schema spells every object ``object.<reference>``; the reader refuses others.
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_bytes(FIXTURE.read_bytes())
    previous = _previous_handoff(tmp_path, schematic, ["object.C1", "ref:C1"])
    final_refs = tmp_path / "final-object-refs.json"
    final_refs.write_text(json.dumps({"items": snapshot_object_refs(schematic)}),
                          encoding="utf-8")

    result = _rebind(previous, schematic, final_refs)

    assert result["success"] is False
    assert result["error_code"] == "semantic_binding_invalid"
    assert "ref:C1" in result["message"]
    assert not list((tmp_path / ".kicad-auto/semantic-staging").glob("sem-v1-rebind-*"))


@pytest.mark.kicad
def test_footprint_receipt_lives_a_day_and_honours_the_override(monkeypatch) -> None:
    monkeypatch.delenv(library.RECEIPT_TTL_ENV, raising=False)
    assert library.receipt_ttl_seconds() == 24 * 60 * 60
    receipt = create_footprint_resolution_receipt(
        "Device:R", "Resistor_SMD:R_0603_1608Metric", "sha256:" + "d" * 64,
    )
    assert receipt["expires_at_epoch"] - receipt["created_at_epoch"] == 24 * 60 * 60

    monkeypatch.setenv(library.RECEIPT_TTL_ENV, "60")
    short = create_footprint_resolution_receipt(
        "Device:R", "Resistor_SMD:R_0603_1608Metric", "sha256:" + "e" * 64,
    )
    assert short["expires_at_epoch"] - short["created_at_epoch"] == 60
    monkeypatch.setattr(library.time, "time", lambda: short["expires_at_epoch"] + 1)
    with pytest.raises(ValueError) as rejected:
        consume_footprint_resolution_receipt(short["resolution_id"])
    assert rejected.value.diagnostic["status"] == "expired"

    monkeypatch.setenv(library.RECEIPT_TTL_ENV, "soon")
    with pytest.raises(ValueError, match="positive integer"):
        library.receipt_ttl_seconds()
