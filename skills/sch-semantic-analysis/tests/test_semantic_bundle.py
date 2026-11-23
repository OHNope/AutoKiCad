from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from kicad_auto_mcp.api import SEMANTIC_HANDOFF_ARTIFACTS, kicad_available, read_semantic_artifact

needs_kicad = pytest.mark.skipif(not kicad_available(), reason="needs KiCad")


MODULE = Path(__file__).parents[1] / "scripts" / "semantic_bundle.py"
SPEC = importlib.util.spec_from_file_location("semantic_bundle", MODULE)
semantic_bundle = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(semantic_bundle)
FIXTURE_SCHEMATIC = MODULE.parents[3] / "kicad-auto-mcp" / "tests" / "fixtures" / "native_kicad10.kicad_sch"



def write_signal_intent(staging: Path) -> None:
    """The AI-written interface intent init leaves out; an empty list declares no interfaces."""
    analysis_id = semantic_bundle.load(staging / "handoff.json")["analysis_id"]
    (staging / "signal_intent.json").write_text(json.dumps({
        "schema_version": "signal_intent.v1", "analysis_id": analysis_id, "interfaces": []}),
        encoding="utf-8")

def test_bind_input_help_lists_all_generated_required_kinds() -> None:
    result = subprocess.run(
        [sys.executable, str(MODULE), "bind-input", "--help"],
        check=False, capture_output=True, text=True,
    )

    assert result.returncode == 0
    for kind in semantic_bundle.GENERATED_REQUIRED_INPUTS:
        assert kind in result.stdout


@needs_kicad
def test_standalone_semantic_bundle_init_validate_publish(tmp_path: Path) -> None:
    schematic = tmp_path / "imported.kicad_sch"
    schematic.write_bytes(FIXTURE_SCHEMATIC.read_bytes())
    args = SimpleNamespace(project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-import",
                           confirmation_state_sha256="sha256:" + "2" * 64)
    assert semantic_bundle.init(args) == 0
    staging = tmp_path / ".kicad-auto/semantic-staging/sem-import"
    write_signal_intent(staging)
    handoff, errors = semantic_bundle.validate_staging(staging)
    assert errors == []
    assert handoff["analysis_id"] == "sem-import"
    assert len(handoff["artifacts"]) == len(semantic_bundle.ARTIFACTS)
    assert semantic_bundle.load(staging / "object_refs.json")["schema_version"] == "semantic_object_refs.v1"
    for kind in ("object_refs", "source_refs", "footprint_assignment", "coverage"):
        document = semantic_bundle.load(staging / f"{kind}.json")
        schema = semantic_bundle.load(
            MODULE.parents[1] / "references" / "schemas" / f"{document['schema_version']}.schema.json"
        )
        jsonschema.Draft202012Validator(schema).validate(document)
    source = tmp_path / "recovery_input.json"
    source.write_text("{}")
    kind = "recover.recovery_input"
    handoff = semantic_bundle.load(staging / "handoff.json")
    copy = semantic_bundle.bind_file(staging, handoff, kind, source, recover=True)
    handoff["recover_input_kinds"] = [kind]
    semantic_bundle.write(staging / "handoff.json", handoff)
    copy.unlink()
    assert semantic_bundle.publish(SimpleNamespace(staging=str(staging))) == 2
    copy.write_bytes(source.read_bytes())
    assert semantic_bundle.publish(SimpleNamespace(staging=str(staging))) == 0
    published = tmp_path / ".kicad-auto/design-data/semantics/sem-import"
    # The projection is the handoff's circuit identity; publish must bind it.
    published_handoff = semantic_bundle.load(published / "handoff.json")
    assert published_handoff["project"][
        "schematic_projection_sha256"] == semantic_bundle.sha256(published / "schematic_projection.json")
    # Every published artifact reads back through the one fail-closed reader.
    read_back = {entry["kind"]: read_semantic_artifact(entry["kind"], published / entry["path"],
                                                       entry["sha256"])
                 for entry in published_handoff["artifacts"]
                 if entry["kind"] in SEMANTIC_HANDOFF_ARTIFACTS}
    assert set(read_back) == SEMANTIC_HANDOFF_ARTIFACTS


def test_validate_reports_block_anchor_and_rigid_scope_errors_before_publish(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("semantic source", encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=str(schematic), analysis_id="analysis-invalid-block",
        mode="imported",
        confirmation_state_sha256="sha256:" + "4" * 64,
    ))
    staging = tmp_path / ".kicad-auto/semantic-staging/analysis-invalid-block"
    manifest = semantic_bundle.load(staging / "semantic_manifest.json")
    manifest["items"] = [{
        "block_id": "block.child", "kind": "mcu_minimum_system",
        "member_object_refs": ["object.member"],
        "anchor_object_ref": "object.anchor", "anchor_kind": "mcu",
        "parent_block_id": "block.missing", "block_level": "subfunction",
        "service_relations": [], "confidence": "high",
        "rigid_scope": {"schema_version": "rigid_block_scope.v2"},
    }]
    semantic_bundle.write(staging / "semantic_manifest.json", manifest)
    object_refs = semantic_bundle.load(staging / "object_refs.json")
    object_refs["items"] = [
        {"object_ref_id": "object.member"}, {"object_ref_id": "object.anchor"},
    ]
    semantic_bundle.write(staging / "object_refs.json", object_refs)

    _, errors = semantic_bundle.validate_staging(staging)

    assert any("subfunction parent does not exist" in error for error in errors)
    assert any("rigid_scope.movable_symbols must be non-empty" in error for error in errors)


def test_bind_input_hashes_project_artifact_without_editing_handoff_by_hand(tmp_path: Path) -> None:
    schematic = tmp_path / "imported.kicad_sch"; schematic.write_text("schematic", encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-input",
        confirmation_state_sha256="sha256:" + "4" * 64,
    ))
    staging = tmp_path / ".kicad-auto/semantic-staging/sem-input"
    evidence = tmp_path / ".kicad-auto/staging/gen-1/placement_analysis_evidence.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"schema_version":"placement_analysis_evidence.v1"}\n', encoding="utf-8")
    assert semantic_bundle.bind_input(SimpleNamespace(
        staging=str(staging), kind="placement_analysis_evidence", artifact=str(evidence),
    )) == 0
    handoff = semantic_bundle.load(staging / "handoff.json")
    assert handoff["input_hashes"]["placement_analysis_evidence"] == semantic_bundle.sha256(evidence)


def test_bind_final_requires_unique_object_bindings(tmp_path: Path) -> None:
    handoff_dir = tmp_path / "sem"; handoff_dir.mkdir()
    (handoff_dir / "semantic_manifest.json").write_text(json.dumps({
        "schema_version": "semantic_manifest.v1", "analysis_id": "sem-1",
        "items": [{"block_id": "block-1", "kind": "decoupling",
                   "member_object_refs": ["object.u1"], "confidence": "high"}],
    }), encoding="utf-8")
    handoff = handoff_dir / "handoff.json"; handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1", "analysis_id": "sem-1",
        "project": {},
        "artifacts": [{"kind": "semantic_manifest", "path": "semantic_manifest.json"}],
    }), encoding="utf-8")
    schematic = tmp_path / "final.kicad_sch"; schematic.write_text("final", encoding="utf-8")
    refs = tmp_path / "refs.json"; refs.write_text(json.dumps({"items": [{
        "object_ref_id": "object.u1", "binding_status": "unique", "uuid": "uuid-u1", "reference": "U1",
    }]}), encoding="utf-8")
    output = tmp_path / "receipt.json"
    assert semantic_bundle.bind_final(SimpleNamespace(
        handoff=str(handoff), schematic=str(schematic), object_refs=str(refs),
        output=str(output))) == 0
    receipt = semantic_bundle.load(output)
    assert receipt["schematic_sha256"] == semantic_bundle.sha256(schematic)
    assert receipt["bindings"][0]["object_ref_id"] == "object.u1"


def test_init_projection_of_a_decided_confirmation_validates(tmp_path: Path) -> None:
    # sc035hgs: validate re-projected the stored projection as queue items, dropping every
    # decision.option_id, so any init with a decided confirmation failed its own validation.
    schematic = tmp_path / "imported.kicad_sch"; schematic.write_text("(kicad_sch)", encoding="utf-8")
    queue = tmp_path / ".kicad-auto/confirmations/items.json"
    queue.parent.mkdir(parents=True)
    queue.write_text(json.dumps({"items": [{
        "confirmation_id": "conf.j1", "input_hash": "sha256:" + "7" * 64, "object_scope": ["J1"],
        "decision": {"option_id": "use_official_map", "actor": "user"}}]}), encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-decided",
        confirmation_state_sha256=None,
    ))
    _, errors = semantic_bundle.validate_staging(
        tmp_path / ".kicad-auto/semantic-staging/sem-decided")
    assert not any("confirmation_state_projection" in error for error in errors)


def test_standalone_semantic_validation_rejects_changed_source_snapshot(tmp_path: Path) -> None:
    schematic = tmp_path / "imported.kicad_sch"; schematic.write_text("before", encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-stale",
        confirmation_state_sha256="sha256:" + "3" * 64,
    ))
    schematic.write_text("after", encoding="utf-8")
    _, errors = semantic_bundle.validate_staging(
        tmp_path / ".kicad-auto/semantic-staging/sem-stale")
    assert "semantic source schematic hash is stale" in errors


def test_generated_compiler_seeds_fresh_semantics_and_reports_only_pcb_gap(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "generated.kicad_sch"
    schematic.write_text("generated", encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path),
        schematic=schematic.name,
        analysis_id="sem-generated",
        mode="generated",
        confirmation_state_sha256="sha256:" + "5" * 64,
    ))
    generation = tmp_path / "generation"
    generation.mkdir()
    documents = {
        "semantic_manifest": {
            "schema_version": "semantic_manifest.v1",
            "generation_id": "gen-1",
            "items": [{"id": "block.main"}],
        },
        "object_refs": {
            "schema_version": "object_refs.v1",
            "generation_id": "gen-1",
            "items": [{"object_ref_id": "object.u1", "binding_status": "unique"}],
        },
        "source_refs": {
            "schema_version": "source_refs.v1",
            "generation_id": "gen-1",
            "items": [{"source_id": "source.u1"}],
        },
        "constraint_set": {
            "schema_version": "constraint_set.v1",
            "generation_id": "gen-1",
            "items": [],
        },
        "footprint_assignment": {
            "schema_version": "footprint_assignment.v1",
            "generation_id": "gen-1",
            "items": [{
                "object_ref_id": "object.u1",
                "selected_footprint": "Package:Footprint",
            }],
        },
        "confidence_annotations": {
            "schema_version": "confidence_annotations.v1",
            "generation_id": "gen-1",
            "items": [],
        },
        "topology_spec": {
            "schema_version": "topology_spec.v1",
            "generation_id": "gen-1",
            "items": [],
        },
        "placement_analysis_evidence": {
            "schema_version": "placement_analysis_evidence.v1",
            "generation_id": "gen-1",
            "coverage": {"status": "complete"},
            "items": [],
        },
        "project_spec": {
            "schema_version": "project_spec.v1",
            "generation_id": "gen-1",
            "items": [],
        },
        "parameter_results": {
            "schema_version": "parameter_results.v1",
            "generation_id": "gen-1",
            "items": [],
        },
        "connectivity_contract": {
            "schema_version": "connectivity_contract.v1",
            "generation_id": "gen-1",
            "items": [],
        },
        "signal_intent": {
            "schema_version": "signal_intent.v1",
            "generation_id": "gen-1",
            "interfaces": [],
        },
    }
    for kind, document in documents.items():
        semantic_bundle.write(generation / f"{kind}.json", document)
    staging = tmp_path / ".kicad-auto/semantic-staging/sem-generated"

    assert semantic_bundle.compile_generated(SimpleNamespace(
        staging=str(staging), generation_staging=str(generation),
    )) == 0

    coverage = semantic_bundle.load(staging / "coverage.json")
    handoff = semantic_bundle.load(staging / "handoff.json")
    assert coverage["readiness"]["schematic_ready"] is True
    assert coverage["readiness"]["pcb_ready"] is False
    assert coverage["readiness"]["schematic_blockers"] == []
    assert coverage["readiness"]["pcb_blockers"] == ["pcb_guidance.compile"]
    assert handoff["compiler"]["gap_scopes"] == ["pcb_guidance.compile"]
    for kind in semantic_bundle.GENERATED_REQUIRED_INPUTS:
        assert handoff["input_hashes"][kind] == handoff["input_hashes"][f"generation.{kind}"]
    assert semantic_bundle.load(staging / "object_refs.json")["schema_version"] == \
        "semantic_object_refs.v1"


def test_cli_uses_mcp_validator_for_placement_scope_equality(tmp_path: Path) -> None:
    schematic = tmp_path / "imported.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-coverage",
        confirmation_state_sha256="sha256:" + "5" * 64,
    ))
    staging = tmp_path / ".kicad-auto/semantic-staging/sem-coverage"
    guidance = semantic_bundle.load(staging / "pcb_guidance.json")
    guidance["placement_scopes"] = [{
        "scope_id": "pcb_placement.antenna", "status": "not_applicable",
        "guidance_ids": [], "gaps": [],
    }]
    semantic_bundle.write(staging / "pcb_guidance.json", guidance)
    write_signal_intent(staging)

    _, errors = semantic_bundle.validate_staging(staging)

    assert errors == ["coverage artifact placement_scopes do not match pcb_guidance"]




def _fixture_project(tmp_path: Path, analysis_id: str, mode: str) -> tuple[Path, Path]:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_bytes(FIXTURE_SCHEMATIC.read_bytes())
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id=analysis_id, mode=mode,
        confirmation_state_sha256="sha256:" + "7" * 64,
    ))
    return schematic, tmp_path / ".kicad-auto/semantic-staging" / analysis_id


def test_compile_generated_binds_snapshot_objects_and_flags_foreign_ids(
    tmp_path: Path, capsys,
) -> None:
    _, staging = _fixture_project(tmp_path, "sem-snapshot", "generated")
    capsys.readouterr()
    generation = tmp_path / "generation"
    generation.mkdir()
    # Generation publishes its own object inventory only at finalize, so this seed is empty;
    # the footprint row spells its ID the hand-built way that later broke bind-final.
    (generation / "object_refs.json").write_text(json.dumps(
        {"schema_version": "object_refs.v1", "items": []}), encoding="utf-8")
    (generation / "footprint_assignment.json").write_text(json.dumps({
        "schema_version": "footprint_assignment.v1",
        "items": [{"object_ref_id": "ref:C1", "reference": "C1",
                   "selected_footprint": "Capacitor_SMD:C_0603_1608Metric"}],
    }), encoding="utf-8")

    assert semantic_bundle.compile_generated(SimpleNamespace(
        staging=str(staging), generation_staging=str(generation))) == 0

    receipt = json.loads(capsys.readouterr().out)
    object_refs = semantic_bundle.load(staging / "object_refs.json")
    assert [item["object_ref_id"] for item in object_refs["items"]] == ["object.C1", "object.R1"]
    assert all(item["binding_status"] == "unique" and item["uuid"] for item in object_refs["items"])
    assert "semantic.object_refs.snapshot" in receipt["compiled_scopes"]
    assert receipt["object_ref_convention_errors"] == [
        "footprint_assignment.json items[0] C1: object_ref_id 'ref:C1' must be 'object.C1'"]
    coverage = semantic_bundle.load(staging / "coverage.json")
    assert "semantic.object_ref_convention" in coverage["readiness"]["schematic_blockers"]


@needs_kicad
def test_bind_final_defaults_to_the_snapshot_and_covers_every_object_row(
    tmp_path: Path, capsys,
) -> None:
    schematic, staging = _fixture_project(tmp_path, "sem-bind", "imported")
    semantic_bundle.write(staging / "object_refs.json", {
        "schema_version": "semantic_object_refs.v1", "analysis_id": "sem-bind",
        "items": [{"object_ref_id": "object.C1", "binding_status": "unique",
                   "uuid": "provisional-uuid", "reference": "C1"}],
    })
    write_signal_intent(staging)
    assert semantic_bundle.publish(SimpleNamespace(staging=str(staging))) == 0
    handoff = tmp_path / ".kicad-auto/design-data/semantics/sem-bind/handoff.json"
    output = tmp_path / ".kicad-auto/work/final-object-refs.json"
    output.parent.mkdir(parents=True)
    capsys.readouterr()

    assert semantic_bundle.bind_final(SimpleNamespace(
        handoff=str(handoff), schematic=str(schematic), object_refs=None, output=str(output),
    )) == 0

    receipt = semantic_bundle.load(output)
    assert receipt["analysis_id"] == "sem-bind"
    assert receipt["semantic_handoff_sha256"] == semantic_bundle.sha256(handoff)
    assert [item["object_ref_id"] for item in receipt["bindings"]] == ["object.C1"]
    assert receipt["bindings"][0]["uuid"] != "provisional-uuid"
    schema = semantic_bundle.load(
        MODULE.parents[1] / "references" / "schemas" / "object_binding_receipt.v1.schema.json")
    jsonschema.Draft202012Validator(schema).validate(receipt)


def test_add_source_binds_a_persisted_user_confirmation(tmp_path: Path, capsys) -> None:
    _, staging = _fixture_project(tmp_path, "sem-source", "imported")
    capsys.readouterr()
    store = MODULE.parents[2] / "sch-generation" / "scripts" / "source_store.py"
    ingested = subprocess.run(
        [sys.executable, str(store), "ingest-private", "--project-root", str(tmp_path),
         "--kind", "user_confirmation", "--stdin", "--filename", "connector-access.md",
         "--title", "User decision: connector edge access"],
        input=b"J1 opens outward on the nearest edge (user, 2026-10-08).\n",
        check=True, capture_output=True,
    )
    source_id = json.loads(ingested.stdout)["item"]["source_id"]
    assert source_id.startswith("source.private.")

    assert semantic_bundle.add_source(SimpleNamespace(
        staging=str(staging), source_id=source_id, provenance="user_confirmed")) == 0

    printed = json.loads(capsys.readouterr().out)
    rows = semantic_bundle.load(staging / "source_refs.json")["items"]
    assert [row["source_id"] for row in rows] == [source_id]
    assert rows[0]["kind"] == "user_confirmation"
    assert rows[0]["provenance"] == "user_confirmed"
    assert printed["evidence_ref_template"]["source_sha256"] == rows[0]["sha256"]
    guidance_schema = semantic_bundle.load(
        MODULE.parents[1] / "references" / "schemas" / "pcb_guidance.v3.schema.json")
    evidence = {**printed["evidence_ref_template"], "section": "Connector edge access"}
    jsonschema.Draft202012Validator(
        {"$defs": guidance_schema["$defs"], "$ref": "#/$defs/evidence"}).validate(evidence)
    write_signal_intent(staging)
    _, errors = semantic_bundle.validate_staging(staging)
    assert errors == []
    # Idempotent for the same record; a missing record names the command that persists it.
    assert semantic_bundle.add_source(SimpleNamespace(
        staging=str(staging), source_id=source_id, provenance="user_confirmed")) == 0
    assert len(semantic_bundle.load(staging / "source_refs.json")["items"]) == 1
    try:
        semantic_bundle.add_source(SimpleNamespace(
            staging=str(staging), source_id="source.private." + "0" * 64, provenance=None))
    except ValueError as exc:
        assert "source_store.py" in str(exc)
    else:
        raise AssertionError("an unpersisted source was added")


def _imported_staging(tmp_path: Path, analysis_id: str) -> Path:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_bytes(FIXTURE_SCHEMATIC.read_bytes())
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id=analysis_id,
        confirmation_state_sha256="sha256:" + "6" * 64))
    return tmp_path / ".kicad-auto/semantic-staging" / analysis_id


def test_validate_enforces_published_schemas(tmp_path: Path) -> None:
    staging = _imported_staging(tmp_path, "sem-strict")
    objects = semantic_bundle.load(staging / "object_refs.json")
    objects["items"] = [{"object_ref_id": "object.C1"}, {"object_ref_id": "object.U1"}]
    semantic_bundle.write(staging / "object_refs.json", objects)
    manifest = semantic_bundle.load(staging / "semantic_manifest.json")
    manifest["items"] = [{
        "relation_id": "relation.decouple.c1", "kind": "decoupling_service",
        "provider": {"component_ref": "object.C1", "power_pin": "1", "ground_pin": "2"},
        "consumer": {"component_ref": "object.U1", "power_pins": ["3"]},
        "rail": "+3V3", "provenance": "sch_generation", "evidence_refs": ["contract"],
        "confidence": "high", "constraint_profile_id": "profile",
        "deferred_to_pcb": ["distance", "loop_area", "layer", "ground_via", "return_path"],
        "rationale": "not in the schema",
    }]
    semantic_bundle.write(staging / "semantic_manifest.json", manifest)
    coverage = semantic_bundle.load(staging / "coverage.json")
    coverage["covered_scopes"] = ["semantic.object_refs", "semantic.object_refs"]
    semantic_bundle.write(staging / "coverage.json", coverage)

    _, errors = semantic_bundle.validate_staging(staging)

    assert any(error.startswith("semantic_manifest.json: items[0]") for error in errors)
    assert "coverage.covered_scopes repeats an entry" in errors
    assert any(error.startswith("coverage.json: covered_scopes") for error in errors)


@needs_kicad
def test_publication_inspector_rejects_schema_violations_and_repeated_scopes(
        tmp_path: Path) -> None:
    staging = _imported_staging(tmp_path, "sem-inspect")
    write_signal_intent(staging)
    assert semantic_bundle.publish(SimpleNamespace(staging=str(staging))) == 0
    published = tmp_path / ".kicad-auto/design-data/semantics/sem-inspect"
    handoff_path, schematic = published / "handoff.json", tmp_path / "board.kicad_sch"
    handoff = semantic_bundle.load(handoff_path)
    repeated = json.loads(json.dumps(handoff))
    repeated["coverage"]["covered_scopes"] = ["semantic.x", "semantic.x"]
    semantic_bundle.write(handoff_path, repeated)
    with pytest.raises(semantic_bundle.KicadAutoError, match="covered_scopes repeats an entry"):
        semantic_bundle.inspect_semantic_analysis_handoff(
            schematic, handoff_path, verify_current_circuit=False)

    coverage = semantic_bundle.load(published / "coverage.json")
    coverage["degraded_scopes"] = ["semantic.y", "semantic.y"]
    semantic_bundle.write(published / "coverage.json", coverage)
    for artifact in handoff["artifacts"]:
        if artifact["kind"] == "coverage":
            artifact["sha256"] = semantic_bundle.sha256(published / "coverage.json")
    semantic_bundle.write(handoff_path, handoff)
    with pytest.raises(semantic_bundle.KicadAutoError, match="coverage violates coverage.v2"):
        semantic_bundle.inspect_semantic_analysis_handoff(
            schematic, handoff_path, verify_current_circuit=False)


def test_close_scopes_records_serial_recovery_and_validate_checks_it(tmp_path: Path) -> None:
    staging = _imported_staging(tmp_path, "sem-serial")
    coverage = semantic_bundle.load(staging / "coverage.json")
    coverage.update({"degraded_scopes": ["semantic.functional_blocks"],
                     "unresolved_items": ["semantic.functional_blocks"],
                     "readiness": {"schematic_ready": False, "pcb_ready": False,
                                   "schematic_blockers": ["semantic.functional_blocks"],
                                   "pcb_blockers": ["semantic.functional_blocks"]}})
    semantic_bundle.write(staging / "coverage.json", coverage)

    result = semantic_bundle.close_scopes(staging, ["semantic.functional_blocks"],
                                          recovered_serially=True)

    coverage = semantic_bundle.load(staging / "coverage.json")
    assert coverage["recovered_serially"] == ["semantic.functional_blocks"]
    assert coverage["covered_scopes"] == ["semantic.functional_blocks"]
    # No antenna decision yet, so the schematic gate opens but the PCB gate does not.
    assert result["readiness"]["schematic_ready"] is True
    assert result["readiness"]["pcb_blockers"] == ["pcb_placement.antenna",
                                                   "pcb_placement.component_roles",
                                                   "pcb_placement.signal_paths"]
    write_signal_intent(staging)
    assert semantic_bundle.validate_staging(staging)[1] == []
    coverage["recovered_serially"].append("semantic.interfaces")
    semantic_bundle.write(staging / "coverage.json", coverage)
    assert any("recovered_serially 'semantic.interfaces'" in error
               for error in semantic_bundle.validate_staging(staging)[1])


def test_compile_generated_derives_decoupling_and_power_tree_from_the_contract(
        tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"; schematic.write_text("schematic", encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-relations",
        mode="generated", confirmation_state_sha256="sha256:" + "7" * 64))
    staging = tmp_path / ".kicad-auto/semantic-staging/sem-relations"
    generation = tmp_path / ".kicad-auto/staging/gen-1"; generation.mkdir(parents=True)
    power_tree = {"schema_version": "power_tree.v1", "rails": []}
    semantic_bundle.write(generation / "object_refs.json", {
        "schema_version": "object_refs.v1", "generation_id": "gen-1", "items": [
            {"object_ref_id": "object.C1", "reference": "C1", "binding_status": "unique"},
            {"object_ref_id": "object.U1", "reference": "U1", "binding_status": "unique"}]})
    semantic_bundle.write(generation / "connectivity_contract.json", {
        "schema_version": "connectivity_contract.v1", "power_tree": power_tree,
        "decoupling_capacitors": [
            {"reference": "C1", "rail": "+3V3", "pins": {"rail": "1", "ground": "2"},
             "consumer_pin": {"reference": "U1", "pin_number": "3"}},
            {"reference": "C9", "rail": "+3V3", "pins": {"rail": "1", "ground": "2"},
             "consumer_pin": {"reference": "U1", "pin_number": "3"}}]})

    assert semantic_bundle.compile_generated(SimpleNamespace(
        staging=str(staging), generation_staging=str(generation))) == 0

    manifest = semantic_bundle.load(staging / "semantic_manifest.json")
    assert manifest["power_tree"] == power_tree
    [relation] = manifest["items"]
    assert relation["relation_id"] == "relation.decouple.c1"
    assert relation["consumer"] == {"component_ref": "object.U1", "power_pins": ["3"]}
    assert semantic_bundle.semantic_artifact_schema_errors("semantic_manifest", manifest) == []
    # C9 is not a placed symbol, so it is reported instead of fabricated.
    assert semantic_bundle.load(staging / "handoff.json")["compiler"]["derived"]["skipped"] == [
        "decoupling_capacitors[1]"]


def test_block_intent_kinds_match_the_manifest_schema() -> None:
    schemas = MODULE.parents[1] / "references" / "schemas"
    manifest = json.loads((schemas / "semantic_manifest.v1.schema.json").read_text())
    intent = json.loads((schemas / "semantic_block_intent.v1.schema.json").read_text())
    defs = manifest["$defs"]["functional_block"]["properties"]
    block = intent["$defs"]["block"]["properties"]
    assert block["kind"]["enum"] == defs["kind"]["enum"]
    assert block["anchor_kind"]["enum"] == defs["anchor_kind"]["enum"]


def test_init_without_confirmation_queue_binds_the_empty_projection(tmp_path: Path) -> None:
    schematic = tmp_path / "imported.kicad_sch"; schematic.write_text("(kicad_sch)", encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-noqueue",
        confirmation_state_sha256=None))
    staging = tmp_path / ".kicad-auto/semantic-staging/sem-noqueue"
    handoff = semantic_bundle.load(staging / "handoff.json")
    # The documented value (references/artifact-contract.md).
    assert handoff["confirmation_state_sha256"] == semantic_bundle.EMPTY_CONFIRMATION_STATE_SHA256 \
        == "sha256:cfb87643c33ec6fda76bc2e06f0a5f3ae8d3ea205a978266ca5d5476505a03e0"
    _, errors = semantic_bundle.validate_staging(staging)
    assert not any("confirmation" in error for error in errors)


def test_add_source_accepts_a_materialized_symlink_into_the_blob_store(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    # nose-camera 2026-10-15: source_store.py materialize links project sources into the global
    # blob store, and add-source rejected the link as "missing or changed".
    project = tmp_path / "project"; project.mkdir()
    _, staging = _fixture_project(project, "sem-link", "imported")
    library = tmp_path / "library"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(library))
    payload = b"MCP2562 datasheet"
    blob = library / "blobs" / "sha256" / "ab" / "abcd.pdf"
    blob.parent.mkdir(parents=True)
    blob.write_bytes(payload)
    directory = project / ".kicad-auto/sources/source.datasheet.c36b"
    directory.mkdir(parents=True)
    (directory / "MCP2562.pdf").symlink_to(blob)
    record = {"source_id": "source.datasheet.c36b", "kind": "datasheet", "mpn": "MCP2562-E-SN",
              "local_path": ".kicad-auto/sources/source.datasheet.c36b/MCP2562.pdf",
              "sha256": semantic_bundle.sha256(blob)}
    semantic_bundle.write(directory / "source.json", record)

    assert semantic_bundle.add_source(SimpleNamespace(
        staging=str(staging), source_id=record["source_id"], provenance="datasheet")) == 0
    write_signal_intent(staging)
    _, errors = semantic_bundle.validate_staging(staging)
    assert errors == []

    # A link out of the project to anything but the blob store is still refused.
    stray = tmp_path / "elsewhere.pdf"; stray.write_bytes(payload)
    (directory / "MCP2562.pdf").unlink()
    (directory / "MCP2562.pdf").symlink_to(stray)
    with pytest.raises(ValueError, match="missing or changed"):
        semantic_bundle.add_source(SimpleNamespace(
            staging=str(staging), source_id=record["source_id"], provenance="datasheet"))


def test_subfunction_inherits_its_parent_anchor_without_listing_it(
        tmp_path: Path, monkeypatch) -> None:
    # 2026-10-20: the documented intent lists only a subfunction's dependent parts, and
    # derive-blocks refused it because the inherited anchor was not among them.
    schematic = tmp_path / "board.kicad_sch"; schematic.write_text("schematic", encoding="utf-8")
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-sub",
        mode="generated", confirmation_state_sha256="sha256:" + "7" * 64))
    staging = tmp_path / ".kicad-auto/semantic-staging/sem-sub"
    semantic_bundle.write(staging / "object_refs.json", {"schema_version": "semantic_object_refs.v1",
        "items": [{"object_ref_id": "object.U1", "reference": "U1"},
                  {"object_ref_id": "object.SW1", "reference": "SW1"}]})
    scopes: dict[str, list[str]] = {}

    def scope(_schematic, block_id, references, **_kwargs):
        scopes[block_id] = references
        return {"owned_power_symbols": [], "boundary_nets": [],
                "provenance": {"member_source": _kwargs["member_source"]}}

    monkeypatch.setattr(semantic_bundle, "compile_object_refs", lambda *args: None)
    monkeypatch.setattr(semantic_bundle, "stage4_block_partition",
                        lambda _path: {"blocks": {"block.u1": ["U1", "SW1"]},
                                       "unpartitioned_references": [],
                                       "mechanical_references": []})
    monkeypatch.setattr(semantic_bundle, "semantic_block_rigid_scope", scope)
    monkeypatch.setattr(semantic_bundle, "close_scopes", lambda *args: {})

    semantic_bundle.derive_blocks(staging, {"schema_version": "semantic_block_intent.v1", "blocks": [
        {"block_id": "block.u1", "kind": "mcu_minimum_system", "anchor_kind": "module"},
        {"block_id": "block.u1.boot", "kind": "reset_boot", "anchor_kind": "module",
         "block_level": "subfunction", "parent_block_id": "block.u1",
         "member_object_refs": ["object.SW1"]}]})

    assert scopes["block.u1.boot"] == ["SW1"]
    boot = next(item for item in semantic_bundle.load(staging / "semantic_manifest.json")["items"]
                if item.get("block_id") == "block.u1.boot")
    assert boot["member_object_refs"] == ["object.SW1"]
    assert boot["anchor_object_ref"] == "object.U1"
