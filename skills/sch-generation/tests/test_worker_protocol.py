from __future__ import annotations

import importlib.util
import json
import sys
import datetime as dt
from unittest.mock import patch
from pathlib import Path

import jsonschema
import pytest
from kicad_auto_mcp.api import file_sha256


SKILL = Path(__file__).parents[1]
SCRIPT_DIR = SKILL / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
SPEC = importlib.util.spec_from_file_location("sch_generation_worker_protocol", SCRIPT_DIR / "worker_protocol.py")
worker_protocol = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(worker_protocol)

FINDINGS_SPEC = importlib.util.spec_from_file_location(
    "sch_generation_worker_findings_packet", SCRIPT_DIR / "worker_findings_packet.py")
worker_findings_packet = importlib.util.module_from_spec(FINDINGS_SPEC)
assert FINDINGS_SPEC.loader is not None
FINDINGS_SPEC.loader.exec_module(worker_findings_packet)


def digest(path: Path) -> str:
    return file_sha256(path)


def setup_dispatch(root: Path, *, max_bytes: int = 4096) -> tuple[Path, Path, Path]:
    source = root / "source-input.json"
    source.write_text('{"component":"DEMO-1"}', encoding="utf-8")
    input_ref = worker_protocol.store_artifact(source, root)
    input_ref = {"path": input_ref["path"], "sha256": input_ref["sha256"]}
    evidence = root / "workers" / "power" / "evidence.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"page":17}', encoding="utf-8")
    packet = root / "workers" / "power" / "result.json"
    packet.write_text(json.dumps({
        "schema_version": "component_decision_packet.v1",
        "packet_id": "worker.power",
        "scope": "power",
        "input_artifacts": [input_ref],
        "status": "complete",
        "confidence": "high",
        "decisions": [{
            "id": "u1",
            "exact_mpn": "DEMO-1",
            "outcome": "package and pin count match",
            "confidence": "high",
            "evidence_refs": [0],
        }],
        "failures": [],
        "evidence": [{
            "artifact_path": "workers/power/evidence.json",
            "artifact_sha256": digest(evidence),
            "locator": "page:17",
        }],
    }), encoding="utf-8")
    dispatch = root / "workers" / "power" / "dispatch.json"
    dispatch.write_text(json.dumps({
        "schema_version": "worker_dispatch.v1",
        "dispatch_id": "worker.power",
        "snapshot_sha256": "sha256:" + "1" * 64,
        "started_at": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat(),
        "deadline_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=60)).isoformat(),
        "scope_id": "power",
        "fork_mode": "none",
        "input_packet": input_ref,
        "output_packet": {
            "path": "workers/power/result.json",
            "schema_version": "component_decision_packet.v1",
            "max_bytes": max_bytes,
        },
        "failure_packet_path": "workers/power/failure.json",
        "run_record_path": "workers/power/run.json",
        "conversational_return": {"schema_version": "worker_receipt.v1", "max_bytes": 512},
    }), encoding="utf-8")
    packet_value = json.loads(packet.read_text())
    packet_value["dispatch_sha256"] = digest(dispatch)
    packet.write_text(json.dumps(packet_value), encoding="utf-8")
    return dispatch, packet, evidence


def setup_semantic_dispatch(root: Path) -> tuple[Path, Path, Path]:
    source = root / "semantic-input.json"
    source.write_text('{"snapshot":"frozen","anchors":["object.j1"]}', encoding="utf-8")
    stored = worker_protocol.store_artifact(source, root)
    input_ref = {"path": stored["path"], "sha256": stored["sha256"]}
    evidence = root / "workers" / "j1" / "evidence.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"source":"graph","objects":["J1","D1"]}', encoding="utf-8")
    packet = root / "workers" / "j1" / "result.json"
    packet.write_text(json.dumps({
        "schema_version": "semantic_recovery_packet.v1",
        "packet_id": "worker.semantic.j1",
        "scope": "semantic.anchor.object.j1",
        "input_artifacts": [input_ref],
        "status": "complete",
        "anchor": {
            "object_ref": "object.j1",
            "reference": "J1",
            "kind": "external_interface_connector",
        },
        "index": [{
            "kind": "interfaces",
            "json_pointer": "/results/interfaces/0",
            "status": "complete",
            "item_count": 1,
        }],
        "results": {"interfaces": [{"interface_id": "usb", "members": ["object.j1", "object.d1"]}]},
        "blockers": [],
        "evidence": [{
            "artifact_path": "workers/j1/evidence.json",
            "artifact_sha256": digest(evidence),
            "locator": "json:/objects",
        }],
    }), encoding="utf-8")
    dispatch = root / "workers" / "j1" / "dispatch.json"
    dispatch.write_text(json.dumps({
        "schema_version": "worker_dispatch.v1",
        "dispatch_id": "worker.semantic.j1",
        "snapshot_sha256": "sha256:" + "3" * 64,
        "started_at": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat(),
        "deadline_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=60)).isoformat(),
        "scope_id": "semantic.anchor.object.j1",
        "fork_mode": "none",
        "input_packet": input_ref,
        "output_packet": {
            "path": "workers/j1/result.json",
            "schema_version": "semantic_recovery_packet.v1",
            "max_bytes": 16384,
        },
        "failure_packet_path": "workers/j1/failure.json",
        "run_record_path": "workers/j1/run.json",
        "conversational_return": {"schema_version": "worker_receipt.v1", "max_bytes": 1024},
    }), encoding="utf-8")
    value = json.loads(packet.read_text())
    value["dispatch_sha256"] = digest(dispatch)
    packet.write_text(json.dumps(value), encoding="utf-8")
    return dispatch, packet, evidence


def test_content_addressed_store_reuses_one_copy(tmp_path: Path) -> None:
    source_a = tmp_path / "a" / "library-table.json"
    source_b = tmp_path / "b" / "library-table.json"
    source_a.parent.mkdir()
    source_b.parent.mkdir()
    source_a.write_text('{"libraries":["Device"]}', encoding="utf-8")
    source_b.write_bytes(source_a.read_bytes())

    first = worker_protocol.store_artifact(source_a, tmp_path / "shared")
    second = worker_protocol.store_artifact(source_b, tmp_path / "shared")

    assert first["path"] == second["path"]
    assert first["sha256"] == second["sha256"]
    assert first["reused"] is False
    assert second["reused"] is True
    assert len(list((tmp_path / "shared" / "objects").glob("*/*"))) == 1


def test_receipt_is_compact_and_run_record_keeps_observability(tmp_path: Path) -> None:
    dispatch, packet, evidence = setup_dispatch(tmp_path)
    dispatch_value = json.loads(dispatch.read_text())

    receipt = worker_protocol.build_receipt(
        dispatch,
        tmp_path,
        wall_time_ms=1234,
        tool_call_count=7,
    )

    assert set(receipt) == {"status", "packet_path", "packet_sha256", "finding_count", "blocking_count"}
    assert receipt["finding_count"] == 1
    assert receipt["blocking_count"] == 0
    assert len(json.dumps(receipt, separators=(",", ":")).encode()) <= 512
    run_record = json.loads((tmp_path / "workers" / "power" / "run.json").read_text())
    metrics = run_record["metrics"]
    assert (metrics["wall_time_ms"], metrics["tool_call_count"]) == (1234, 7)
    assert metrics["artifact_bytes"] == packet.stat().st_size + evidence.stat().st_size
    for schema_name, value in (
        ("worker_dispatch.v1.schema.json", dispatch_value),
        ("worker_receipt.v1.schema.json", receipt),
        ("worker_run_record.v1.schema.json", run_record),
    ):
        schema = json.loads((SKILL / "references" / "schemas" / schema_name).read_text())
        jsonschema.Draft202012Validator(schema).validate(value)


def test_dispatch_rejects_history_fork_and_receipt_rejects_oversize(tmp_path: Path) -> None:
    dispatch, packet, _ = setup_dispatch(tmp_path, max_bytes=1024)
    value = json.loads(dispatch.read_text())
    value["fork_mode"] = "all"
    assert 'fork_mode must be "none"' in worker_protocol.validate_dispatch(value, tmp_path)

    packet.write_text(packet.read_text() + " " * 1024, encoding="utf-8")
    with pytest.raises(ValueError, match="exceeds max_bytes"):
        worker_protocol.build_receipt(dispatch, tmp_path)


def test_non_semantic_dispatch_is_limited_to_four_kilobytes(tmp_path: Path) -> None:
    dispatch, _, _ = setup_dispatch(tmp_path, max_bytes=8192)

    assert any("at most 4096" in error
               for error in worker_protocol.validate_dispatch(
                   json.loads(dispatch.read_text()), tmp_path))


def test_wait_all_agents_returns_one_aggregate_receipt() -> None:
    receipts = [
        {"status": "complete", "packet_path": "workers/a/result.json"},
        {"status": "failed", "packet_path": "workers/b/failure.json"},
    ]
    with patch.object(worker_protocol, "settle_dispatch", side_effect=receipts) as settle:
        result = worker_protocol.wait_all_agents(
            [Path("workers/a/dispatch.json"), Path("workers/b/dispatch.json")],
            Path("/tmp/worker-artifacts"), timeout_seconds=0,
        )

    assert result["status"] == "complete"
    assert result["receipts"] == receipts
    assert result["pending_dispatches"] == []
    assert settle.call_count == 2


def test_receipt_measures_dispatch_wall_time_when_runtime_does_not_supply_it(tmp_path: Path) -> None:
    dispatch, _, _ = setup_dispatch(tmp_path)

    worker_protocol.build_receipt(dispatch, tmp_path)

    run_record = json.loads((tmp_path / "workers" / "power" / "run.json").read_text())
    assert isinstance(run_record["metrics"]["wall_time_ms"], int)
    assert run_record["metrics"]["wall_time_ms"] >= 0


def test_receipt_rejects_result_not_bound_to_dispatched_input(tmp_path: Path) -> None:
    dispatch, packet, _ = setup_dispatch(tmp_path)
    value = json.loads(packet.read_text())
    other = tmp_path / "other.json"
    other.write_text("{}", encoding="utf-8")
    value["input_artifacts"] = [{"path": "other.json", "sha256": digest(other)}]
    packet.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(ValueError, match="not bound to the dispatched input packet"):
        worker_protocol.build_receipt(dispatch, tmp_path)


def test_receipt_rejects_result_from_stale_dispatch(tmp_path: Path) -> None:
    dispatch, _, _ = setup_dispatch(tmp_path)
    value = json.loads(dispatch.read_text())
    value["snapshot_sha256"] = "sha256:" + "2" * 64
    dispatch.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(ValueError, match="not bound to the current dispatch"):
        worker_protocol.build_receipt(dispatch, tmp_path)


def test_semantic_worker_uses_same_compact_receipt_and_run_record_protocol(tmp_path: Path) -> None:
    dispatch, packet, evidence = setup_semantic_dispatch(tmp_path)

    receipt = worker_protocol.build_receipt(
        dispatch, tmp_path, wall_time_ms=800, input_tokens=1200, output_tokens=300, cached_tokens=900
    )

    assert receipt["finding_count"] == 1
    assert receipt["blocking_count"] == 0
    assert len(json.dumps(receipt, separators=(",", ":")).encode()) <= 1024
    run_record = json.loads((tmp_path / "workers/j1/run.json").read_text())
    metrics = run_record["metrics"]
    assert (metrics["input_tokens"], metrics["output_tokens"], metrics["cached_tokens"]) == (
        1200, 300, 900)
    assert metrics["artifact_bytes"] == packet.stat().st_size + evidence.stat().st_size
    semantic_schema = json.loads((
        SKILL / "references/schemas/semantic_recovery_packet.v1.schema.json"
    ).read_text())
    jsonschema.Draft202012Validator(semantic_schema).validate(json.loads(packet.read_text()))


def test_semantic_packet_slice_requires_receipt_hash_and_published_json_pointer(tmp_path: Path) -> None:
    dispatch, packet, _ = setup_semantic_dispatch(tmp_path)
    receipt = worker_protocol.build_receipt(dispatch, tmp_path)

    selected = worker_protocol.read_packet_slice(
        packet, receipt["packet_sha256"], "/results/interfaces/0", max_bytes=1024
    )

    assert selected["value"] == {"interface_id": "usb", "members": ["object.j1", "object.d1"]}
    with pytest.raises(ValueError, match="not published"):
        worker_protocol.read_packet_slice(packet, receipt["packet_sha256"], "/anchor")
    with pytest.raises(ValueError, match="hash mismatch"):
        worker_protocol.read_packet_slice(packet, "sha256:" + "0" * 64, "/index")


def test_semantic_packet_rejects_unindexed_result_and_oversize_index(tmp_path: Path) -> None:
    _, packet, _ = setup_semantic_dispatch(tmp_path)
    value = json.loads(packet.read_text())
    value["results"]["pcb_guidance"] = []

    errors = worker_protocol.semantic_worker_packet.validate_packet(value, tmp_path)

    assert "index must cover every and only published result kind" in errors

    value["index"] = [{
        "kind": "interfaces",
        "json_pointer": "/results/interfaces",
        "status": "complete",
        "item_count": 1,
        "padding": "x" * 4096,
    }]
    errors = worker_protocol.semantic_worker_packet.validate_packet(value, tmp_path)
    assert any("at most 4096 bytes" in error for error in errors)


def setup_findings_dispatch(root: Path) -> tuple[Path, Path, Path]:
    source = root / "pcb-input.json"
    source.write_text('{"snapshot":"frozen","board":"candidate.kicad_pcb"}', encoding="utf-8")
    stored = worker_protocol.store_artifact(source, root)
    input_ref = {"path": stored["path"], "sha256": stored["sha256"]}
    evidence = root / "workers" / "zone" / "evidence.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"islands":2}', encoding="utf-8")
    packet = root / "workers" / "zone" / "result.json"
    packet.write_text(json.dumps({
        "schema_version": "worker_findings_packet.v1",
        "packet_id": "worker.pcb.zone",
        "scope": "pcb.postfill.gnd",
        "scope_kind": "pcb_postfill_study",
        "input_artifacts": [input_ref],
        "status": "complete",
        "index": [{"kind": "findings", "json_pointer": "/results/findings/0",
                   "status": "complete", "item_count": 1}],
        "results": {"findings": [{"id": "zone.island.gnd", "severity": "should"}]},
        "blockers": [],
        "evidence": [{"artifact_path": "workers/zone/evidence.json",
                      "artifact_sha256": digest(evidence), "locator": "json:/islands"}],
    }), encoding="utf-8")
    dispatch = root / "workers" / "zone" / "dispatch.json"
    dispatch.write_text(json.dumps({
        "schema_version": "worker_dispatch.v1",
        "dispatch_id": "worker.pcb.zone",
        "snapshot_sha256": "sha256:" + "5" * 64,
        "started_at": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat(),
        "deadline_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=60)).isoformat(),
        "scope_id": "pcb.postfill.gnd",
        "fork_mode": "none",
        "input_packet": input_ref,
        "output_packet": {"path": "workers/zone/result.json",
                          "schema_version": "worker_findings_packet.v1", "max_bytes": 4096},
        "failure_packet_path": "workers/zone/failure.json",
        "run_record_path": "workers/zone/run.json",
        "conversational_return": {"schema_version": "worker_receipt.v1", "max_bytes": 1024},
    }), encoding="utf-8")
    value = json.loads(packet.read_text())
    value["dispatch_sha256"] = digest(dispatch)
    packet.write_text(json.dumps(value), encoding="utf-8")
    return dispatch, packet, evidence


def test_findings_worker_shares_the_compact_receipt_protocol(tmp_path: Path) -> None:
    """PCB analysis workers keep their output on disk and return only the bounded receipt."""
    dispatch, packet, _ = setup_findings_dispatch(tmp_path)

    receipt = worker_protocol.build_receipt(dispatch, tmp_path, wall_time_ms=500)

    assert receipt["finding_count"] == 1 and receipt["blocking_count"] == 0
    assert len(json.dumps(receipt, separators=(",", ":")).encode()) <= 1024
    schema = json.loads((
        SKILL / "references/schemas/worker_findings_packet.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(json.loads(packet.read_text()))
    dispatch_schema = json.loads((
        SKILL / "references/schemas/worker_dispatch.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(dispatch_schema).validate(json.loads(dispatch.read_text()))


def test_findings_packet_rejects_unknown_scope_kind_and_unindexed_results(tmp_path: Path) -> None:
    _, packet, _ = setup_findings_dispatch(tmp_path)
    value = json.loads(packet.read_text())
    value["scope_kind"] = "freeform"
    assert any("scope_kind" in error
               for error in worker_findings_packet.validate_packet(value, tmp_path))
    value["scope_kind"] = "pcb_postfill_study"
    value["results"]["measurements"] = [{"neck_mm": 0.2}]
    assert any("index must cover" in error
               for error in worker_findings_packet.validate_packet(value, tmp_path))


def test_settle_closes_missing_worker_as_hash_bound_failure(tmp_path: Path) -> None:
    dispatch, packet, _ = setup_dispatch(tmp_path)
    packet.unlink()
    value = json.loads(dispatch.read_text())
    value["deadline_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat()
    dispatch.write_text(json.dumps(value), encoding="utf-8")

    receipt = worker_protocol.settle_dispatch(dispatch, tmp_path, wall_time_ms=2200)

    assert receipt["status"] == "failed"
    assert receipt["packet_path"] == "workers/power/failure.json"
    failure = json.loads((tmp_path / "workers/power/failure.json").read_text())
    assert failure["failure_code"] == "deadline_exceeded"
    run_record = json.loads((tmp_path / "workers/power/run.json").read_text())
    assert run_record["status"] == "failed"
    assert run_record["failure"]["code"] == "deadline_exceeded"
    for schema_name, value in (
        ("worker_failure_packet.v1.schema.json", failure),
        ("worker_run_record.v1.schema.json", run_record),
    ):
        schema = json.loads((SKILL / "references" / "schemas" / schema_name).read_text())
        jsonschema.Draft202012Validator(schema).validate(value)


def test_settle_reports_not_ready_without_waiting(tmp_path: Path) -> None:
    dispatch, packet, _ = setup_dispatch(tmp_path)
    packet.unlink()
    with pytest.raises(ValueError, match="not ready"):
        worker_protocol.settle_dispatch(dispatch, tmp_path)
