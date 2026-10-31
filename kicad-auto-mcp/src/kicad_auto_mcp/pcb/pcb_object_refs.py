"""Resolve human PCB references and object IDs against a board graph."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..sch.object_aliases import is_kicad_uuid
from .pcb_board import read_pcb_graph
from .pcb_pad_aliases import (
    build_pcb_object_alias_registry,
    resolve_pad_ref,
    resolve_pad_refs,
    resolve_pcb_object_ref,
)
from .pcb_tool_contracts import SpecialRoutingProfile



def resolve_pad_id(board: Path, value: str) -> str:
    """Resolve one model pad reference to a canonical ``pad:<uuid>`` for the router.

    The router's own vocabulary is the ``pad:<uuid>`` object id, so a caller may
    write either that id or the human-facing ``reference.number`` alias (``U1.3``).
    Every value is validated against the board: a ``pad:<uuid>`` in canonical
    format can still be stale (the pad was removed since the id was captured,
    e.g. a blocker id from an earlier snapshot), and it must fail as
    ``no_such_pad`` here rather than leak to the router as an opaque
    ``pad target ... matched 0 objects`` provider error that reads exactly like
    a geometry seal.
    """
    return resolve_pad_ref(read_pcb_graph(board), value)


def resolve_pad_ids(board: Path, values: list[str]) -> list[str]:
    """Resolve a list of pad references in one graph read, always validating.

    Like :func:`_resolve_pad_id`, even canonical ``pad:<uuid>`` values are checked
    against the board so a stale id fails closed as ``no_such_pad`` instead of
    surfacing as an opaque router provider error.
    """
    return resolve_pad_refs(read_pcb_graph(board), list(values))


def resolve_special_profile_pad_refs(
    board: Path, profile: SpecialRoutingProfile,
) -> tuple[SpecialRoutingProfile, list[dict[str, str]]]:
    """Canonicalize every pad selector embedded in a special-route profile.

    ``net_pad_groups`` already accept aliases such as ``J1.A6``; v2 pair nodes
    and fanout waypoints must use the same public selector contract.  The
    canonical profile is what the plan persists and hashes, while the bounded
    mapping preserves how caller-facing aliases were resolved.
    """
    if not isinstance(profile, dict):
        raise ValueError("profile must be an object")
    resolved: SpecialRoutingProfile = json.loads(json.dumps(profile))
    mapping: list[dict[str, str]] = []

    nodes = resolved.get("pair_nodes")
    if isinstance(nodes, list):
        canonical_nodes: list[dict[str, str]] = []
        for index, node in enumerate(nodes):
            if isinstance(node, list) and len(node) == 2 and all(isinstance(v, str) for v in node):
                positive, negative = node
            elif isinstance(node, dict):
                positive, negative = node.get("positive_pad_id"), node.get("negative_pad_id")
                if not isinstance(positive, str) or not isinstance(negative, str):
                    raise ValueError(
                        f"profile.pair_nodes[{index}] requires positive_pad_id and negative_pad_id"
                    )
            else:
                raise ValueError(
                    f"profile.pair_nodes[{index}] must be an alias pair or pad-id object"
                )
            canonical_positive, canonical_negative = resolve_pad_ids(board, [positive, negative])
            canonical_nodes.append({"positive_pad_id": canonical_positive,
                                    "negative_pad_id": canonical_negative})
            for original, canonical in ((positive, canonical_positive),
                                        (negative, canonical_negative)):
                if original != canonical:
                    mapping.append({"input": original, "resolved_pad_id": canonical})
        resolved["pair_nodes"] = canonical_nodes

    topology = resolved.get("topology")
    if isinstance(topology, dict):
        for waypoint in topology.get("fanout_waypoints") or []:
            if not isinstance(waypoint, dict) or not isinstance(waypoint.get("pad_id"), str):
                continue
            original = waypoint["pad_id"]
            canonical = resolve_pad_id(board, original)
            waypoint["pad_id"] = canonical
            if original != canonical:
                mapping.append({"input": original, "resolved_pad_id": canonical})
    # Stable order makes the plan hash independent of traversal accidents.
    mapping = sorted({(item["input"], item["resolved_pad_id"]) for item in mapping})
    return resolved, [{"input": original, "resolved_pad_id": canonical}
                      for original, canonical in mapping]


def _is_canonical_object_id(value: str) -> bool:
    """True for a canonical ``kind:<single-token>`` object id.

    ``segment:<uuid>``, ``via:<uuid>`` and ``net:<code>`` are canonical; a compact
    id such as ``track:SIG:F.Cu:2.0,5.0->18.0,5.0`` carries extra colons and a bare
    ``reference`` (``C3``) carries none -- both need alias resolution.
    """
    if is_kicad_uuid(value):
        return True
    kind, _, rest = value.partition(":")
    if not kind or not rest:
        return False
    return ":" not in rest


def target_needs_alias_resolution(operation: dict[str, Any]) -> bool:
    """True when a patch operation's target names its object by alias/compact id.

    Footprint ``reference`` targets and ``object_id``/``object_ref_id`` values that
    are a compact id (``track:...``, ``via:...``) or a bare reference need to be
    canonicalized to ``kicad_uuid`` before the native apply, which only understands
    ``kind:<uuid>`` ids and bare KiCad uuids.
    """
    target = operation.get("target")
    if not isinstance(target, dict):
        return False
    if target.get("reference"):
        return True
    for key in ("object_id", "object_ref_id"):
        value = target.get(key)
        if isinstance(value, str) and value and not _is_canonical_object_id(value):
            return True
    return False


def _resolve_object_id(board: Path, value: str) -> str:
    """Resolve one model object reference (any kind) to its canonical object id.

    Pads resolve through ``reference.number``; footprints through ``reference``;
    tracks/vias/zones/keepouts/board_edges through their compact ids; canonical
    ``kind:<uuid>`` object ids and bare KiCad uuids pass through.  The graph is
    read only when the value is not already a canonical object id, keeping the
    canonical hot path free of a board re-parse.
    """
    if value in {"", None} or is_kicad_uuid(value):
        return resolve_pcb_object_ref(read_pcb_graph(board), value)
    graph = read_pcb_graph(board)
    registry = build_pcb_object_alias_registry(graph)
    if value in registry["by_object_id"]:
        return value
    return resolve_pcb_object_ref(graph, value, registry)


def resolve_object_ids(board: Path, values: list[str]) -> list[str]:
    """Resolve a list of object references in one graph read when any is an alias."""
    graph = read_pcb_graph(board)
    registry = build_pcb_object_alias_registry(graph)
    if all(value in registry["by_object_id"] for value in values):
        return list(values)
    return [resolve_pcb_object_ref(graph, value, registry) for value in values]


def resolve_footprint_ids(board: Path, footprint_ids: list[str] | None) -> list[str] | None:
    """Resolve footprint references / object ids / bare uuids to canonical footprint object ids.

    A displacement caller names the footprints it will allow to move by their ``reference``
    (``C3``) exactly as the diagnostic tools emit it; the planner itself compares against
    canonical ``footprint:<uuid>`` ids, so aliases are canonicalized in one graph read.
    """
    if not footprint_ids:
        return None
    graph = read_pcb_graph(board)
    registry = build_pcb_object_alias_registry(graph)
    resolved: list[str] = []
    for value in footprint_ids:
        object_id = (value if value in registry["by_object_id"]
                     else resolve_pcb_object_ref(graph, value, registry))
        if registry["kind_of"].get(object_id) != "footprint":
            raise ValueError(f"{value} does not name a footprint on this board")
        resolved.append(object_id)
    return resolved
