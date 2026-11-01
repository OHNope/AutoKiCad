"""Cooperative lifecycle control for long-running PCB generation operations.

The MCP transport may stop waiting for a synchronous tool call without stopping the Python
worker.  This module gives generation code a small, durable control plane: operations have an
identity, a deadline, a cancellation event, progress, and an atomic receipt in the workspace.
The worker remains responsible for checking the guard at safe boundaries; no thread is forcefully
terminated while it owns a candidate transaction.

Only the owning process writes the receipt.  Another process (the ``kicad-auto-mcp call`` CLI)
cancels by creating the operation's cancel marker, which never goes away; the owner reads it at
every checkpoint, so a later receipt write can never undo a submitted cancel.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from .errors import KicadAutoError
from .fileio import write_json_atomic


OPERATION_SCHEMA = "pcb_generation_operation.v1"
TERMINAL_STATUSES = {"completed", "failed", "canceled"}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ACTIVE: dict[str, "OperationHandle"] = {}
_RECEIPTS: dict[str, Path] = {}
_LOCK = threading.RLock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cancel_marker(receipt_path: Path) -> Path:
    return receipt_path.with_suffix(".cancel")


def _safe_operation_id(value: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError("operation_id must contain only letters, numbers, '.', ':', '_' or '-' and be at most 128 characters")
    return value


class OperationCanceled(KicadAutoError):
    """Raised at a safe worker boundary when cancellation or the deadline is observed."""

    def __init__(self, operation_id: str, reason: str) -> None:
        self.operation_id = operation_id
        self.cancel_reason = reason
        super().__init__("operation_timeout" if reason == "timeout" else "operation_canceled",
                         f"PCB generation operation {operation_id} canceled: {reason}",
                         operation_id=operation_id, cancel_reason=reason)


class OperationHandle:
    """In-process state plus the durable receipt for one generation operation."""

    def __init__(self, operation_id: str, workspace: Path, kind: str,
                 max_runtime_ms: float | None, receipt_path: Path) -> None:
        self.operation_id = operation_id
        self.workspace = workspace
        self.kind = kind
        self.max_runtime_ms = max_runtime_ms
        self.receipt_path = receipt_path
        self.started_monotonic = time.monotonic()
        self.deadline = (
            self.started_monotonic + max_runtime_ms / 1000.0
            if max_runtime_ms is not None else None
        )
        self.cancel_event = threading.Event()
        self._last_persist = 0.0
        self.record: dict[str, Any] = {
            "schema_version": OPERATION_SCHEMA,
            "operation_id": operation_id,
            "kind": kind,
            "workspace": str(workspace),
            "status": "running",
            "max_runtime_ms": max_runtime_ms,
            "started_at": _utc_now(),
            "updated_at": _utc_now(),
            "stage": "queued",
            "progress": 0.0,
            "cancel_requested": False,
            "abort_reason": None,
            "receipt_path": str(receipt_path.relative_to(workspace)),
        }

    def _persist_locked(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_persist < 0.15:
            return
        self.record["updated_at"] = _utc_now()
        write_json_atomic(self.receipt_path, self.record)
        self._last_persist = now

    def _cancel_reason_locked(self) -> str | None:
        if not self.record["cancel_requested"] and _cancel_marker(self.receipt_path).is_file():
            self.record["cancel_requested"] = True
            self.record["abort_reason"] = "cancel_requested"
            self.cancel_event.set()
        if self.cancel_event.is_set() or self.record.get("cancel_requested"):
            return str(self.record.get("abort_reason") or "cancel_requested")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return "timeout"
        return None

    def checkpoint(self, stage: str, progress: float | None = None,
                   *, force_persist: bool = False) -> None:
        """Update progress and raise ``OperationCanceled`` at a safe boundary if needed."""
        with _LOCK:
            if self.record["status"] in TERMINAL_STATUSES:
                if self.record["status"] == "canceled":
                    raise OperationCanceled(self.operation_id,
                                            str(self.record.get("abort_reason") or "canceled"))
                return
            reason = self._cancel_reason_locked()
            if reason:
                self.record["status"] = "canceled"
                self.record["abort_reason"] = reason
                self.record["stage"] = "aborted"
                self.record["progress"] = min(1.0, max(0.0, float(progress))) if progress is not None else self.record.get("progress", 0.0)
                self._persist_locked(force=True)
                raise OperationCanceled(self.operation_id, reason)
            self.record["stage"] = str(stage)
            if progress is not None:
                self.record["progress"] = min(1.0, max(0.0, float(progress)))
            self._persist_locked(force=force_persist)

    def request_cancel(self, reason: str = "cancel_requested") -> dict[str, Any]:
        with _LOCK:
            if self.record["status"] in TERMINAL_STATUSES:
                return deepcopy(self.record)
            self.record["cancel_requested"] = True
            self.record["abort_reason"] = reason
            self.cancel_event.set()
            self._persist_locked(force=True)
            return deepcopy(self.record)

    def finish(self, status: str, *, reason: str | None = None,
               result_artifacts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"invalid terminal operation status: {status}")
        with _LOCK:
            # A cancellation request wins over a late success.  The caller must restore any
            # candidate transaction before marking the durable receipt terminal.
            if status == "completed" and self._cancel_reason_locked() is not None:
                self.record["status"] = "canceled"
                self.record["abort_reason"] = self.record.get("abort_reason") or "cancel_requested"
            if self.record["status"] == "canceled":
                status = "canceled"
                reason = reason or self.record.get("abort_reason") or "canceled"
            self.record["status"] = status
            self.record["stage"] = "completed" if status == "completed" else status
            self.record["progress"] = 1.0 if status == "completed" else self.record.get("progress", 0.0)
            self.record["elapsed_ms"] = round((time.monotonic() - self.started_monotonic) * 1000, 3)
            if reason is not None:
                self.record["abort_reason"] = reason
            if result_artifacts is not None:
                self.record["result_artifacts"] = result_artifacts
            self._persist_locked(force=True)
            if _ACTIVE.get(self.operation_id) is self:
                _ACTIVE.pop(self.operation_id, None)
            return deepcopy(self.record)

    def snapshot(self) -> dict[str, Any]:
        with _LOCK:
            return deepcopy(self.record)


def start_operation(workspace: Path, kind: str, operation_id: str | None = None,
                    max_runtime_ms: float | None = None) -> OperationHandle:
    root = workspace.expanduser().resolve()
    if max_runtime_ms is not None:
        if isinstance(max_runtime_ms, bool) or not isinstance(max_runtime_ms, (int, float)) or max_runtime_ms <= 0:
            raise ValueError("max_runtime_ms must be positive when supplied")
        max_runtime_ms = float(max_runtime_ms)
    operation_id = _safe_operation_id(operation_id) if operation_id else f"op-{uuid.uuid4().hex}"
    receipt_path = root / "operations" / f"{operation_id}.json"
    with _LOCK:
        if operation_id in _ACTIVE:
            raise ValueError(f"operation_id is already active: {operation_id}")
        if receipt_path.exists():
            try:
                previous = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                previous = {}
            if isinstance(previous, dict) and previous.get("status") not in TERMINAL_STATUSES:
                raise ValueError(f"operation_id is already active: {operation_id}")
            raise ValueError(f"operation_id has already been used: {operation_id}")
        handle = OperationHandle(operation_id, root, kind, max_runtime_ms, receipt_path)
        _ACTIVE[operation_id] = handle
        _RECEIPTS[operation_id] = receipt_path
        handle._persist_locked(force=True)
        return handle


def get_operation_status(operation_id: str, workspace: Path | None = None) -> dict[str, Any]:
    operation_id = _safe_operation_id(operation_id)
    with _LOCK:
        handle = _ACTIVE.get(operation_id)
        if handle is not None:
            return handle.snapshot()
    candidates: list[Path] = []
    if workspace is not None:
        candidates.append(workspace.expanduser().resolve() / "operations" / f"{operation_id}.json")
    else:
        with _LOCK:
            remembered = _RECEIPTS.get(operation_id)
        if remembered is not None:
            candidates.append(remembered)
    for path in candidates:
        if path.is_file():
            return _receipt_view(path)
    return {"schema_version": OPERATION_SCHEMA, "operation_id": operation_id,
            "status": "unknown", "message": "operation receipt was not found"}


def _receipt_view(path: Path) -> dict[str, Any]:
    """A receipt owned by another process, with a cancel it has not yet observed folded in."""
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("status") not in TERMINAL_STATUSES and _cancel_marker(path).is_file():
        document["cancel_requested"] = True
        document["abort_reason"] = document.get("abort_reason") or "cancel_requested"
    return document


def cancel_operation(operation_id: str, workspace: Path | None = None) -> dict[str, Any]:
    operation_id = _safe_operation_id(operation_id)
    with _LOCK:
        handle = _ACTIVE.get(operation_id)
        if handle is not None:
            return handle.request_cancel()
    if workspace is not None:
        path = workspace.expanduser().resolve() / "operations" / f"{operation_id}.json"
    else:
        with _LOCK:
            path = _RECEIPTS.get(operation_id)
    if path is not None and path.is_file():
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("status") not in TERMINAL_STATUSES:
            _cancel_marker(path).write_text(_utc_now(), encoding="utf-8")
            return _receipt_view(path)
        return document
    return {"schema_version": OPERATION_SCHEMA, "operation_id": operation_id,
            "status": "unknown", "message": "operation receipt was not found"}


def canceled_result(handle: OperationHandle, exc: OperationCanceled,
                    *, workspace: Path, message: str | None = None) -> dict[str, Any]:
    receipt = handle.finish("canceled", reason=exc.cancel_reason)
    return {
        "success": False,
        "status": "canceled",
        "operation_status": "canceled",
        "operation_id": handle.operation_id,
        "abort_reason": exc.cancel_reason,
        "message": message or str(exc),
        "workspace": str(workspace),
        "operation_receipt": {
            "artifact_id": f"operation:{handle.operation_id}",
            "path": receipt["receipt_path"],
            "workspace_relative_path": receipt["receipt_path"],
            "schema_version": OPERATION_SCHEMA,
        },
    }
