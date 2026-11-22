"""The one execution order every PCB workspace apply follows.

lock and recover -> open and re-check the workspace -> the family prepares its operations ->
stage a copy of the candidate -> mutate the copy -> every check on the copy -> judge by policy ->
re-check the protected inputs -> commit (journal, files, workspace.json last) -> outcome.

Nothing reaches the candidate before the judgement, so a refused, canceled or crashed apply never
leaves copper the gate did not see.  A refusal keeps its evidence under
``operations/<operation_id>/``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from ..core.errors import KicadAutoError
from ..core.fileio import write_json_atomic
from ..core.hash_utils import file_sha256
from ..core.outcome import (ApplyOutcome, ArtifactRef, CheckEvidence, PlanRef, Rejection,
                            SubjectRef, ValidationReport)
from ..core.transaction import discard
from ..pcb.pcb_rules_gate import label_divergence
from ..pcb.pcb_design_rules import design_rules_fingerprint
from ..pcb.pcb_workspace_manifest import open_workspace, workspace_root
from ..pcb.pcb_workspace_tx import (StagedApply, apply_effects, commit_patch, drc_evidence,
                                    mutate_staged, stage_candidate, verify_workspace_inputs)
from .context import RequestContext, bind_target, mutation
from .policies import ApplyPolicy

Guard = Callable[[str, float | None], None]
Prepare = Callable[[Path, dict[str, Any], Path], StagedApply]

_CANCEL_CODES = frozenset({"operation_canceled", "operation_timeout"})


def workspace_project(manifest: dict[str, Any]) -> Path:
    """The project a workspace writes on behalf of: its active board's directory."""
    return Path(str(manifest["active_board"]["path"])).expanduser().resolve().parent


def workspace_subject(manifest: dict[str, Any], candidate: Path) -> SubjectRef:
    return SubjectRef(kind="pcb_workspace",
                      identity={"workspace_id": str(manifest.get("generation_id")),
                                "candidate": str(manifest["candidate_board"]["path"])},
                      state={"board": file_sha256(candidate),
                             "project_rules": design_rules_fingerprint(candidate)})


def apply_staged(ctx: RequestContext, workspace: Path, *, operation: str, policy: ApplyPolicy,
                 prepare: Prepare, dry_run: bool, not_requested: set[str] = frozenset(),
                 guard: Guard | None = None) -> ApplyOutcome:
    """Run one workspace apply in the fixed order.

    ``prepare(root, manifest, candidate)`` loads and re-checks whatever the family applies, inside
    the lock and after recovery.  ``not_requested`` names advisory checks the caller turned off.
    """
    # Only the identity is read before the lock: a half-written commit is recovered first, and
    # every freshness check below must see the recovered workspace.
    root = workspace_root(workspace)
    identity = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    project = bind_target(ctx, workspace_project(identity))
    with mutation(ctx, project, root):
        root, manifest, candidate = open_workspace(root)
        verify_workspace_inputs(root, manifest)
        subject = workspace_subject(manifest, candidate)
        staged_apply = prepare(root, manifest, candidate)
        plan = (PlanRef(plan_id=staged_apply.plan_id, digest=staged_apply.plan_digest or "")
                if staged_apply.plan_id else None)
        empty = ValidationReport(policy_id=policy.validation.policy_id)
        if staged_apply.not_applicable is not None:
            reason = dict(staged_apply.not_applicable)
            return ApplyOutcome(
                operation=operation, operation_id=ctx.operation_id, subject=subject, plan=plan,
                status="not_applicable", complete=False, validation=empty,
                rejection=Rejection(error_code="plan_not_applicable",
                                    message=str(reason.pop("message", "the stored plan is not "
                                                           "applicable; nothing was written")),
                                    reason={**reason, "planner": staged_apply.planner}))
        if not staged_apply.operations and not staged_apply.rule_files and not staged_apply.finalize_rules:
            return ApplyOutcome(
                operation=operation, operation_id=ctx.operation_id, subject=subject, plan=plan,
                status="no_change", complete=staged_apply.complete, validation=empty,
                remaining=staged_apply.remaining or [],
                detail=staged_apply.detail(candidate, {}) if staged_apply.detail else {})
        try:
            return _run(ctx, root, manifest, candidate, subject, plan, staged_apply,
                        operation=operation, policy=policy, dry_run=dry_run,
                        not_requested=not_requested, guard=guard)
        except KicadAutoError as exc:
            if exc.code not in _CANCEL_CODES:
                raise
            return ApplyOutcome(
                operation=operation, operation_id=ctx.operation_id, subject=subject, plan=plan,
                status="rejected", complete=False, validation=empty,
                rejection=Rejection(error_code=exc.code, message=exc.message, reason=exc.reason))
        finally:
            discard(root, ctx.operation_id)


def _run(ctx: RequestContext, root: Path, manifest: dict[str, Any], candidate: Path,
         subject: SubjectRef, plan: PlanRef | None, staged_apply: StagedApply, *,
         operation: str, policy: ApplyPolicy, dry_run: bool, not_requested: set[str],
         guard: Guard | None) -> ApplyOutcome:
    operations = staged_apply.operations
    staged = stage_candidate(root, candidate, ctx.operation_id, staged_apply.rule_files)
    results, graph = mutate_staged(staged, operations, guard)
    if staged_apply.finalize_rules:
        has_rule_write = staged_apply.finalize_rules(staged)
        if not operations and not has_rule_write:
            return ApplyOutcome(operation=operation, operation_id=ctx.operation_id, subject=subject,
                                plan=plan, status="no_change", complete=staged_apply.complete,
                                validation=ValidationReport(policy_id=policy.validation.policy_id),
                                detail=staged_apply.detail(staged, graph) if staged_apply.detail else {})
    staged_hash = file_sha256(staged)
    rules = design_rules_fingerprint(staged)
    effects = apply_effects(operations, (subject.state["board"], staged_hash),
                            (subject.state["project_rules"], rules))
    detail = staged_apply.detail(staged, graph) if staged_apply.detail else {}
    detail["operation_results"] = results
    detail.update({"zone_fill": item["zone_fill"] for item in results if "zone_fill" in item})
    remaining = staged_apply.remaining or []
    if dry_run:
        return ApplyOutcome(
            operation=operation, operation_id=ctx.operation_id, subject=subject, plan=plan,
            status="previewed", complete=staged_apply.complete,
            validation=ValidationReport(policy_id=policy.validation.policy_id),
            effects=effects, remaining=remaining,
            detail={**detail, "projected_counts": graph["board"]["counts"]})

    checks = policy.validation.checks() - set(not_requested)
    evidence: dict[str, CheckEvidence] = {}
    after_drc = None
    if "drc" in checks:
        evidence["drc"], after_drc = drc_evidence(root, manifest, candidate, staged, graph,
                                                  operations, guard)
        delta = (evidence["drc"].detail or {}).get("drc_delta")
        if delta:
            detail["drc_delta"] = delta
        if plan is not None and delta:
            # The stored plan's copper passed the engine under the same rules (store_plan's
            # gate): a clearance KiCad still finds is the rules model diverging from KiCad.
            divergence = [label for item in delta.get("newly_introduced_violations") or []
                          if (label := label_divergence(item)) is not None]
            if divergence:
                delta["rules_model_divergence"] = divergence
    for name, judge in (staged_apply.judges or {}).items():
        if name in checks:
            evidence[name] = judge(staged, graph)
    report = policy.validation.report(evidence, {"board": staged_hash}, rules,
                                      not_requested=set(not_requested))
    validation = report_summary(report)
    verdict = report.verdict
    if verdict in {"rejected", "unavailable"}:
        return _rejected(ctx, root, subject, plan, report, operation=operation, effects=effects,
                         staged_hash=staged_hash, after_drc=after_drc, detail=detail)
    if guard:
        guard("commit", 0.98)
    # Protected inputs may have moved during a long check.
    _root, current, _candidate = open_workspace(root)
    verify_workspace_inputs(root, current)
    committed = commit_patch(root, manifest, candidate, staged, graph, operation=operation,
                             operation_id=ctx.operation_id, staged_apply=staged_apply,
                             detail=detail, validation=validation, evidence=evidence,
                             after_drc=after_drc)
    after = SubjectRef(kind="pcb_workspace", identity=subject.identity,
                       state={"board": committed["after_hash"],
                              "project_rules": committed["rules_after"]})
    receipt = committed["receipt"]
    return ApplyOutcome(
        operation=operation, operation_id=ctx.operation_id, subject=subject, after=after,
        plan=plan, status="committed", complete=staged_apply.complete, validation=report,
        effects=committed["effects"], remaining=remaining,
        receipt=ArtifactRef(artifact_id=receipt["artifact_id"], path=receipt["path"],
                            sha256=receipt["sha256"], schema_version=receipt["schema_version"]),
        detail={**detail, "patch_id": committed["patch_id"]})


def report_summary(report: ValidationReport) -> dict[str, Any]:
    """The report as a receipt persists it: verdict plus one line per check."""
    return {"policy_id": report.policy_id, "verdict": report.verdict,
            "checks": {name: {"requirement": entry.requirement, "status": entry.status,
                              **({"reason_code": entry.reason_code} if entry.reason_code else {}),
                              **({"counts": entry.evidence.counts}
                                 if entry.evidence is not None and entry.evidence.counts else {})}
                       for name, entry in report.entries.items()}}


def _rejected(ctx: RequestContext, root: Path, subject: SubjectRef, plan: PlanRef | None,
              report: ValidationReport, *, operation: str, effects: Any, staged_hash: str,
              after_drc: dict[str, Any] | None, detail: dict[str, Any]) -> ApplyOutcome:
    verdict = report.verdict
    code = "validation_rejected" if verdict == "rejected" else "validation_unavailable"
    check = report.first(verdict)
    relative = f"operations/{ctx.operation_id}/failure_evidence.json"
    failure = root / relative
    write_json_atomic(failure, {
        "schema_version": "apply_failure_evidence.v1", "operation": operation,
        "operation_id": ctx.operation_id, "staged_board_sha256": staged_hash,
        "validation": report.model_dump(mode="json"),
        "drc_report": (after_drc or {}).get("report")})
    entry = report.entries.get(check) if check else None
    message = (f"the required check {check!r} rejected the staged board; nothing was written"
               if verdict == "rejected" else
               f"the required check {check!r} could not be judged; nothing was written")
    return ApplyOutcome(
        operation=operation, operation_id=ctx.operation_id, subject=subject, plan=plan,
        status="rejected", complete=False, validation=report,
        rejection=Rejection(check=check, error_code=code, message=message,
                            reason={"reason_code": entry.reason_code} if entry and
                            entry.reason_code else {}),
        effects=effects,
        failure_evidence=ArtifactRef(artifact_id=f"artifact:{relative}", path=relative,
                                     sha256=file_sha256(failure),
                                     schema_version="apply_failure_evidence.v1"),
        detail=detail)
