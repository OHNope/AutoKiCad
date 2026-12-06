"""Stored routing plans: load a hash-bound plan artifact and read what its envelope reports.

A plan tool persists its solve as a content-addressed workspace artifact; the matching apply
replays it by ``plan_id``.  This module owns that binding (``load_workspace_plan``) and the
readers both sides share, so the plan response and the apply receipt report one canonical
open-connection list (``plan_unrouted_connections``) whichever envelope carried it.
"""

from __future__ import annotations

from collections import Counter
from typing import Any



#: Operations that put copper on the board.  A partial plan without one would only rip up.
COPPER_ADDITION_OPS = frozenset({"add_track", "add_via", "add_arc_track"})


def plan_solved_partial_ok(plan: dict[str, Any]) -> bool:
    """The ``partial_ok`` a stored incomplete negotiated plan was solved under, which
    ``fail_closed_incomplete_route`` stamps into ``completion_gate`` at solve time (a complete
    plan has no stamp and answers False)."""
    gate = plan.get("completion_gate")
    return isinstance(gate, dict) and gate.get("partial_ok") is True


def plan_unrouted_connections(plan: dict[str, Any],
                              pad_nets: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Every connection a negotiated plan leaves open: the top-level list and each per-net
    route's own, deduplicated by pad pair."""
    found: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()

    def add(connection: Any, net: Any = None) -> None:
        if not isinstance(connection, dict):
            return
        pair = (connection.get("start_pad_id"), connection.get("end_pad_id"))
        if pair != (None, None):
            if pair in seen:
                return
            seen.add(pair)
        entry = dict(connection)
        if entry.get("net") is None and net is not None:
            entry["net"] = net
        if not entry.get("net_name") and pad_nets:
            name = pad_nets.get(str(pair[0])) or pad_nets.get(str(pair[1]))
            if name:
                entry["net_name"] = name
        found.append(entry)

    for connection in plan.get("unrouted_connections") or []:
        add(connection)
    for route in plan.get("routes") or []:
        if isinstance(route, dict):
            for connection in route.get("unrouted_connections") or []:
                add(connection, route.get("net"))
    return found


def unrouted_footprints(connections: list[dict[str, Any]], pads: list[dict[str, Any]]) -> dict[str, Any]:
    """Rank endpoint footprints across the complete residual, counting each pair once per owner."""
    owners = {pad["object_id"]: pad["reference"] for pad in pads if pad.get("reference")}
    counts: Counter[str] = Counter()
    endpoints = []
    for connection in connections:
        refs = {owners[connection[key]] for key in ("start_pad_id", "end_pad_id")
                if connection.get(key) in owners}
        endpoints.append(refs)
        counts.update(refs)
    top = sorted(counts, key=lambda ref: (-counts[ref], ref))[:5]
    return {"top": [{"reference": ref, "connections": counts[ref]} for ref in top],
            "connections_touching_top": sum(not refs.isdisjoint(top) for refs in endpoints)}


def plan_routed_pairs(plan: dict[str, Any]) -> list[tuple[str, str]]:
    """The (start, end) pad pairs a negotiated plan claims it routed."""
    pairs: list[tuple[str, str]] = []
    sources = [plan.get("routed_connections") or []]
    sources.extend(route.get("routed_connections") or []
                   for route in plan.get("routes") or [] if isinstance(route, dict))
    for source in sources:
        for connection in source:
            if not isinstance(connection, dict):
                continue
            start, end = connection.get("start_pad_id"), connection.get("end_pad_id")
            if isinstance(start, str) and isinstance(end, str) and (start, end) not in pairs:
                pairs.append((start, end))
    return pairs


def plan_pad_groups(plan: dict[str, Any]) -> list[list[str]]:
    """The pad groups a stored plan actually solved, read back out of the plan.

    A ``plan_id`` apply is a replay, so it does not take ``net_pad_groups`` -- but the
    post-apply connectivity gate still has to check the same pads, and an empty group
    list would make it vacuously "connected".  Each per-net envelope carries the
    ``pad_ids`` it was solved for, which is exactly that input.
    """
    groups: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for route in plan.get("routes") or []:
        pad_ids = route.get("pad_ids") if isinstance(route, dict) else None
        if not isinstance(pad_ids, list) or len(pad_ids) < 2:
            continue
        group = tuple(str(pad_id) for pad_id in pad_ids)
        if group in seen:
            continue
        seen.add(group)
        groups.append(list(group))
    return groups
