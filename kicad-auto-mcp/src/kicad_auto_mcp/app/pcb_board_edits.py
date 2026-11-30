"""Direct board edits and placement: patches, zones, outlines, single objects, layout replays.

Direct edits use advisory DRC; copper patch operations select their required checks.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..core.operation_control import start_operation
from ..core.outcome import ApplyOutcome
from ..pcb.pcb_contracts import zone_fill_arguments
from ..pcb.pcb_plan_apply import prepare_pad_distance_plan
from ..pcb.pcb_workspace_layout import prepare_layout
from ..pcb.pcb_workspace_tx import StagedApply
from .context import RequestContext, new_context
from .pcb_apply import apply_staged
from .pcb_plans import plan_prepare
from .pcb_manual_copper import prepare_hand_patch
from .policies import COPPER_APPLY, EDIT_APPLY, MANUAL_COPPER_APPLY, drc_requested

Prepare = Callable[[Path, dict[str, Any], Path], StagedApply]


def apply_edit(ctx: RequestContext, workspace: Path, operation: str, prepare: Prepare, *,
               dry_run: bool, run_drc: bool) -> ApplyOutcome:
    return apply_staged(ctx, workspace, operation=operation, policy=EDIT_APPLY, prepare=prepare,
                        dry_run=dry_run, not_requested=drc_requested(run_drc))


def apply_workspace_patch(ctx: RequestContext, workspace: Path, operations: list[dict[str, Any]],
                          manual_copper_id: str | None, *, dry_run: bool,
                          run_drc: bool) -> ApplyOutcome:
    """Select the existing edit, generated copper, or justified manual copper policy."""
    prepare = prepare_hand_patch(operations, manual_copper_id, preview_checks=dry_run)
    if manual_copper_id:
        return apply_staged(ctx, workspace, operation="apply_pcb_workspace_patch",
                            policy=MANUAL_COPPER_APPLY, prepare=prepare, dry_run=dry_run)
    if "teardrops" in zone_fill_arguments(operations):
        return apply_staged(ctx, workspace, operation="apply_pcb_workspace_patch",
                            policy=COPPER_APPLY, prepare=prepare, dry_run=dry_run)
    return apply_edit(ctx, workspace, "apply_pcb_workspace_patch", prepare, dry_run=dry_run,
                      run_drc=run_drc)


def operations_edit(operations: list[dict[str, Any]],
                    detail: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None
                    ) -> Prepare:
    """A fixed operation list, resolved before the lock."""
    def prepare(_root: Path, _manifest: dict[str, Any], _candidate: Path) -> StagedApply:
        return StagedApply(operations=list(operations), detail=detail)
    return prepare


def refine_pad_distance(ctx: RequestContext, workspace: Path, plan_id: str, *, dry_run: bool,
                        run_drc: bool) -> ApplyOutcome:
    return apply_edit(ctx, workspace, "refine_pcb_workspace_pad_distance",
                      plan_prepare(plan_id, "refine_pcb_workspace_pad_distance",
                                   prepare_pad_distance_plan),
                      dry_run=dry_run, run_drc=run_drc)


def apply_layout(workspace: Path, plan_id: str, *, dry_run: bool, run_drc: bool,
                 operation_id: str | None, max_runtime_ms: float | None) -> ApplyOutcome:
    """Replay a bound layout plan under a cancellable operation receipt.

    The operation id is the apply's identity, so a cancel or timeout before the commit point is a
    ``rejected`` outcome and the candidate is untouched.
    """
    root = Path(workspace).expanduser().resolve()
    handle = start_operation(root, "layout_pcb_workspace", operation_id, max_runtime_ms)
    try:
        outcome = apply_staged(new_context(operation_id=handle.operation_id), root,
                               operation="layout_pcb_workspace", policy=EDIT_APPLY,
                               prepare=plan_prepare(plan_id, "layout_pcb_workspace",
                                                    prepare_layout), dry_run=dry_run,
                               not_requested=drc_requested(run_drc), guard=handle.checkpoint)
    except Exception as exc:
        handle.finish("failed", reason=type(exc).__name__)
        raise
    if outcome.status == "rejected" and outcome.rejection is not None \
            and outcome.rejection.error_code in {"operation_canceled", "operation_timeout"}:
        handle.finish("canceled", reason=str(outcome.rejection.reason.get("cancel_reason")))
    else:
        handle.finish("completed")
    return outcome


