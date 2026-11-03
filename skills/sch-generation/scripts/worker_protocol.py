#!/usr/bin/env python3
"""Prepare and close bounded, hash-bound schematic worker dispatches."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import worker_packet
import semantic_worker_packet
import worker_findings_packet
import dataset_extraction_packet

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    digest_hex, file_sha256 as sha256, write_json_atomic as _write_json,
)
from worker_packet import safe_relative_path  # noqa: E402


HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
DISPATCH_SCHEMA = "worker_dispatch.v1"
RECEIPT_SCHEMA = "worker_receipt.v1"
RUN_RECORD_SCHEMA = "worker_run_record.v1"
FAILURE_PACKET_SCHEMA = "worker_failure_packet.v1"
RESULT_SCHEMAS = {"component_decision_packet.v1", "semantic_recovery_packet.v1",
                  "worker_findings_packet.v1", "dataset_extraction_packet.v1"}
NON_SEMANTIC_RESULT_SCHEMAS = {"component_decision_packet.v1", "worker_findings_packet.v1",
                               "dataset_extraction_packet.v1"}
WORKER_KINDS = {"deterministic", "preflight_low_reasoning", "semantic"}
MAX_NON_SEMANTIC_RESULT_BYTES = 4096
FAILURE_CODES = {"deadline_exceeded", "no_result", "invalid_result", "worker_failed", "cancelled"}


def _resolve(root: Path, relative: str) -> Path:
    candidate = (root / relative).resolve()
    candidate.relative_to(root.resolve())
    return candidate


def _artifact_errors(value: object, label: str, root: Path | None) -> list[str]:
    if not isinstance(value, dict):
        return [f"{label} must be an object"]
    errors: list[str] = []
    if set(value) != {"path", "sha256"}:
        errors.append(f"{label} must contain only path and sha256")
    path, digest = value.get("path"), value.get("sha256")
    if not safe_relative_path(path):
        errors.append(f"{label} has unsafe artifact path")
    if not isinstance(digest, str) or not HASH.fullmatch(digest):
        errors.append(f"{label} has invalid SHA-256")
    if root and not errors:
        try:
            candidate = _resolve(root, path)
        except ValueError:
            errors.append(f"{label} escapes artifact root")
        else:
            if not candidate.is_file():
                errors.append(f"{label} artifact is missing")
            elif sha256(candidate) != digest:
                errors.append(f"{label} artifact hash mismatch")
    return errors


def store_artifact(source: Path, artifact_root: Path) -> dict[str, Any]:
    """Store one immutable artifact once under its content hash."""
    source = source.expanduser().resolve()
    artifact_root = artifact_root.expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"artifact source is not a file: {source}")
    digest = sha256(source)
    hex_digest = digest_hex(digest)
    relative = Path("objects") / hex_digest[:2] / hex_digest
    destination = artifact_root / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    reused = destination.is_file()
    if reused:
        if sha256(destination) != digest:
            raise ValueError(f"content-addressed artifact is corrupt: {destination}")
    else:
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
                temp_path = Path(temp.name)
                with source.open("rb") as stream:
                    shutil.copyfileobj(stream, temp)
            os.replace(temp_path, destination)
        finally:
            if temp_path and temp_path.exists():
                temp_path.unlink()
    return {
        "path": relative.as_posix(),
        "sha256": digest,
        "bytes": destination.stat().st_size,
        "reused": reused,
    }


def validate_dispatch(dispatch: object, artifact_root: Path | None = None) -> list[str]:
    if not isinstance(dispatch, dict):
        return ["dispatch must be an object"]
    required = {
        "schema_version",
        "dispatch_id",
        "snapshot_sha256",
        "started_at",
        "deadline_at",
        "scope_id",
        "fork_mode",
        "input_packet",
        "output_packet",
        "failure_packet_path",
        "run_record_path",
        "conversational_return",
    }
    optional = {"worker_kind", "model_policy"}
    errors = [f"unknown dispatch fields: {sorted(set(dispatch) - required - optional)}"] if set(dispatch) - required - optional else []
    errors.extend(f"missing {key}" for key in required - set(dispatch))
    if dispatch.get("schema_version") != DISPATCH_SCHEMA:
        errors.append("unsupported dispatch schema_version")
    for key, limit in (("dispatch_id", 160), ("scope_id", 160)):
        value = dispatch.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            errors.append(f"{key} must be a non-empty string of at most {limit} characters")
    if not isinstance(dispatch.get("snapshot_sha256"), str) or not HASH.fullmatch(dispatch.get("snapshot_sha256", "")):
        errors.append("snapshot_sha256 must be a SHA-256")
    try:
        started_at = dt.datetime.fromisoformat(str(dispatch.get("started_at")))
        if started_at.tzinfo is None:
            raise ValueError
    except ValueError:
        errors.append("started_at must be a timezone-aware ISO-8601 timestamp")
    try:
        deadline_at = dt.datetime.fromisoformat(str(dispatch.get("deadline_at")))
        if deadline_at.tzinfo is None:
            raise ValueError
        if "started_at" in dispatch:
            started = dt.datetime.fromisoformat(str(dispatch["started_at"]))
            if started.tzinfo is not None and deadline_at <= started:
                errors.append("deadline_at must be later than started_at")
    except ValueError:
        errors.append("deadline_at must be a timezone-aware ISO-8601 timestamp later than started_at")
    if dispatch.get("fork_mode") != "none":
        errors.append('fork_mode must be "none"')
    errors.extend(_artifact_errors(dispatch.get("input_packet"), "input_packet", artifact_root))

    output = dispatch.get("output_packet")
    if not isinstance(output, dict):
        errors.append("output_packet must be an object")
    else:
        if set(output) != {"path", "schema_version", "max_bytes"}:
            errors.append("output_packet must contain only path, schema_version, and max_bytes")
        if not safe_relative_path(output.get("path")):
            errors.append("output_packet has unsafe path")
        if output.get("schema_version") not in RESULT_SCHEMAS:
            errors.append("output_packet has unsupported schema_version")
        max_bytes = output.get("max_bytes")
        if not isinstance(max_bytes, int) or not 1024 <= max_bytes <= 65536:
            errors.append("output_packet.max_bytes must be between 1024 and 65536")
        elif output.get("schema_version") in NON_SEMANTIC_RESULT_SCHEMAS and max_bytes > MAX_NON_SEMANTIC_RESULT_BYTES:
            errors.append(
                f"non-semantic worker output_packet.max_bytes must be at most {MAX_NON_SEMANTIC_RESULT_BYTES}"
            )

    worker_kind = dispatch.get("worker_kind")
    if worker_kind is not None and worker_kind not in WORKER_KINDS:
        errors.append("worker_kind is unsupported")
    model_policy = dispatch.get("model_policy")
    if model_policy is not None:
        if not isinstance(model_policy, dict) or set(model_policy) != {"provider", "reasoning_effort"}:
            errors.append("model_policy must contain only provider and reasoning_effort")
        else:
            if model_policy.get("provider") not in {"non_llm", "llm"}:
                errors.append("model_policy.provider is unsupported")
            if model_policy.get("reasoning_effort") not in {"none", "low", "high"}:
                errors.append("model_policy.reasoning_effort is unsupported")
            expected = {
                "deterministic": ("non_llm", "none"),
                "preflight_low_reasoning": ("llm", "low"),
                "semantic": ("llm", "high"),
            }.get(worker_kind)
            if expected and (model_policy.get("provider"), model_policy.get("reasoning_effort")) != expected:
                errors.append("model_policy does not match worker_kind")

    if not safe_relative_path(dispatch.get("run_record_path")):
        errors.append("run_record_path has unsafe path")
    if not safe_relative_path(dispatch.get("failure_packet_path")):
        errors.append("failure_packet_path has unsafe path")
    elif dispatch.get("failure_packet_path") == (dispatch.get("output_packet") or {}).get("path"):
        errors.append("failure_packet_path must differ from output_packet.path")
    conversational = dispatch.get("conversational_return")
    if not isinstance(conversational, dict):
        errors.append("conversational_return must be an object")
    else:
        if set(conversational) != {"schema_version", "max_bytes"}:
            errors.append("conversational_return must contain only schema_version and max_bytes")
        if conversational.get("schema_version") != RECEIPT_SCHEMA:
            errors.append("conversational_return has unsupported schema_version")
        if not isinstance(conversational.get("max_bytes"), int) or not 256 <= conversational.get("max_bytes", 0) <= 1024:
            errors.append("conversational_return.max_bytes must be between 256 and 1024")
    return errors


def _artifact_bytes(packet_path: Path, packet: dict[str, Any], artifact_root: Path) -> int:
    total = packet_path.stat().st_size
    seen = {packet_path.resolve()}
    for item in packet.get("evidence", []):
        candidate = _resolve(artifact_root, item["artifact_path"])
        if candidate not in seen:
            total += candidate.stat().st_size
            seen.add(candidate)
    return total


def _validate_result_packet(packet: object, schema_version: str, artifact_root: Path) -> list[str]:
    if schema_version == "component_decision_packet.v1":
        return worker_packet.validate_packet(packet, artifact_root)
    if schema_version == "semantic_recovery_packet.v1":
        return semantic_worker_packet.validate_packet(packet, artifact_root)
    if schema_version == "worker_findings_packet.v1":
        return worker_findings_packet.validate_packet(packet, artifact_root)
    if schema_version == "dataset_extraction_packet.v1":
        return dataset_extraction_packet.validate_packet(packet, artifact_root)
    return ["unsupported result packet schema_version"]


def _failure_packet_errors(
    packet: object,
    dispatch: dict[str, Any],
    artifact_root: Path,
    dispatch_digest: str,
) -> list[str]:
    if not isinstance(packet, dict):
        return ["failure packet must be an object"]
    allowed = {
        "schema_version", "packet_id", "dispatch_sha256", "scope", "input_artifacts",
        "status", "failure_code", "reason", "observed_at", "expected_schema",
        "observed_output",
    }
    errors = [f"unknown failure packet fields: {sorted(set(packet) - allowed)}"] if set(packet) - allowed else []
    errors.extend(f"missing failure packet field: {key}" for key in {
        "schema_version", "packet_id", "dispatch_sha256", "scope", "input_artifacts",
        "status", "failure_code", "reason", "observed_at", "expected_schema",
    } - set(packet))
    if packet.get("schema_version") != FAILURE_PACKET_SCHEMA:
        errors.append("unsupported failure packet schema_version")
    if packet.get("packet_id") != dispatch.get("dispatch_id") + ".failure":
        errors.append("failure packet_id does not match dispatch_id")
    if packet.get("dispatch_sha256") != dispatch_digest:
        errors.append("failure packet is not bound to the current dispatch")
    if packet.get("scope") != dispatch.get("scope_id"):
        errors.append("failure packet scope does not match scope_id")
    if packet.get("status") != "failed":
        errors.append("failure packet status must be failed")
    if packet.get("failure_code") not in FAILURE_CODES:
        errors.append("failure packet failure_code is unsupported")
    if not isinstance(packet.get("reason"), str) or not packet["reason"].strip() or len(packet["reason"]) > 480:
        errors.append("failure packet reason must be a bounded string")
    try:
        observed_at = dt.datetime.fromisoformat(str(packet.get("observed_at")))
        if observed_at.tzinfo is None:
            raise ValueError
    except ValueError:
        errors.append("failure packet observed_at must be timezone-aware")
    if packet.get("expected_schema") != dispatch.get("output_packet", {}).get("schema_version"):
        errors.append("failure packet expected_schema does not match output packet")
    if dispatch.get("input_packet") not in packet.get("input_artifacts", []):
        errors.append("failure packet is not bound to the dispatched input packet")
    observed_output = packet.get("observed_output")
    if observed_output is not None:
        errors.extend(_artifact_errors(observed_output, "observed_output", artifact_root))
    return errors


def _result_counts(packet: dict[str, Any], schema_version: str) -> tuple[int, int]:
    if schema_version == "component_decision_packet.v1":
        blocking = len(packet["failures"])
        return len(packet["decisions"]) + blocking, blocking
    if schema_version == "worker_findings_packet.v1":
        return worker_findings_packet.result_counts(packet)
    if schema_version == "dataset_extraction_packet.v1":
        return dataset_extraction_packet.result_counts(packet)
    return semantic_worker_packet.result_counts(packet)


def _validate_metrics(values: dict[str, int | None]) -> None:
    for name, value in values.items():
        if value is not None and (not isinstance(value, int) or value < 0):
            raise ValueError(f"{name} must be a non-negative integer when supplied")


def _elapsed_ms(dispatch: dict[str, Any], wall_time_ms: int | None) -> int:
    if wall_time_ms is not None:
        return wall_time_ms
    started_at = dt.datetime.fromisoformat(dispatch["started_at"])
    return max(0, int((dt.datetime.now(dt.timezone.utc) - started_at).total_seconds() * 1000))


def _failure_receipt(
    path: Path, packet: dict[str, Any], dispatch: dict[str, Any], path_value: str | None = None,
) -> dict[str, Any]:
    receipt = {
        "status": "failed",
        "packet_path": path_value or str(path),
        "packet_sha256": sha256(path),
        "finding_count": 1,
        "blocking_count": 1,
    }
    encoded = json.dumps(receipt, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > dispatch["conversational_return"]["max_bytes"]:
        raise ValueError("worker failure receipt exceeds conversational_return.max_bytes")
    return receipt


def close_failure(
    dispatch_path: Path,
    artifact_root: Path,
    *,
    failure_code: str,
    reason: str,
    allow_early: bool = False,
    wall_time_ms: int | None = None,
    tool_call_count: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cached_tokens: int | None = None,
) -> dict[str, Any]:
    """Close a dispatch with a durable failure packet when no valid result arrived.

    A timeout is never represented by an absent file. The failure packet is hash-bound to the
    dispatch and input, and the normal five-field receipt remains available to the orchestrator.
    """
    artifact_root = artifact_root.expanduser().resolve()
    dispatch_path = dispatch_path.expanduser().resolve()
    dispatch = json.loads(dispatch_path.read_text(encoding="utf-8"))
    errors = validate_dispatch(dispatch, artifact_root)
    if errors:
        raise ValueError("; ".join(errors))
    if failure_code not in FAILURE_CODES:
        raise ValueError(f"unsupported worker failure_code: {failure_code}")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 480:
        raise ValueError("worker failure reason must be a non-empty string of at most 480 characters")
    _validate_metrics({
        "wall_time_ms": wall_time_ms, "tool_call_count": tool_call_count,
        "input_tokens": input_tokens, "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
    })
    now = dt.datetime.now(dt.timezone.utc)
    deadline = dt.datetime.fromisoformat(dispatch["deadline_at"])
    if not allow_early and now < deadline:
        raise ValueError(f"worker deadline has not elapsed: {dispatch['deadline_at']}")

    failure_path = _resolve(artifact_root, dispatch["failure_packet_path"])
    dispatch_digest = sha256(dispatch_path)
    if failure_path.is_file():
        packet = json.loads(failure_path.read_text(encoding="utf-8"))
        packet_errors = _failure_packet_errors(packet, dispatch, artifact_root, dispatch_digest)
        if packet_errors:
            raise ValueError("; ".join(packet_errors))
        return _failure_receipt(failure_path, packet, dispatch, dispatch["failure_packet_path"])

    output = dispatch["output_packet"]
    output_path = _resolve(artifact_root, output["path"])
    observed_output = None
    if output_path.is_file():
        observed_output = {
            "path": output["path"], "sha256": sha256(output_path),
        }
    packet: dict[str, Any] = {
        "schema_version": FAILURE_PACKET_SCHEMA,
        "packet_id": dispatch["dispatch_id"] + ".failure",
        "dispatch_sha256": dispatch_digest,
        "scope": dispatch["scope_id"],
        "input_artifacts": [dispatch["input_packet"]],
        "status": "failed",
        "failure_code": failure_code,
        "reason": reason,
        "observed_at": now.isoformat(),
        "expected_schema": output["schema_version"],
    }
    if observed_output:
        packet["observed_output"] = observed_output
    _write_json(failure_path, packet)
    packet_errors = _failure_packet_errors(packet, dispatch, artifact_root, dispatch_digest)
    if packet_errors:
        raise ValueError("; ".join(packet_errors))
    receipt = _failure_receipt(failure_path, packet, dispatch, dispatch["failure_packet_path"])
    elapsed = _elapsed_ms(dispatch, wall_time_ms)
    run_record = {
        "schema_version": RUN_RECORD_SCHEMA,
        "dispatch_id": dispatch["dispatch_id"],
        "dispatch_sha256": dispatch_digest,
        "snapshot_sha256": dispatch["snapshot_sha256"],
        "status": "failed",
        "packet": {
            "path": dispatch["failure_packet_path"],
            "sha256": receipt["packet_sha256"],
            "bytes": failure_path.stat().st_size,
        },
        "failure": {"code": failure_code, "reason": reason},
        "metrics": {
            "fork_mode": dispatch["fork_mode"], "wall_time_ms": elapsed,
            "artifact_bytes": failure_path.stat().st_size,
            "tool_call_count": tool_call_count, "input_tokens": input_tokens,
            "output_tokens": output_tokens, "cached_tokens": cached_tokens,
        },
        "finding_count": 1,
        "blocking_count": 1,
    }
    _write_json(_resolve(artifact_root, dispatch["run_record_path"]), run_record)
    return receipt


def settle_dispatch(
    dispatch_path: Path,
    artifact_root: Path,
    **metrics: int | None,
) -> dict[str, Any]:
    """Return a result receipt or close a dispatch after its bounded deadline.

    This is the runner-facing polling entry point. It never waits; callers may invoke it once
    after their bounded wait and receive an explicit not-ready error or a durable failure receipt.
    """
    dispatch_value = json.loads(dispatch_path.read_text(encoding="utf-8"))
    errors = validate_dispatch(dispatch_value, artifact_root.expanduser().resolve())
    if errors:
        raise ValueError("; ".join(errors))
    output_path = _resolve(artifact_root.expanduser().resolve(), dispatch_value["output_packet"]["path"])
    if output_path.is_file():
        try:
            return build_receipt(dispatch_path, artifact_root, **metrics)
        except ValueError as exc:
            deadline = dt.datetime.fromisoformat(dispatch_value["deadline_at"])
            if dt.datetime.now(dt.timezone.utc) < deadline:
                raise ValueError(f"worker result is invalid before deadline: {exc}") from exc
            return close_failure(
                dispatch_path, artifact_root, failure_code="invalid_result",
                reason=f"Worker output did not satisfy the result contract: {exc}",
                allow_early=True, **metrics,
            )
    failure_path = _resolve(artifact_root.expanduser().resolve(), dispatch_value["failure_packet_path"])
    if failure_path.is_file():
        packet = json.loads(failure_path.read_text(encoding="utf-8"))
        errors = _failure_packet_errors(
            packet, dispatch_value, artifact_root.expanduser().resolve(), sha256(dispatch_path.expanduser().resolve())
        )
        if errors:
            raise ValueError("; ".join(errors))
        return _failure_receipt(failure_path, packet, dispatch_value, dispatch_value["failure_packet_path"])
    deadline = dt.datetime.fromisoformat(dispatch_value["deadline_at"])
    if dt.datetime.now(dt.timezone.utc) < deadline:
        raise ValueError(f"worker result not ready; retry after {dispatch_value['deadline_at']}")
    return close_failure(
        dispatch_path, artifact_root, failure_code="deadline_exceeded",
        reason="Worker did not publish a valid result packet before the dispatch deadline.",
        allow_early=True, **metrics,
    )


def wait_all_agents(
    dispatch_paths: list[Path],
    artifact_root: Path,
    *,
    timeout_seconds: float = 60.0,
    poll_interval_ms: int = 50,
    metrics_by_dispatch: dict[str, dict[str, int | None]] | None = None,
) -> dict[str, Any]:
    """Wait for a group of dispatches and settle them through one orchestration boundary.

    Callers submit all dispatch paths once and receive one aggregate result.  A not-ready worker is
    kept internal to this loop; callers do not need to poll each worker independently.  The
    function never sleeps for more than half a second and returns pending paths if its caller-set
    timeout expires before a worker deadline.
    """
    if not isinstance(dispatch_paths, list) or not dispatch_paths:
        raise ValueError("wait_all_agents requires at least one dispatch path")
    if timeout_seconds < 0:
        raise ValueError("timeout_seconds must be non-negative")
    if not isinstance(poll_interval_ms, int) or not 0 <= poll_interval_ms <= 500:
        raise ValueError("poll_interval_ms must be between 0 and 500")
    normalized = [Path(path).expanduser().resolve() for path in dispatch_paths]
    if len(set(normalized)) != len(normalized):
        raise ValueError("wait_all_agents does not accept duplicate dispatch paths")
    pending = list(normalized)
    receipts: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    deadline = time.monotonic() + timeout_seconds
    while pending:
        next_pending: list[Path] = []
        for dispatch_path in pending:
            metrics = (metrics_by_dispatch or {}).get(str(dispatch_path), {})
            try:
                receipts.append(settle_dispatch(dispatch_path, artifact_root, **metrics))
            except ValueError as exc:
                if "worker result not ready" in str(exc):
                    next_pending.append(dispatch_path)
                else:
                    raise
        pending = next_pending
        if not pending:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(min(poll_interval_ms / 1000, 0.5, max(0, deadline - time.monotonic())))
    return {
        "status": "complete" if not pending else "timeout",
        "receipts": receipts,
        "pending_dispatches": [str(path) for path in pending],
        "errors": errors,
    }


def _decode_json_pointer_token(token: str) -> str:
    if "~" in token:
        index = 0
        while index < len(token):
            if token[index] == "~" and (index + 1 >= len(token) or token[index + 1] not in "01"):
                raise ValueError("json pointer contains an invalid escape")
            index += 2 if token[index] == "~" else 1
    return token.replace("~1", "/").replace("~0", "~")


def read_packet_slice(
    packet_path: Path,
    expected_sha256: str,
    pointer: str,
    *,
    max_bytes: int = 4096,
) -> dict[str, Any]:
    """Read one indexed RFC 6901 slice after verifying the packet content hash."""
    packet_path = packet_path.expanduser().resolve()
    if not worker_packet.HASH.fullmatch(expected_sha256):
        raise ValueError("expected packet SHA-256 is invalid")
    if sha256(packet_path) != expected_sha256:
        raise ValueError("worker packet hash mismatch")
    if not isinstance(max_bytes, int) or not 256 <= max_bytes <= 4096:
        raise ValueError("max_bytes must be between 256 and 4096")
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    allowed_pointers = {"/index"}
    allowed_pointers.update(
        item.get("json_pointer") for item in packet.get("index", []) if isinstance(item, dict)
    )
    if pointer not in allowed_pointers:
        raise ValueError("json pointer is not published in the packet index")
    value: Any = packet
    for raw_token in pointer.split("/")[1:]:
        token = _decode_json_pointer_token(raw_token)
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list) and token.isdigit() and int(token) < len(value):
            value = value[int(token)]
        else:
            raise ValueError("json pointer does not resolve")
    result = {"packet_sha256": expected_sha256, "json_pointer": pointer, "value": value}
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > max_bytes:
        raise ValueError("selected packet slice exceeds max_bytes")
    return result


def build_receipt(
    dispatch_path: Path,
    artifact_root: Path,
    *,
    wall_time_ms: int | None = None,
    tool_call_count: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cached_tokens: int | None = None,
) -> dict[str, Any]:
    """Validate a worker result, persist its metrics, and return only a compact receipt."""
    artifact_root = artifact_root.expanduser().resolve()
    dispatch_path = dispatch_path.expanduser().resolve()
    dispatch = json.loads(dispatch_path.read_text(encoding="utf-8"))
    errors = validate_dispatch(dispatch, artifact_root)
    if errors:
        raise ValueError("; ".join(errors))

    output = dispatch["output_packet"]
    packet_path = _resolve(artifact_root, output["path"])
    if not packet_path.is_file():
        raise ValueError("worker output packet is missing")
    packet_bytes = packet_path.stat().st_size
    if packet_bytes > output["max_bytes"]:
        raise ValueError(f"worker output packet exceeds max_bytes: {packet_bytes} > {output['max_bytes']}")
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    packet_errors = _validate_result_packet(packet, output["schema_version"], artifact_root)
    if packet_errors:
        raise ValueError("; ".join(packet_errors))
    if packet.get("packet_id") != dispatch["dispatch_id"]:
        raise ValueError("worker output packet_id does not match dispatch_id")
    if packet.get("dispatch_sha256") != sha256(dispatch_path):
        raise ValueError("worker output is not bound to the current dispatch")
    if packet.get("scope") != dispatch["scope_id"]:
        raise ValueError("worker output scope does not match scope_id")
    if dispatch["input_packet"] not in packet.get("input_artifacts", []):
        raise ValueError("worker output is not bound to the dispatched input packet")

    for name, value in (
        ("wall_time_ms", wall_time_ms),
        ("tool_call_count", tool_call_count),
        ("input_tokens", input_tokens),
        ("output_tokens", output_tokens),
        ("cached_tokens", cached_tokens),
    ):
        if value is not None and (not isinstance(value, int) or value < 0):
            raise ValueError(f"{name} must be a non-negative integer when supplied")
    if wall_time_ms is None:
        started_at = dt.datetime.fromisoformat(dispatch["started_at"])
        wall_time_ms = max(0, int(
            (dt.datetime.now(dt.timezone.utc) - started_at).total_seconds() * 1000
        ))

    finding_count, blocking_count = _result_counts(packet, output["schema_version"])
    receipt = {
        "status": packet["status"],
        "packet_path": output["path"],
        "packet_sha256": sha256(packet_path),
        "finding_count": finding_count,
        "blocking_count": blocking_count,
    }
    encoded_receipt = json.dumps(receipt, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded_receipt) > dispatch["conversational_return"]["max_bytes"]:
        raise ValueError("worker receipt exceeds conversational_return.max_bytes")

    run_record = {
        "schema_version": RUN_RECORD_SCHEMA,
        "dispatch_id": dispatch["dispatch_id"],
        "dispatch_sha256": sha256(dispatch_path),
        "snapshot_sha256": dispatch["snapshot_sha256"],
        "status": packet["status"],
        "packet": {
            "path": output["path"],
            "sha256": receipt["packet_sha256"],
            "bytes": packet_bytes,
        },
        "finding_count": receipt["finding_count"],
        "blocking_count": receipt["blocking_count"],
        "metrics": {
            "fork_mode": dispatch["fork_mode"],
            "wall_time_ms": wall_time_ms,
            "artifact_bytes": _artifact_bytes(packet_path, packet, artifact_root),
            "tool_call_count": tool_call_count,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
        },
    }
    run_record_path = _resolve(artifact_root, dispatch["run_record_path"])
    _write_json(run_record_path, run_record)
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    store_parser = subparsers.add_parser("store", help="store one immutable shared artifact by SHA-256")
    store_parser.add_argument("source", type=Path)
    store_parser.add_argument("--artifact-root", required=True, type=Path)

    validate_parser = subparsers.add_parser("validate-dispatch", help="validate a worker dispatch")
    validate_parser.add_argument("dispatch", type=Path)
    validate_parser.add_argument("--artifact-root", required=True, type=Path)

    receipt_parser = subparsers.add_parser("receipt", help="validate output and emit the compact final receipt")
    receipt_parser.add_argument("dispatch", type=Path)
    receipt_parser.add_argument("--artifact-root", required=True, type=Path)
    receipt_parser.add_argument("--wall-time-ms", type=int)
    receipt_parser.add_argument("--tool-call-count", type=int)
    receipt_parser.add_argument("--input-tokens", type=int)
    receipt_parser.add_argument("--output-tokens", type=int)
    receipt_parser.add_argument("--cached-tokens", type=int)

    settle_parser = subparsers.add_parser(
        "settle", help="return a result receipt or close a missing/invalid result after its deadline"
    )
    settle_parser.add_argument("dispatch", type=Path)
    settle_parser.add_argument("--artifact-root", required=True, type=Path)
    settle_parser.add_argument("--wall-time-ms", type=int)
    settle_parser.add_argument("--tool-call-count", type=int)
    settle_parser.add_argument("--input-tokens", type=int)
    settle_parser.add_argument("--output-tokens", type=int)
    settle_parser.add_argument("--cached-tokens", type=int)

    fail_parser = subparsers.add_parser(
        "fail", help="close a worker dispatch with an explicit worker failure packet"
    )
    fail_parser.add_argument("dispatch", type=Path)
    fail_parser.add_argument("--artifact-root", required=True, type=Path)
    fail_parser.add_argument("--reason", required=True)
    fail_parser.add_argument("--failure-code", choices=sorted(FAILURE_CODES - {"deadline_exceeded", "invalid_result"}), default="worker_failed")
    fail_parser.add_argument("--wall-time-ms", type=int)
    fail_parser.add_argument("--tool-call-count", type=int)
    fail_parser.add_argument("--input-tokens", type=int)
    fail_parser.add_argument("--output-tokens", type=int)
    fail_parser.add_argument("--cached-tokens", type=int)

    wait_parser = subparsers.add_parser(
        "wait-all", help="wait for a group of dispatches and return one aggregate receipt"
    )
    wait_parser.add_argument("dispatch", nargs="+", type=Path)
    wait_parser.add_argument("--artifact-root", required=True, type=Path)
    wait_parser.add_argument("--timeout-seconds", type=float, default=60.0)
    wait_parser.add_argument("--poll-interval-ms", type=int, default=50)

    slice_parser = subparsers.add_parser(
        "read-slice", help="read one indexed JSON Pointer slice from a hash-verified worker packet"
    )
    slice_parser.add_argument("packet", type=Path)
    slice_parser.add_argument("--sha256", required=True)
    slice_parser.add_argument("--pointer", required=True)
    slice_parser.add_argument("--max-bytes", type=int, default=4096)

    args = parser.parse_args()
    if args.command == "store":
        output = store_artifact(args.source, args.artifact_root)
    elif args.command == "validate-dispatch":
        dispatch = json.loads(args.dispatch.read_text(encoding="utf-8"))
        errors = validate_dispatch(dispatch, args.artifact_root.expanduser().resolve())
        output = {"valid": not errors, "dispatch": str(args.dispatch.expanduser().resolve()), "errors": errors}
        print(json.dumps(output, ensure_ascii=False))
        return 0 if not errors else 2
    elif args.command == "receipt":
        output = build_receipt(
            args.dispatch,
            args.artifact_root,
            wall_time_ms=args.wall_time_ms,
            tool_call_count=args.tool_call_count,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            cached_tokens=args.cached_tokens,
        )
    elif args.command == "settle":
        output = settle_dispatch(
            args.dispatch, args.artifact_root,
            wall_time_ms=args.wall_time_ms, tool_call_count=args.tool_call_count,
            input_tokens=args.input_tokens, output_tokens=args.output_tokens,
            cached_tokens=args.cached_tokens,
        )
    elif args.command == "fail":
        output = close_failure(
            args.dispatch, args.artifact_root, failure_code=args.failure_code,
            reason=args.reason, allow_early=True,
            wall_time_ms=args.wall_time_ms, tool_call_count=args.tool_call_count,
            input_tokens=args.input_tokens, output_tokens=args.output_tokens,
            cached_tokens=args.cached_tokens,
        )
    elif args.command == "wait-all":
        output = wait_all_agents(
            args.dispatch, args.artifact_root,
            timeout_seconds=args.timeout_seconds, poll_interval_ms=args.poll_interval_ms,
        )
    else:
        output = read_packet_slice(
            args.packet, args.sha256, args.pointer, max_bytes=args.max_bytes
        )
    print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)
