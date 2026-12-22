"""Resolve caller-named nets to net codes.

Net names, ``net:<code>`` references and bare net codes all work.  An unknown net is refused
rather than skipped: silently dropping one makes a result read better than it is.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph


def _pads_by_net(graph: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for pad in graph.get("objects", {}).get("pads", []) or []:
        net = pad.get("net")
        if isinstance(net, int) and net > 0:
            grouped.setdefault(net, []).append(pad)
    return grouped


def _net_codes_by_name(graph: dict[str, Any]) -> dict[str, int]:
    """Map every net name on the board to its code.

    A name that somehow appears on two codes is dropped rather than resolved arbitrarily: the
    caller gets an "unknown net" error naming it, which is recoverable, instead of touching the
    wrong copper.
    """
    seen: dict[str, set[int]] = {}
    for pad in graph.get("objects", {}).get("pads", []) or []:
        name, net = pad.get("net_name"), pad.get("net")
        if isinstance(name, str) and name and isinstance(net, int) and net > 0:
            seen.setdefault(name, set()).add(net)
    return {name: next(iter(codes)) for name, codes in seen.items() if len(codes) == 1}


def _resolve_one(reference: Any, by_name: dict[str, int], known: set[int]) -> int | None:
    """Resolve one caller reference to a net code, or None when the board has no such net."""
    if isinstance(reference, bool):
        return None
    if isinstance(reference, int):
        return reference if reference in known else None
    if not isinstance(reference, str) or not reference.strip():
        return None
    text = reference.strip()
    # A name always wins over the numeric readings below, so a net literally called "12"
    # resolves to itself rather than to net code 12.
    if text in by_name:
        return by_name[text]
    if text.startswith("net:"):
        tail = text[4:]
        if tail in by_name:
            return by_name[tail]
        text = tail
    try:
        code = int(text)
    except ValueError:
        return None
    return code if code in known else None


def resolve_net_codes(board: Path, nets: list[Any]) -> list[int]:
    """Resolve caller-named nets (names, ``net:<code>`` references or bare codes)
    to net codes, in the order they were named.

    Unknown nets are refused rather than silently dropped.
    """
    if not nets:
        raise ValueError("nets must name at least one net")
    graph = read_pcb_graph(Path(board))
    known = set(_pads_by_net(graph))
    by_name = _net_codes_by_name(graph)
    codes: list[int] = []
    unknown: list[str] = []
    for reference in nets:
        code = _resolve_one(reference, by_name, known)
        if code is None:
            unknown.append(str(reference))
        elif code not in codes:
            codes.append(code)
    if unknown:
        available = ", ".join(sorted(by_name)[:20])
        raise ValueError(f"no net on this board matches {unknown}; board nets include: {available}")
    return codes


def resolve_net_references(graph: dict[str, Any], references: list[Any]) -> dict[str, list[int]]:
    """Resolve each net reference (name, ``net:<code>``, code or ``fnmatch`` glob such as
    ``/CSI_*``) to its net codes on ``graph``.  A reference matching nothing fails closed."""
    import fnmatch

    known = set(_pads_by_net(graph))
    by_name = _net_codes_by_name(graph)
    resolved: dict[str, list[int]] = {}
    unknown: list[str] = []
    for reference in references:
        code = _resolve_one(reference, by_name, known)
        if code is not None:
            resolved[str(reference)] = [code]
            continue
        text = str(reference).strip()
        matches = (sorted({c for name, c in by_name.items() if fnmatch.fnmatchcase(name, text)})
                   if any(ch in text for ch in "*?[") else [])
        if matches:
            resolved[str(reference)] = matches
        else:
            unknown.append(text)
    if unknown:
        available = ", ".join(sorted(by_name)[:20])
        raise ValueError(f"no net on this board matches {unknown}; board nets include: {available}")
    return resolved
