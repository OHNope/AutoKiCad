from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import jsonschema
import pytest
from kicad_auto_mcp.api import kicad_available


@pytest.fixture(autouse=True)
def _isolated_global_library(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))


SKILL = Path(__file__).parents[1]
ROOT = SKILL.parents[1]
DATASHEETS = ROOT / "skills" / "datasheets"
FIXTURES = DATASHEETS / "tests" / "fixtures"
sys.path.insert(0, str(DATASHEETS / "scripts"))

from datasheet_extract_cache import cache_extraction  # noqa: E402

SPEC = importlib.util.spec_from_file_location(
    "placement_evidence", SKILL / "scripts" / "placement_evidence.py"
)
placement_evidence = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(placement_evidence)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def provenance_hashes(value) -> set[str]:
    result: set[str] = set()
    if isinstance(value, dict):
        if isinstance(value.get("source_hash"), str):
            result.add(value["source_hash"])
        for child in value.values():
            result.update(provenance_hashes(child))
    elif isinstance(value, list):
        for child in value:
            result.update(provenance_hashes(child))
    return result


def provenance_revisions(value) -> dict[str, str]:
    result: dict[str, str] = {}
    if isinstance(value, dict):
        if isinstance(value.get("source_hash"), str) and isinstance(value.get("revision"), str):
            result[value["source_hash"]] = value["revision"]
        for child in value.values():
            result.update(provenance_revisions(child))
    elif isinstance(value, list):
        for child in value:
            result.update(provenance_revisions(child))
    return result


def staging_for(tmp_path: Path, extraction: dict, *, exact: bool = True) -> tuple[Path, Path]:
    root = tmp_path / "project"
    staging = root / ".kicad-auto" / "staging" / "gen-test"
    staging.mkdir(parents=True)
    cache_extraction(root / "datasheets" / "extracted", extraction["mpn"], deepcopy(extraction))
    footprint_item = {
        "object_ref_id": "object.u1", "reference": "U1", "core_device": True,
        "selected_footprint": "RF_Module:ESP32-S3-WROOM-1",
        "binding_status": "unique", "variant_status": "exact",
        "footprint_variant_match": True,
        "footprint_orientation": {"zero_rotation": "antenna_at_local_top"},
    }
    if exact:
        footprint_item["exact_mpn"] = extraction["mpn"]
    else:
        footprint_item["value"] = "ESP32-S3-WROOM"
    (staging / "footprint_assignment.json").write_text(json.dumps({
        "schema_version": "footprint_assignment.v1", "generation_id": "gen-test",
        "items": [footprint_item],
    }), encoding="utf-8")
    revisions = provenance_revisions(extraction)
    sources = [{
        "source_id": f"source.{index}", "sha256": value, "revision": revisions.get(value, "test"),
        "local_path": f".kicad-auto/sources/source.{index}/datasheet.pdf",
    } for index, value in enumerate(sorted(provenance_hashes(extraction)), start=1)]
    (staging / "source_refs.json").write_text(json.dumps({
        "schema_version": "source_refs.v1", "generation_id": "gen-test", "items": sources,
    }), encoding="utf-8")
    (staging / "project_spec.json").write_text(json.dumps({
        "schema_version": "project_spec.v1", "generation_id": "gen-test", "items": [],
        "core_parts": [{"component_ref": "U1", "mpn": extraction["mpn"] if exact else ""}],
        "mechanical_intent": [{"intent_id": "mechanical.edge", "preferred_edge": "top"}],
    }), encoding="utf-8")
    return root, staging


@pytest.mark.skipif(not kicad_available(), reason="recover projects the schematic with KiCad")
def test_wroom_1_evidence_is_passed_to_semantic_analysis(tmp_path: Path) -> None:
    extraction = fixture("esp32-s3-wroom-1.json")
    root, staging = staging_for(tmp_path, extraction)
    evidence = placement_evidence.collect(staging, root)
    assert evidence["items"][0]["exact_mpn"] == "ESP32-S3-WROOM-1"
    assert evidence["items"][0]["datasheet_placement_semantics"]["antenna_type"] == "onboard_pcb"
    assert evidence["items"][0]["footprint_convention"]["local_coordinate_system"]["kind"] == "footprint_local"
    assert evidence["items"][0]["known_user_mechanical_intent"][0]["preferred_edge"] == "top"
    assert evidence["items"][0]["source_evidence"]
    schema = json.loads((SKILL / "references/schemas/placement_analysis_evidence.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(evidence)

    evidence_path = staging / "placement_analysis_evidence.json"
    evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
    graph = staging / "graph.json"
    graph.write_text(json.dumps({
        "components": [{"binding": {
            "object_ref_id": "object.u1", "symbol_uuid": "uuid-u1", "reference": "U1",
            "exact_mpn": "ESP32-S3-WROOM-1", "footprint_lib_id": "RF_Module:ESP32-S3-WROOM-1",
            "binding_status": "unique", "variant_status": "exact",
        }}],
    }), encoding="utf-8")
    schematic = staging / "design.kicad_sch"
    schematic.write_text(
        '(kicad_sch (version 20240108) (generator eeschema)\n'
        '  (symbol (lib_id "RF_Module:ESP32-S3-WROOM-1") (at 1.27 1.27 0) (uuid "uuid-u1")\n'
        '    (property "Reference" "U1" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        '    (property "Value" "ESP32-S3-WROOM-1" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        '    (instances (project "x" (path "/" (reference "U1"))))))\n', encoding="utf-8")
    roles = staging / "component_roles.json"
    roles.write_text(json.dumps({"schema_version": "component_roles.v1", "analysis_id": "sem-test",
                                 "items": [{"reference": "U1", "object_ref_id": "object.U1",
                                            "role": "module", "description": "Wi-Fi module",
                                            "onboard_antenna": True, "antenna_side": "-y",
                                            "sources": [{"kind": "ai_judgement",
                                                         "reasoning": "WROOM-1 has a PCB antenna"}]}]}),
                     encoding="utf-8")
    # No interfaces and no declared paths: the antenna guidance does not depend on them.
    signal_files = {
        "signal_intent": {"schema_version": "signal_intent.v1", "analysis_id": "sem-test",
                          "interfaces": []},
        "semantic_manifest": {"schema_version": "semantic_manifest.v1", "analysis_id": "sem-test",
                              "items": []},
        "signal_declaration": {"signal_paths": [], "non_series_passives": [],
                               "special_net_classification": []},
    }
    # The staging coverage a derive-blocks run left: semantic scopes closed, readiness set.
    signal_files["coverage"] = {
        "schema_version": "coverage.v2", "analysis_id": "sem-test", "status": "partial",
        "covered_scopes": ["semantic.functional_blocks"], "degraded_scopes": [],
        "blocked_scopes": [], "unresolved_items": [], "placement_scopes": [],
        "readiness": {"schematic_ready": True, "pcb_ready": False, "schematic_blockers": [],
                      "pcb_blockers": []}}
    signal_files["handoff"] = {"schema_version": "sch_semantic_analysis_handoff.v1"}
    for name, document in signal_files.items():
        (staging / f"{name}.json").write_text(json.dumps(document), encoding="utf-8")
    result = subprocess.run([
        sys.executable, str(ROOT / "skills/sch-semantic-analysis/scripts/pcb_guidance.py"),
        "recover", "--analysis-id", "sem-test", "--staging", str(staging),
        "--recovery-input", str(graph),
        "--source-refs", str(staging / "source_refs.json"),
        "--placement-evidence", str(evidence_path), "--component-roles", str(roles),
        "--schematic", str(schematic), "--signal-intent", str(staging / "signal_intent.json"),
        "--semantic-manifest", str(staging / "semantic_manifest.json"),
        "--signal-declaration", str(staging / "signal_declaration.json"),
    ], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    guidance = json.loads((staging / "pcb_guidance.json").read_text(encoding="utf-8"))
    antenna = next(item for item in guidance["items"] if item["kind"] == "edge_antenna_module")
    assert antenna["antenna_variant"] == "ESP32-S3-WROOM-1"
    # The coverage recover leaves is valid as written: the scope derive-blocks closed survives
    # and readiness is recomputed, matching pcb_guidance's placement scopes.
    coverage = json.loads((staging / "coverage.json").read_text(encoding="utf-8"))
    schema = json.loads((ROOT / "skills/sch-semantic-analysis/references/schemas/"
                         "coverage.v2.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(coverage)
    assert "semantic.functional_blocks" in coverage["covered_scopes"]
    assert coverage["placement_scopes"] == guidance["placement_scopes"]
    assert coverage["readiness"]["schematic_ready"] is True


def test_generic_value_without_exact_mpn_requires_confirmation(tmp_path: Path) -> None:
    root, staging = staging_for(tmp_path, fixture("esp32-s3-wroom-1.json"), exact=False)
    evidence = placement_evidence.collect(staging, root)
    gap = evidence["coverage"]["gaps"][0]
    assert evidence["coverage"]["status"] == "degraded"
    assert gap["severity"] == "needs_confirmation"
    assert gap["confirmation_type"] == "low_confidence_recognition"
    assert "no exact MPN" in gap["reason"]


def test_legacy_project_without_placement_is_explicitly_degraded(tmp_path: Path) -> None:
    extraction = fixture("esp32-s3-wroom-1u.json")
    extraction.pop("pcb_placement_requirements")
    root, staging = staging_for(tmp_path, extraction)
    evidence = placement_evidence.collect(staging, root)
    assert evidence["items"] == []
    assert evidence["coverage"]["status"] == "degraded"
    assert "no current exact-MPN" in evidence["coverage"]["gaps"][0]["reason"]
    # A pinless skeleton without placement is unextracted, not a datasheet without guidance.
    assert evidence["coverage"]["gaps"][0]["reason_code"] == "placement_section_absent"


def test_unavailable_placement_names_which_precondition_failed(tmp_path: Path) -> None:
    extraction = fixture("esp32-s3-wroom-1u.json")
    extraction["pcb_placement_requirements"]["variant_scope"] = "family"
    root, staging = staging_for(tmp_path, extraction)

    evidence = placement_evidence.collect(staging, root)

    # A family-scoped section, a missing extraction and a stale one all used to read as the same
    # sentence, which left the operator to open the extraction JSON to tell them apart.
    gap = evidence["coverage"]["gaps"][0]
    assert gap["diagnosis"]["reason"] == "placement_variant_scope_not_exact_mpn"
    assert gap["diagnosis"]["variant_scope"] == "family"
    assert gap["diagnosis"]["extract_dir"].endswith("datasheets/extracted")
    assert "placement_variant_scope_not_exact_mpn" in gap["reason"]


def test_unbound_provenance_names_the_document_the_project_never_persisted(
    tmp_path: Path,
) -> None:
    root, staging = staging_for(tmp_path, fixture("esp32-s3-wroom-1.json"))
    sources = json.loads((staging / "source_refs.json").read_text())
    dropped = sources["items"].pop()
    (staging / "source_refs.json").write_text(json.dumps(sources), encoding="utf-8")

    evidence = placement_evidence.collect(staging, root)

    gap = next(gap for gap in evidence["coverage"]["gaps"]
               if gap["reason"].startswith("placement provenance does not resolve"))
    unbound = gap["diagnosis"]["unbound_provenance"]
    assert {item["source_hash"] for item in unbound} == {dropped["sha256"]}
    assert {item["cause"] for item in unbound} == {
        "cited source hash is absent from source_refs.json"}
    assert dropped["sha256"] not in gap["diagnosis"]["persisted_source_hashes"]


def test_unbound_provenance_distinguishes_a_revision_mismatch(tmp_path: Path) -> None:
    root, staging = staging_for(tmp_path, fixture("esp32-s3-wroom-1.json"))
    sources = json.loads((staging / "source_refs.json").read_text())
    sources["items"][0]["revision"] = "some-other-revision"
    (staging / "source_refs.json").write_text(json.dumps(sources), encoding="utf-8")

    evidence = placement_evidence.collect(staging, root)

    gap = next(gap for gap in evidence["coverage"]["gaps"]
               if gap["reason"].startswith("placement provenance does not resolve"))
    causes = {item["cause"] for item in gap["diagnosis"]["unbound_provenance"]}
    assert all(cause.startswith("revision mismatch:") for cause in causes)
    assert any("some-other-revision" in cause for cause in causes)
    # The first thing a reader sees is the reason, so the cause belongs there, not only in diagnosis.
    assert all(cause in gap["reason"] for cause in causes)


def _without_revisions(value):
    if isinstance(value, dict):
        if isinstance(value.get("provenance"), dict):
            value["provenance"].update(revision="", revision_unavailable=True)
        for child in value.values():
            _without_revisions(child)
    elif isinstance(value, list):
        for child in value:
            _without_revisions(child)
    return value


def test_must_from_a_source_without_revision_binds_by_hash_with_revision_unavailable(
    tmp_path: Path,
) -> None:
    extraction = _without_revisions(fixture("esp32-s3-wroom-1u.json"))
    root, staging = staging_for(tmp_path, extraction)
    assert {item["revision"] for item in
            json.loads((staging / "source_refs.json").read_text())["items"]} == {""}

    evidence = placement_evidence.collect(staging, root)

    item = evidence["items"][0]
    assert item["must_requirement_present"] is True
    assert item["source_evidence"] and item["status"] == "complete", item["gaps"]
    assert evidence["coverage"]["status"] == "complete"


def test_citing_a_revision_the_source_lacks_points_at_revision_unavailable(tmp_path: Path) -> None:
    root, staging = staging_for(tmp_path, fixture("esp32-s3-wroom-1u.json"))
    sources = json.loads((staging / "source_refs.json").read_text())
    for source in sources["items"]:
        source["revision"] = ""
    (staging / "source_refs.json").write_text(json.dumps(sources), encoding="utf-8")

    evidence = placement_evidence.collect(staging, root)

    assert evidence["coverage"]["status"] == "blocked"
    gap = next(gap for gap in evidence["coverage"]["gaps"]
               if gap["reason"].startswith("placement provenance does not resolve"))
    assert "revision_unavailable: true" in gap["reason"]


def test_extraction_without_placement_guidance_is_info_not_degraded(tmp_path: Path) -> None:
    extraction = fixture("esp32-s3-wroom-1u.json")
    extraction.pop("pcb_placement_requirements")
    extraction["pins"] = [{"number": "1", "name": "GND", "type": "power_in"}]
    root, staging = staging_for(tmp_path, extraction)

    evidence = placement_evidence.collect(staging, root)

    gap = evidence["coverage"]["gaps"][0]
    assert (gap["severity"], gap["reason_code"]) == ("info", "no_placement_guidance_in_source")
    assert evidence["coverage"]["status"] == "complete"
    assert evidence["coverage"]["degraded_refs"] == []


def test_evidence_publishes_extraction_coverage(tmp_path: Path) -> None:
    root, staging = staging_for(tmp_path, fixture("esp32-s3-wroom-1.json"))

    coverage = placement_evidence.collect(staging, root)["items"][0]["extraction_coverage"]

    # The fixture carries placement semantics but no peripherals, and a reader of the bundle
    # should not have to infer that from an empty field.
    assert coverage["available"] is True
    assert "pcb_placement_requirements" in coverage["present_sections"]
    assert "peripherals" in coverage["absent_sections"]


def test_datasheet_must_without_persisted_source_is_blocking(tmp_path: Path) -> None:
    root, staging = staging_for(tmp_path, fixture("esp32-s3-wroom-1u.json"))
    (staging / "source_refs.json").write_text(json.dumps({
        "schema_version": "source_refs.v1", "generation_id": "gen-test", "items": [],
    }), encoding="utf-8")
    evidence = placement_evidence.collect(staging, root)
    assert evidence["coverage"]["status"] == "blocked"
    assert evidence["items"][0]["must_requirement_present"] is True
    assert any("no bound persisted datasheet" in gap["reason"] for gap in evidence["coverage"]["gaps"])


def test_must_variant_or_footprint_mismatch_is_blocking(tmp_path: Path) -> None:
    root, staging = staging_for(tmp_path, fixture("esp32-s3-wroom-1u.json"))
    assignment_path = staging / "footprint_assignment.json"
    assignment = json.loads(assignment_path.read_text())
    assignment["items"][0]["variant_status"] = "ambiguous"
    assignment["items"][0]["footprint_variant_match"] = False
    assignment_path.write_text(json.dumps(assignment), encoding="utf-8")
    evidence = placement_evidence.collect(staging, root)
    assert evidence["coverage"]["status"] == "blocked"
    reasons = {gap["reason"] for gap in evidence["coverage"]["gaps"]}
    assert "exact variant is not established" in reasons
    assert "selected footprint does not match the exact variant" in reasons


def test_cli_help_states_the_input_contract() -> None:
    help_text = subprocess.run(
        [sys.executable, str(SKILL / "scripts/placement_evidence.py"), "--help"],
        check=True, capture_output=True, text=True).stdout

    # The three staging inputs are discovered only by reading the source otherwise.
    for required in ("footprint_assignment.json", "source_refs.json", "project_spec.json"):
        assert required in help_text
    # A caller whose items are silently ignored needs to see the one spelling each key has.
    for key in ("core_device", "exact_mpn", "reference", "selected_footprint", "component_ref",
                "mechanical_intent"):
        assert key in help_text
    assert "placement_analysis_evidence.json" in help_text
