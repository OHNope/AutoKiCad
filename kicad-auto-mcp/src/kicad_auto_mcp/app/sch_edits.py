"""Every schematic write: guarded, staged, checked at its validation level, then committed.

lock and recover -> snapshot guard -> KiCad editor-state guard -> stage the schematic with its
project files -> apply the operations to the copy -> fast or milestone checks against the baseline
-> judge (topology preserved where asked, no new findings unless accepted) -> re-check the
snapshot -> commit (journal; the schematic is the commit file) -> outcome.

A refused write changed nothing: the file on disk was never touched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Literal

from ..core.errors import KicadAutoError
from ..core.fileio import json_text
from ..core.hash_utils import file_sha256, sha256_ref
from ..core.models import PatchOperation, PatchPlan
from ..core.outcome import (ApplyOutcome, ArtifactRef, CheckEvidence, CheckRequirement, Effects,
                            PlanResult, Rejection, SolverRef, SubjectRef, ValidationPolicy,
                            WrittenState)
from ..core.profiling import stage as profile_stage
from ..core.snapshot_refs import snapshot_matches
from ..core.transaction import discard
from ..sch.edits import SCHEMATIC_GRID_MM, apply_operations, normalize_schematic_move_operations
from ..sch.review import schematic_validation_cache_key
from ..sch.sch_write_checks import (VALIDATION_LEVELS, write_baseline_checks,
                                    compact_milestone_checks, fast_candidate_checks,
                                    fast_check_delta, full_candidate_checks,
                                    milestone_check_delta, normalized_sha256, remember_write_baseline,
                                    schematic_editor_state,
                                    verify_fast_connection_intent)
from ..sch.sch_write_tx import commit_schematic, stage_schematic
from . import plan_store
from .context import RequestContext, bind_target, mutation, new_context
from .plan_store import OperationsBody, PlanKind

#: Where a committed schematic write records what it wrote and which write plan it consumed.
WRITE_RECEIPTS = Path(".kicad-auto") / "write-receipts"
WRITE_RECEIPT_SCHEMA = "schematic_write_receipt.v1"


def _policy(validation_level: str, preserve_topology: bool,
            accept_new_findings: bool) -> ValidationPolicy:
    """Topology is required only when the write promises to preserve it; new findings block unless
    the caller accepted them."""
    required = ([CheckRequirement("topology")] if preserve_topology else []) + \
        ([] if accept_new_findings else [CheckRequirement("candidate_findings")])
    advisory = ([] if preserve_topology else [CheckRequirement("topology")]) + \
        ([CheckRequirement("candidate_findings")] if accept_new_findings else [])
    return ValidationPolicy(f"sch.write.{validation_level}", required=tuple(required),
                            advisory=tuple(advisory))


def _normalize(operations: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[Any]]:
    normalized: list[dict[str, Any]] = []
    for operation in operations:
        item = dict(operation)
        target = item.get("target")
        if isinstance(target, dict) and not target.get("locator"):
            selector = target.get("reference") or target.get("alias")
            if selector:
                item["target"] = {**target, "locator": {"reference": str(selector)}}
        normalized.append(item)
    return normalize_schematic_move_operations(normalized)


def write_schematic(path: Path, operations: list[dict[str, Any]], *, dry_run: bool,
                    preserve_topology: bool,
                    expected_connections: list[dict[str, str]] | None = None,
                    validation_level: Literal["fast", "milestone"] = "fast",
                    expected_snapshot_ref: str | None = None,
                    accept_new_findings: bool = False,
                    ctx: RequestContext | None = None,
                    mutate: Callable[[Path], dict[str, Any]] | None = None,
                    consumes: dict[str, str] | None = None) -> ApplyOutcome:
    """Apply ``operations`` to ``path`` through the one schematic write order.

    ``mutate(staged)`` replaces the operation interpreter for a write that edits the staged copy
    itself (wire rerouting); it returns ``changed_refs`` like ``apply_operations``.
    ``consumes`` (``{plan_id, kind}``) records the write plan this write applies in a write receipt
    committed with the schematic.
    """
    ctx = ctx or new_context()
    if validation_level not in VALIDATION_LEVELS:
        raise ValueError("validation_level must be fast or milestone")
    operations, grid_snap_adjustments = _normalize(operations)
    required_checks = (["parse", "grid", "connection_intent", "obvious_overlap"]
                       if validation_level == "fast"
                       else ["parse", "netlist", "erc", "static", "presentation_lint"])
    plan = PatchPlan(operations=[PatchOperation.model_validate(item) for item in operations],
                     preserve_topology=preserve_topology, required_checks=required_checks)
    project = bind_target(ctx, path.parent)
    with mutation(ctx, project, project):
        expected = normalized_sha256(expected_snapshot_ref) if expected_snapshot_ref else None
        before_snapshot = file_sha256(path)
        if expected is not None and not snapshot_matches(before_snapshot, expected):
            raise KicadAutoError("stale_snapshot",
                                 "schematic snapshot does not match expected_snapshot_ref",
                                 expected_snapshot=expected, current_snapshot=before_snapshot)
        editor_state = schematic_editor_state(path)
        if editor_state["unsaved_gui_changes_possible"]:
            raise KicadAutoError("gui_state_conflict", "KiCad lock/session state indicates "
                                 "possible unsaved editor changes", editor_state=editor_state)
        try:
            return _run(ctx, project, path, operations, plan, grid_snap_adjustments,
                        dry_run=dry_run, preserve_topology=preserve_topology,
                        expected_connections=expected_connections,
                        validation_level=validation_level, expected=expected,
                        before_snapshot=before_snapshot,
                        accept_new_findings=accept_new_findings, mutate=mutate,
                        consumes=consumes)
        finally:
            discard(project, ctx.operation_id)


def _run(ctx: RequestContext, project: Path, path: Path, operations: list[dict[str, Any]],
         plan: PatchPlan, grid_snap_adjustments: list[Any], *, dry_run: bool,
         preserve_topology: bool, expected_connections: list[dict[str, str]] | None,
         validation_level: str, expected: str | None, before_snapshot: str,
         accept_new_findings: bool,
         mutate: Callable[[Path], dict[str, Any]] | None,
         consumes: dict[str, str] | None) -> ApplyOutcome:
    if validation_level == "milestone":
        before_checks, baseline_cache_hit = write_baseline_checks(path)
        before = before_checks["netlist"]["topology_fingerprint"]
    else:
        before_checks, baseline_cache_hit = fast_candidate_checks(path), False
        before = before_checks["fast_topology_fingerprint"]
    staged = stage_schematic(project, path, ctx.operation_id)
    applied = (mutate(staged) if mutate is not None
               else apply_operations(staged, operations, dry_run=False))
    if validation_level == "milestone":
        staged_key = schematic_validation_cache_key(staged, relocating=True)
        after_checks = full_candidate_checks(staged)
        after = after_checks["netlist"]["topology_fingerprint"]
        delta = milestone_check_delta(before_checks, after_checks)
    else:
        after_checks = fast_candidate_checks(staged)
        after = after_checks["fast_topology_fingerprint"]
        delta = fast_check_delta(before_checks, after_checks)
    topology_match = before == after
    if expected_connections:
        if validation_level == "milestone":
            memberships = {
                (str(net.get("name", "")).lstrip("/"), str(node.get("reference")),
                 str(node.get("pin")))
                for net in after_checks["netlist"].get("topology", {}).get("nets", [])
                for node in net.get("nodes", [])}
            failed = [item for item in expected_connections
                      if (str(item["net"]).lstrip("/"), str(item["reference"]),
                          str(item["pin"])) not in memberships]
            intent = {"passed": not failed, "failed": failed}
        else:
            intent = verify_fast_connection_intent(after_checks, expected_connections)
        delta["intended_net_membership"] = intent
        delta["acceptable"] = delta["acceptable"] and intent["passed"]
    level_checks = (compact_milestone_checks(before_checks, after_checks, path)
                    if validation_level == "milestone" else
                    {"fast_candidate_checks": {key: after_checks[key] for key in (
                        "schema_version", "snapshot_ref", "counts", "findings", "acceptable")}})
    staged_snapshot = file_sha256(staged)
    state = {"schematic": staged_snapshot}
    policy = _policy(validation_level, preserve_topology, accept_new_findings)
    report = policy.report({
        "topology": CheckEvidence(check="topology",
                                  status="verified" if topology_match else "rejected",
                                  subject=state),
        "candidate_findings": CheckEvidence(
            check="candidate_findings", status="verified" if delta["acceptable"] else "rejected",
            subject=state),
    }, state, None)
    subject = SubjectRef(kind="schematic", identity={"schematic": str(path)},
                         state={"schematic": before_snapshot, "topology": str(before)})
    contract_required = any(
        item.get("op") == "add_symbol" or (
            item.get("op") == "edit_symbol_properties"
            and "Footprint" in item.get("arguments", {}).get("properties", {}))
        for item in operations)
    detail: dict[str, Any] = {
        "operations": [item.model_dump(mode="json", exclude_none=True) for item in plan.operations],
        "changed_refs": [ref.model_dump(mode="json") if hasattr(ref, "model_dump") else ref
                         for ref in applied.get("changed_refs", [])],
        "topology": {"before": before, "after": after, "match": topology_match,
                     "provider": ("kicad_netlist" if validation_level == "milestone"
                                  else "structural_fast_non_authoritative")},
        "snapshot": {"expected": expected, "before": before_snapshot},
        "checks": {"validation_level": validation_level, "baseline_cache_hit": baseline_cache_hit,
                   "delta": delta,
                   "grid_snap": {"grid_mm": SCHEMATIC_GRID_MM,
                                 "adjustment_count": len(grid_snap_adjustments),
                                 "adjustments": grid_snap_adjustments},
                   "reread_counts": after_checks["graph"]["counts"],
                   "prewrite_contract_validation": {
                       "required": contract_required,
                       "status": "passed" if contract_required else "not_applicable",
                       "provider": "validated_high_level_path" if contract_required else None},
                   **level_checks},
    }
    effects = Effects(written=[WrittenState(name="schematic", before=before_snapshot,
                                            after=staged_snapshot)],
                      operations={str(item.get("op")): sum(1 for other in operations
                                                           if other.get("op") == item.get("op"))
                                  for item in operations})
    verdict = report.verdict
    if verdict in {"rejected", "unavailable"}:
        check = report.first(verdict)
        if verdict == "unavailable":
            code = "validation_unavailable"
            message = f"{validation_level} validation could not establish whether the write is safe"
        elif check == "topology":
            code = "topology_changed"
            message = "the write would change the schematic topology"
        else:
            code = "validation_rejected"
            message = f"the candidate introduced new {validation_level} validation findings"
        return ApplyOutcome(
            operation="schematic_write", operation_id=ctx.operation_id, subject=subject,
            status="rejected", complete=False, validation=report, effects=effects, detail=detail,
            rejection=Rejection(check=check, error_code=code, message=message + "; nothing was written"))
    if staged_snapshot == before_snapshot:
        return ApplyOutcome(operation="schematic_write", operation_id=ctx.operation_id,
                            subject=subject, status="no_change", complete=True,
                            validation=report, effects=effects, detail=detail)
    if dry_run:
        detail["snapshot"]["after"] = staged_snapshot
        return ApplyOutcome(operation="schematic_write", operation_id=ctx.operation_id,
                            subject=subject, status="previewed", complete=True,
                            validation=report, effects=effects, detail=detail)
    current = file_sha256(path)
    if current != before_snapshot:
        raise KicadAutoError("stale_snapshot", "schematic changed while the write was validating",
                             expected_snapshot=before_snapshot, current_snapshot=current)
    receipt = {"schema_version": WRITE_RECEIPT_SCHEMA, "operation_id": ctx.operation_id,
               "schematic": path.name, "before_snapshot": before_snapshot,
               "after_snapshot": staged_snapshot, **({"plan": consumes} if consumes else {})}
    receipt_bytes = json_text(receipt).encode("utf-8")
    relative = (WRITE_RECEIPTS / f"{ctx.operation_id}.json").as_posix()
    committed_key = None
    if validation_level == "milestone":
        staged_bytes = staged.read_bytes()
        live_key = schematic_validation_cache_key(path, relocating=True, root_bytes=staged_bytes)
        if (live_key[1] == staged_key[1]
                and schematic_validation_cache_key(staged, relocating=True) == staged_key):
            committed_key = live_key
    with profile_stage("write"):
        commit_schematic(project, path, staged, ctx.operation_id,
                         [(project / relative, receipt_bytes)])
    if committed_key is not None:
        remember_write_baseline(committed_key, after_checks)
    detail["snapshot"]["after"] = staged_snapshot
    return ApplyOutcome(
        operation="schematic_write", operation_id=ctx.operation_id, subject=subject,
        after=SubjectRef(kind="schematic", identity=subject.identity,
                         state={"schematic": staged_snapshot, "topology": str(after)}),
        status="committed", complete=True, validation=report, effects=effects, detail=detail,
        receipt=ArtifactRef(artifact_id=f"artifact:{relative}", path=relative,
                            sha256=sha256_ref(receipt_bytes), schema_version=WRITE_RECEIPT_SCHEMA))


def outcome_snapshot(outcome: ApplyOutcome) -> str:
    """The schematic snapshot an outcome leaves on disk (the projected one for a preview)."""
    written = outcome.effects.written[0] if outcome.effects.written else None
    if outcome.status in {"committed", "previewed"} and written is not None:
        return str(written.after)
    return outcome.subject.state["schematic"]


# --- write plans --------------------------------------------------------------------------------
#
# A previewed write's operations stored as a plan envelope, so the apply replays exactly what was
# validated.  The kind is the writing tool; the plan is exact against the schematic snapshot.


def _write_kind(kind: str) -> PlanKind:
    name = "sch-" + kind.replace("_", "-")
    if name not in plan_store.PLAN_KINDS:
        plan_store.register(PlanKind(
            kind=name, body_version="sch-write.v1", body_model=OperationsBody, planner=kind,
            apply_operation=kind, required_dependencies=(), freshness="exact",
            evaluator_version="exact.v1"))
    return plan_store.PLAN_KINDS[name]


def persist_write_plan(path: Path, kind: str, operations: list[dict[str, Any]],
                       snapshot_sha256: str, *,
                       metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Store validated operations so the apply references them by ``plan_id``; an identical batch
    on an identical snapshot is the same plan."""
    envelope = plan_store.put(
        path.parent, _write_kind(kind),
        subject=SubjectRef(kind="schematic", identity={"schematic": path.name},
                           state={"schematic": snapshot_sha256}),
        dependencies={}, reach_mm=None, solver=SolverRef(provider="kicad-auto"),
        result=PlanResult(status="solved" if operations else "no_change", applicable=True,
                          complete=True),
        body={"operations": operations, "metadata": metadata or {}})
    return {"plan_id": envelope.plan_id, "operation_count": len(operations),
            "base_snapshot_ref": snapshot_sha256}


def load_write_plan(path: Path, plan_id: str, kind: str,
                    current_snapshot_sha256: str) -> dict[str, Any]:
    """The stored plan for ``kind`` on this schematic, refused when the snapshot moved (which a
    consumed plan's own write did)."""
    envelope = plan_store.load(path.parent, plan_id, _write_kind(kind).apply_operation)
    plan_store.require_fresh(envelope, {}, {"schematic": current_snapshot_sha256})
    return {"plan_id": envelope.plan_id, "kind": kind,
            "operations": envelope.body["operations"],
            "metadata": envelope.body.get("metadata") or {},
            "base_snapshot_ref": envelope.subject.state["schematic"]}


def applied_write_plans(path: Path, kind: str) -> list[dict[str, Any]]:
    """Plans of ``kind`` committed to this schematic, most recent first, from the write receipts.

    A tool reads these to recognise objects it drew itself; an object without such a record is
    never treated as tool-owned.
    """
    root = path.parent / WRITE_RECEIPTS
    found: list[tuple[float, dict[str, Any]]] = []
    for record in root.glob("*.json") if root.is_dir() else []:
        receipt = json.loads(record.read_text(encoding="utf-8"))
        plan = receipt.get("plan") or {}
        if receipt.get("schematic") != path.name or plan.get("kind") != kind:
            continue
        envelope = plan_store.load(path.parent, plan["plan_id"], _write_kind(kind).apply_operation)
        found.append((record.stat().st_mtime, {"plan_id": envelope.plan_id, "kind": kind,
                                               "operations": envelope.body["operations"],
                                               "metadata": envelope.body.get("metadata") or {}}))
    return [plan for _, plan in sorted(found, key=lambda item: item[0], reverse=True)]


def record_dry_run_plan(outcome: ApplyOutcome, path: Path, kind: str,
                        operations: list[dict[str, Any]], *, preserve_topology: bool,
                        validation_level: str = "fast", accept_new_findings: bool = False,
                        metadata: dict[str, Any] | None = None) -> ApplyOutcome:
    """Give a previewed single write the ``plan_id`` its apply references (``detail.plan_id``)."""
    if outcome.status != "previewed":
        return outcome
    record = persist_write_plan(
        path, kind, operations, outcome.subject.state["schematic"],
        metadata={**(metadata or {}), "write_options": {
            "preserve_topology": preserve_topology, "validation_level": validation_level,
            "accept_new_findings": accept_new_findings}})
    outcome.detail["plan_id"] = record["plan_id"]
    return outcome


def plan_write_options(plan: dict[str, Any]) -> dict[str, Any]:
    """Keyword arguments that replay a loaded plan through ``write_schematic``."""
    options = plan["metadata"].get("write_options") or {}
    return {"preserve_topology": bool(options.get("preserve_topology")),
            "validation_level": options.get("validation_level") or "fast",
            "accept_new_findings": bool(options.get("accept_new_findings")),
            "expected_snapshot_ref": plan["base_snapshot_ref"],
            "consumes": {"plan_id": plan["plan_id"], "kind": plan["kind"]}}


def with_plan(outcome: ApplyOutcome, plan: dict[str, Any]) -> ApplyOutcome:
    """Name the stored write plan an outcome replayed."""
    outcome.detail["plan_id"] = plan["plan_id"]
    outcome.detail.setdefault("checks", {})["write_plan"] = {
        "plan_id": plan["plan_id"], "kind": plan["kind"], "revalidated": True}
    return outcome


def replay_write_plan(path: Path, plan_id: str, kind: str, dry_run: bool,
                      writer: Callable[..., ApplyOutcome] = write_schematic,
                      ) -> tuple[ApplyOutcome, dict[str, Any]]:
    """Preview or apply a stored write plan's validated operations."""
    plan = load_write_plan(path, plan_id, kind, file_sha256(path))
    return with_plan(writer(path, plan["operations"], dry_run=dry_run,
                            **plan_write_options(plan)), plan), plan
