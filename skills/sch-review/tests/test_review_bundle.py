import importlib.util
import json
from types import SimpleNamespace
from pathlib import Path

import pytest

MODULE = Path(__file__).parents[1] / "scripts" / "review_bundle.py"
SPEC = importlib.util.spec_from_file_location("review_bundle", MODULE)
rb = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(rb)


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def fixture(tmp_path):
    root = tmp_path; sch = root / "main.kicad_sch"; sch.write_text("(kicad_sch)", encoding="utf-8")
    dump(root / "main.kicad_pro", {"erc": {"erc_severities": {}}})
    handoff = root / ".kicad-auto/generations/gen-1/handoff_manifest.json"
    dump(handoff, {"generation_id": "gen-1", "project": {"schematic_sha256": rb.sha256(sch)}})
    staging = root / ".kicad-auto/review-staging/review-1"; staging.mkdir(parents=True)
    dump(staging / "review_config.json", {"schema_version": "sch_review_config.v1", "review_id": "review-1",
         "generation_id": "gen-1", "project_root": "../../..", "project_path": "", "schematic_path": "main.kicad_sch",
         "handoff_path": ".kicad-auto/generations/gen-1/handoff_manifest.json", "sheet_scope": "single_sheet"})
    erc = root / "build/erc.json"; dump(erc, {"sheets": [{"violations": []}]})
    dump(staging / rb.REGISTRY_FILE, {"schema_version": rb.REGISTRY_SCHEMA,
                                      "registry_version": "test-v1",
                                      "required_checks": [{"check_id": "erc.clean",
                                                           "evidence_level": "A"}]})
    evidence = staging / "erc_evidence.json"; dump(evidence, {"provider": "test"})
    inputs = {"schema_version": rb.INPUT_SCHEMA, "erc_report_path": "build/erc.json", "netlist_path": None,
              "required_checks": ["erc.clean"],
              "check_results": [{"check_id": "erc.clean", "status": "pass", "provider_mode": "qualified",
                                 "coverage_claims": ["erc.clean"],
                                 "evidence_refs": ["erc_evidence.json"],
                                 "artifact_hash": rb.sha256(evidence)}],
              "review_items": [], "open_confirmations": [], "unsupported_features": []}
    dump(staging / "review_inputs.json", inputs); return sch, erc, staging


def use_required_check(staging, check_id, status, *, mode="qualified"):
    """Point the registry and the evidence-bound check result at one check."""
    dump(staging / rb.REGISTRY_FILE, {"schema_version": rb.REGISTRY_SCHEMA,
                                      "registry_version": "test-v1",
                                      "required_checks": [{"check_id": check_id,
                                                           "evidence_level": "A"}]})
    evidence = staging / "erc_evidence.json"
    return {"check_id": check_id, "status": status, "provider_mode": mode,
            "coverage_claims": [check_id] if mode == "qualified" else [],
            "evidence_refs": ["erc_evidence.json"], "artifact_hash": rb.sha256(evidence)}


def test_init_refuses_stale_handoff_before_creating_staging(tmp_path):
    sch, _, _ = fixture(tmp_path)
    sch.write_text("changed")
    with pytest.raises(ValueError, match="hash no longer matches"):
        rb.init(SimpleNamespace(project_root=str(tmp_path), schematic=sch.name,
                                handoff=".kicad-auto/generations/gen-1/handoff_manifest.json",
                                review_id="stale"))
    assert not (tmp_path / ".kicad-auto/review-staging/stale").exists()


def test_clean_qualified_review_passes(tmp_path):
    _, _, staging = fixture(tmp_path); report, errors = rb.compile_report(staging)
    assert errors == []; assert report["gate_result"]["status"] == "pass"
    assert report["gate_result"]["sch2pcb_allowed"] is True


def test_erc_violation_fails_and_is_normalized(tmp_path):
    _, erc, staging = fixture(tmp_path)
    dump(erc, {"sheets": [{"violations": [{"type": "pin_not_connected", "description": "Pin is not connected", "severity": "error"}]}]})
    report, errors = rb.compile_report(staging)
    assert errors == []; assert report["gate_result"]["status"] == "fail"
    assert report["erc"]["summary"]["total"] == 1
    assert report["review_items"][0]["blocking_level"] == "blocks_sch2pcb"


def test_hash_mismatch_is_stale(tmp_path):
    sch, _, staging = fixture(tmp_path); sch.write_text("changed", encoding="utf-8")
    report, errors = rb.compile_report(staging)
    assert errors == []; assert report["gate_result"]["status"] == "stale"


def test_duplicate_stale_handoff_findings_are_collapsed_with_count():
    items = [
        {"review_id": "agent-a", "rule_id": "handoff.stale", "category": "freshness",
         "message": "handoff hash is stale at /tmp/a.json"},
        {"review_id": "agent-b", "rule_id": "snapshot.mismatch", "category": "freshness",
         "message": "handoff hash is stale at /tmp/b.json"},
        {"review_id": "agent-c", "rule_id": "different.semantic", "category": "protocol",
         "message": "protocol role is missing"},
    ]

    collapsed = rb.dedupe_stale_review_items(items)

    assert [item["review_id"] for item in collapsed] == ["agent-a", "agent-c"]
    assert collapsed[0]["duplicate_count"] == 2
    assert "duplicate_count" not in collapsed[1]


def test_shadow_or_missing_required_check_fails_closed(tmp_path):
    _, _, staging = fixture(tmp_path); inputs = rb.load(staging / "review_inputs.json")
    inputs["check_results"][0]["provider_mode"] = "shadow"; dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []; assert report["gate_result"]["status"] == "fail"
    assert report["gate_result"]["required_check_coverage"] == 0.0


def test_qualified_failure_is_covered_but_blocks_gate(tmp_path):
    _, _, staging = fixture(tmp_path); inputs = rb.load(staging / "review_inputs.json")
    inputs["check_results"][0]["status"] = "fail"; dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []; assert report["gate_result"]["status"] == "fail"
    assert report["gate_result"]["required_check_coverage"] == 1.0
    assert report["gate_result"]["reasons"] == ["required checks failed: erc.clean"]


def test_bundle_local_erc_reference_survives_atomic_publish(tmp_path):
    _, erc, staging = fixture(tmp_path)
    local_erc = staging / "erc.raw.json"; local_erc.write_bytes(erc.read_bytes())
    inputs = rb.load(staging / "review_inputs.json")
    inputs["erc_report_path"] = str(local_erc.relative_to(tmp_path))
    dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["erc"]["raw_report_ref"] == "erc.raw.json"


def test_generation_receipt_or_topology_mismatch_selects_stale(tmp_path):
    _, _, staging = fixture(tmp_path)
    config = rb.load(staging / "review_config.json")
    root = (staging / config["project_root"]).resolve()
    handoff_path = root / config["handoff_path"]
    handoff = rb.load(handoff_path)
    handoff.update({"schema_version": "sch_generation_handoff.v1", "artifacts": []})
    handoff["project"]["topology_fingerprint"] = "expected-topology"
    handoff["semantic_analysis"] = None
    dump(handoff_path, handoff)
    inputs = rb.load(staging / "review_inputs.json")
    inputs["freshness_evidence"] = {
        "schematic_sha256": rb.sha256(root / "main.kicad_sch"),
        "topology_fingerprint": "different-topology", "library_index_hashes": {},
    }
    dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "stale"
    assert any("topology fingerprint" in reason for reason in report["gate_result"]["reasons"])


def test_mapped_erc_object_waiver_resolves_gate_but_preserves_violation(tmp_path, monkeypatch):
    sch, erc, staging = fixture(tmp_path)
    violation = {"erc_code": "pin_not_connected", "description": "Pin is intentionally open",
                 "object_refs": [{"kind": "pin", "uuid": "pin-1", "reference": "U1", "pin": "3"}],
                 "sheet_path": "/"}
    dump(erc, {"violations": [{"type": "pin_not_connected", "description": "Pin is intentionally open"}]})
    mapped = staging / "erc.mapped.json"; dump(mapped, {"count": 1, "violations": [violation]})
    inputs = rb.load(staging / "review_inputs.json")
    inputs["mapped_erc_path"] = str(mapped.relative_to(tmp_path))
    inputs["freshness_evidence"] = {"schematic_sha256": rb.sha256(sch), "topology_fingerprint": "topo-1"}
    inputs["required_checks"] = ["erc.gate_resolved"]
    inputs["check_results"] = [use_required_check(staging, "erc.gate_resolved", "fail")]
    item = rb.normalize_erc_items([violation])[0]
    waiver_store = tmp_path / ".kicad-auto/confirmations/waivers.json"
    dump(waiver_store, {"schema_version": "erc_waiver_store.v2", "items": [{
        "waiver_id": "waiver-1", "status": "approved", "rule_id": "pin_not_connected",
        "violation_fingerprint": item["violation_fingerprint"], "objects": item["objects"],
        "reason": "The scoped test fixture intentionally leaves this exact pin open.",
        "erc_read_fingerprint": "sha256:" + "5" * 64,
        "policy_hash": rb.erc_policy_hash(), "evidence_refs": ["decision:conf-1"],
        "approved_by": "user", "expires_at": "2099-01-01T00:00:00Z",
    }]})
    inputs["waiver_store_path"] = str(waiver_store.relative_to(tmp_path))
    dump(staging / "review_inputs.json", inputs)
    monkeypatch.setattr(rb, "schematic_erc_read_fingerprint", lambda _: "sha256:" + "5" * 64)
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "pass"
    assert report["erc"]["clean"] is False
    assert report["review_items"][0]["objects"] == violation["object_refs"]
    assert report["review_items"][0]["covered_by_waiver_id"] == "waiver-1"


def test_mapped_erc_cannot_remove_a_raw_violation(tmp_path):
    sch, erc, staging = fixture(tmp_path)
    dump(erc, {"violations": [{"type": "pin_not_connected", "description": "Open pin"}]})
    mapped = staging / "erc.mapped.json"
    dump(mapped, {"count": 0, "violations": []})
    inputs = rb.load(staging / "review_inputs.json")
    inputs["mapped_erc_path"] = str(mapped.relative_to(tmp_path))
    inputs["freshness_evidence"] = {
        "schematic_sha256": rb.sha256(sch), "topology_fingerprint": "topo-raw",
    }
    dump(staging / "review_inputs.json", inputs)

    report, errors = rb.compile_report(staging)

    assert errors == []
    assert report["gate_result"]["status"] == "stale"
    assert any("mapped ERC evidence" in reason for reason in report["gate_result"]["reasons"])
    assert len(report["review_items"]) == 1


def test_external_erc_item_cannot_self_authorize_forbidden_or_global_waiver():
    items = [{
        "review_id": "injected", "category": "erc", "rule_id": "power_pin_not_driven",
        "waiver_allowed": True, "ambiguous_target": False,
        "objects": [{"kind": "schematic", "path": "*"}],
        "violation_fingerprint": "sha256:" + "1" * 64,
    }]
    store = {"schema_version": "erc_waiver_store.v2", "items": [{
        "waiver_id": "global", "status": "approved", "rule_id": "power_pin_not_driven",
        "violation_fingerprint": "sha256:" + "1" * 64,
        "objects": items[0]["objects"], "reason": "global ignore",
        "erc_read_fingerprint": "sha256:" + "2" * 64,
        "policy_hash": rb.erc_policy_hash(), "evidence_refs": ["decision:x"],
        "approved_by": "user",
    }]}

    applied, _ = rb.apply_erc_waivers(items, store, "sha256:" + "2" * 64)

    assert applied[0]["waiver_allowed"] is False
    assert "covered_by_waiver_id" not in applied[0]


def test_permitted_local_waiver_requires_nonempty_reason():
    item = {
        "review_id": "local", "category": "erc", "rule_id": "pin_not_connected",
        "objects": [{"kind": "pin", "reference": "U1", "pin": "3"}],
        "violation_fingerprint": "sha256:" + "3" * 64,
    }
    store = {"schema_version": "erc_waiver_store.v2", "items": [{
        "waiver_id": "missing-reason", "status": "approved", "rule_id": "pin_not_connected",
        "violation_fingerprint": item["violation_fingerprint"], "objects": item["objects"],
        "erc_read_fingerprint": "sha256:" + "4" * 64,
        "policy_hash": rb.erc_policy_hash(), "evidence_refs": ["decision:x"],
        "approved_by": "user",
    }]}

    applied, residual = rb.apply_erc_waivers([item], store, "sha256:" + "4" * 64)

    assert "covered_by_waiver_id" not in applied[0]
    assert residual[0]["reason"] == "waiver lacks a scoped reason"


def test_project_erc_global_ignore_is_a_nonwaivable_blocker():
    items = rb.project_erc_policy_items({
        "erc_severities": {"pin_not_connected": "ignore"},
        "erc_exclusions": ["all legacy opens"],
    })

    assert len(items) == 2
    assert all(item["blocking_level"] == "blocks_sch2pcb" for item in items)
    assert all(item["waiver_allowed"] is False for item in items)


def test_imported_semantic_handoff_is_accepted_without_generation_id(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "handoff_circuit_status", lambda *args: {"equivalent": True})
    sch, _, staging = fixture(tmp_path)
    semantic = tmp_path / ".kicad-auto/design-data/semantics/sem-import/handoff.json"
    dump(semantic, {"schema_version": "sch_semantic_analysis_handoff.v1", "analysis_id": "sem-import",
                    "project": {"schematic_sha256": rb.sha256(sch)},
                    "artifacts": []})
    config = rb.load(staging / "review_config.json")
    config.update({"generation_id": None, "handoff_kind": "sch_semantic_analysis_handoff.v1",
                   "handoff_id": "sem-import", "handoff_path": str(semantic.relative_to(tmp_path))})
    dump(staging / "review_config.json", config)
    inputs = rb.load(staging / "review_inputs.json")
    inputs["freshness_evidence"] = {"schematic_sha256": rb.sha256(sch),
                                    "topology_fingerprint": "topo-import"}
    dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "pass"
    assert report["project"]["handoff_id"] == "sem-import"


def test_ambiguous_mapping_suppresses_fix_and_fails_closed(tmp_path):
    sch, erc, staging = fixture(tmp_path)
    violation = {"erc_code": "pin_not_connected", "description": "Open pin",
                 "object_refs": [], "ambiguous_target": True, "sheet_path": "/"}
    dump(erc, {"violations": [{"type": "pin_not_connected", "description": "Open pin"}]})
    mapped = staging / "erc.mapped.json"; dump(mapped, {"count": 1, "violations": [violation]})
    inputs = rb.load(staging / "review_inputs.json")
    inputs["mapped_erc_path"] = str(mapped.relative_to(tmp_path))
    inputs["freshness_evidence"] = {"schematic_sha256": rb.sha256(sch), "topology_fingerprint": "topo-2"}
    inputs["required_checks"] = ["erc.gate_resolved"]
    inputs["check_results"] = [use_required_check(staging, "erc.gate_resolved", "fail")]
    dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "fail"
    assert report["review_items"][0]["ambiguous_target"] is True
    assert report["review_items"][0]["waiver_allowed"] is False
    assert report["suggested_fixes"] == []


def test_configured_waiver_store_with_wrong_schema_is_stale(tmp_path):
    _, _, staging = fixture(tmp_path)
    store = tmp_path / ".kicad-auto/confirmations/waivers.json"
    dump(store, {"schema_version": "wrong", "items": []})
    inputs = rb.load(staging / "review_inputs.json")
    inputs["waiver_store_path"] = str(store.relative_to(tmp_path))
    dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "stale"
    assert "configured waiver store is invalid" in report["gate_result"]["reasons"]


def test_registry_owns_required_checks_and_records_its_hash(tmp_path):
    _, _, staging = fixture(tmp_path)
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["registry_hash"].startswith("sha256:")

    inputs = rb.load(staging / "review_inputs.json")
    inputs["required_checks"] = ["erc.clean", "sch.invented.check"]
    dump(staging / "review_inputs.json", inputs)
    _, errors = rb.compile_report(staging)
    assert any("registry does not own" in error for error in errors)

    (staging / rb.REGISTRY_FILE).unlink()
    _, errors = rb.compile_report(staging)
    assert any(rb.REGISTRY_FILE in error for error in errors)


@pytest.mark.parametrize("tamper", ["hash", "no_evidence", "other_claim"])
def test_tampered_evidence_hash_cannot_cover(tmp_path, tamper):
    """A qualified claim only counts when the staged artifact it names has the hash it
    claims and the result claims coverage of the required check."""
    _, _, staging = fixture(tmp_path)
    inputs = rb.load(staging / "review_inputs.json")
    result = inputs["check_results"][0]
    if tamper == "hash":
        result["artifact_hash"] = "sha256:" + "0" * 64
    elif tamper == "no_evidence":
        result["evidence_refs"] = []
        result["artifact_hash"] = ""
    else:
        result["coverage_claims"] = ["some.other.check"]
    dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["required_check_coverage"] == 0.0
    if tamper == "hash":
        assert "artifact_hash does not match" in report["check_results"][0]["evidence_verification"]
    if tamper == "no_evidence":
        assert report["gate_result"]["status"] == "fail"


def test_missing_project_file_blocks_instead_of_claiming_no_suppression(tmp_path):
    """erc_severities and erc_exclusions live in the project file."""
    sch, _, staging = fixture(tmp_path)
    (tmp_path / "main.kicad_pro").unlink()
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "fail"
    blocker = next(item for item in report["review_items"]
                   if item["rule_id"] == "project_erc_policy_unverified")
    assert blocker["blocking_level"] == "blocks_sch2pcb" and blocker["waiver_allowed"] is False


def test_changed_project_file_is_stale(tmp_path):
    sch, _, staging = fixture(tmp_path)
    config = rb.load(staging / "review_config.json")
    config["project_path"] = "main.kicad_pro"
    config["project_sha256"] = rb.sha256(tmp_path / "main.kicad_pro")
    dump(staging / "review_config.json", config)
    dump(tmp_path / "main.kicad_pro", {"erc": {"erc_exclusions": ["added|0|0|a|b"]}})
    report, errors = rb.compile_report(staging)
    assert errors == []
    assert report["gate_result"]["status"] == "stale"
    assert any("project file changed" in reason for reason in report["gate_result"]["reasons"])


def test_publish_is_atomic_and_keeps_staging_inspectable(tmp_path):
    _, _, staging = fixture(tmp_path)
    import argparse
    rb.publish(argparse.Namespace(staging=str(staging)))
    published = tmp_path / ".kicad-auto" / "reviews" / "review-1"
    assert (published / "sch_review.json").is_file()
    assert (published / rb.REGISTRY_FILE).is_file()
    assert staging.is_dir()
    assert not any(item.name.startswith(".review-1.") for item in published.parent.iterdir())

    # The published registry validates against its public contract.
    import jsonschema
    schema_path = (Path(__file__).parents[3] / "docs" / "contracts" / "sch-review" /
                   "schemas" / "sch_review_check_registry.v1.schema.json")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(rb.load(published / rb.REGISTRY_FILE))


def _trusted_footprint_fixture(tmp_path, current_footprint_hash):
    _, _, staging = fixture(tmp_path)
    config = rb.load(staging / "review_config.json")
    root = (staging / config["project_root"]).resolve()
    handoff_path = root / config["handoff_path"]
    assignment = handoff_path.parent / "footprint_assignment.json"
    dump(assignment, {"items": [{"library_index_hash": "trusted_global_binding_fingerprint_v1",
                                 "resolution_receipt": {
                                     "validation_mode": "trusted_global_binding_fingerprint_v1",
                                     "footprint_lib_id": "Lib:FP", "symbol_lib_id": "Lib:SYM",
                                     "footprint_resource_sha256": "sha256:fp",
                                     "symbol_resource_sha256": "sha256:sym",
                                     "datasheet_evidence_hash": "sha256:ds"}}]})
    handoff = rb.load(handoff_path)
    handoff.update({"schema_version": "sch_generation_handoff.v1", "artifacts": [{
        "kind": "footprint_assignment", "path": "footprint_assignment.json",
        "sha256": rb.sha256(assignment)}]})
    dump(handoff_path, handoff)
    inputs = rb.load(staging / "review_inputs.json")
    inputs["freshness_evidence"] = {
        "schematic_sha256": rb.sha256(root / "main.kicad_sch"),
        "library_index_hashes": {"footprint": "sha256:whole-index-changed"},
        "library_resource_hashes": {"footprint": {"Lib:FP": current_footprint_hash},
                                    "symbol": {"Lib:SYM": "sha256:sym"}},
    }
    dump(staging / "review_inputs.json", inputs)
    report, errors = rb.compile_report(staging)
    assert errors == []
    return [r for r in report["gate_result"]["reasons"] if "footprint resolution receipt" in r]


def test_trusted_footprint_receipt_is_fresh_while_its_resources_are_unchanged(tmp_path):
    # Unrelated library churn changes the whole-index hash; a trusted binding only pins its files.
    assert _trusted_footprint_fixture(tmp_path, "sha256:fp") == []


def test_trusted_footprint_receipt_is_stale_when_its_footprint_changes(tmp_path):
    assert _trusted_footprint_fixture(tmp_path, "sha256:edited") == [
        "footprint resolution receipt is stale: items[0]"
    ]
