"""Project per-connection routed length vs straight-line distance from a negotiated plan.

The negotiated plan's ``routed_connections`` carry connection identity (start/end pad
ids) but not geometry; the matching route objects in the plan's per-net ``routes``
array carry their own ``metrics`` -- ``length_mm`` (routed) and ``straight_line_mm``, both
computed by the routing engine.  This module joins the two so an
apply receipt can report ``routed_mm`` / ``straight_mm`` / ``detour_ratio`` per connection
without a second pass over the plan artifact.  This is a pure projection; it never mutates
the plan or the board.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_pad_aliases import build_pcb_pad_alias_registry, pad_alias_for_object_id


def _net_names(graph: dict[str, Any]) -> dict[int, str]:
    """Map net code -> net name from the board graph (nets table, then pad fallback)."""
    names: dict[int, str] = {}
    nets = graph.get("nets") if isinstance(graph, dict) else None
    if isinstance(nets, dict):
        for code, entry in nets.items():
            if isinstance(entry, dict) and entry.get("name"):
                try:
                    names[int(code)] = str(entry["name"])
                except (TypeError, ValueError):
                    continue
    if not names:
        for pad in graph.get("objects", {}).get("pads", []):
            if not isinstance(pad, dict):
                continue
            code = pad.get("net")
            name = pad.get("net_name")
            if isinstance(code, int) and isinstance(name, str) and code not in names:
                names[code] = name
    return names


def project_connection_lengths(plan: dict[str, Any],
                               board_graph: dict[str, Any] | None = None,
                               board_path: Path | None = None) -> list[dict[str, Any]]:
    """Join a negotiated plan's routed connections to their routed and straight lengths.

    One entry per routed connection across every net in ``plan["routes"]``, each with
    ``start_pad_id`` / ``end_pad_id`` (canonical ``pad:<uuid>`` ids), the matching
    ``start_pad_alias`` / ``end_pad_alias`` (``reference.number``), ``net``, ``net_name``,
    ``routed_mm`` and ``straight_mm``, and ``detour_ratio`` (``routed_mm / straight_mm``)
    when the pads are apart.

    Exactly one of ``board_graph`` / ``board_path`` is required (only when there is at
    least one routed connection); ``board_path`` is resolved with
    :func:`kicad_auto_mcp.pcb.pcb_board.read_pcb_graph`.
    """
    per_net_results = plan.get("routes") if isinstance(plan, dict) else None
    if not isinstance(per_net_results, list) or not per_net_results:
        return []
    # Pre-scan so a plan with no routed copper never pays for a board read.
    has_routed = any(
        isinstance(net, dict) and isinstance(net.get("routed_connections"), list)
        and net["routed_connections"]
        for net in per_net_results
    )
    if not has_routed:
        return []
    if board_graph is None:
        if board_path is None:
            raise ValueError("project_connection_lengths needs board_graph or board_path")
        board_graph = read_pcb_graph(Path(board_path))
    net_names = _net_names(board_graph)
    try:
        aliases = build_pcb_pad_alias_registry(board_graph)
    except Exception:
        aliases = {}
    lengths: list[dict[str, Any]] = []
    for net_result in per_net_results:
        if not isinstance(net_result, dict):
            continue
        net = net_result.get("net")
        # The engine bridge builds one route per routed connection, in the same order.
        for connection, route in zip(net_result.get("routed_connections") or [],
                                     net_result.get("routes") or []):
            start, end = connection["start_pad_id"], connection["end_pad_id"]
            routed_mm = float(route["metrics"]["length_mm"])
            straight_mm = float(route["metrics"]["straight_line_mm"])
            entry: dict[str, Any] = {
                "start_pad_id": start, "end_pad_id": end,
                "start_pad_alias": pad_alias_for_object_id(aliases, start),
                "end_pad_alias": pad_alias_for_object_id(aliases, end),
                "net": net,
                "net_name": net_result.get("net_name") or (
                    net_names.get(net) if isinstance(net, int) else None),
                "routed_mm": round(routed_mm, 6), "straight_mm": round(straight_mm, 6),
            }
            if straight_mm > 0:
                entry["detour_ratio"] = round(routed_mm / straight_mm, 6)
            lengths.append(entry)
    return lengths
