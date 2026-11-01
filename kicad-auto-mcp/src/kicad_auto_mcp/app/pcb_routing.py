"""Routing applies: every stored routing plan replayed through the one execution order.

Routing copper must pass DRC and its own connectivity judgement on the staged board
(``ROUTING_APPLY``); stitching and plane fan-out have no connection target and need DRC only
(``COPPER_APPLY``).  Neither can be turned off by the caller.
"""

from __future__ import annotations

from pathlib import Path

from ..core.outcome import ApplyOutcome
from ..pcb.pcb_plan_apply import (prepare_net_plan, prepare_repair_plan, prepare_two_pad_plan,
                                  prepare_via_plan, require_plan_kind)
from ..pcb.pcb_special_routing import prepare_special
from ..pcb.pcb_workspace_operations import prepare_negotiated
from .context import RequestContext
from .pcb_apply import apply_staged
from .policies import COPPER_APPLY, ROUTING_APPLY


def route_two_pad(ctx: RequestContext, workspace: Path, plan_id: str,
                  expected_plan_sha256: str | None, dry_run: bool,
                  apply_tool: str) -> ApplyOutcome:
    """``route_pcb_workspace_signal`` / ``route_pcb_workspace_multilayer_signal``."""
    require_plan_kind(plan_id, apply_tool)
    return apply_staged(ctx, workspace, operation=apply_tool, policy=ROUTING_APPLY,
                        prepare=prepare_two_pad_plan(plan_id, expected_plan_sha256, apply_tool),
                        dry_run=dry_run)


def route_net(ctx: RequestContext, workspace: Path, plan_id: str,
              expected_plan_sha256: str | None, dry_run: bool) -> ApplyOutcome:
    require_plan_kind(plan_id, "route_pcb_workspace_net")
    return apply_staged(ctx, workspace, operation="route_pcb_workspace_net",
                        policy=ROUTING_APPLY,
                        prepare=prepare_net_plan(plan_id, expected_plan_sha256), dry_run=dry_run)


def route_negotiated(ctx: RequestContext, workspace: Path, plan_id: str,
                     expected_plan_sha256: str | None, dry_run: bool) -> ApplyOutcome:
    require_plan_kind(plan_id, "route_pcb_workspace_negotiated")
    return apply_staged(ctx, workspace, operation="route_pcb_workspace_negotiated",
                        policy=ROUTING_APPLY,
                        prepare=prepare_negotiated(plan_id, expected_plan_sha256),
                        dry_run=dry_run)


def route_special(ctx: RequestContext, workspace: Path, plan_id: str,
                  expected_plan_sha256: str | None, dry_run: bool) -> ApplyOutcome:
    require_plan_kind(plan_id, "route_pcb_workspace_special")
    return apply_staged(ctx, workspace, operation="route_pcb_workspace_special",
                        policy=ROUTING_APPLY,
                        prepare=prepare_special(plan_id, expected_plan_sha256), dry_run=dry_run)


def repair_placement(ctx: RequestContext, workspace: Path, plan_id: str,
                     expected_plan_sha256: str | None, dry_run: bool,
                     apply_tool: str) -> ApplyOutcome:
    """A footprint repair and the reroute of every net it disturbs, judged as routing."""
    require_plan_kind(plan_id, apply_tool)
    return apply_staged(ctx, workspace, operation=apply_tool, policy=ROUTING_APPLY,
                        prepare=prepare_repair_plan(plan_id, expected_plan_sha256, apply_tool),
                        dry_run=dry_run)


def apply_via_plan(ctx: RequestContext, workspace: Path, plan_id: str,
                   expected_plan_sha256: str | None, dry_run: bool,
                   apply_tool: str) -> ApplyOutcome:
    """``stitch_pcb_workspace_vias`` / ``fanout_pcb_workspace_plane_vias``."""
    require_plan_kind(plan_id, apply_tool)
    return apply_staged(ctx, workspace, operation=apply_tool, policy=COPPER_APPLY,
                        prepare=prepare_via_plan(plan_id, expected_plan_sha256, apply_tool),
                        dry_run=dry_run)
