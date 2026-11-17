"""Stored plans: content-addressed ``PlanEnvelope`` files and the registry of plan kinds.

A plan is immutable once written.  Loading checks, in order: the full digest, a registered kind
and body version, the body against the kind's model, every dependency the kind requires, and only
then the dependency fingerprints and the kind's freshness evaluator.  Consumption is not recorded
here: it is the ``plan_id`` on the commit record of the apply that consumed the plan, written in
the same commit.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, ValidationError

from ..core.errors import KicadAutoError
from ..core.fileio import write_bytes_atomic
from ..core.hash_utils import canonical_json_bytes, sha256_ref, digest_hex
from ..core.outcome import Freshness, PlanEnvelope, PlanResult, SolverRef, SubjectRef

PLAN_DIR = Path(".kicad-auto") / "plans"


class OperationsBody(BaseModel):
    """The body every board plan shares: the exact operations its apply replays.  The rest of a
    kind's body is its own evidence (routes, metrics, decisions), carried as given."""

    model_config = ConfigDict(extra="allow")
    operations: list[dict[str, Any]]
_PLAN_ID = re.compile(r"^plan:([a-z0-9][a-z0-9-]*):([0-9a-f]{20})$")


@dataclass(frozen=True)
class PlanKind:
    kind: str
    body_version: str
    body_model: type[BaseModel]
    planner: str
    apply_operation: str
    required_dependencies: tuple[str, ...]
    freshness: str
    evaluator_version: str


PLAN_KINDS: dict[str, PlanKind] = {}


def register(kind: PlanKind) -> PlanKind:
    PLAN_KINDS[kind.kind] = kind
    return kind


def _digest(envelope: dict[str, Any]) -> str:
    return sha256_ref(canonical_json_bytes({k: v for k, v in envelope.items() if k != "plan_id"}))


def _path(root: Path, kind: str, short: str) -> Path:
    return root / PLAN_DIR / f"{kind}-{short}.json"


def put(root: Path, kind: PlanKind, *, subject: SubjectRef, dependencies: dict[str, str],
        reach_mm: float | None, solver: SolverRef, result: PlanResult,
        body: dict[str, Any]) -> PlanEnvelope:
    """Validate and store a plan; an identical plan is the same file and the same id."""
    missing = [name for name in kind.required_dependencies if name not in dependencies]
    if missing:
        raise ValueError(f"plan kind {kind.kind} requires dependencies {missing}")
    kind.body_model.model_validate(body)
    envelope = {
        "schema_version": "plan_envelope.v1", "plan_id": "", "kind": kind.kind,
        "body_version": kind.body_version, "planner": kind.planner,
        "subject": subject.model_dump(), "dependencies": dict(sorted(dependencies.items())),
        "freshness": Freshness(policy=kind.freshness, evaluator_version=kind.evaluator_version,
                               reach_mm=reach_mm).model_dump(),
        "solver": solver.model_dump(), "result": result.model_dump(), "body": body,
    }
    digest = _digest(envelope)
    envelope["plan_id"] = f"plan:{kind.kind}:{digest_hex(digest)[:20]}"
    path = _path(root, kind.kind, digest_hex(digest)[:20])
    if not path.is_file():
        write_bytes_atomic(path, canonical_json_bytes(envelope) + b"\n")
    return PlanEnvelope.model_validate(envelope)


def digest_of(envelope: PlanEnvelope) -> str:
    return _digest(envelope.model_dump())


def load(root: Path, plan_id: str, apply_operation: str) -> PlanEnvelope:
    """The stored plan for ``apply_operation``, checked for integrity, kind and dependencies."""
    kind_name = _parse(plan_id)[0]
    kind = PLAN_KINDS.get(kind_name)
    if kind is None or kind.apply_operation != apply_operation:
        raise KicadAutoError("invalid_request",
                             f"{apply_operation} does not apply plans of kind {kind_name!r}",
                             plan_id=plan_id, kind=kind_name)
    return read(root, plan_id)


def _parse(plan_id: str) -> tuple[str, str]:
    match = _PLAN_ID.match(str(plan_id))
    if match is None:
        raise KicadAutoError("artifact_format_outdated" if str(plan_id).startswith("artifact:")
                             else "invalid_request",
                             f"plan_id {plan_id!r} is not a plan:<kind>:<digest> id; plan again",
                             plan_id=plan_id)
    return match[1], match[2]


def read(root: Path, plan_id: str) -> PlanEnvelope:
    """The stored plan of any registered kind, checked for integrity and dependencies."""
    kind_name, short = _parse(plan_id)
    kind = PLAN_KINDS.get(kind_name)
    if kind is None:
        raise KicadAutoError("invalid_request", f"no plan kind {kind_name!r}", plan_id=plan_id,
                             kind=kind_name)
    path = _path(root, kind_name, short)
    if not path.is_file():
        raise KicadAutoError("plan_not_found", f"no stored plan {plan_id}", plan_id=plan_id)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise KicadAutoError("plan_not_found", f"stored plan {plan_id} is unreadable: {exc}",
                             plan_id=plan_id) from exc
    if document.get("schema_version") != "plan_envelope.v1" or \
            document.get("body_version") != kind.body_version:
        raise KicadAutoError("artifact_format_outdated",
                             f"stored plan {plan_id} has an outdated format; plan again",
                             plan_id=plan_id, path=str(path))
    digest = _digest(document)
    if document.get("plan_id") != plan_id or not digest_hex(digest).startswith(short):
        raise KicadAutoError("plan_not_found",
                             f"stored plan {plan_id} does not match its content", plan_id=plan_id)
    try:
        envelope = PlanEnvelope.model_validate(document)
        kind.body_model.model_validate(envelope.body)
    except ValidationError as exc:
        raise KicadAutoError("artifact_format_outdated",
                             f"stored plan {plan_id} does not match its kind's model: {exc}",
                             plan_id=plan_id) from exc
    missing = [name for name in kind.required_dependencies if name not in envelope.dependencies]
    if missing:
        raise KicadAutoError("artifact_format_outdated",
                             f"stored plan {plan_id} lacks required dependencies {missing}",
                             plan_id=plan_id)
    return envelope


def require_unconsumed(plan_id: str, consumer: dict[str, Any] | None) -> None:
    """A plan already committed is stale: its own change moved its subject."""
    if consumer is not None:
        raise KicadAutoError("plan_stale", f"plan {plan_id} was already applied; plan again for "
                             "anything still open", plan_id=plan_id, consumed_by=consumer)


def require_fresh(envelope: PlanEnvelope, dependencies: dict[str, str],
                  subject_state: dict[str, str],
                  neighbourhood_holds: Callable[[], bool] | None = None) -> None:
    """Refuse a plan whose dependencies moved, or whose subject moved beyond its freshness."""
    moved = sorted(name for name, value in envelope.dependencies.items()
                   if dependencies.get(name) != value)
    if moved:
        raise KicadAutoError("plan_stale", f"plan {envelope.plan_id} depends on {moved}, which "
                             "changed since it was solved; plan again",
                             plan_id=envelope.plan_id, changed=moved, planner=envelope.planner)
    if envelope.subject.state == subject_state:
        return
    if envelope.freshness.policy == "neighbourhood" and neighbourhood_holds is not None \
            and neighbourhood_holds():
        return
    raise KicadAutoError("plan_stale", f"plan {envelope.plan_id} was solved against another "
                         "state of its subject; plan again", plan_id=envelope.plan_id,
                         planner=envelope.planner,
                         changed=sorted(name for name in envelope.subject.state
                                        if subject_state.get(name) != envelope.subject.state[name]))


def locate(plan_id: str) -> Path:
    """Resolve a durable plan locator; callers must still load and verify the plan under lock."""
    match = _PLAN_ID.fullmatch(str(plan_id))
    if match is None:
        raise KicadAutoError("invalid_request", "invalid plan identifier", plan_id=plan_id)
    locator = Path.home() / ".cache" / "kicad-auto" / "plan-locators" / f"{match[1]}-{match[2]}.json"
    try:
        document = json.loads(locator.read_text(encoding="utf-8"))
        root = Path(document["root"])
        if document.get("plan_id") != plan_id or not root.is_absolute() or root != root.resolve():
            raise ValueError("invalid locator binding")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise KicadAutoError("plan_not_found", "plan locator is missing or invalid",
                             plan_id=plan_id) from exc
    return root


def record_locator(root: Path, plan_id: str) -> None:
    """Persist a plan's project locator after the immutable envelope has been stored."""
    match = _PLAN_ID.fullmatch(str(plan_id))
    if match is None:
        raise KicadAutoError("invalid_request", "invalid plan identifier", plan_id=plan_id)
    root = root.expanduser().resolve()
    if not _path(root, match[1], match[2]).is_file():
        raise KicadAutoError("plan_not_found", "cannot locate an unstored plan", plan_id=plan_id)
    locator = Path.home() / ".cache" / "kicad-auto" / "plan-locators" / f"{match[1]}-{match[2]}.json"
    data = canonical_json_bytes({"plan_id": plan_id, "root": str(root)}) + b"\n"
    if locator.exists() and locator.read_bytes() != data:
        raise KicadAutoError("plan_locator_conflict", "plan locator already names another project",
                             plan_id=plan_id)
    locator.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(locator, data)
