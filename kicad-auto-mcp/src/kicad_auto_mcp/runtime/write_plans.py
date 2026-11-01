"""Server-issued write plans: validate a batch payload once, then apply it by reference.

A batch mutation is normally validated with ``dry_run=true`` and then applied with an identical
payload.  Resending the payload costs the caller its full size a second time and only proves that
the caller *claims* the two payloads match.  A write plan records the validated operations under a
content-addressed ``plan_id``; the apply call references that ID, and the server re-checks the
snapshot binding itself.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable
from ..core.errors import KicadAutoError
from ..core.hash_utils import canonical_json_bytes, file_sha256
from ..core.fileio import write_bytes_atomic
from ..core.outcome import ApplyOutcome


WRITE_PLAN_SCHEMA = "schematic_write_plan.v1"


class WritePlanError(KicadAutoError, ValueError):
    """A referenced write plan is missing, mis-bound, stale, or already consumed."""

    def __init__(self, code: str, message: str, *, expected: str | None = None,
                 current: str | None = None) -> None:
        self.expected = expected
        self.current = current
        super().__init__(code, message, expected=expected, current=current)


def _plan_root(path: Path) -> Path:
    root = path.parent / ".kicad-auto" / "write-plans"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_plan_file(target: Path, payload: dict[str, Any]) -> None:
    write_bytes_atomic(target, canonical_json_bytes(payload) + b"\n")


def persist_write_plan(path: Path, kind: str, operations: list[dict[str, Any]],
                       snapshot_sha256: str, *,
                       metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record validated operations so the matching apply call can reference them by ID.

    The plan ID is the digest of the binding itself, so an identical batch validated against an
    identical schematic snapshot is the same plan rather than a new one.
    """
    resolved = str(path.resolve())
    binding = {"schema_version": WRITE_PLAN_SCHEMA, "kind": kind, "schematic_path": resolved,
               "base_snapshot_sha256": snapshot_sha256, "operations": operations}
    plan_id = hashlib.sha256(canonical_json_bytes(binding)).hexdigest()
    target = _plan_root(path) / f"{plan_id}.json"
    if not target.exists():
        _write_plan_file(target, {**binding, "plan_id": plan_id, "state": "validated",
                                    "metadata": metadata or {}})
    return {"plan_id": plan_id, "operation_count": len(operations),
            "base_snapshot_sha256": snapshot_sha256}


def load_write_plan(path: Path, plan_id: str, kind: str, current_snapshot_sha256: str) -> dict[str, Any]:
    """Return a validated plan bound to this schematic, kind and current snapshot, or raise."""
    identifier = str(plan_id or "")
    if len(identifier) != 64 or any(character not in "0123456789abcdef" for character in identifier):
        raise WritePlanError("invalid_write_plan_id", "plan_id must be a 64-character hex digest")
    record_path = _plan_root(path) / f"{identifier}.json"
    if not record_path.is_file():
        raise WritePlanError(
            "write_plan_not_found",
            f"no validated write plan {identifier}; re-run the dry run to obtain a fresh plan_id",
        )
    plan = json.loads(record_path.read_text(encoding="utf-8"))
    if (plan.get("schema_version") != WRITE_PLAN_SCHEMA or plan.get("kind") != kind
            or plan.get("schematic_path") != str(path.resolve())):
        raise WritePlanError(
            "write_plan_binding_mismatch",
            f"write plan {identifier} is not bound to {kind} on this schematic",
        )
    if plan.get("state") != "validated":
        raise WritePlanError(
            "write_plan_already_applied",
            f"write plan {identifier} was already applied; re-run the dry run for a new plan",
        )
    if plan.get("base_snapshot_sha256") != current_snapshot_sha256:
        raise WritePlanError(
            "stale_write_plan",
            "schematic changed since the plan was validated; refresh the snapshot and re-run the dry run",
            expected=plan.get("base_snapshot_sha256"), current=current_snapshot_sha256,
        )
    return plan


def consume_write_plan(path: Path, plan_id: str, receipt: dict[str, Any]) -> None:
    """Mark a plan applied so the same validated batch can never be written twice."""
    record_path = _plan_root(path) / f"{plan_id}.json"
    if not record_path.is_file():
        return
    plan = json.loads(record_path.read_text(encoding="utf-8"))
    plan["state"] = "applied"
    plan["receipt"] = receipt
    _write_plan_file(record_path, plan)


def applied_write_plans(path: Path, kind: str) -> list[dict[str, Any]]:
    """Plans of ``kind`` already applied to this schematic, most recently written first.

    A tool reads these to recognise objects it drew itself, such as a local capacitor wire it may
    later redraw; an object without such a record is never treated as tool-owned.
    """
    root = path.parent / ".kicad-auto" / "write-plans"
    if not root.is_dir():
        return []
    resolved = str(path.resolve())
    found: list[tuple[float, dict[str, Any]]] = []
    for record in root.glob("*.json"):
        try:
            plan = json.loads(record.read_text(encoding="utf-8"))
            mtime = record.stat().st_mtime
        except (OSError, ValueError):
            continue
        if (isinstance(plan, dict) and plan.get("kind") == kind and plan.get("state") == "applied"
                and plan.get("schematic_path") == resolved):
            found.append((mtime, plan))
    return [plan for _, plan in sorted(found, key=lambda item: item[0], reverse=True)]


def record_dry_run_plan(outcome: ApplyOutcome, path: Path, kind: str,
                        operations: list[dict[str, Any]], *, preserve_topology: bool,
                        validation_level: str = "fast", accept_new_findings: bool = False,
                        metadata: dict[str, Any] | None = None) -> ApplyOutcome:
    """Give a previewed single write the ``plan_id`` its apply references (``detail.plan_id``).

    The plan stores the exact native operations and verification options the preview validated,
    so the apply replays them against the same snapshot instead of re-deriving them.
    """
    if outcome.status != "previewed":
        return outcome
    record = persist_write_plan(
        path, kind, operations, outcome.subject.state["schematic"],
        metadata={**(metadata or {}), "write_options": {
            "preserve_topology": preserve_topology, "validation_level": validation_level,
            "accept_new_findings": accept_new_findings,
        }},
    )
    outcome.detail["plan_id"] = record["plan_id"]
    return outcome


def plan_write_options(plan: dict[str, Any]) -> dict[str, Any]:
    """Keyword arguments that replay a loaded plan through ``write_schematic``."""
    options = (plan.get("metadata") or {}).get("write_options") or {}
    return {"preserve_topology": bool(options.get("preserve_topology")),
            "validation_level": options.get("validation_level") or "fast",
            "accept_new_findings": bool(options.get("accept_new_findings")),
            "expected_snapshot_sha256": plan["base_snapshot_sha256"]}


def finish_plan_apply(outcome: ApplyOutcome, path: Path, plan: dict[str, Any]) -> ApplyOutcome:
    """Record which plan a replayed write came from and consume it once it is committed."""
    outcome.detail["plan_id"] = plan["plan_id"]
    outcome.detail.setdefault("checks", {})["write_plan"] = {
        "plan_id": plan["plan_id"], "kind": plan["kind"], "revalidated": True}
    if outcome.status == "committed":
        consume_write_plan(path, plan["plan_id"], {
            "applied_by": "plan_id", "after_snapshot_sha256": outcome.after.state["schematic"],
        })
    return outcome


def replay_write_plan(path: Path, plan_id: str, kind: str, dry_run: bool,
                      writer: Callable[..., ApplyOutcome],
                      ) -> tuple[ApplyOutcome, dict[str, Any]]:
    """Preview or apply a dry run's validated operations through ``writer``
    (``write_schematic``); a missing, mis-bound, stale or consumed plan raises."""
    plan = load_write_plan(path, plan_id, kind, file_sha256(path))
    outcome = writer(path, plan["operations"], dry_run=dry_run, **plan_write_options(plan))
    return finish_plan_apply(outcome, path, plan), plan
