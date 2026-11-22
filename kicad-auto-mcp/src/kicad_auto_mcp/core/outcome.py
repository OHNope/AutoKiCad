"""The shared envelopes: what was operated on, what a check found, what an apply did, what a plan is.

Only the envelopes are shared.  Which checks a kind of operation requires, how a plan goes stale
and how it is solved stay with the owner of that operation; these types only let them say so in
one shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ArtifactRef(_Strict):
    artifact_id: str
    path: str
    sha256: str
    schema_version: str | None = None


class SubjectRef(_Strict):
    """What an operation acts on: its identity and its state as named fingerprints.

    The fingerprints stay separate (board, project_rules, board_constraints, workflow_state ...):
    a rules-only change moves ``project_rules`` and leaves ``board`` alone.
    """

    kind: Literal["pcb_workspace", "pcb_board", "schematic", "project", "order_package", "bundle"]
    identity: dict[str, str]
    state: dict[str, str]


# --- validation -------------------------------------------------------------------------------

EvidenceStatus = Literal["verified", "rejected", "unavailable"]
EntryStatus = Literal["verified", "rejected", "unavailable", "not_requested"]
ReasonCode = Literal["provider_missing", "provider_failed", "not_run", "input_missing",
                     "evidence_stale", "scope_mismatch", "not_applicable"]


class CheckEvidence(_Strict):
    """What one check found on one snapshot.  The producer judges; it does not decide whether
    the check blocks -- the operation's policy does."""

    check: str
    status: EvidenceStatus
    reason_code: ReasonCode | None = None
    subject: dict[str, str] = Field(default_factory=dict)
    rules_fingerprint: str | None = None
    scope: dict[str, Any] = Field(default_factory=dict)
    provider: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    evidence: ArtifactRef | None = None
    detail: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _reason_iff_unavailable(self) -> "CheckEvidence":
        if (self.status == "unavailable") != (self.reason_code is not None):
            raise ValueError("reason_code is required exactly when status is unavailable")
        return self


class ReportEntry(_Strict):
    requirement: Literal["required", "advisory"]
    status: EntryStatus
    reason_code: ReasonCode | None = None
    evidence: CheckEvidence | None = None


class ValidationReport(_Strict):
    policy_id: str
    entries: dict[str, ReportEntry] = Field(default_factory=dict)

    @property
    def verdict(self) -> EntryStatus:
        """From the required entries only: rejected, else unavailable, else verified; no required
        check at all is ``not_requested``."""
        required = [entry for entry in self.entries.values() if entry.requirement == "required"]
        if not required:
            return "not_requested"
        if any(entry.status == "rejected" for entry in required):
            return "rejected"
        if any(entry.status != "verified" for entry in required):
            return "unavailable"
        return "verified"

    def first(self, status: EntryStatus) -> str | None:
        """The first required check in ``status``, the one a rejection names."""
        return next((name for name, entry in self.entries.items()
                     if entry.requirement == "required" and entry.status == status), None)


# --- apply ------------------------------------------------------------------------------------

class WrittenState(_Strict):
    name: Literal["board", "project_rules", "custom_rules", "workflow_state", "artifact", "active_board", "export",
                  "schematic"]
    before: str | None = None
    after: str | None = None


class Effects(_Strict):
    """What an apply wrote (projected on a preview), by named state, op counts and affected nets."""

    written: list[WrittenState] = Field(default_factory=list)
    operations: dict[str, int] = Field(default_factory=dict)
    affected: list[dict[str, Any]] = Field(default_factory=list)


class PlanRef(_Strict):
    plan_id: str
    digest: str


class Rejection(_Strict):
    check: str | None = None
    error_code: str
    message: str
    reason: dict[str, Any] = Field(default_factory=dict)


class ReleaseVerdict(_Strict):
    verdict: Literal["allowed", "blocked"]
    gate: str
    bound_to: SubjectRef
    reasons: list[dict[str, Any]] = Field(default_factory=list)


ApplyStatus = Literal["previewed", "committed", "rejected", "not_applicable", "no_change"]


class ApplyOutcome(_Strict):
    """What one apply did.  A refused apply changed nothing; only a committed one has ``after``
    and ``receipt``."""

    schema_version: Literal["apply_outcome.v1"] = "apply_outcome.v1"
    operation: str
    operation_id: str
    subject: SubjectRef
    after: SubjectRef | None = None
    plan: PlanRef | None = None
    status: ApplyStatus
    complete: bool
    validation: ValidationReport
    release: ReleaseVerdict | None = None
    rejection: Rejection | None = None
    effects: Effects = Field(default_factory=Effects)
    remaining: list[dict[str, Any]] = Field(default_factory=list)
    receipt: ArtifactRef | None = None
    failure_evidence: ArtifactRef | None = None
    detail: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _invariants(self) -> "ApplyOutcome":
        refused = self.status in {"rejected", "not_applicable"}
        if refused != (self.rejection is not None):
            raise ValueError("rejection is present exactly when the apply was refused")
        committed = self.status == "committed"
        if committed != (self.after is not None) or committed != (self.receipt is not None):
            raise ValueError("after and receipt are present exactly when the apply committed")
        if committed and not self.complete and not self.remaining:
            raise ValueError("a committed incomplete apply must list what remains")
        return self


# --- plans ------------------------------------------------------------------------------------

class Freshness(_Strict):
    policy: Literal["exact", "neighbourhood"]
    evaluator_version: str
    reach_mm: float | None = None


class SolverRef(_Strict):
    """Where a plan came from; provenance only, never a reason for a stored plan to expire."""

    provider: str
    build: str | None = None
    protocol_version: str | None = None
    cost_profile: dict[str, Any] = Field(default_factory=dict)


class PlanResult(_Strict):
    status: Literal["solved", "partial", "failed", "no_change"]
    applicable: bool
    complete: bool
    open_count: int = 0
    failure_kind: str | None = None


class PlanEnvelope(_Strict):
    """One immutable, content-addressed plan: ``plan:<kind>:<digest>``."""

    schema_version: Literal["plan_envelope.v1"] = "plan_envelope.v1"
    plan_id: str
    kind: str
    body_version: str
    planner: str
    subject: SubjectRef
    dependencies: dict[str, str]
    freshness: Freshness
    solver: SolverRef
    result: PlanResult
    body: dict[str, Any]


# --- policy mechanism (the instances are the application layer's decisions) -------------------

@dataclass(frozen=True)
class CheckRequirement:
    check: str
    scope: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationPolicy:
    policy_id: str
    required: tuple[CheckRequirement, ...] = ()
    advisory: tuple[CheckRequirement, ...] = ()

    def checks(self) -> set[str]:
        return {item.check for item in (*self.required, *self.advisory)}

    def report(self, evidence: dict[str, CheckEvidence], state: dict[str, str],
               rules_fingerprint: str | None, *,
               not_requested: set[str] = frozenset()) -> ValidationReport:
        """The report over every check this policy names.  ``not_requested`` lists advisory
        checks the caller turned off; a required check cannot be turned off."""
        entries: dict[str, ReportEntry] = {}
        for requirement in self.required:
            entries[requirement.check] = _entry(requirement, "required",
                                                evidence.get(requirement.check), state,
                                                rules_fingerprint)
        for requirement in self.advisory:
            entries[requirement.check] = (
                ReportEntry(requirement="advisory", status="not_requested")
                if requirement.check in not_requested else
                _entry(requirement, "advisory", evidence.get(requirement.check), state,
                       rules_fingerprint))
        return ValidationReport(policy_id=self.policy_id, entries=entries)


def _entry(requirement: CheckRequirement, kind: str, found: CheckEvidence | None,
           state: dict[str, str], rules_fingerprint: str | None) -> ReportEntry:
    if found is None:
        return ReportEntry(requirement=kind, status="unavailable", reason_code="not_run")
    if found.status == "unavailable":
        return ReportEntry(requirement=kind, status="unavailable",
                           reason_code=found.reason_code, evidence=found)
    stale = any(state.get(name) != value for name, value in found.subject.items()) or \
        (found.rules_fingerprint is not None and found.rules_fingerprint != rules_fingerprint)
    if stale:
        return ReportEntry(requirement=kind, status="unavailable", reason_code="evidence_stale",
                           evidence=found)
    if any(found.scope.get(key) != value for key, value in requirement.scope.items()):
        return ReportEntry(requirement=kind, status="unavailable", reason_code="scope_mismatch",
                           evidence=found)
    return ReportEntry(requirement=kind, status=found.status, evidence=found)
