"""Stored routing plans: load a hash-bound plan artifact and read what its envelope reports.

A plan tool persists its solve as a content-addressed workspace artifact; the matching apply
replays it by ``plan_id``.  This module owns that binding (``load_workspace_plan``) and the
readers both sides share, so the plan response and the apply receipt report one canonical
open-connection list (``plan_unrouted_connections``) whichever envelope carried it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..core.hash_utils import digest_hex, file_sha256, sha256_ref
from .pcb_plan_region import plan_fits_candidate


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


def workspace_plan_digest(root: Path, plan_id: str) -> str:
    """The canonical digest of a stored plan (its body without the trailing newline)."""
    raw = (root / plan_id.removeprefix("artifact:")).read_bytes()
    return sha256_ref(raw[:-1] if raw.endswith(b"\n") else raw)


def load_workspace_plan(root: Path, plan_id: str, expected_plan_sha256: str | None,
                        candidate: Path, *,
                        tool: str = "plan_pcb_negotiated_routes") -> dict[str, Any]:
    """Resolve and verify a hash-bound routing plan stored in the workspace.

    ``plan_id`` is the ``plan_artifact.artifact_id`` returned by the matching planner (``tool``)
    and must point inside the workspace -- which is the contract that the plan was solved against
    the workspace's own candidate board.  ``expected_plan_sha256`` is the ``sha256:`` reference
    from the same ``plan_artifact``; when supplied it is checked before the board binding, so a
    tampered or stale artifact is rejected without consulting the board.
    """
    if not isinstance(plan_id, str) or not plan_id:
        raise ValueError(f"plan_id must be a non-empty artifact_id from {tool}")
    prefix = "artifact:"
    if not plan_id.startswith(prefix):
        raise ValueError("plan_id must be an artifact_id (plan_artifact.artifact_id from the plan tool)")
    relative = Path(plan_id[len(prefix):])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("plan_id path must stay inside the workspace")
    path = (root / relative).resolve()
    if path.parent != root and root not in path.parents:
        raise ValueError("plan_id path must stay inside the workspace")
    if not path.is_file() or path.suffix != ".json":
        raise ValueError(f"plan artifact was not found: {plan_id}")
    raw = path.read_bytes()
    # persist_json_artifact writes the canonical body plus a trailing newline; the returned
    # sha256: reference is over the body alone, so reproduce it the same way.
    body = raw[:-1] if raw.endswith(b"\n") else raw
    actual = sha256_ref(body)
    embedded_digest = re.search(r"-([0-9a-f]{20})$", path.stem)
    if embedded_digest is not None and not digest_hex(actual).startswith(embedded_digest.group(1)):
        raise ValueError(
            "plan artifact content does not match its content-addressed plan_id; "
            "replan against the workspace candidate board"
        )
    if expected_plan_sha256 is not None and actual != expected_plan_sha256:
        # Compact responses strip digests from text, so the field names must carry the meaning.
        raise ValueError(
            f"plan artifact hash mismatch: expected_plan_sha256 {expected_plan_sha256} is not "
            f"this plan's plan_artifact.sha256 {actual} (the canonical plan digest, not the plan "
            "file's hash); pass plan_artifact.sha256 from the plan response or replan")
    plan = json.loads(raw.decode("utf-8"))
    board_hash = (plan.get("context") or {}).get("board_hash")
    # Another apply since the plan changes the hash; the plan holds while nothing it depends on
    # changed (pcb_plan_region).
    if board_hash != file_sha256(candidate) and not plan_fits_candidate(root, plan, candidate):
        raise ValueError(
            f"plan was solved against board {board_hash}, and the candidate has since changed "
            "near its copper (within its rules' clearance reach), on its nets or in the objects "
            "it targets, or the plan states no clearance reach and so depends on the whole board; "
            "replan against the workspace candidate board")
    return plan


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
