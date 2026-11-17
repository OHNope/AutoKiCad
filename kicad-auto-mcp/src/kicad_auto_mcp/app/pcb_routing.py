"""Routing applies: every stored routing plan replayed through the one execution order.

Routing copper must pass DRC and its own connectivity judgement on the staged board
(``ROUTING_APPLY``); stitching and plane fan-out have no connection target and need DRC only
(``COPPER_APPLY``); length tuning needs DRC, the staged lengths the plan predicted and the
tuned pads joined (``TUNING_APPLY``).  None can be turned off by the caller.
"""

from __future__ import annotations

from pathlib import Path

from ..core.outcome import ApplyOutcome
from ..pcb.pcb_plan_apply import (prepare_net_plan, prepare_repair_plan, prepare_two_pad_plan,
                                  prepare_via_plan)
from ..pcb.pcb_length_tuning import prepare_length_tuning
from ..pcb.pcb_special_routing import prepare_special
from ..pcb.pcb_workspace_operations import prepare_negotiated
from .context import RequestContext
from .pcb_apply import apply_staged
from .pcb_plans import plan_prepare
from .policies import COPPER_APPLY, ROUTING_APPLY, TUNING_APPLY


def route_two_pad(ctx: RequestContext, workspace: Path, plan_id: str,
                  dry_run: bool,
                  apply_tool: str) -> ApplyOutcome:
    """``route_pcb_workspace_signal`` / ``route_pcb_workspace_multilayer_signal``."""
    return apply_staged(ctx, workspace, operation=apply_tool, policy=ROUTING_APPLY,
                        prepare=plan_prepare(plan_id, apply_tool, prepare_two_pad_plan),
                        dry_run=dry_run)


def route_net(ctx: RequestContext, workspace: Path, plan_id: str,
              dry_run: bool) -> ApplyOutcome:
    return apply_staged(ctx, workspace, operation="route_pcb_workspace_net",
                        policy=ROUTING_APPLY,
                        prepare=plan_prepare(plan_id, "route_pcb_workspace_net", prepare_net_plan),
                        dry_run=dry_run)


def route_negotiated(ctx: RequestContext, workspace: Path, plan_id: str,
                     dry_run: bool) -> ApplyOutcome:
    return apply_staged(ctx, workspace, operation="route_pcb_workspace_negotiated",
                        policy=ROUTING_APPLY,
                        prepare=plan_prepare(plan_id, "route_pcb_workspace_negotiated",
                                             prepare_negotiated),
                        dry_run=dry_run)


def route_special(ctx: RequestContext, workspace: Path, plan_id: str,
                  dry_run: bool) -> ApplyOutcome:
    return apply_staged(ctx, workspace, operation="route_pcb_workspace_special",
                        policy=ROUTING_APPLY,
                        prepare=plan_prepare(plan_id, "route_pcb_workspace_special",
                                             prepare_special), dry_run=dry_run)


def tune_length(ctx: RequestContext, workspace: Path, plan_id: str,
                dry_run: bool) -> ApplyOutcome:
    return apply_staged(ctx, workspace, operation="tune_pcb_workspace_length",
                        policy=TUNING_APPLY,
                        prepare=plan_prepare(plan_id, "tune_pcb_workspace_length",
                                             prepare_length_tuning), dry_run=dry_run)


def repair_placement(ctx: RequestContext, workspace: Path, plan_id: str,
                     dry_run: bool,
                     apply_tool: str) -> ApplyOutcome:
    """A footprint repair and the reroute of every net it disturbs, judged as routing."""
    return apply_staged(ctx, workspace, operation=apply_tool, policy=ROUTING_APPLY,
                        prepare=plan_prepare(plan_id, apply_tool, prepare_repair_plan(apply_tool)),
                        dry_run=dry_run)


def apply_via_plan(ctx: RequestContext, workspace: Path, plan_id: str,
                   dry_run: bool,
                   apply_tool: str) -> ApplyOutcome:
    """``stitch_pcb_workspace_vias`` / ``fanout_pcb_workspace_plane_vias``."""
    return apply_staged(ctx, workspace, operation=apply_tool, policy=COPPER_APPLY,
                        prepare=plan_prepare(plan_id, apply_tool, prepare_via_plan(apply_tool)),
                        dry_run=dry_run)
