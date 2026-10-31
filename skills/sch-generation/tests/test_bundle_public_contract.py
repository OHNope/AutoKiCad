from __future__ import annotations

import pytest
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import jsonschema

from importlib.util import module_from_spec, spec_from_file_location


CONTRACT_SPEC = spec_from_file_location(
    "bundle_contract", Path(__file__).parents[1] / "scripts" / "bundle_contract.py"
)
bundle_contract = module_from_spec(CONTRACT_SPEC)
assert CONTRACT_SPEC.loader is not None
CONTRACT_SPEC.loader.exec_module(bundle_contract)


SCRIPT = Path(__file__).parents[1] / "scripts" / "bundle.py"
MCP_SRC = Path(__file__).parents[3] / "kicad-auto-mcp" / "src"
if str(MCP_SRC) not in sys.path:
    sys.path.insert(0, str(MCP_SRC))
from kicad_auto_mcp.api import (  # noqa: E402
    sha256_ref, PROJECTION_FILE, component_binding_key, kicad_available, projection_bytes,
    schematic_projection,
)

needs_kicad = pytest.mark.skipif(not kicad_available(), reason="needs KiCad")
FIXTURE_SCHEMATIC = MCP_SRC.parent / "tests" / "fixtures" / "native_kicad10.kicad_sch"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
    )


def test_schema_exposes_footprint_required_fields_and_receipt_modes() -> None:
    result = run_cli("schema", "--artifact", "footprint_assignment")

    assert result.returncode == 0
    schema = json.loads(result.stdout)
    item_schema = schema["properties"]["items"]["items"]
    assert {
        "object_ref_id",
        "selected_footprint",
        "candidates",
        "selection_reason",
        "package_evidence",
        "contract_result",
        "resolution_receipt",
    } <= set(item_schema["required"])
    valid = {
        "schema_version": "footprint_assignment.v1",
        "generation_id": "gen-test",
        "items": [{
            "object_ref_id": "object.u1",
            "selected_footprint": "Package:Part",
            "candidates": [],
            "selection_reason": "trusted exact-MPN binding",
            "package_evidence": {},
            "contract_result": {"valid": True},
            "resolution_receipt": {
                "contract_valid": True,
                "validation_mode": "trusted_global_binding_fingerprint_v1",
                "binding_id": "binding.demo",
                "binding_contract_sha256": "digest",
                "symbol_resource_sha256": "sha256:symbol",
                "footprint_resource_sha256": "sha256:footprint",
            },
        }],
    }
    jsonschema.Draft202012Validator(schema).validate(valid)

    report = run_cli("schema", "--artifact", "generation_report")
    assert report.returncode == 0
    report_schema = json.loads(report.stdout)
    assert report_schema["$id"] == "sch_generation_report.v1"
    assert {"sources", "evidence", "design_decisions", "unresolved"} <= set(
        report_schema["required"])


def test_contract_explains_attach_finalize_publish_and_failure_status() -> None:
    result = run_cli("contract")

    assert result.returncode == 0
    contract = json.loads(result.stdout)
    assert contract["commands"]["attach-semantic"]["copies"] == []
    assert contract["commands"]["attach-semantic"]["generated_compile_required_input_hashes"] == [
        "project_spec", "parameter_results", "connectivity_contract", "source_refs",
        "footprint_assignment", "placement_analysis_evidence",
    ]
    assert contract["commands"]["attach-semantic"]["explain"]["mutates"] == []
    assert "authoritative_path" in contract["commands"]["explain"]["gap_fields"]
    assert "staging_copy_path" in contract["commands"]["explain"]["gap_fields"]
    assert "classification" in contract["commands"]["explain"]["gap_fields"]
    assert contract["commands"]["finalize"]["required_inputs"] == ["staging"]
    assert contract["commands"]["finalize-and-publish"]["state"] == "candidate_ready"
    assert contract["commands"]["init"]["generation_id_rule"] == "gen-<id>"
    assert "2" in contract["exit_status"]
    assert "generation_report" in contract["artifacts"]
    assert "report" in contract["commands"]

    help_text = run_cli("finalize-and-publish", "--help")
    assert help_text.returncode == 0
    for option in (
        "--semantic-handoff", "--binding-receipt", "--verification-receipt", "--phase-token",
    ):
        assert option in help_text.stdout


def test_init_rejects_noncanonical_generation_id(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    schematic = root / "main.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")

    result = run_cli(
        "init", "--project-root", str(root), "--schematic", schematic.name,
        "--generation-id", "plain-id",
    )

    assert result.returncode == 2
    assert "gen-<id>" in result.stderr
    assert not (root / ".kicad-auto/staging/plain-id").exists()


def test_explain_is_read_only_and_returns_structured_candidate_gaps(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    schematic = root / "main.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    initialized = run_cli(
        "init",
        "--project-root", str(root),
        "--schematic", schematic.name,
        "--generation-id", "gen-explain",
    )
    assert initialized.returncode == 0
    staging = root / ".kicad-auto" / "staging" / "gen-explain"
    snapshot = staging / "schematic_snapshot.kicad_sch"
    manifest_before = (staging / "handoff_manifest.json").read_bytes()

    result = run_cli(
        "explain",
        "--staging", str(staging),
        "--state", "candidate_ready",
    )

    assert result.returncode == 2
    explanation = json.loads(result.stdout)
    assert explanation["ok"] is False
    assert explanation["gaps"]
    assert any(gap["code"] == "semantic_closure" for gap in explanation["gaps"])
    receipt_kinds = {item["kind"] for item in explanation["source_receipts"]}
    assert {"semantic_handoff", "object_binding_receipt", "verification_receipt"} <= receipt_kinds
    assert not snapshot.exists()
    assert (staging / "handoff_manifest.json").read_bytes() == manifest_before


def attach_fixture(tmp_path: Path, generation_id: str) -> tuple[Path, Path]:
    """A generation staging plus a generated_compile handoff for the fixture schematic."""
    root = tmp_path / "project"
    root.mkdir()
    schematic = root / "main.kicad_sch"
    schematic.write_bytes(FIXTURE_SCHEMATIC.read_bytes())
    initialized = run_cli(
        "init", "--project-root", str(root), "--schematic", schematic.name,
        "--generation-id", generation_id,
    )
    assert initialized.returncode == 0
    staging = root / ".kicad-auto/staging" / generation_id
    handoff = root / ".kicad-auto/semantic-handoff.json"
    projection = projection_bytes(schematic_projection(schematic))
    (handoff.parent / PROJECTION_FILE).write_bytes(projection)
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "analysis_id": f"sem-{generation_id}",
        "analysis_mode": "generated_compile",
        "state": "partial",
        "project": {
            "schematic_sha256": "sha256:schematic",
            "schematic_projection_sha256": sha256_ref(projection),
        },
        "input_hashes": {
            key: f"sha256:{key}" for key in (
                "project_spec", "parameter_results", "connectivity_contract", "source_refs",
                "footprint_assignment", "placement_analysis_evidence",
            )
        },
    }), encoding="utf-8")
    return staging, handoff


def trusted_assignment(**overrides: object) -> dict:
    return {
        "object_ref_id": "object.u1",
        "selected_footprint": "Package:Part",
        "candidates": [],
        "selection_reason": "trusted exact-MPN binding",
        "package_evidence": {},
        "contract_result": {"valid": True},
        "resolution_receipt": {
            "contract_valid": True,
            "validation_mode": "trusted_global_binding_fingerprint_v1",
            "binding_id": "binding.demo",
            "binding_contract_sha256": "sha256:" + "a" * 64,
            "symbol_resource_sha256": "sha256:" + "b" * 64,
            "footprint_resource_sha256": "sha256:" + "c" * 64,
        },
        **overrides,
    }


def write_artifact(staging: Path, kind: str, items: list[dict]) -> None:
    (staging / f"{kind}.json").write_text(json.dumps({
        "schema_version": f"{kind}.v1", "generation_id": staging.name, "items": items,
    }), encoding="utf-8")


@needs_kicad
def test_attach_semantic_explain_checks_closure_without_mutating_staging(tmp_path: Path) -> None:
    staging, handoff = attach_fixture(tmp_path, "gen-attach-explain")
    manifest_path = staging / "handoff_manifest.json"
    manifest_before = manifest_path.read_bytes()

    result = run_cli(
        "attach-semantic", "--staging", str(staging), "--handoff", str(handoff), "--explain",
    )

    assert result.returncode == 0
    explanation = json.loads(result.stdout)
    assert explanation["ok"] is True
    assert explanation["mutates"] is False
    assert manifest_path.read_bytes() == manifest_before


@needs_kicad
def test_attach_semantic_refuses_malformed_footprint_assignment(tmp_path: Path) -> None:
    staging, handoff = attach_fixture(tmp_path, "gen-attach-footprint")
    manifest_path = staging / "handoff_manifest.json"
    manifest_before = manifest_path.read_bytes()
    write_artifact(staging, "object_refs", [
        {"object_ref_id": "object.u1", "kind": "symbol", "reference": "U1"},
    ])
    write_artifact(staging, "footprint_assignment", [
        {"object_ref_id": "object.u1", "selected_footprint": "Package:Part"},
    ])

    explained = run_cli(
        "attach-semantic", "--staging", str(staging), "--handoff", str(handoff), "--explain",
    )
    attached = run_cli("attach-semantic", "--staging", str(staging), "--handoff", str(handoff))

    assert explained.returncode == 2
    errors = json.loads(explained.stdout)["errors"]
    assert errors and all(error.startswith("footprint_assignment.json:") for error in errors)
    assert attached.returncode == 2
    assert "footprint_assignment.json: items[0] missing" in attached.stderr
    assert manifest_path.read_bytes() == manifest_before

    write_artifact(staging, "footprint_assignment", [trusted_assignment()])
    assert run_cli(
        "attach-semantic", "--staging", str(staging), "--handoff", str(handoff), "--explain",
    ).returncode == 0


@needs_kicad
def test_assign_footprint_writes_a_valid_item_from_resolver_evidence(
    tmp_path: Path, monkeypatch,
) -> None:
    footprint_spec = spec_from_file_location(
        "footprint_assignment", Path(__file__).parents[1] / "scripts" / "footprint_assignment.py"
    )
    footprint_assignment = module_from_spec(footprint_spec)
    assert footprint_spec.loader is not None
    footprint_spec.loader.exec_module(footprint_assignment)
    staging, _ = attach_fixture(tmp_path, "gen-assign")
    write_artifact(staging, "object_refs", [
        {"object_ref_id": "object.U1", "kind": "symbol", "reference": "U1",
         "exact_mpn": "PART-1", "symbol_lib_id": "Lib:Part"},
        {"object_ref_id": "object.R1", "kind": "symbol", "reference": "R1"},
    ])
    binding_key = component_binding_key("PART-1", "Lib:Part", "Package:Part")
    receipt = {
        "resolution_id": "res-1", "symbol_lib_id": "Lib:Part", "footprint_lib_id": "Package:Part",
        "exact_mpn": "PART-1", "binding_key": binding_key, "contract_valid": True,
        "library_index_hash": "sha256:" + "d" * 64,
    }
    evidence = {
        "resolution_id": "res-1", "symbol_lib_id": "Lib:Part", "footprint_lib_id": "Package:Part",
        "exact_mpn": "PART-1", "binding_key": binding_key, "component_binding": None,
        "library_index_hash": receipt["library_index_hash"],
        "candidates": [{"footprint_lib_id": "Package:Part", "contract_valid": True}],
        "package_evidence": {"lib_id": "Package:Part", "pad_count": 8},
        "contract_result": {"valid": True, "issues": []},
        "resolution_receipt": receipt,
    }
    seen: list[tuple[str, Path]] = []
    monkeypatch.setattr(footprint_assignment, "footprint_assignment_evidence",
                        lambda resolution_id, root: seen.append((resolution_id, root)) or evidence)

    assignment_path = staging / "footprint_assignment.json"
    before = assignment_path.read_bytes() if assignment_path.exists() else None
    lower_case = footprint_assignment.assign_footprint(SimpleNamespace(
        staging=str(staging), object_ref="object.u1", resolution_id="res-1",
        selection_reason="datasheet SOIC-8 land pattern", reference="U1", core_device=True,
    ))
    assert lower_case == 2
    assert (assignment_path.read_bytes() if assignment_path.exists() else None) == before

    code = footprint_assignment.assign_footprint(SimpleNamespace(
        staging=str(staging), object_ref="object.U1", resolution_id="res-1",
        selection_reason="datasheet SOIC-8 land pattern", reference=None, core_device=True,
    ))

    assert code == 0
    assert seen == [("res-1", (tmp_path / "project").resolve())]
    assert footprint_assignment.validate_footprint_assignment_artifact(
        staging, require_complete=False) == []
    item = json.loads((staging / "footprint_assignment.json").read_text())["items"][0]
    assert (item["reference"], item["binding_status"], item["core_device"]) == ("U1", "unique", True)
    validated = subprocess.run(
        [sys.executable, str(SCRIPT.parent / "schema_validate.py"),
         str(staging / "footprint_assignment.json"), "footprint_assignment.v1.schema.json"],
        check=False, capture_output=True, text=True,
    )
    assert validated.returncode == 0, validated.stderr


def test_explain_reports_invalid_staging_as_structured_json(tmp_path: Path) -> None:
    result = run_cli(
        "explain",
        "--staging", str(tmp_path / "missing"),
        "--state", "candidate_ready",
    )

    assert result.returncode == 2
    explanation = json.loads(result.stdout)
    assert explanation["ok"] is False
    assert explanation["gaps"]
    assert explanation["gaps"][0]["message"]


def test_explain_identifies_stale_semantic_compatibility_copy(tmp_path: Path) -> None:
    root = tmp_path / "project"
    staging = root / ".kicad-auto/staging/gen-origin"
    semantic_dir = root / ".kicad-auto/design-data/semantics/sem-origin"
    staging.mkdir(parents=True)
    semantic_dir.mkdir(parents=True)
    authoritative = semantic_dir / "semantic_manifest.json"
    authoritative.write_text(json.dumps({"items": [{"id": "authoritative"}]}), encoding="utf-8")
    (staging / "semantic_manifest.json").write_text(
        json.dumps({"items": [{"id": "stale"}]}), encoding="utf-8"
    )
    handoff = semantic_dir / "handoff.json"
    handoff.write_text(json.dumps({
        "artifacts": [{"kind": "semantic_manifest", "path": authoritative.name,
                       "sha256": bundle_contract._sha256(authoritative)}],
    }), encoding="utf-8")
    manifest = {
        "generation_id": "gen-origin",
        "project": {"project_root": "../../..", "schematic_path": "main.kicad_sch"},
        "semantic_analysis": {
            "handoff_path": ".kicad-auto/design-data/semantics/sem-origin/handoff.json",
            "handoff_sha256": bundle_contract._sha256(handoff),
        },
    }
    explanation = bundle_contract.build_explanation(
        staging, "candidate_ready", manifest,
        ["semantic_manifest.json: items[3]: anchor_object_ref must be a block member"],
    )
    gap = explanation["gaps"][0]
    assert gap["classification"] == "staging_copy_stale"
    assert gap["authoritative_path"] == str(authoritative.resolve())
    assert gap["staging_copy_path"] == str((staging / "semantic_manifest.json").resolve())
    assert "finalize" in gap["suggested_action"]


def test_explain_points_to_authoritative_artifact_when_copy_is_current(tmp_path: Path) -> None:
    root = tmp_path / "project"
    staging = root / ".kicad-auto/staging/gen-origin"
    semantic_dir = root / ".kicad-auto/design-data/semantics/sem-origin"
    staging.mkdir(parents=True)
    semantic_dir.mkdir(parents=True)
    authoritative = semantic_dir / "semantic_manifest.json"
    payload = json.dumps({"items": [{"id": "authoritative"}]})
    authoritative.write_text(payload, encoding="utf-8")
    staging_copy = staging / "semantic_manifest.json"
    staging_copy.write_text(payload, encoding="utf-8")
    handoff = semantic_dir / "handoff.json"
    handoff.write_text(json.dumps({
        "artifacts": [{"kind": "semantic_manifest", "path": authoritative.name,
                       "sha256": bundle_contract._sha256(authoritative)}],
    }), encoding="utf-8")
    manifest = {
        "generation_id": "gen-origin",
        "project": {"project_root": "../../..", "schematic_path": "main.kicad_sch"},
        "semantic_analysis": {
            "handoff_path": ".kicad-auto/design-data/semantics/sem-origin/handoff.json",
            "handoff_sha256": bundle_contract._sha256(handoff),
        },
    }
    explanation = bundle_contract.build_explanation(
        staging, "candidate_ready", manifest,
        ["semantic_manifest.json: items[3]: anchor_object_ref must be a block member"],
    )
    gap = explanation["gaps"][0]
    assert gap["classification"] == "authoritative_artifact_defect"
    assert str(authoritative) in gap["suggested_action"]
