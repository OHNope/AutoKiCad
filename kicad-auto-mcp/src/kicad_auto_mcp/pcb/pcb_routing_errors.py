"""The completion gate of a routing plan: an incomplete plan is never a success."""

from __future__ import annotations

from typing import Any


def fail_closed_incomplete_route(plan: dict[str, Any], partial_ok: bool) -> dict[str, Any]:
    """Make an incomplete plan explicit; partial copper is never a success verdict."""
    metrics = plan.get("metrics") if isinstance(plan.get("metrics"), dict) else {}
    unrouted = int(metrics.get("unrouted_connection_count") or 0)
    if unrouted <= 0:
        return plan
    plan["success"] = False
    plan["status"] = "partially_routed"
    plan["failure_kind"] = plan.get("failure_kind") or "incomplete_route"
    plan["completion_gate"] = {
        "requested_connection_count": int(metrics.get("requested_connection_count") or 0),
        "routed_connection_count": int(metrics.get("routed_connection_count") or 0),
        "unrouted_connection_count": unrouted,
        "partial_ok": partial_ok,
        "action": "do_not_treat_as_complete; diagnose each unrouted connection",
    }
    return plan
