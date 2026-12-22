import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from argparse import Namespace
from unittest.mock import patch

import jsonschema
import pytest
from kicad_auto_mcp.api import kicad_available



MODULE = Path(__file__).parents[1] / "scripts" / "review_runner.py"
SPEC = importlib.util.spec_from_file_location("review_runner", MODULE)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)
# A schematic with no symbols: the semantic packet reads the placed components.
# Its design rule report has nothing to judge.
NO_RULES = {"coverage": {"parts_with_rules": 0, "parts_without_rules": 0, "without_rules": []},
            "passed": [], "excepted": [], "recommendations": [], "open_items": []}
EMPTY_SCHEMATIC = '(kicad_sch (version 20250114) (generator "eeschema") (paper "A4"))\n'


def semantic_result(packet, schematic, *, assessment="pass", findings=(), partitions=None,
                    packet_sha256=None):
    """A preflight_result.v1 semantic review covering every required partition."""
    partitions = runner.SEMANTIC_CONFIRMATION_PARTITIONS if partitions is None else partitions
    return {
        "schema_version": "preflight_result.v1", "result_id": "preflight.semantic.1",
        "packet_sha256": packet_sha256 or runner.artifact_hash(packet),
        "snapshot_sha256": runner.artifact_hash(schematic),
        "scope_kind": "semantic_review", "worker_status": "complete", "assessment": assessment,
        "source_registry": {"src.profile": {"sha256": None, "local_path": None, "kind": "profile",
                                            "components": [], "source_ref": "profile:semantic.v1"}},
        "object_registry": {},
        "scopes": [{"scope_id": partition_id, "status": "pass", "source_ids": ["src.profile"],
                    "object_ids": [], "evidence_ids": []} for partition_id in partitions],
        "findings": list(findings), "evidence": [], "failures": [],
    }


def test_runtime_doctor_reports_missing_dependencies_structurally():
    real_find_spec = importlib.util.find_spec

    def find_spec(name):
        return None if name == "mcp" else real_find_spec(name)

    with patch.object(runner.importlib.util, "find_spec", side_effect=find_spec):
        result = runner.runtime_doctor()

    assert result["ok"] is False
    assert result["error"]["code"] == "missing_runtime_dependency"
    assert result["error"]["dependencies"] == ["mcp"]


def test_launcher_dispatches_doctor_and_bundle():
    launcher = MODULE.with_name("sch_review.py")
    completed = subprocess.run(
        [sys.executable, str(launcher), "doctor"], check=False, capture_output=True, text=True,
    )
    result = json.loads(completed.stdout)

    assert completed.returncode == 0
    assert result["schema_version"] == "sch_review_runtime_doctor.v1"
    assert result["ok"] is True

    bundle = subprocess.run(
        [sys.executable, str(launcher), "bundle", "--help"], check=False, capture_output=True,
        text=True,
    )
    assert bundle.returncode == 0
    assert "{init,validate,publish}" in bundle.stdout


def test_main_converts_missing_module_to_structured_runtime_error(capsys):
    missing = ModuleNotFoundError("No module named 'mcp'", name="mcp")
    argv = [
        str(MODULE), "--staging", "/tmp/review-staging", "--stage", "collect-core",
    ]
    with patch.object(runner.sys, "argv", argv), patch.object(
            runner, "run", side_effect=missing):
        exit_code = runner.main()

    error = json.loads(capsys.readouterr().err)
    assert exit_code == 2
    assert error["error"]["code"] == "missing_runtime_dependency"
    assert error["error"]["dependency"] == "mcp"


def test_source_registry_carries_cache_identity_and_preserves_invalid_key(tmp_path):
    source = tmp_path / "u1.pdf"
    source.write_bytes(b"datasheet")
    cache_key = runner.source_cache_key("MPN-U1", "manufacturer_datasheet", "revA")
    handoff = {
        "source_registry": {
            "source.u1.datasheet": {
                "sha256": runner.artifact_hash(source),
                "local_path": source.name,
                "kind": "manufacturer_datasheet",
                "components": ["U1"],
                "mpn": "MPN-U1",
                "revision": "revA",
                "cache_key": cache_key,
            },
        },
    }

    registry = runner.build_source_registry(handoff, root=tmp_path)

    assert registry["source.u1.datasheet"]["cache_key"] == cache_key
    assert registry["source.u1.datasheet"]["cache_status"] == "hit"
    assert registry["source.u1.datasheet"]["mpn"] == "MPN-U1"

    handoff["source_registry"]["source.u1.datasheet"]["cache_key"] = "source-cache.v1:" + "0" * 64
    invalid = runner.build_source_registry(handoff, root=tmp_path)
    assert invalid["source.u1.datasheet"]["cache_status"] == "invalid"

    handoff["source_registry"]["source.u1.datasheet"].update({
        "cache_key": cache_key,
        "sha256": "sha256:" + "0" * 64,
        "cache_status": "hit",
    })
    invalid_hash = runner.build_source_registry(handoff, root=tmp_path)
    assert invalid_hash["source.u1.datasheet"]["cache_status"] == "invalid"


def test_presentation_review_item_separates_hard_and_advisory_findings():
    hard = runner.presentation_review_item(
        {"code": "symbol_body_overlap", "blocking": True, "confidence": "medium", "object_refs": []},
        "provider.json",
    )
    advisory = runner.presentation_review_item(
        {"code": "diagonal_wire", "blocking": False, "confidence": "high", "object_refs": []},
        "provider.json",
    )
    assert hard["level"] == "must" and hard["blocking_level"] == "blocks_sch2pcb"
    assert advisory["level"] == "prefer" and advisory["blocking_level"] == "non_blocking"


def test_footprint_pad_role_static_items_keep_finding_level_and_blocking():
    hold_down = runner.static_review_item(
        {"code": "grounded_hold_down_pin_not_ground", "blocking": True, "level": "must",
         "reason": "J1 pin 6 carries the grounded hold-down land but its net is +3V3",
         "object_refs": []}, "provider.json")
    exposed_pad = runner.static_review_item(
        {"code": "mechanical_pad_on_signal_net", "blocking": False, "level": "should",
         "suggested_action": "Confirm from the datasheet", "object_refs": []}, "provider.json")
    assert (hold_down["level"], hold_down["blocking_level"], hold_down["category"]) == (
        "must", "blocks_sch2pcb", "footprint")
    assert "+3V3" in hold_down["reason"]
    assert (exposed_pad["level"], exposed_pad["blocking_level"]) == ("should", "non_blocking")
    assert exposed_pad["suggested_action"] == "Confirm from the datasheet"


def test_high_confidence_schematic_flow_through_finding_is_promoted_to_blocking():
    item = runner.semantic_review_item({
        "rule_id": "esd.flow_through_side_separation", "status": "fail", "level": "should",
        "schematic_closable": True, "source_evidence_confidence": "high",
        "category": "topology_modeling", "objects": ["U2", "J1"],
        "evidence": {"source_refs": ["source.usblc6.datasheet"], "confidence": 0.8},
    }, "semantic_agent_result.json")
    assert item["level"] == "must"
    assert item["blocking_level"] == "blocks_sch2pcb"


def test_isolated_semantic_result_is_packet_bound_and_blocks_must_failure(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    packet = runner.build_semantic_agent_packet(
        staging, schematic, {"generation_id": "gen-1"}, core,
        {"design_rules": NO_RULES, "graph": {"counts": {}}, "netlist": {"topology": {"nets": []}}, "mapped_erc": {"count": 0}},
    )
    result = tmp_path / "semantic-result.json"
    result.write_text(json.dumps(semantic_result(packet, schematic, assessment="fail", findings=[{
        "finding_id": "i2c.pullups", "rule_id": "i2c.pullups", "status": "fail", "level": "must",
        "category": "protocol_role", "message": "I2C pull-ups are missing",
        "source_ids": ["src.profile"], "object_ids": [], "evidence_ids": [],
    }])))
    inputs = {"check_results": [], "review_items": [], "provider_results": [], "provider_versions": {}}
    runner.ingest_semantic_agent_result(staging, schematic, inputs, str(result))
    assert inputs["check_results"][0]["check_id"] == "semantic.design_intent"
    assert inputs["check_results"][0]["status"] == "fail"
    assert inputs["review_items"][0]["blocking_level"] == "blocks_sch2pcb"


def test_semantic_agent_receipt_is_compact_and_keeps_metrics_out_of_chat(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    packet = runner.build_semantic_agent_packet(
        staging, schematic, {"generation_id": "gen-1"}, core,
        {"design_rules": NO_RULES, "graph": {"counts": {}}, "netlist": {"topology": {"nets": []}}},
    )
    result = tmp_path / "semantic-result.json"
    result.write_text(json.dumps(semantic_result(packet, schematic)))

    receipt = runner.build_semantic_agent_receipt(
        staging, schematic, str(result), wall_time_ms=900, tool_call_count=40,
    )

    assert set(receipt) == {
        "status", "packet_path", "packet_sha256", "finding_count", "blocking_count",
    }
    assert receipt["status"] == "complete"
    assert len(json.dumps(receipt, separators=(",", ":")).encode()) <= 512
    run_record = json.loads((tmp_path / "semantic_agent_run.json").read_text())
    metrics = run_record["metrics"]
    assert (metrics["wall_time_ms"], metrics["tool_call_count"]) == (900, 40)
    assert metrics["artifact_bytes"] == Path(receipt["packet_path"]).stat().st_size
    # The default budget is audited against reported usage; missing counters stay unreported.
    budget = json.loads(packet.read_text())["execution_contract"]["budget"]
    assert run_record["budget"] == {
        "max_tool_calls": budget["max_tool_calls"],
        "max_total_tokens": budget["max_total_tokens"],
        "tool_calls": "exceeded", "total_tokens": "unreported",
    }


def test_ingest_rejects_missing_counts_before_writing(tmp_path):
    args = Namespace(tool_call_count=4, total_tokens=None, input_tokens=12,
                     output_tokens=None, cached_tokens=None, counts_unavailable=None)
    with pytest.raises(ValueError, match="tokens"):
        runner.ingest_and_finalize(tmp_path, "unused", args)
    args.counts_unavailable = "runtime lacks output tokens"
    with pytest.raises(ValueError, match="excludes"):
        runner.ingest_and_finalize(tmp_path, "unused", args)


def test_semantic_agent_receipt_rejects_oversized_result(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    runner.build_semantic_agent_packet(staging, schematic, {}, core, {"design_rules": NO_RULES, "graph": {"counts": {}}})
    result = tmp_path / "semantic-result.json"
    result.write_text("x" * (runner.SEMANTIC_RESULT_MAX_BYTES + 1))

    try:
        runner.build_semantic_agent_receipt(staging, schematic, str(result))
    except ValueError as exc:
        assert "exceeds max_result_bytes" in str(exc)
    else:
        assert False, "oversized semantic result must fail closed"


def test_semantic_agent_receipt_measures_wall_time_by_default(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    packet = runner.build_semantic_agent_packet(staging, schematic, {}, core, {"design_rules": NO_RULES, "graph": {"counts": {}}})
    result = tmp_path / "semantic-result.json"
    result.write_text(json.dumps(semantic_result(packet, schematic)))

    runner.build_semantic_agent_receipt(staging, schematic, str(result))

    run_record = json.loads((tmp_path / "semantic_agent_run.json").read_text())
    assert isinstance(run_record["metrics"]["wall_time_ms"], int)
    assert run_record["metrics"]["wall_time_ms"] >= 0


def test_isolated_semantic_result_rejects_unbound_packet(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    runner.build_semantic_agent_packet(staging, schematic, {}, core, {"design_rules": NO_RULES, "graph": {"counts": {}}})
    result = tmp_path / "semantic-result.json"
    result.write_text(json.dumps(semantic_result(schematic, schematic, packet_sha256="sha256:" + "0" * 64)))
    try:
        runner.ingest_semantic_agent_result(staging, schematic, {}, str(result))
    except ValueError as exc:
        assert "not bound" in str(exc)
    else:
        assert False, "unbound result must fail closed"


def test_frozen_core_state_rejects_snapshot_change_without_recollecting(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text("snapshot-a")
    provider_dir = staging / "provider_results" / "kicad_auto_mcp"; provider_dir.mkdir(parents=True)
    core = provider_dir / "collect_schematic_review_evidence.json"; core.write_text("{}")
    inputs = {"provider_results": [{
        "provider": "kicad_auto_mcp", "provider_mode": "qualified",
        "artifact_ref": str(core.relative_to(staging)), "artifact_hash": runner.artifact_hash(core),
        "snapshot_sha256": runner.artifact_hash(schematic),
    }]}
    runner._record_core_state(staging, schematic, inputs)
    assert runner._require_fresh_core_state(staging, schematic, inputs) == core.resolve()

    schematic.write_text("snapshot-b")
    try:
        runner._require_fresh_core_state(staging, schematic, inputs)
    except ValueError as exc:
        assert "stale" in str(exc)
    else:
        assert False, "a changed schematic must not reuse or recollect frozen core evidence"


def test_final_semantic_review_requires_every_core_check_to_pass():
    inputs = {"check_results": [
        {"check_id": check_id, "status": "pass"}
        for check_id in runner.FINAL_SEMANTIC_PREREQUISITE_CHECK_IDS
    ]}
    runner._require_final_semantic_prerequisites(inputs)

    inputs["check_results"] = [
        {"check_id": check_id,
         "status": "fail" if check_id == "erc.gate_resolved" else "pass"}
        for check_id in runner.FINAL_SEMANTIC_PREREQUISITE_CHECK_IDS
    ]
    try:
        runner._require_final_semantic_prerequisites(inputs)
    except ValueError as exc:
        assert "erc.gate_resolved" in str(exc)
    else:
        assert False, "an ERC failure must prevent final semantic review"


def test_semantic_packet_compacts_artifacts_and_uses_shared_source_registry(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    manifest = staging / "semantic_manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": "semantic_manifest.v1",
        "items": [{"id": "block.u1", "statement": "secret-semantic-content"}],
        "source_refs": [{"source_id": "source.u1.datasheet"}],
    }))
    library = staging / "library_evidence.json"
    library.write_text(json.dumps({"schema_version": "library_evidence.v1",
                                   "items": [{"mpn": "secret-library-content"}]}))
    source_hash = runner.artifact_hash(manifest)
    handoff = {
        "schema_version": "sch_generation_handoff.v1",
        "generation_id": "gen-1",
        "semantic_analysis": {"analysis_id": "sem-1", "state": "published",
                               "artifacts": [{"payload": "must not be copied"}]},
        "source_registry": {
            "source.u1.datasheet": {
                "sha256": source_hash, "local_path": "sources/u1.pdf",
                "kind": "manufacturer_datasheet", "components": ["U1"],
            },
        },
        "artifacts": [
            {"kind": "semantic_manifest", "path": manifest.name, "sha256": source_hash},
            {"kind": "library_evidence", "path": library.name,
             "sha256": runner.artifact_hash(library)},
        ],
    }

    packet = runner.build_semantic_agent_packet(
        staging, schematic, handoff, core, {"design_rules": NO_RULES, "graph": {"counts": {}}},
    )
    content = json.loads(packet.read_text())
    encoded = packet.read_text()

    registry_entry = content["source_registry"]["source.u1.datasheet"]
    assert registry_entry["sha256"] == source_hash
    assert registry_entry["local_path"] == "sources/u1.pdf"
    assert registry_entry["kind"] == "manufacturer_datasheet"
    assert registry_entry["components"] == ["U1"]
    assert "mpn" not in registry_entry and "cache_key" not in registry_entry
    assert registry_entry["cache_status"] == "unknown"
    assert content["execution_contract"]["worker_kind"] == "semantic"
    assert "secret-semantic-content" not in encoded
    assert "secret-library-content" not in encoded
    assert "payload" not in content["semantic_handoff"]
    assert "artifacts" not in content["semantic_handoff"]
    assert list(content["evidence_registry"]) == ["ev.review.core"]

    assert content["required_semantic_partitions"] == list(runner.SEMANTIC_CONFIRMATION_PARTITIONS)


def test_semantic_result_requires_complete_partition_coverage(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    packet = runner.build_semantic_agent_packet(staging, schematic, {}, core, {"design_rules": NO_RULES, "graph": {"counts": {}}})
    result = tmp_path / "semantic-result.json"
    result.write_text(json.dumps(semantic_result(
        packet, schematic, partitions=runner.SEMANTIC_CONFIRMATION_PARTITIONS[:-1])))
    try:
        runner.ingest_semantic_agent_result(staging, schematic, {}, str(result))
    except ValueError as exc:
        assert "required partitions" in str(exc)
    else:
        assert False, "an incomplete semantic partition review must fail closed"


def test_preflight_plan_is_deterministic_first_and_only_adds_suspicious_scopes(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    inputs = {
        "required_checks": [*runner.FINAL_SEMANTIC_PREREQUISITE_CHECK_IDS, "semantic.design_intent"],
        "check_results": [
            {"check_id": check_id, "status": "pass"}
            for check_id in runner.FINAL_SEMANTIC_PREREQUISITE_CHECK_IDS
        ],
        "review_items": [{"rule_id": "invalid_footprint_contract"}],
    }

    path = runner.build_preflight_plan(staging, schematic, inputs)
    plan = json.loads(path.read_text())

    kinds = {item["scope_kind"] for item in plan["required_scopes"]}
    assert kinds == {"semantic_review", "symbol_footprint_contract"}
    assert plan["policy"] == "deterministic_first_on_demand"
    symbol_scope = next(item for item in plan["required_scopes"]
                        if item["scope_kind"] == "symbol_footprint_contract")
    packet_path = staging / symbol_scope["packet_path"]
    assert symbol_scope["packet_sha256"] == runner.artifact_hash(packet_path)
    packet = json.loads(packet_path.read_text())
    packet_schema = json.loads((MODULE.parents[1] / "references/schemas/preflight_input_packet.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(packet_schema).validate(packet)
    plan_schema = json.loads((MODULE.parents[1] / "references/schemas/preflight_plan.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(plan_schema).validate(plan)
    assert inputs["preflight_plan_hash"] == runner.artifact_hash(path)


def test_on_demand_preflight_ingest_persists_one_result_artifact(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    packet = staging / "symbol_packet.json"; packet.write_text("{}")
    plan = {
        "schema_version": "preflight_plan.v1",
        "snapshot_sha256": runner.artifact_hash(schematic),
        "policy": "deterministic_first_on_demand",
        "required_scopes": [{
            "scope_id": "preflight.symbol_footprint_contract",
            "scope_kind": "symbol_footprint_contract", "required": True,
            "trigger": "deterministic_suspicion", "trigger_codes": ["invalid_footprint_contract"],
            "packet_path": "symbol_packet.json", "packet_sha256": runner.artifact_hash(packet),
        }],
        "blocked_scopes": [], "deterministic_findings": ["invalid_footprint_contract"],
    }
    plan_path = staging / "preflight_plan.json"; plan_path.write_text(json.dumps(plan))
    (staging / "review_inputs.json").write_text(json.dumps({
        "preflight_plan_path": "preflight_plan.json",
    }))
    result = tmp_path / "result.json"
    result.write_text(json.dumps({
        "schema_version": "preflight_result.v1", "result_id": "preflight.symbols.1",
        "packet_sha256": runner.artifact_hash(packet),
        "snapshot_sha256": runner.artifact_hash(schematic),
        "scope_kind": "symbol_footprint_contract", "worker_status": "complete",
        "assessment": "fail", "source_registry": {}, "object_registry": {},
        "scopes": [{"scope_id": "symbols", "status": "fail", "source_ids": [], "object_ids": []}],
        "findings": [{"finding_id": "footprint.1", "rule_id": "invalid_footprint_contract",
                      "status": "fail", "level": "should", "category": "footprint",
                      "message": "contract needs review", "source_ids": [], "object_ids": []}],
        "evidence": [], "failures": [],
    }))
    inputs = {"check_results": [], "review_items": [], "preflight_results": [], "provider_results": []}

    runner.ingest_generic_preflight_result(staging, schematic, inputs, str(result))

    assert inputs["preflight_results"][0]["result_id"] == "preflight.symbols.1"
    stored = staging / "preflight_results/preflight.symbols.1.json"
    assert stored.is_file()
    assert json.loads(stored.read_text())["schema_version"] == "preflight_result.v1"


def test_failed_preflight_result_is_packet_bound_and_covers_the_planned_scope(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    packet = staging / "symbol_packet.json"; packet.write_text("{}")
    plan = {
        "schema_version": "preflight_plan.v1",
        "snapshot_sha256": runner.artifact_hash(schematic),
        "policy": "deterministic_first_on_demand",
        "required_scopes": [{
            "scope_id": "preflight.symbol_footprint_contract",
            "scope_kind": "symbol_footprint_contract", "required": True,
            "trigger": "deterministic_suspicion", "trigger_codes": ["invalid_footprint_contract"],
            "packet_path": "symbol_packet.json", "packet_sha256": runner.artifact_hash(packet),
        }],
        "blocked_scopes": [], "deterministic_findings": ["invalid_footprint_contract"],
    }
    (staging / "preflight_plan.json").write_text(json.dumps(plan))
    (staging / "review_inputs.json").write_text(json.dumps({
        "preflight_plan_path": "preflight_plan.json",
    }))

    result_path = runner.create_preflight_failure_result(
        staging, schematic, "symbol_footprint_contract",
        reason="worker deadline elapsed; run this scope serially",
        failure_code="deadline_exceeded",
    )
    value = json.loads(result_path.read_text())

    assert value["worker_status"] == "failed"
    assert value["assessment"] == "unknown"
    assert value["packet_sha256"] == runner.artifact_hash(packet)
    assert value["scopes"][0]["scope_id"] == "symbol_footprint_contract"
    assert preflight_result_errors(value) == []
    inputs = {"check_results": [], "review_items": [], "preflight_results": [], "provider_results": []}
    runner.ingest_generic_preflight_result(staging, schematic, inputs, str(result_path))
    assert any(item["review_id"].startswith("sch.preflight.worker_failed.")
               for item in inputs["review_items"])


def preflight_result_errors(value):
    return runner.preflight_result.validate_result(
        value, packet_sha256=value["packet_sha256"], snapshot_sha256=value["snapshot_sha256"],
    )


def test_semantic_packet_indexes_verified_generation_facts_per_partition(tmp_path):
    project = tmp_path / "project"
    generation = project / ".kicad-auto" / "generations" / "gen-1"
    generation.mkdir(parents=True)
    staging = project / ".kicad-auto" / "review-staging" / "rev-1"; staging.mkdir(parents=True)
    schematic = project / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    pdf = project / "sources" / "ldo.pdf"; pdf.parent.mkdir(); pdf.write_bytes(b"%PDF ldo")
    pdf_hash = runner.artifact_hash(pdf)

    def write(name, value):
        path = generation / name
        path.write_text(json.dumps(value))
        return {"kind": name.removesuffix(".json"), "path": name,
                "sha256": runner.artifact_hash(path)}

    params = write("parameter_results.json", {"schema_version": "parameter_results.v1", "items": [
        {"param_id": "param.ldo_vout", "value": "secret-value-3v3", "status": "verified",
         "object_refs": ["object.u1"],
         "evidence_refs": [{"source_ref": "source.datasheet.ldo", "source_page": 7}]},
        {"param_id": "param.r9", "value": "10k", "status": "unknown"},
    ]})
    spec = write("project_spec.json", {"schema_version": "project_spec.v1", "items": [],
                                       "requirements": [{"requirement_id": "req.uart",
                                                         "statement": "UART to J1"}],
                                       "open_questions": [{"question_id": "q.boot_strap"}]})
    objects = write("object_refs.json", {"schema_version": "object_refs.v1", "items": [
        {"object_ref_id": "object.u1", "mcp_ref": {"locator": {"reference": "U1"}}},
    ]})
    constraints = write("constraint_set.json", {"schema_version": "constraint_set.v1", "items": [
        {"constraint_id": "constraint.i2c_level", "kind": "io_voltage_limit",
         "objects": ["object.u1"], "evidence_refs": ["source.datasheet.ldo"]},
    ]})
    constraints["sha256"] = "sha256:" + "0" * 64  # rewritten after the handoff bound it
    (generation / "connectivity_contract.json").write_text(json.dumps({
        "schema_version": "connectivity_contract.v1",
        "functional_blocks": [{"block_id": "power", "kind": "power_rail",
                               "member_references": ["U1", "C1"],
                               "assertions": [{"kind": "pin_set", "net": "+3V3", "pins": []}]}],
        "power_tree": {"rails": [{"rail_id": "rail.3v3", "net": "+3V3",
                                  "evidence_refs": ["source.datasheet.ldo"]}]},
    }))
    extracted = project / ".kicad-auto" / "datasheets" / "extracted"; extracted.mkdir(parents=True)
    (extracted / "manifest.json").write_text("{}")
    (extracted / "LDO1_abc123.json").write_text(json.dumps({
        "mpn": "LDO1", "category": "power_management", "pins": [{"name": "secret-pin"}],
        "extraction_metadata": {"source_id": "source.datasheet.ldo", "source_pdf_hash": pdf_hash,
                                "extracted_from_pages": [1, 3, 7]},
    }))
    handoff = {
        "schema_version": "sch_generation_handoff.v1", "generation_id": "gen-1",
        "project": {"schematic_sha256": runner.artifact_hash(schematic)},
        "source_registry": {"source.datasheet.ldo": {
            "sha256": pdf_hash, "local_path": "sources/ldo.pdf", "kind": "datasheet",
            "components": ["U1"], "mpn": "LDO1"}},
        "artifacts": [params, spec, objects, constraints],
    }
    handoff_path = generation / "handoff_manifest.json"
    handoff_path.write_text(json.dumps(handoff))
    (staging / "review_config.json").write_text(json.dumps({
        "project_root": "../../..",
        "handoff_path": ".kicad-auto/generations/gen-1/handoff_manifest.json",
        "schematic_path": "main.kicad_sch",
    }))

    packet = runner.build_semantic_agent_packet(
        staging, schematic, handoff, core, {"design_rules": NO_RULES, "graph": {"counts": {}}},
        max_tool_calls=12,
    )
    content = json.loads(packet.read_text())
    encoded = packet.read_text()
    index = content["verified_generation_facts"]
    facts = {fact_id: record for records in index["facts"].values()
             for fact_id, record in records.items()}
    scopes = content["partition_scopes"]

    # Facts cite [source_id, pages]; the hash lives once in source_registry and each artifact
    # is identified by path + sha256.  Statements, values and extraction payloads stay behind.
    assert facts["param.ldo_vout"]["sources"] == [["source.datasheet.ldo", [7]]]
    assert facts["param.ldo_vout"]["objects"] == ["U1"]
    assert "open" not in facts["param.ldo_vout"]
    assert facts["extraction.LDO1"]["sources"] == [["source.datasheet.ldo", [1, 3, 7]]]
    assert facts["extraction.LDO1"]["objects"] == ["U1"]
    assert facts["power"]["basis"] == "generation_connectivity_contract"
    assert facts["rail.3v3"]["sources"] == ["source.datasheet.ldo"]
    assert content["source_registry"]["source.datasheet.ldo"]["sha256"] == pdf_hash
    assert index["artifacts"]["art.parameter_results"] == {
        "path": ".kicad-auto/generations/gen-1/parameter_results.json",
        "sha256": params["sha256"]}
    assert index["artifacts"]["art.extraction.LDO1"]["path"].endswith("LDO1_abc123.json")
    for secret in ("secret-value-3v3", "secret-pin", "UART to J1"):
        assert secret not in encoded

    # Deltas and open questions are open items, never verified facts.
    assert facts["param.r9"]["open"] == "status:unknown"
    assert facts["constraint.i2c_level"]["open"] == "stale_artifact"
    assert index["stale_artifacts"] == ["art.constraint_set"]
    assert facts["req.uart"]["open"] == "trace_requirement"
    assert facts["q.boot_strap"]["open"] == "open_question"

    # Each partition gets only its facts, objects and nets.
    assert set(scopes) == set(runner.SEMANTIC_CONFIRMATION_PARTITIONS)
    power = scopes["power_and_decoupling"]
    assert {"power", "rail.3v3", "extraction.LDO1"} <= set(power["verified_facts"])
    assert power["nets"] == ["+3V3"] and {"U1", "C1"} <= set(power["objects"])
    assert "constraint.i2c_level" in scopes["interface_protocol_roles"]["open_items"]
    assert "q.boot_strap" in scopes["reset_enable_and_boot_straps"]["open_items"]
    assert "param.ldo_vout" in scopes["datasheet_profile_required_support"]["verified_facts"]
    assert "req.uart" in scopes["requirements_traceability"]["open_items"]
    assert "power" not in scopes["requirements_traceability"]["verified_facts"]

    # Fact-bearing artifacts are identified once, in the facts index.
    inventory_keys = {entry["key"] for entry in content["artifact_inventory"]}
    assert inventory_keys == {"art.object_refs"}
    contract = content["execution_contract"]
    assert contract["evidence_reuse"]["policy"] == "verify_deltas_and_open_items_only"
    assert contract["budget"]["max_tool_calls"] == 12
    assert contract["budget"]["source"] == "explicit"
    assert index["counts"]["open"] == len([f for f in facts.values() if f.get("open")])
    assert runner.semantic_worker_budget(0, max_tool_calls=0, max_total_tokens=0) is None


@pytest.mark.skipif(not kicad_available(), reason="needs KiCad")
def test_presentation_only_edit_keeps_the_semantic_handoff_reviewable(tmp_path):
    """A frame snap after analysis used to stop collect with an immutable-snapshot mismatch."""
    fixture = Path(__file__).parents[3] / "kicad-auto-mcp/tests/fixtures/native_kicad10.kicad_sch"
    schematic = tmp_path / "board.kicad_sch"
    base = fixture.read_text(encoding="utf-8")
    schematic.write_text(base, encoding="utf-8")
    bundle = tmp_path / ".kicad-auto/semantic-staging/sem-1"
    bundle.mkdir(parents=True)
    data = runner.review_bundle.projection_bytes(runner.review_bundle.schematic_projection(schematic))
    (bundle / runner.review_bundle.PROJECTION_FILE).write_bytes(data)
    handoff = bundle / "handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1", "analysis_id": "sem-1",
        "project": {"schematic_path": schematic.name,
                    "schematic_sha256": runner.artifact_hash(schematic),
                    "schematic_projection_sha256": runner.review_bundle.sha256_ref(data)},
        "artifacts": []}), encoding="utf-8")
    staging = tmp_path / ".kicad-auto/review-staging/review-1"
    staging.mkdir(parents=True)
    (staging / "review_config.json").write_text(json.dumps({
        "schema_version": "sch_review_config.v1", "review_id": "review-1", "handoff_id": "sem-1",
        "project_root": "../../..", "schematic_path": schematic.name,
        "handoff_path": str(handoff.relative_to(tmp_path))}), encoding="utf-8")
    (staging / "review_inputs.json").write_text("{}", encoding="utf-8")

    schematic.write_text(base.replace('(label "VIN"\n\t\t(at 50.8 41.91 0)',
                                      '(label "VIN"\n\t\t(at 63.5 41.91 0)'), encoding="utf-8")
    loaded = json.loads(handoff.read_text(encoding="utf-8"))
    assert runner.review_bundle.handoff_snapshot_basis(tmp_path, schematic, handoff, loaded) == \
        ("field_projection", "")
    runner.load_context(staging)

    # A generation handoff speaks for the edited schematic through the semantic handoff it publishes.
    generation = {**loaded, "schema_version": "sch_generation_handoff.v1",
                  "semantic_analysis": {"handoff_path": str(handoff.relative_to(tmp_path))}}
    assert runner.review_bundle.handoff_snapshot_basis(
        tmp_path, schematic, handoff, generation) == ("field_projection", "")


def test_semantic_packet_carries_the_worker_materials(tmp_path):
    staging = tmp_path / "staging"; staging.mkdir()
    schematic = tmp_path / "main.kicad_sch"; schematic.write_text(EMPTY_SCHEMATIC)
    core = staging / "core.json"; core.write_text("{}")
    components = [{"reference": "U1", "exact_mpn": "LDO1-A/B"}, {"reference": "R1", "exact_mpn": ""}]
    extraction = tmp_path / "ldo1.json"
    extraction.write_text(json.dumps({"category": "linear_regulator", "pins": [
        {"number": "1", "name": "VIN", "type": "power", "power_role": "power_input"},
        {"number": "2", "name": "NC", "type": "no_connect"},
        {"number": "3", "name": "EN", "type": "digital", "function": "EN",
         "required_external": "Do not float"}]}))
    preference = {"id": "pref.ldo", "category": "ldo", "level": "preferred",
                  "parts": [{"mpn": "LDO1-A-B"}]}
    with patch.object(runner, "schematic_components", return_value=components), \
            patch.object(runner, "find_extraction", return_value=extraction), \
            patch.object(runner, "load_global_component_preferences",
                         return_value=({"entries": [preference]}, "sha256:" + "0" * 64, [])):
        packet = runner.build_semantic_agent_packet(
            staging, schematic, {"generation_id": "gen-1"}, core, {"design_rules": NO_RULES, "graph": {"counts": {}}})

    materials = json.loads(packet.read_text())["worker_materials"]
    assert {"schema_version", "required", "fields"} <= set(materials["result_schema"])
    assert {item["source"] for item in materials["rules"]} == {
        "sch-review/SKILL.md", "sch-semantic-analysis/references/artifact-contract.md"}
    # The separator spelling of an MPN does not hide the preference that names it.
    assert [(item["tier"], item["used_by"]) for item in materials["component_preferences"]["entries"]
            if item["tier"] == "global"] == [("global", ["U1"])]
    facts = materials["datasheet_facts"]
    assert [item["mpn"] for item in facts] == ["LDO1-A/B"]
    assert [pin["number"] for pin in facts[0]["pins"]] == ["1", "3"]


def test_a_contract_validated_footprint_is_a_verified_fact_not_an_open_item():
    import generation_facts as facts
    index = facts._Index({})
    row = {"object_ref_id": "object.C1", "footprint_lib_id": "Capacitor_SMD:C_0603_1608Metric",
           "contract_result": {"valid": True},
           "package_evidence": {"datasheet_evidence_hash": "sha256:" + "b" * 64},
           "resolution_receipt": {"datasheet_evidence_hash": "sha256:" + "b" * 64}}
    facts._index_items(index, {"items": [row, {**row, "object_ref_id": "object.C2",
                                               "contract_result": {"valid": False}}]},
                       artifact_key="art.footprint_assignment",
                       artifact_kind="footprint_assignment", open_reason=None)
    records = index.facts["art.footprint_assignment"]
    assert records["object.C1"]["basis"] == "footprint_contract" and "open" not in records["object.C1"]
    assert records["object.C2"]["open"] == "no_source"
