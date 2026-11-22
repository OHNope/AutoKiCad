"""Board plans: every PCB planner's result stored as a ``PlanEnvelope``, and the load that every
plan apply performs inside the writer lock.

The kinds are registered from ``pcb_plan_apply.PLAN_BINDINGS``; a plan is stored beside the board
it was solved on (a workspace's plans beside its candidate).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..core.hash_utils import file_sha256
from ..core.outcome import PlanEnvelope, PlanResult, SolverRef, SubjectRef
from ..pcb.pcb_plan_apply import PLAN_BINDINGS, PlanBinding, plan_dependencies
from ..pcb.pcb_plan_region import plan_fits_candidate
from ..pcb.pcb_rules_gate import require_rules_model
from ..pcb.pcb_routing_engine import PROTOCOL_VERSION, engine_identity
from ..pcb.pcb_workspace_tx import StagedApply
from . import plan_store
from .plan_store import OperationsBody, PlanKind

#: Planner -> its binding and the apply operation that replays it.
_BY_PLANNER: dict[str, tuple[str, PlanBinding]] = {
    binding.planner: (apply, binding) for apply, binding in PLAN_BINDINGS.items()}

#: The kinds whose solver is the routing engine (their plans record its build).
_ENGINE_KINDS = frozenset({"signal-route", "multilayer-route", "multi-pad-route",
                           "negotiated-routes", "special-routes", "length-tuning", "local-displacement",
                           "joint-displacement", "placement-repair-loop", "plane-fanout"})

for _apply, _binding in PLAN_BINDINGS.items():
    plan_store.register(PlanKind(
        kind=_binding.kind, body_model=OperationsBody,
        body_version="stitching-vias.v2" if _binding.kind == "stitching-vias" else f"{_binding.kind}.v1",
        planner=_binding.planner, apply_operation=_apply,
        required_dependencies=_binding.dependencies, freshness=_binding.freshness,
        evaluator_version="pcb_plan_region.v1" if _binding.freshness == "neighbourhood"
        else "exact.v1"))


def _result(plan: dict[str, Any]) -> PlanResult:
    operations = [item for item in plan.get("operations") or [] if isinstance(item, dict)]
    unrouted = plan.get("unrouted_connections") or []
    gate = plan.get("completion_gate") if isinstance(plan.get("completion_gate"), dict) else {}
    additions = any(item.get("op") in {"add_track", "add_via", "add_arc_track"}
                    for item in operations)
    partial = (plan.get("success") is not True and bool(gate.get("partial_ok")) and additions
               and int(gate.get("routed_connection_count") or 0) > 0)
    if plan.get("success") is True:
        status = "solved" if operations else "no_change"
    else:
        status = "partial" if partial else "failed"
    return PlanResult(status=status, applicable=status in {"solved", "partial", "no_change"},
                      complete=plan.get("success") is True and not unrouted,
                      open_count=len(unrouted) if isinstance(unrouted, list) else 0,
                      failure_kind=(None if plan.get("success") is True
                                    else str(plan.get("failure_kind") or "constraint_not_met")))


def _solver(kind: str) -> SolverRef:
    if kind not in _ENGINE_KINDS:
        return SolverRef(provider="kicad-auto")
    identity = engine_identity()
    return SolverRef(provider="routing-engine", build=identity.get("build"),
                     protocol_version=str(identity.get("protocol_version", PROTOCOL_VERSION)))


def store_plan(board: Path, planner: str, plan: dict[str, Any]) -> PlanEnvelope:
    """Store ``planner``'s ``plan`` (solved against ``board``) as an immutable envelope."""
    _apply, binding = _BY_PLANNER[planner]
    context = plan.get("context") if isinstance(plan.get("context"), dict) else {}
    body = {key: value for key, value in plan.items() if key != "context"}
    body["operations"] = list(plan.get("operations") or [])
    body["context"] = context
    reach = context.get("clearance_reach_mm")
    result = _result(plan)
    if result.applicable:
        require_rules_model(board, planner, body["operations"])
    return plan_store.put(
        board.parent, plan_store.PLAN_KINDS[binding.kind],
        subject=SubjectRef(kind="pcb_board", identity={"board": board.name},
                           state={"board": file_sha256(board)}),
        dependencies=plan_dependencies(binding, board, plan),
        reach_mm=float(reach) if isinstance(reach, (int, float)) and not isinstance(reach, bool)
        else None,
        solver=_solver(binding.kind), result=result, body=body)


def plan_summary(envelope: PlanEnvelope) -> dict[str, Any]:
    """What a plan tool returns about the stored plan; ``applicable_when_planned`` is the plan's
    own executability, not a promise that it is fresh now."""
    return {"plan_id": envelope.plan_id, "kind": envelope.kind, "status": envelope.result.status,
            "applicable_when_planned": envelope.result.applicable,
            "complete": envelope.result.complete, "open_count": envelope.result.open_count,
            "freshness": envelope.freshness.policy}


def consumed_by(manifest: dict[str, Any], plan_id: str) -> dict[str, Any] | None:
    for patch in manifest.get("patches") or []:
        if isinstance(patch, dict) and patch.get("plan_id") == plan_id:
            return {"patch_id": patch.get("patch_id"), "operation_id": patch.get("operation_id"),
                    "receipt": (patch.get("artifact") or {}).get("path")}
    return None


Prepare = Callable[[Path, dict[str, Any], Path], StagedApply]


def plan_prepare(plan_id: str, apply_operation: str,
                 prepare: Callable[[Path, dict[str, Any], Path, PlanEnvelope], StagedApply]
                 ) -> Prepare:
    """The family's prepare, behind the plan load every plan apply performs inside the lock:
    integrity, kind, unconsumed, dependencies and freshness."""
    def staged(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        envelope = plan_store.load(root, plan_id, apply_operation)
        plan_store.require_unconsumed(plan_id, consumed_by(manifest, plan_id))
        binding = PLAN_BINDINGS[apply_operation]
        plan_store.require_fresh(
            envelope, plan_dependencies(binding, candidate, envelope.body),
            {"board": file_sha256(candidate)},
            neighbourhood_holds=lambda: plan_fits_candidate(root, envelope.body, candidate))
        return prepare(root, manifest, candidate, envelope)
    return staged
