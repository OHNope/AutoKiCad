from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest


SKILL = Path(__file__).parents[1]
SCRIPT_DIR = SKILL / "scripts"
SEMANTIC_SKILL = SKILL.parent / "sch-semantic-analysis"
SPEC = importlib.util.spec_from_file_location("sch_generation_bundle", SCRIPT_DIR / "bundle.py")
bundle = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(bundle)
import footprint_assignment  # noqa: E402  (bundle.py puts scripts/ on sys.path)
from kicad_auto_mcp.api import SEMANTIC_ARTIFACT_REGISTRY  # noqa: E402

PROJECTION = "sha256:" + "c" * 64
TOPOLOGY = "sha256:" + "a" * 64


@pytest.fixture(autouse=True)
def _same_circuit(monkeypatch) -> None:
    """Placeholder schematics cannot be exported; projection equivalence is tested in the MCP."""
    monkeypatch.setattr(bundle, "semantic_circuit_binding",
                        lambda schematic, path, handoff: (PROJECTION, TOPOLOGY))


def relation() -> dict:
    return {
        "relation_id": "relation.decouple.u1.vdd1.c5",
        "kind": "decoupling_service",
        "provider": {"component_ref": "object.c5", "power_pin": "1", "ground_pin": "2"},
        "consumer": {"component_ref": "object.u1", "power_pins": ["VDD1"]},
        "rail": "+3V3",
        "provenance": "sch_generation",
        "source_refs": ["source.u1.datasheet"],
        "evidence_refs": ["profile.u1.decoupling"],
        "confidence": "high",
        "constraint_profile_id": "decoupling.default.v1",
        "deferred_to_pcb": ["distance", "loop_area", "layer", "ground_via", "return_path"],
    }


def rigid_scope(anchor: str) -> dict:
    return {
        "schema_version": "rigid_block_scope.v2",
        "movable_symbols": [{"object_ref_id": anchor, "uuid": f"uuid-{anchor}",
                              "mcp_ref": {"uuid": f"uuid-{anchor}"}}],
        "owned_power_symbols": [], "owned_wires": [], "owned_labels": [], "owned_junctions": [],
        "owned_no_connects": [], "owned_texts": [], "owned_rectangles": [], "owned_graphics": [],
        "boundary_ports": [], "boundary_nets": [], "shared_rail_wires": [],
        "provenance": {"resolver": "fixture", "schematic_sha256": "sha256:" + "0" * 64},
    }


def anchored_block(*, block_id: str = "block.u1", anchor: str = "object.u1",
                   anchor_kind: str = "mcu", level: str = "top_level",
                   parent: str | None = None, members: list[str] | None = None) -> dict:
    return {
        "block_id": block_id, "kind": "mcu_minimum_system",
        "member_object_refs": members or [anchor], "rigid_scope": rigid_scope(anchor),
        "confidence": "high", "anchor_object_ref": anchor, "anchor_kind": anchor_kind,
        "parent_block_id": parent, "block_level": level, "service_relations": [],
    }


def write_semantic_handoff(root: Path, schematic: Path,
                           placement_hash: str, state: str = "ready",
                           schematic_ready: bool | None = None) -> Path:
    semantic_dir = root / ".kicad-auto/design-data/semantics/sem-test"
    semantic_dir.mkdir(parents=True, exist_ok=True)
    artifacts = []
    # The smallest document of each kind its registered schema accepts.
    shapes = {
        "signal_intent": {"interfaces": []},
        "pcb_guidance": {"recovery_pipeline": "sch_semantic_analysis", "items": [],
                         "placement_scopes": [], "signal_paths": [], "non_series_passives": [],
                         "special_net_classification": []},
        "coverage": {"status": "partial", "covered_scopes": [], "degraded_scopes": [],
                     "blocked_scopes": [], "unresolved_items": [], "placement_scopes": [],
                     "readiness": {"schematic_ready": False, "pcb_ready": False,
                                   "schematic_blockers": [], "pcb_blockers": []}},
    }
    for kind in sorted(bundle.SEMANTIC_ARTIFACT_KINDS):
        artifact = semantic_dir / f"{kind}.json"
        artifact.write_text(json.dumps({
            "schema_version": SEMANTIC_ARTIFACT_REGISTRY[kind], "analysis_id": "sem-test",
            **shapes.get(kind, {"items": []}),
        }), encoding="utf-8")
        artifacts.append({"kind": kind, "path": artifact.name, "sha256": bundle.sha256(artifact)})
    handoff = {
        "schema_version": "sch_semantic_analysis_handoff.v1", "analysis_id": "sem-test",
        "state": state,
        "project": {"schematic_sha256": bundle.sha256(schematic),
                    "schematic_projection_sha256": PROJECTION},
        "coverage": {
            "status": "complete" if state == "ready" else "partial",
            "readiness": {
                "schematic_ready": (
                    state == "ready" if schematic_ready is None else schematic_ready
                ),
                "pcb_ready": state == "ready",
                "schematic_blockers": [],
                "pcb_blockers": [] if state == "ready" else ["pcb.mechanical.board_outline"],
            },
        },
        "input_hashes": {"placement_analysis_evidence": placement_hash},
        "confirmation_state_sha256": "sha256:" + "5" * 64,
        "artifacts": artifacts,
    }
    path = semantic_dir / "handoff.json"
    bundle.write_json_atomic(path, handoff)
    return path


def test_decoupling_relation_passes_semantic_and_json_schema_validation() -> None:
    document = {"schema_version": "semantic_manifest.v1", "generation_id": "gen-1", "items": [relation()]}
    errors = bundle.validate_semantic_manifest(document, {"object.c5", "object.u1"}, {"source.u1.datasheet"})
    assert errors == []
    schema = json.loads((SEMANTIC_SKILL / "references/schemas/semantic_manifest.v1.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(document)


def test_decoupling_relation_rejects_unresolved_nested_object_ref() -> None:
    errors = bundle.validate_semantic_manifest(
        {"items": [relation()]}, {"object.c5"}, {"source.u1.datasheet"}
    )
    assert any("unresolved object ref object.u1" in error for error in errors)


def test_decoupling_relation_rejects_missing_rail_and_incomplete_pcb_handoff() -> None:
    item = relation()
    item["rail"] = ""
    item["deferred_to_pcb"] = ["distance"]
    errors = bundle.validate_semantic_manifest(
        {"items": [item]}, {"object.c5", "object.u1"}, {"source.u1.datasheet"}
    )
    assert any("rail must be a non-empty string" in error for error in errors)
    assert any("all decoupling PCB checks" in error for error in errors)


def test_decoupling_relation_rejects_duplicate_relation_id() -> None:
    errors = bundle.validate_semantic_manifest(
        {"items": [relation(), relation()]}, {"object.c5", "object.u1"}, {"source.u1.datasheet"}
    )
    assert any("duplicate semantic id relation.decouple.u1.vdd1.c5" in error for error in errors)


def test_decoupling_block_relation_reference_must_resolve() -> None:
    block = anchored_block(block_id="block.u1.decoupling", anchor="object.u1", level="subfunction",
                           parent="block.u1", members=["object.c5", "object.u1"])
    block["relation_refs"] = ["relation.missing"]
    errors = bundle.validate_semantic_manifest(
        {"items": [anchored_block(), block, relation()]}, {"object.c5", "object.u1"}, {"source.u1.datasheet"}
    )
    assert any("unresolved semantic relation ref relation.missing" in error for error in errors)


def test_top_level_semantic_block_requires_a_valid_primary_anchor() -> None:
    block = anchored_block(anchor="object.c5", anchor_kind="mcu", members=["object.c5"])
    block.pop("anchor_object_ref")
    errors = bundle.validate_semantic_manifest({"items": [block]}, {"object.c5"}, set())
    assert any("anchor_object_ref" in error for error in errors)


def test_anchor_owned_block_schema_accepts_parent_child_hierarchy() -> None:
    parent = anchored_block(members=["object.u1", "object.r1"])
    child = anchored_block(block_id="block.u1.boot_reset", anchor="object.u1", level="subfunction",
                           parent="block.u1", members=["object.u1", "object.r1"])
    child["service_relations"] = [{
        "kind": "strap_service", "served_object_ref": "object.u1",
        "served_pins": ["EN", "BOOT0"], "provider_object_refs": ["object.r1"],
    }]
    document = {"schema_version": "semantic_manifest.v1", "generation_id": "gen-1",
                "items": [parent, child]}
    assert bundle.validate_semantic_manifest(document, {"object.u1", "object.r1"}, set()) == []
    schema = json.loads((SEMANTIC_SKILL / "references/schemas/semantic_manifest.v1.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(document)


def test_subfunction_must_bind_the_same_anchor_as_its_parent() -> None:
    parent = anchored_block()
    child = anchored_block(block_id="block.u1.boot_reset", anchor="object.u2", level="subfunction",
                           parent="block.u1", members=["object.u2"])
    errors = bundle.validate_semantic_manifest({"items": [parent, child]}, {"object.u1", "object.u2"}, set())
    assert any("subfunction anchor must equal parent anchor" in error for error in errors)


def test_functional_block_requires_uuid_bound_rigid_scope() -> None:
    block = {
        "block_id": "block.usb", "kind": "usb_c_sink_native_usb",
        "member_object_refs": ["object.u1"], "confidence": "high",
        "anchor_object_ref": "object.u1", "anchor_kind": "external_interface_connector",
        "block_level": "top_level", "parent_block_id": None, "service_relations": [],
        "rigid_scope": {
            "schema_version": "rigid_block_scope.v2",
            "movable_symbols": [{"uuid": "u1-uuid", "mcp_ref": {}, "object_ref_id": "object.u1"}],
            "owned_power_symbols": [], "owned_wires": [], "owned_labels": [],
            "owned_junctions": [], "owned_no_connects": [], "owned_texts": [],
            "boundary_ports": [], "boundary_nets": [], "shared_rail_wires": [],
            "provenance": {"resolver": "test", "schematic_sha256": "sha256:" + "0" * 64},
        },
    }
    assert bundle.validate_semantic_manifest({"items": [block]}, {"object.u1"}, set()) == []
    schema = json.loads((SEMANTIC_SKILL / "references/schemas/semantic_manifest.v1.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate({
        "schema_version": "semantic_manifest.v1", "analysis_id": "sem-1", "items": [block],
    })
    block["rigid_scope"]["schema_version"] = "rigid_block_scope.v1"
    assert any("rigid_block_scope.v2 is required" in error for error in bundle.validate_semantic_manifest(
        {"items": [block]}, {"object.u1"}, set()))


def test_add_decoupling_command_writes_atomic_relation(tmp_path: Path) -> None:
    manifest = tmp_path / "semantic_manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": "semantic_manifest.v1", "generation_id": "gen-1", "items": []
    }), encoding="utf-8")
    command = [
        sys.executable, str(SEMANTIC_SKILL / "scripts/semantic_manifest.py"), "add-decoupling",
        "--manifest", str(manifest),
        "--relation-id", "relation.decouple.u1.vdd1.c5",
        "--capacitor-ref", "object.c5",
        "--capacitor-power-pin", "1",
        "--capacitor-ground-pin", "2",
        "--device-ref", "object.u1",
        "--device-power-pin", "VDD1",
        "--rail", "+3V3",
        "--source-ref", "source.u1.datasheet",
        "--evidence-ref", "profile.u1.decoupling",
        "--constraint-profile-id", "decoupling.default.v1",
    ]
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert saved["items"] == [relation()]


def test_bundle_prepare_validates_nested_semantic_reference_closure(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic="main.kicad_sch", generation_id="gen-1"
    ))
    staging = root / ".kicad-auto/staging/gen-1"
    bundle.write_json_atomic(staging / "semantic_manifest.json", {
        "schema_version": "semantic_manifest.v1", "generation_id": "gen-1", "items": [relation()]
    })
    bundle.write_json_atomic(staging / "object_refs.json", {
        "schema_version": "object_refs.v1", "generation_id": "gen-1",
        "items": [{"object_ref_id": "object.c5"}, {"object_ref_id": "object.u1"}],
    })
    bundle.write_json_atomic(staging / "source_refs.json", {
        "schema_version": "source_refs.v1", "generation_id": "gen-1",
        "items": [{"source_id": "source.u1.datasheet"}],
    })
    _, errors = bundle.prepare(staging, "failed")
    assert errors == []


def test_attach_generated_semantic_requires_and_accepts_direct_input_aliases(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    schematic = root / "main.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic=schematic.name, generation_id="gen-aliases",
    ))
    staging = root / ".kicad-auto/staging/gen-aliases"
    placement_hash = bundle.sha256(staging / "placement_analysis_evidence.json")
    handoff_path = write_semantic_handoff(
        root, schematic, placement_hash, state="partial",
        schematic_ready=True,
    )
    handoff = bundle.load(handoff_path)
    handoff["analysis_mode"] = "generated_compile"
    bundle.write_json_atomic(handoff_path, handoff)
    with pytest.raises(ValueError, match="input binding closure failed"):
        bundle.attach_semantic(SimpleNamespace(
            staging=str(staging), handoff=str(handoff_path),
        ))
    for kind in bundle.GENERATED_SEMANTIC_INPUTS:
        digest = placement_hash if kind == "placement_analysis_evidence" else f"sha256:{kind}"
        handoff["input_hashes"][kind] = digest
        handoff["input_hashes"][f"generation.{kind}"] = digest
    bundle.write_json_atomic(handoff_path, handoff)

    assert bundle.attach_semantic(SimpleNamespace(
        staging=str(staging), handoff=str(handoff_path),
    )) == 0
    attached = bundle.load(staging / "handoff_manifest.json")["semantic_analysis"]
    assert attached["placement_analysis_evidence_sha256"] == placement_hash


def test_candidate_ready_requires_electrical_format_and_presentation_checks(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic="main.kicad_sch", generation_id="gen-checks"
    ))
    staging = root / ".kicad-auto/staging/gen-checks"
    manifest_path = staging / "handoff_manifest.json"
    manifest = bundle.load(manifest_path)
    for key in bundle.CHECKS:
        manifest["generation_checks"][key] = True
    manifest["generation_checks"]["presentation_ok"] = False
    bundle.write_json_atomic(manifest_path, manifest)
    _, errors = bundle.prepare(staging, "candidate_ready")
    assert "generation check not passed: presentation_ok" in errors


def test_footprint_assignment_requires_receipt_contract_and_index_evidence(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic="main.kicad_sch", generation_id="gen-footprint"
    ))
    staging = root / ".kicad-auto/staging/gen-footprint"
    bundle.write_json_atomic(staging / "footprint_assignment.json", {
        "schema_version": "footprint_assignment.v1", "generation_id": "gen-footprint",
        "items": [{"object_ref_id": "object.u1", "footprint_lib_id": "Package:Part"}],
    })
    _, errors = bundle.prepare(staging, "failed")
    assert any("footprint_assignment.json: items[0] missing" in error for error in errors)


def test_footprint_assignment_accepts_trusted_binding_fingerprints_without_index(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic="main.kicad_sch", generation_id="gen-trusted"
    ))
    staging = root / ".kicad-auto/staging/gen-trusted"
    bundle.write_json_atomic(staging / "object_refs.json", {
        "schema_version": "object_refs.v1", "generation_id": "gen-trusted",
        "items": [{"object_ref_id": "object.u1", "kind": "symbol", "reference": "U1"}],
    })
    bundle.write_json_atomic(staging / "footprint_assignment.json", {
        "schema_version": "footprint_assignment.v1", "generation_id": "gen-trusted",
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
                "binding_contract_sha256": "sha256:" + "a" * 64,
                "symbol_resource_sha256": "sha256:" + "b" * 64,
                "footprint_resource_sha256": "sha256:" + "c" * 64,
            },
        }],
    })

    _, errors = bundle.prepare(staging, "failed")

    assert not any("footprint_assignment.json: items[0]" in error for error in errors)


def test_footprint_assignment_must_cover_each_board_symbol_exactly_once(tmp_path: Path) -> None:
    object_refs = [
        {"object_ref_id": "object.r1", "kind": "symbol", "reference": "R1"},
        {"object_ref_id": "object.r2", "kind": "symbol", "reference": "R2"},
        {"object_ref_id": "object.pwr", "kind": "symbol", "reference": "#PWR01"},
    ]
    assignments = [
        {"object_ref_id": "object.r1", "selected_footprint": "Resistor_SMD:R_0603_1608Metric"},
        {"object_ref_id": "object.r1", "selected_footprint": "Resistor_SMD:R_0402_1005Metric"},
        {"object_ref_id": "object.pwr", "selected_footprint": "Power:None"},
    ]
    errors = footprint_assignment.validate_footprint_assignment_coverage(object_refs, assignments)
    assert "footprint_assignment.json: board symbol object.r1 has 2 assignments; expected exactly one" in errors
    assert "footprint_assignment.json: missing assignment for board symbol object.r2" in errors
    assert "footprint_assignment.json: assignment targets non-board or unknown symbol object.pwr" in errors


def test_candidate_ready_separates_gui_reload_from_cli_and_library_evidence(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    schematic = root / "main.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic="main.kicad_sch", generation_id="gen-gui"
    ))
    staging = root / ".kicad-auto/staging/gen-gui"
    manifest_path = staging / "handoff_manifest.json"
    manifest = bundle.load(manifest_path)
    manifest["verification_evidence"].update({
        "disk_snapshot_sha256": bundle.sha256(schematic), "cli_erc_clean": True,
        "library_resolution_clean": True, "gui_reload_verified": False,
        "gui_editor_diagnostics_clean": True,
    })
    bundle.write_json_atomic(manifest_path, manifest)
    _, errors = bundle.prepare(staging, "candidate_ready")
    assert "GUI diagnostics cannot be clean without reload evidence for the same snapshot" in errors


def test_fresh_semantic_handoff_must_bind_schematic_projection_and_placement_hash(tmp_path: Path) -> None:
    root = tmp_path / "project"
    semantic_dir = root / ".kicad-auto/design-data/semantics/sem-1"
    semantic_dir.mkdir(parents=True)
    schematic = root / "main.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    semantic_artifacts = []
    for kind in sorted(bundle.SEMANTIC_ARTIFACT_KINDS):
        artifact = semantic_dir / f"{kind}.json"
        artifact.write_text(json.dumps({"schema_version": f"{kind}.v1", "items": []}), encoding="utf-8")
        semantic_artifacts.append({"kind": kind, "path": artifact.name, "sha256": bundle.sha256(artifact)})
    schematic_hash = bundle.sha256(schematic)
    placement_hash = "sha256:" + "2" * 64
    handoff = {
        "schema_version": "sch_semantic_analysis_handoff.v1", "analysis_id": "sem-1",
        "state": "ready",
        "project": {"schematic_sha256": schematic_hash, "schematic_projection_sha256": PROJECTION},
        "coverage": {"status": "complete", "readiness": {"schematic_ready": True}},
        "input_hashes": {"placement_analysis_evidence": placement_hash},
        "confirmation_state_sha256": "sha256:" + "5" * 64,
        "artifacts": semantic_artifacts,
    }
    handoff_path = semantic_dir / "handoff.json"
    bundle.write_json_atomic(handoff_path, handoff)
    manifest = {
        "semantic_analysis": {
            "analysis_id": "sem-1",
            "handoff_path": str(handoff_path.relative_to(root)),
            "handoff_sha256": bundle.sha256(handoff_path),
        },
    }
    assert bundle.validate_semantic_handoff(
        manifest, root, schematic_hash, placement_hash, "candidate_ready"
    ) == []
    errors = bundle.validate_semantic_handoff(
        manifest, root, schematic_hash, "sha256:" + "9" * 64, "candidate_ready"
    )
    assert "does not bind placement analysis evidence" in errors[0]


def test_pcb_only_placement_gap_does_not_block_schematic_candidate_ready(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    schematic = root / "main.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic="main.kicad_sch", generation_id="gen-partial",
    ))
    staging = root / ".kicad-auto/staging/gen-partial"
    # Stage 4's build_topology_write_receipt writes it; init no longer leaves a placeholder.
    bundle.write_json_atomic(staging / "topology_spec.json", {
        "schema_version": "topology_spec.v1", "generation_id": "gen-partial", "items": []})
    placement_hash = bundle.sha256(staging / "placement_analysis_evidence.json")
    semantic_path = write_semantic_handoff(
        root, schematic, placement_hash,
        state="partial", schematic_ready=True,
    )
    manifest_path = staging / "handoff_manifest.json"
    manifest = bundle.load(manifest_path)
    manifest["semantic_analysis"] = {
        "analysis_id": "sem-test", "handoff_path": str(semantic_path.relative_to(root)),
        "handoff_sha256": bundle.sha256(semantic_path),
    }
    receipt = {
        "schema_version": "object_binding_receipt.v1", "analysis_id": "sem-test",
        "semantic_handoff_sha256": bundle.sha256(semantic_path),
        "schematic_sha256": bundle.sha256(schematic),
        "bindings": [], "created_at": "2026-01-01T00:00:00+00:00",
    }
    receipt_path = staging / "final_object_binding_receipt.json"
    bundle.write_json_atomic(receipt_path, receipt)
    manifest["semantic_analysis"].update({
        "object_binding_receipt_path": receipt_path.name,
        "object_binding_receipt_sha256": bundle.sha256(receipt_path),
    })
    bundle.write_json_atomic(manifest_path, manifest)

    _, partial_errors = bundle.prepare(staging, "partial")
    assert partial_errors == []
    _, ready_errors = bundle.prepare(staging, "candidate_ready")
    assert "candidate_ready requires complete placement evidence coverage" not in ready_errors
    assert not any("schematic_ready semantic_analysis handoff" in error for error in ready_errors)


def test_final_binding_receipt_allows_presentation_hash_change_but_rejects_stale_receipt(tmp_path: Path) -> None:
    root = tmp_path / "project"; root.mkdir()
    schematic = root / "main.kicad_sch"; schematic.write_text("topology snapshot", encoding="utf-8")
    bundle.init(SimpleNamespace(project_root=str(root), schematic="main.kicad_sch",
                                generation_id="gen-binding"))
    staging = root / ".kicad-auto/staging/gen-binding"
    placement_hash = bundle.sha256(staging / "placement_analysis_evidence.json")
    handoff_path = write_semantic_handoff(root, schematic, placement_hash)
    semantic_hash = bundle.sha256(handoff_path)
    schematic.write_text("same topology, new presentation", encoding="utf-8")
    receipt_path = staging / "final_object_binding_receipt.json"
    bundle.write_json_atomic(receipt_path, {
        "schema_version": "object_binding_receipt.v1", "analysis_id": "sem-test",
        "semantic_handoff_sha256": semantic_hash, "schematic_sha256": bundle.sha256(schematic),
        "bindings": [], "created_at": "2026-01-01T00:00:00+00:00",
    })
    manifest = bundle.load(staging / "handoff_manifest.json")
    manifest["semantic_analysis"] = {
        "analysis_id": "sem-test", "handoff_path": str(handoff_path.relative_to(root)),
        "handoff_sha256": semantic_hash, "object_binding_receipt_path": receipt_path.name,
        "object_binding_receipt_sha256": bundle.sha256(receipt_path),
    }
    assert bundle.validate_semantic_handoff(manifest, root, bundle.sha256(schematic),
                                            placement_hash, "candidate_ready") == []
    assert bundle.validate_object_binding_receipt(manifest, staging, bundle.sha256(schematic)) == []
    schematic.write_text("newer presentation", encoding="utf-8")
    errors = bundle.validate_object_binding_receipt(manifest, staging, bundle.sha256(schematic))
    assert "final object binding receipt is stale for the schematic snapshot" in errors


def test_finalize_imports_receipts_and_is_the_only_candidate_ready_check_writer(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"; root.mkdir()
    schematic = root / "main.kicad_sch"; schematic.write_text("snapshot", encoding="utf-8")
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic=schematic.name, generation_id="gen-finalize",
    ))
    staging = root / ".kicad-auto/staging/gen-finalize"
    # Stage 4's build_topology_write_receipt writes it; init no longer leaves a placeholder.
    bundle.write_json_atomic(staging / "topology_spec.json", {
        "schema_version": "topology_spec.v1", "generation_id": "gen-finalize", "items": []})
    placement = bundle.load(staging / "placement_analysis_evidence.json")
    placement["coverage"] = {
        "status": "complete", "covered_refs": [], "degraded_refs": [],
        "blocked_refs": [], "gaps": [],
    }
    bundle.write_json_atomic(staging / "placement_analysis_evidence.json", placement)
    semantic = write_semantic_handoff(
        root, schematic, bundle.sha256(staging / "placement_analysis_evidence.json"),
    )
    binding = root / ".kicad-auto/binding.json"
    bundle.write_json_atomic(binding, {
        "schema_version": "object_binding_receipt.v1", "analysis_id": "sem-test",
        "semantic_handoff_sha256": bundle.sha256(semantic),
        "schematic_sha256": bundle.sha256(schematic), "bindings": [],
        "created_at": "2026-01-01T00:00:00+00:00",
    })
    verification = root / ".kicad-auto/verification.json"
    receipt_checks = {key: True for key in bundle.RECEIPT_PROVED_CHECKS}
    bundle.write_json_atomic(verification, {
        "schema_version": "verification_receipt.v1", "status": "passed",
        "schematic_sha256": bundle.sha256(schematic),
        "topology_fingerprint": TOPOLOGY,
        "semantic_handoff_sha256": bundle.sha256(semantic),
        "generation_checks": receipt_checks,
        "verification_evidence": {
            "disk_snapshot_sha256": bundle.sha256(schematic),
            "cli_erc_clean": True, "library_resolution_clean": True,
            "gui_reload_verified": False, "gui_editor_diagnostics_clean": None,
        },
    })
    workflow_path = bundle.generation_workflow_path(schematic)
    bundle.write_json_atomic(workflow_path, {
        "schema_version": "schematic_generation_workflow.v1",
        "generation_id": "gen-finalize",
        "generation_staging": str(staging.resolve()),
        "phase_input": {"artifacts": [{
            "kind": "verification_receipt", "path": str(verification),
            "sha256": bundle.sha256(verification),
        }]},
        "receipts": [{"output_snapshot": {"artifacts": [{
            "kind": "semantic_analysis_handoff", "path": str(semantic),
            "sha256": bundle.sha256(semantic),
        }]}}],
    })

    # The library_contract receipt binds footprint_assignment.json's bytes; finalize keeps them.
    footprints = staging / "footprint_assignment.json"
    bundle.write_json_atomic(footprints, {
        **bundle.load(footprints), "producer": {"api": "build_footprint_assignment"},
    })
    bound_footprints = footprints.read_bytes()

    assert bundle.finalize(SimpleNamespace(staging=str(staging), binding_receipt=str(binding))) == 0
    assert footprints.read_bytes() == bound_footprints
    manifest = bundle.load(staging / "handoff_manifest.json")
    assert all(manifest["generation_checks"].values())
    assert manifest["verification_evidence"]["disk_snapshot_sha256"] == bundle.sha256(schematic)
    assert (staging / "verification_receipt.json").is_file()
    assert bundle.load(staging / "object_refs.json")["schema_version"] == "object_refs.v1"


def test_candidate_ready_rejects_verification_bound_to_another_semantic_handoff(
    tmp_path: Path,
) -> None:
    receipt = {
        "schema_version": "verification_receipt.v1", "status": "passed",
        "schematic_sha256": "sha256:" + "1" * 64,
        "topology_fingerprint": "sha256:" + "2" * 64,
        "semantic_handoff_sha256": "sha256:" + "3" * 64,
        "generation_checks": {key: True for key in bundle.RECEIPT_PROVED_CHECKS},
        "verification_evidence": {"disk_snapshot_sha256": "sha256:" + "1" * 64},
    }
    errors = bundle.validate_verification_receipt(
        receipt, "sha256:" + "1" * 64, "sha256:" + "2" * 64,
        "sha256:" + "4" * 64,
    )
    assert "verification receipt semantic handoff hash mismatch" in errors


def test_generation_source_ref_accepts_project_symlink_to_global_blob(
    tmp_path: Path, monkeypatch,
) -> None:
    root = tmp_path / "project"; root.mkdir()
    schematic = root / "main.kicad_sch"; schematic.write_text("snapshot", encoding="utf-8")
    global_blob = tmp_path / "global-library/blob.pdf"
    global_blob.parent.mkdir()
    global_blob.write_bytes(b"immutable datasheet")
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_blob.parent))
    bundle.init(SimpleNamespace(
        project_root=str(root), schematic=schematic.name,
        generation_id="gen-source-link",
    ))
    staging = root / ".kicad-auto/staging/gen-source-link"
    local = root / ".kicad-auto/sources/blob.pdf"
    local.parent.mkdir(parents=True)
    local.symlink_to(global_blob)
    sources = bundle.load(staging / "source_refs.json")
    sources["items"] = [{
        "source_id": "source.u1.datasheet",
        "local_path": str(local.relative_to(root)),
        "sha256": bundle.sha256(global_blob),
    }]
    bundle.write_json_atomic(staging / "source_refs.json", sources)
    _, errors = bundle.prepare(staging, "blocked")
    assert not any("invalid persisted source path" in error for error in errors)


def test_block_kinds_match_the_semantic_manifest_schema() -> None:
    # bundle.py and semantic_manifest.v1 validate the same artifact; a kind the schema
    # accepts must not be rejected at finalize-and-publish.
    schema = json.loads((SEMANTIC_SKILL / "references" / "schemas"
                         / "semantic_manifest.v1.schema.json").read_text(encoding="utf-8"))
    block = schema["$defs"]["functional_block"]["properties"]
    assert bundle.SEMANTIC_BLOCK_KINDS == set(block["kind"]["enum"])
    assert bundle.PRIMARY_ANCHOR_KINDS == set(block["anchor_kind"]["enum"])
