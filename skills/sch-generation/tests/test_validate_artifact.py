from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "scripts" / "bundle.py"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], check=False, capture_output=True, text=True,
    )


def write(path: Path, document: object) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def staging_dir(tmp_path: Path) -> Path:
    staging = tmp_path / ".kicad-auto" / "staging" / "gen-demo"
    staging.mkdir(parents=True)
    return staging


def test_validate_artifact_passes_a_conforming_artifact(tmp_path: Path) -> None:
    staging = staging_dir(tmp_path)
    write(staging / "source_refs.json",
          {"schema_version": "source_refs.v1", "generation_id": "gen-demo", "items": []})

    result = run_cli("validate-artifact", "--staging", str(staging), "--artifact", "source_refs")

    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["validated"] == 1


def test_freshly_initialized_bundle_validates(tmp_path: Path) -> None:
    # 2026-10-20: init wrote an empty topology_spec.json that failed its own schema, so Stage 1
    # could never pass validate-artifact.
    init = run_cli("init", "--project-root", str(tmp_path), "--schematic",
                   str(tmp_path / "board.kicad_sch"), "--generation-id", "gen-demo")
    assert init.returncode == 0, init.stdout + init.stderr

    result = run_cli("validate-artifact", "--staging",
                     str(tmp_path / ".kicad-auto" / "staging" / "gen-demo"))

    assert result.returncode == 0, result.stdout


def test_validate_artifact_names_the_failing_pointer(tmp_path: Path) -> None:
    staging = staging_dir(tmp_path)
    # The 2026-10-08 failure: a footprint_assignment copied from an older project, whose items
    # lacked the receipt fields the current schema requires.
    write(staging / "footprint_assignment.json", {
        "schema_version": "footprint_assignment.v1",
        "generation_id": "gen-old",
        "items": [{"object_ref_id": "object.U1", "footprint": "Package_TO_SOT_SMD:SOT-23-5"}],
    })

    result = run_cli(
        "validate-artifact", "--staging", str(staging), "--artifact", "footprint_assignment",
    )

    assert result.returncode == 2
    report = json.loads(result.stdout)
    errors = report["results"][0]["errors"]
    assert any(error["pointer"] == "/items/0" for error in errors)
    assert any(error["pointer"] == "/generation_id" for error in errors)


def test_validate_artifact_without_kind_checks_every_present_artifact(tmp_path: Path) -> None:
    staging = staging_dir(tmp_path)
    write(staging / "source_refs.json",
          {"schema_version": "source_refs.v1", "generation_id": "gen-demo", "items": []})
    write(staging / "object_refs.json",
          {"schema_version": "wrong.v1", "generation_id": "gen-demo", "items": []})

    result = run_cli("validate-artifact", "--staging", str(staging))

    assert result.returncode == 2
    report = json.loads(result.stdout)
    by_kind = {item["artifact"]: item for item in report["results"]}
    assert set(by_kind) == {"source_refs", "object_refs"}
    assert by_kind["source_refs"]["ok"] is True
    assert by_kind["object_refs"]["errors"][0]["pointer"] == "/schema_version"


def test_validate_artifact_reports_missing_and_accepts_connectivity_contract(
    tmp_path: Path,
) -> None:
    staging = staging_dir(tmp_path)

    missing = run_cli("validate-artifact", "--staging", str(staging), "--artifact", "project_spec")
    assert missing.returncode == 2
    assert json.loads(missing.stdout)["missing"]

    contract = write(tmp_path / "contract.json", {"schema_version": "connectivity_contract.v1"})
    result = run_cli(
        "validate-artifact", "--staging", str(staging), "--artifact", "connectivity_contract",
        "--path", str(contract),
    )
    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["results"][0]["artifact"] == "connectivity_contract"
    assert report["results"][0]["errors"]


def test_validate_artifact_is_in_the_public_contract() -> None:
    result = run_cli("contract")
    assert result.returncode == 0
    command = json.loads(result.stdout)["commands"]["validate-artifact"]
    assert command["mutates"] == []


def test_validate_artifact_applies_the_gate_footprint_content_rules(tmp_path: Path) -> None:
    staging = staging_dir(tmp_path)
    write(staging / "footprint_assignment.json", {
        "schema_version": "footprint_assignment.v1",
        "generation_id": "gen-demo",
        "items": [{
            "object_ref_id": "object.u1", "reference": "U1",
            "selected_footprint": "Package:Part", "candidates": [], "selection_reason": "demo",
            "package_evidence": {}, "contract_result": {"valid": True},
            "resolution_receipt": {
                "contract_valid": True,
                "validation_mode": "trusted_global_binding_fingerprint_v1",
                "binding_id": "binding.demo", "binding_contract_sha256": "digest",
                "symbol_resource_sha256": "sha256:symbol",
                "footprint_resource_sha256": "sha256:footprint",
            },
        }],
    })

    result = run_cli(
        "validate-artifact", "--staging", str(staging), "--artifact", "footprint_assignment",
    )

    assert result.returncode == 2
    messages = [error["message"] for error in json.loads(result.stdout)["results"][0]["errors"]]
    assert any("object.U1" in message for message in messages)
