"""The library_contract producer, its content gate and the guarded library-contract refresh."""

import json
from pathlib import Path

import jsonschema
import pytest

import kicad_auto_mcp.app.sch_workflow as generation_workflow
import kicad_auto_mcp.sch.library as library
from kicad_auto_mcp.sch.footprint_assignment_builder import schematic_assignment_errors
from kicad_auto_mcp.tools.footprint_assignment_tools import build_footprint_assignment
from kicad_auto_mcp.tools.schematic_authoring_tools import _validated_symbol_arguments
from kicad_auto_mcp.sch.generation_artifact_schemas import load_public_schema
from kicad_auto_mcp.app.sch_workflow import (PHASES, REQUIRED_OUTPUT_KINDS, WorkflowGateError,
                                                begin_workflow, classify_workflow_state,
                                                complete_phase, phase_contract,
                                                refresh_library_contract)
from kicad_auto_mcp.core.hash_utils import GENERIC_PART_EVIDENCE_HASH, file_sha256
from kicad_auto_mcp.sch.library import create_footprint_resolution_receipt
from workflow_fixtures import gate_valid_content

DATASHEET = "sha256:" + "c" * 64
RESISTOR = ("Device:R", "Resistor_SMD:R_0603_1608Metric")


def _begin(root: Path, generation_id: str) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "board.kicad_pro").write_text("{}\n", encoding="utf-8")
    schematic = root / "board.kicad_sch"
    schematic.write_text("schematic\n", encoding="utf-8")
    staging = root / ".kicad-auto" / "staging" / generation_id
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(json.dumps({
        "schema_version": "sch_generation_handoff.v1", "generation_id": generation_id,
        "project": {"project_root": "../../..", "schematic_path": schematic.name},
    }) + "\n", encoding="utf-8")
    return schematic, str(begin_workflow(schematic, generation_id, staging)["phase_token"])


def _state(schematic: Path) -> dict:
    return json.loads(generation_workflow.workflow_state_path(schematic).read_text("utf-8"))


def _artifact(schematic: Path, kind: str, content: dict | None = None) -> dict[str, str]:
    state = _state(schematic)
    path = Path(state["generation_staging"]) / "workflow-artifacts" / f"{kind}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content or gate_valid_content(kind, state)) + "\n", "utf-8")
    return {"kind": kind, "path": str(path)}


def _advance(schematic: Path, token: str, until: str,
             overrides: dict[str, dict] | None = None) -> str:
    while _state(schematic)["phase"] != until:
        phase = _state(schematic)["phase"]
        token = str(complete_phase(schematic, token, [
            (overrides or {}).get(kind) or _artifact(schematic, kind)
            for kind in sorted(REQUIRED_OUTPUT_KINDS[phase])
        ])["phase_token"])
    return token


def _resistor_row(reference: str, **extra) -> dict:
    return {"reference": reference, "symbol_lib_id": RESISTOR[0], "footprint_lib_id": RESISTOR[1],
            "datasheet_evidence_hash": DATASHEET, **extra}


@pytest.mark.kicad
def test_producer_writes_schema_valid_assignment_the_gate_accepts(tmp_path: Path) -> None:
    schematic, token = _begin(tmp_path / "project", "gen-producer")
    token = _advance(schematic, token, "library_contract")
    contract = phase_contract(schematic)
    library_artifact = contract["required_artifacts"][0]
    assert library_artifact["producer_api"] == "build_footprint_assignment"
    assert library_artifact["content_schema_id"] == "footprint_assignment.v1"
    assert "build_footprint_assignment" in contract["allowed_api_ids"]

    receipt = create_footprint_resolution_receipt(
        *RESISTOR, DATASHEET, schematic.parent, exact_mpn="RC0603FR-0710KL")
    built = build_footprint_assignment(str(schematic), token, [
        _resistor_row("R2", exact_mpn="RC0603FR-0710KL", resolution_id=receipt["resolution_id"],
                      variant_status="exact", core_device=True),
        _resistor_row("R1", locked_exact_footprint=True, variant_status="generic"),
        _resistor_row("R3", locked_exact_footprint=True, variant_status="generic"),
    ])

    assert built["success"] is True, built
    assert (built["item_count"], built["receipt_count"], built["generic_count"]) == (3, 2, 2)
    document = json.loads(Path(built["output_artifacts"][0]["path"]).read_text("utf-8"))
    jsonschema.Draft202012Validator(load_public_schema("footprint_assignment.v1")).validate(document)
    by_ref = {item["reference"]: item for item in document["items"]}
    assert [item["object_ref_id"] for item in document["items"]] == [
        "object.R1", "object.R2", "object.R3"]
    assert "exact_mpn" not in by_ref["R1"] and by_ref["R1"]["binding_status"] == "unbound"
    assert by_ref["R2"]["binding_key"] == receipt["binding_key"]
    assert by_ref["R2"]["resolution_receipt"]["contract_valid"] is True
    assert by_ref["R1"]["resolution_receipt"]["resolution_id"] == (
        by_ref["R3"]["resolution_receipt"]["resolution_id"])

    advanced = complete_phase(schematic, token, built["output_artifacts"])
    assert advanced["phase"] == "topology_write"


@pytest.mark.kicad
def test_producer_rejects_bad_rows_and_expired_receipts_without_writing(
    tmp_path: Path, monkeypatch,
) -> None:
    schematic, token = _begin(tmp_path / "project", "gen-producer-errors")
    token = _advance(schematic, token, "library_contract")
    receipt = create_footprint_resolution_receipt(*RESISTOR, DATASHEET, schematic.parent)
    monkeypatch.setattr(library.time, "time", lambda: 10 ** 12)

    built = build_footprint_assignment(str(schematic), token, [
        _resistor_row("R1", resolution_id=receipt["resolution_id"], variant_status="generic"),
        _resistor_row("R2", locked_exact_footprint=True, variant_status="exact"),
        _resistor_row("R3", resolution_id="x", locked_exact_footprint=True,
                      variant_status="generic"),
    ])

    assert built["error_code"] == "footprint_assignment_rows_rejected"
    assert built["reason"]["written"] is False
    errors = {error["reference"]: error for error in built["reason"]["row_errors"]}
    assert errors["R1"]["receipt_status"] == "expired"
    assert "cannot have variant_status exact" in errors["R2"]["message"]
    assert "exactly one of resolution_id" in errors["R3"]["message"]
    assert not (Path(_state(schematic)["generation_staging"]) / "footprint_assignment.json").exists()


@pytest.mark.kicad
def test_generic_rows_take_the_generic_part_evidence_marker(tmp_path: Path) -> None:
    schematic, token = _begin(tmp_path / "project", "gen-producer-generic")
    token = _advance(schematic, token, "library_contract")
    generic = {"reference": "R1", "symbol_lib_id": RESISTOR[0], "footprint_lib_id": RESISTOR[1],
               "locked_exact_footprint": True, "variant_status": "generic"}
    exact = {**generic, "exact_mpn": "RC0603FR-0710KL", "variant_status": "exact"}

    refused = build_footprint_assignment(str(schematic), token, [
        {**exact, "reference": "R2"},
        {**exact, "reference": "R3", "datasheet_evidence_hash": GENERIC_PART_EVIDENCE_HASH},
    ])
    errors = {error["reference"]: error["message"] for error in refused["reason"]["row_errors"]}
    assert "required for an exact_mpn row" in errors["R2"]
    assert "generic-part evidence marker" in errors["R3"]

    built = build_footprint_assignment(str(schematic), token, [generic])
    assert built["success"] is True, built
    [item] = json.loads(Path(built["output_artifacts"][0]["path"]).read_text("utf-8"))["items"]
    assert item["resolution_receipt"]["datasheet_evidence_hash"] == GENERIC_PART_EVIDENCE_HASH


@pytest.mark.kicad
def test_generic_symbol_write_consumes_its_receipt_without_an_evidence_hash(tmp_path: Path) -> None:
    """2026-11-02: batch_add_schematic_symbols refused generic rows that, as documented, omit
    datasheet_evidence_hash; the resolver had bound them to the generic-part marker."""
    (tmp_path / "board.kicad_pro").write_text("{}\n", encoding="utf-8")
    receipt = create_footprint_resolution_receipt(*RESISTOR, GENERIC_PART_EVIDENCE_HASH, tmp_path)

    validated = _validated_symbol_arguments(tmp_path / "board.kicad_sch", {
        "lib_id": RESISTOR[0], "reference": "R1", "position": [50.8, 50.8],
        "footprint": RESISTOR[1], "footprint_resolution_id": receipt["resolution_id"]})

    assert validated["footprint"] == RESISTOR[1] and "footprint_resolution_id" not in validated


def _hand_written_assignment(generation_id: str) -> dict:
    """The shape the Stamp-P4 run assembled by hand: reference receipts and ``ref:`` ids."""
    return {"schema_version": "footprint_assignment.v1", "generation_id": generation_id, "items": [{
        "object_ref_id": "ref:R1", "reference": "R1", "selected_footprint": RESISTOR[1],
        "symbol_lib_id": RESISTOR[0], "footprint_lib_id": RESISTOR[1],
        "candidates": [RESISTOR[1]], "selection_reason": "explicit",
        "package_evidence": {}, "contract_result": {"valid": True},
        "resolution_receipt": {"resolution_id": "abc", "receipt_sha256": "sha256:" + "0" * 64,
                               "path": ".kicad-auto/footprint-resolution-receipts/abc.json"},
        "library_index_hash": None, "binding_status": "generic",
    }]}


def test_library_contract_gate_validates_content_not_only_the_hash(tmp_path: Path) -> None:
    schematic, token = _begin(tmp_path / "project", "gen-gate")
    token = _advance(schematic, token, "library_contract")
    artifact = _artifact(schematic, "library_contract_receipt",
                         _hand_written_assignment("gen-gate"))

    with pytest.raises(WorkflowGateError) as rejected:
        complete_phase(schematic, token, [artifact])

    message = str(rejected.value)
    assert "contract_valid" in message
    assert "'ref:R1' must be 'object.R1'" in message
    assert "regenerate with build_footprint_assignment" in message
    assert _state(schematic)["phase"] == "library_contract"


def _advance_past_semantic_with_malformed_assignment(
    root: Path, monkeypatch,
) -> tuple[Path, str, Path]:
    """Reproduce gen-sp4main-20261008: a malformed assignment bound before the gate existed."""
    schematic, token = _begin(root, "gen-refresh")
    with monkeypatch.context() as patched:
        patched.setattr(generation_workflow, "_check_artifact_content", lambda *_: None)
        token = _advance(schematic, token, "library_contract")
        staging = Path(_state(schematic)["generation_staging"])
        assignment = staging / "footprint_assignment.json"
        assignment.write_text(json.dumps(_hand_written_assignment("gen-refresh")), "utf-8")
        connectivity = _artifact(schematic, "connectivity_contract_receipt",
                                 {"status": "passed", "topology_fingerprint": "sha256:topology"})
        token = _advance(schematic, token, "immutable_publish", {
            "library_contract_receipt": {"kind": "library_contract_receipt",
                                         "path": str(assignment)},
            "connectivity_contract_receipt": connectivity,
        })
    return schematic, token, assignment


def _generic_document(generation_id: str) -> dict:
    item = {
        "object_ref_id": "object.R1", "reference": "R1", "symbol_lib_id": RESISTOR[0],
        "footprint_lib_id": RESISTOR[1], "selected_footprint": RESISTOR[1],
        "variant_status": "generic", "binding_status": "unbound",
        "library_index_hash": "sha256:" + "d" * 64, "candidates": [],
        "selection_reason": "locked", "package_evidence": {}, "contract_result": {"valid": True},
        "resolution_receipt": {"contract_valid": True, "library_index_hash": "sha256:" + "d" * 64},
    }
    return {"schema_version": "footprint_assignment.v1", "generation_id": generation_id,
            "items": [item]}


def test_refresh_repairs_a_bound_assignment_and_discards_only_dependent_receipts(
    tmp_path: Path, monkeypatch,
) -> None:
    schematic, token, assignment = _advance_past_semantic_with_malformed_assignment(
        tmp_path / "project", monkeypatch)
    before_sha = file_sha256(assignment)
    kept = {receipt["phase"]: receipt["output_snapshot"]
            for receipt in _state(schematic)["receipts"]}
    assert phase_contract(schematic)["transition_rules"]["library_contract_refresh_api"] == (
        "refresh_library_contract_artifacts")

    with pytest.raises(WorkflowGateError, match="topology changed"):
        refresh_library_contract(schematic, token, _generic_document("gen-refresh"), "receipts",
                                 topology_fingerprint=lambda _: "sha256:other")
    assert file_sha256(assignment) == before_sha
    with pytest.raises(WorkflowGateError, match="registered schema"):
        refresh_library_contract(schematic, token, _hand_written_assignment("gen-refresh"),
                                 "format", topology_fingerprint=lambda _: "sha256:topology")

    refreshed = refresh_library_contract(
        schematic, token, _generic_document("gen-refresh"), "expired receipts and ref: ids",
        topology_fingerprint=lambda _: "sha256:topology",
    )

    assert refreshed["phase"] == "semantic_analysis"
    assert refreshed["refresh"]["discarded_receipt_count"] == 3
    assert refreshed["refresh"]["topology"]["basis"] == "connectivity_contract_topology_fingerprint"
    assert file_sha256(Path(refreshed["refresh"]["superseded_copy"])) == before_sha
    state = classify_workflow_state(schematic)
    assert state["chain_valid"] is True, state["errors"]
    receipts = {receipt["phase"]: receipt for receipt in _state(schematic)["receipts"]}
    assert list(receipts) == list(PHASES[:6])
    assert receipts["library_contract"]["output_snapshot"]["artifacts"][0]["sha256"] == (
        file_sha256(assignment))
    for phase in ("requirements", "connectivity_contract", "power_flags"):
        assert receipts[phase]["output_snapshot"] == kept[phase]
    with pytest.raises(WorkflowGateError, match="stale or invalid"):
        refresh_library_contract(schematic, token, _generic_document("gen-refresh"), "again",
                                 topology_fingerprint=lambda _: "sha256:topology")
    _advance(schematic, str(refreshed["phase_token"]), "immutable_publish")


def test_refresh_rows_must_match_the_placed_symbols() -> None:
    document = _generic_document("gen-x")
    placed = [{"reference": "R1", "symbol_lib_id": RESISTOR[0], "footprint_lib_id": RESISTOR[1],
               "exact_mpn": ""},
              {"reference": "#PWR01", "symbol_lib_id": "power:GND", "footprint_lib_id": "",
               "exact_mpn": ""}]
    assert schematic_assignment_errors(document, placed) == []
    placed[0]["footprint_lib_id"] = "Resistor_SMD:R_0402_1005Metric"
    placed.append({"reference": "C1", "symbol_lib_id": "Device:C", "footprint_lib_id": "x",
                   "exact_mpn": "GRM"})
    errors = schematic_assignment_errors(document, placed)
    assert errors == [
        "C1: placed symbol has no assignment row",
        "R1: footprint_lib_id 'Resistor_SMD:R_0603_1608Metric' differs from the schematic's "
        "'Resistor_SMD:R_0402_1005Metric'",
    ]
