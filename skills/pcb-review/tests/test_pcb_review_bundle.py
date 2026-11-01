from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import jsonschema
import pytest

SCHEMA_DIR = Path(__file__).parents[3] / "docs" / "contracts" / "pcb-review" / "schemas"


SCRIPT = Path(__file__).parents[1] / "scripts" / "review_bundle.py"
SPEC = importlib.util.spec_from_file_location("pcb_review_bundle", SCRIPT)
bundle = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(bundle)


def make_staging(tmp_path: Path, violations: list[dict] | None = None) -> Path:
    root = tmp_path / "project"
    staging = root / ".kicad-auto" / "pcb-review-staging" / "pcb-review-test"
    staging.mkdir(parents=True)
    board = root / "board.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (generator pcbnew))\n", encoding="utf-8")
    drc = staging / "drc.raw.json"
    graph = staging / "pcb_graph.json"
    bundle.write_json_atomic(drc, {"violations": violations or [], "unconnected_items": []})
    bundle.write_json_atomic(graph, {"schema_version": "pcb_review_graph.v1", "objects": {}, "relations": []})
    bundle.write_json_atomic(staging / "review_config.json", {
        "schema_version": bundle.CONFIG_SCHEMA, "review_id": staging.name,
        "project_root": "../../..", "board_path": "board.kicad_pcb", "project_path": "",
        "board_sha256": bundle.sha256(board),
        "design_rules_sha256": bundle.design_rules_fingerprint(board),
    })
    bundle.write_json_atomic(staging / bundle.REGISTRY_FILE, {
        "schema_version": bundle.REGISTRY_SCHEMA, "registry_version": "v1",
        "required_checks": [item for item in bundle.CORE_REQUIRED_CHECKS
                            if item["check_id"] in {"pcb.file.parseable", "pcb.drc.clean"}],
    })
    bundle.write_json_atomic(staging / "review_inputs.json", {
        "schema_version": bundle.INPUT_SCHEMA,
        "drc_report_path": str(drc.relative_to(root)),
        "pcb_graph_path": str(graph.relative_to(root)),
        "required_checks": ["pcb.file.parseable", "pcb.drc.clean"],
        "check_results": [
            {"check_id": "pcb.file.parseable", "status": "pass", "provider": "pcb_graph.extract",
             "provider_mode": "qualified", "evidence_level": "A",
             "coverage_claims": ["pcb.file.parseable"],
             "evidence_refs": ["pcb_graph.json"], "artifact_hash": bundle.sha256(graph)},
            {"check_id": "pcb.drc.clean", "status": "pass" if not violations else "fail",
             "provider": "kicad_cli.pcb_drc", "provider_mode": "qualified", "evidence_level": "A",
             "coverage_claims": ["pcb.drc.clean"],
             "evidence_refs": ["drc.raw.json"], "artifact_hash": bundle.sha256(drc)},
        ],
        "review_items": [], "repair_intents": [], "provider_results": [],
        "open_confirmations": [], "unsupported_features": [], "residual_risks": [],
    })
    return staging


def test_clean_board_passes(tmp_path: Path) -> None:
    report, errors = bundle.compile_report(make_staging(tmp_path))
    assert errors == []
    assert report["gate_result"]["status"] == "pass"
    assert report["gate_result"]["release_allowed"] is True
    assert report["gate_result"]["required_check_coverage"] == 1.0


def test_drc_violation_blocks_release_but_allows_iteration(tmp_path: Path) -> None:
    violation = {"type": "clearance", "severity": "error", "description": "clearance violation"}
    report, errors = bundle.compile_report(make_staging(tmp_path, [violation]))
    assert errors == []
    assert report["gate_result"]["status"] == "fail"
    assert report["gate_result"]["release_allowed"] is False
    assert report["gate_result"]["generation_iteration_allowed"] is True
    assert report["drc"]["summary"]["total"] == 1
    assert report["review_items"][0]["blocking_level"] == "blocks_release"


def test_board_hash_change_is_stale(tmp_path: Path) -> None:
    staging = make_staging(tmp_path)
    root = (staging / "../../..").resolve()
    (root / "board.kicad_pcb").write_text("changed\n", encoding="utf-8")
    report, errors = bundle.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "stale"
    assert report["gate_result"]["generation_iteration_allowed"] is False


def test_shadow_result_does_not_cover_required_check(tmp_path: Path) -> None:
    staging = make_staging(tmp_path)
    inputs = bundle.load(staging / "review_inputs.json")
    inputs["check_results"][1]["provider_mode"] = "shadow"
    bundle.write_json_atomic(staging / "review_inputs.json", inputs)
    report, errors = bundle.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "fail"
    assert report["gate_result"]["required_check_coverage"] == 0.5


@pytest.mark.parametrize("tamper", ["hash", "no_evidence"])
def test_tampered_evidence_hash_cannot_cover(tmp_path: Path, tamper: str) -> None:
    """A qualified claim only counts when the staged artifact it names has the hash it claims."""
    staging = make_staging(tmp_path)
    inputs = bundle.load(staging / "review_inputs.json")
    if tamper == "hash":
        inputs["check_results"][1]["artifact_hash"] = "sha256:" + "0" * 64
    else:
        inputs["check_results"][1]["evidence_refs"] = []
        inputs["check_results"][1]["artifact_hash"] = ""
    bundle.write_json_atomic(staging / "review_inputs.json", inputs)
    report, errors = bundle.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["required_check_coverage"] == 0.5
    if tamper == "hash":
        drc_result = next(item for item in report["check_results"]
                          if item["check_id"] == "pcb.drc.clean")
        assert "artifact_hash does not match" in drc_result["evidence_verification"]
    else:
        assert report["gate_result"]["status"] == "fail"


def test_registry_owns_the_required_check_list(tmp_path: Path) -> None:
    staging = make_staging(tmp_path)
    report, errors = bundle.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["registry_hash"].startswith("sha256:")

    inputs = bundle.load(staging / "review_inputs.json")
    inputs["required_checks"] = ["pcb.file.parseable", "pcb.invented.check"]
    bundle.write_json_atomic(staging / "review_inputs.json", inputs)
    _, errors = bundle.compile_report(staging)
    assert any("registry does not own" in error for error in errors)

    (staging / bundle.REGISTRY_FILE).unlink()
    _, errors = bundle.compile_report(staging)
    assert any(bundle.REGISTRY_FILE in error for error in errors)


def test_compiled_report_validates_against_the_published_contract(tmp_path: Path) -> None:
    """The contract PCB generation publication reads; a rename here breaks the release gate."""
    schema = json.loads((SCHEMA_DIR / "pcb_review.v1.schema.json").read_text(encoding="utf-8"))
    staging = make_staging(tmp_path)
    report, errors = bundle.compile_report(staging)
    assert errors == []
    jsonschema.Draft202012Validator(schema).validate(report)
    registry_schema = json.loads(
        (SCHEMA_DIR / "pcb_review_check_registry.v1.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(registry_schema).validate(
        bundle.load(staging / bundle.REGISTRY_FILE))
    assert "release_allowed" in schema["properties"]["gate_result"]["required"]
    assert "board" in schema["properties"]["gate_result"]["properties"]["input_hashes"]["required"]


def test_release_gate_and_mcp_gates_classify_one_drc_report_alike() -> None:
    """pcb-review and the MCP publish gate once disagreed on exclusions and zone-fragment opens."""
    from kicad_auto_mcp.api import drc_severity_summary

    zone = {"description": "Zone [GND] on F.Cu", "uuid": "11111111-1111-4111-8111-111111111111"}
    report = {
        "violations": [
            {"type": "silk_overlap", "severity": "warning", "description": "silk"},
            {"type": "clearance", "severity": "exclusion", "description": "excluded clearance"},
            # Inside one input footprint: reported as a library defect, never a board error.
            {"type": "malformed_courtyard", "severity": "error",
             "items": [{"description": "Footprint U8", "uuid": "u8"}]},
            {"type": "hole_clearance", "severity": "error",
             "items": [{"description": "Pad A1 [GND] of J6 on F.Cu", "uuid": "j6-a1"},
                       {"description": "NPTH pad of J6", "uuid": "j6-npth"}]},
            # Two footprints, a footprint against board copper, or an object the index cannot
            # place: the board's own defects.
            {"type": "courtyards_overlap", "severity": "error",
             "items": [{"description": "Footprint U1", "uuid": "u1"},
                       {"description": "Footprint U2", "uuid": "u2"}]},
            {"type": "clearance", "severity": "error",
             "items": [{"description": "Pad 1 [SIG] of J6 on F.Cu", "uuid": "j6-1"},
                       {"description": "Track [GND] on F.Cu, length 1.0000 mm", "uuid": "t"}]},
        ],
        "unconnected_items": [
            {"description": "Missing connection", "items": [zone, zone]},
            {"description": "Missing connection", "items": [
                {"description": "Pad 1 [SIG] of R1 on F.Cu", "uuid": "a"},
                {"description": "Pad 2 [SIG] of R2 on F.Cu", "uuid": "b"}]},
        ],
    }
    owners = {"u8": {"reference": "U8", "pad": None}, "u1": {"reference": "U1", "pad": None},
              "u2": {"reference": "U2", "pad": None}, "j6-a1": {"reference": "J6", "pad": "A1"},
              "j6-npth": {"reference": "J6", "pad": ""}, "j6-1": {"reference": "J6", "pad": "1"}}

    errors, intrinsic, warnings = bundle.split_drc_violations(report, owners)
    summary = drc_severity_summary({"report": report, "footprint_owners": owners})

    assert [item["type"] for _, item in warnings] == ["silk_overlap"]
    assert [item["type"] for _, item in intrinsic] == ["malformed_courtyard", "hole_clearance"]
    assert summary["footprint_intrinsic_count"] == 2
    # The zone cited against itself is a split pour: an open on both sides of the boundary.
    assert len(errors) == summary["error_count"] + summary["unconnected_count"] == 5
    items = {item["review_id"]: item for item in bundle.normalize_drc_items(report, owners, "drc.json")}
    assert items["pcb.drc.footprint_intrinsic.U8.malformed_courtyard"]["blocking_level"] \
        == "non_blocking"
    assert bundle.drc_block(report, owners, "drc.json", "project")["footprint_intrinsic_count"] == 2
    assert summary["zone_fragment_unconnected_count"] == 1
    assert summary["blocking"] is True


def test_design_rules_fingerprint_matches_the_mcp_publication_gate(tmp_path: Path) -> None:
    """Publication compares input_hashes.design_rules with the MCP fingerprint of the candidate."""
    from kicad_auto_mcp.api import design_rules_fingerprint

    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (generator pcbnew))\n", encoding="utf-8")
    project, dru = board.with_suffix(".kicad_pro"), board.with_suffix(".kicad_dru")
    seen = set()
    for step in ("bare", "project", "dru", "meta", "unreadable"):
        if step == "project":
            project.write_text(json.dumps({
                "meta": {"filename": "board.kicad_pro", "version": 3},
                "board": {"design_settings": {"rules": {"min_clearance": 0.2}}},
                "net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}}),
                encoding="utf-8")
        elif step == "dru":
            dru.write_text('(version 1)\n(rule "x" (constraint clearance (min 0.1mm)))\n',
                           encoding="utf-8")
        elif step == "meta":
            document = json.loads(project.read_text(encoding="utf-8"))
            document["meta"]["version"] = 4
            project.write_text(json.dumps(document, indent=2), encoding="utf-8")
        elif step == "unreadable":
            project.write_text("{not json", encoding="utf-8")
        fingerprint = bundle.design_rules_fingerprint(board)
        assert fingerprint == design_rules_fingerprint(board), step
        seen.add(fingerprint)
    assert len(seen) == 4  # the meta-only rewrite kept the fingerprint
