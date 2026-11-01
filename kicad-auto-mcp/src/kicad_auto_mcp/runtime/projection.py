"""Fixed projections of the shared envelopes onto the wire; no acceptance is recomputed here."""

from __future__ import annotations

from typing import Any, Literal

from ..app.recovery import recovery_for
from ..core.errors import KicadAutoError
from ..core.outcome import ApplyOutcome, ValidationReport


def error_envelope(exc: KicadAutoError) -> dict[str, Any]:
    """The one error shape every tool, the dispatch gate and the CLI return."""
    envelope: dict[str, Any] = {"success": False, "error_code": exc.code, "message": exc.message}
    if exc.reason:
        envelope["reason"] = exc.reason
    recovery = recovery_for(exc)
    if recovery is not None:
        envelope["recovery_action"] = recovery.model_dump(exclude_defaults=True)
    return envelope


def validation_summary(report: ValidationReport) -> dict[str, Any]:
    """A report as the wire carries it: the derived verdict and one compact line per check."""
    entries = {}
    for name, entry in report.entries.items():
        line: dict[str, Any] = {"requirement": entry.requirement, "status": entry.status}
        if entry.reason_code:
            line["reason_code"] = entry.reason_code
        if entry.evidence is not None and entry.evidence.counts:
            line["counts"] = entry.evidence.counts
        entries[name] = line
    return {"policy_id": report.policy_id, "verdict": report.verdict, "checks": entries}


#: An apply's response: the bounded summary, or that plus the complete outcome.
ApplyResponseProfile = Literal["compact", "full"]

#: How many remaining items and per-operation results a compact apply response inlines.
APPLY_INLINE_LIMIT = 20


def apply_response(outcome: ApplyOutcome, response_profile: str = "compact") -> dict[str, Any]:
    """An apply as the wire carries it.

    ``previewed``, ``committed`` and ``no_change`` are ``success: true``; ``rejected`` and
    ``not_applicable`` are the error envelope with the outcome's summary beside it, so the
    dispatch returns them as ``isError``.  ``full`` adds the complete outcome.
    """
    body: dict[str, Any] = {
        "operation": outcome.operation, "operation_id": outcome.operation_id,
        "status": outcome.status, "applied": outcome.status == "committed",
        "complete": outcome.complete,
    }
    if outcome.plan is not None:
        body["plan_id"] = outcome.plan.plan_id
    if outcome.validation.entries:
        body["validation"] = validation_summary(outcome.validation)
    written = {item.name: {"before": item.before, "after": item.after}
               for item in outcome.effects.written if item.before != item.after}
    if written or outcome.effects.operations:
        body["effects"] = {"operations": outcome.effects.operations, "written": written}
    if outcome.remaining:
        body["remaining_count"] = len(outcome.remaining)
        body["remaining"] = outcome.remaining[:APPLY_INLINE_LIMIT]
    if outcome.receipt is not None:
        body["receipt"] = outcome.receipt.artifact_id
    if outcome.failure_evidence is not None:
        body["failure_evidence"] = outcome.failure_evidence.artifact_id
    detail = {key: value for key, value in outcome.detail.items() if key != "operation_results"}
    if detail:
        body["detail"] = detail
    if response_profile == "full":
        body["outcome"] = outcome.model_dump(mode="json")
    if outcome.rejection is None:
        return {"success": True, **body}
    rejection = outcome.rejection
    error = KicadAutoError(rejection.error_code, rejection.message,
                           **({"check": rejection.check} if rejection.check else {}),
                           **rejection.reason)
    return {**error_envelope(error), **body}
