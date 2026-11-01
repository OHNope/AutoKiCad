"""Fixed projections of the shared envelopes onto the wire; no acceptance is recomputed here."""

from __future__ import annotations

from typing import Any

from ..app.recovery import recovery_for
from ..core.errors import KicadAutoError
from ..core.outcome import ValidationReport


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
