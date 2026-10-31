"""Resolve caller-named nets into the pad groups and net codes the router takes.

Every routing entry point speaks ``net_pad_groups``: a list of pad-object-id lists, one per net.
That is the router's own vocabulary, but it is not the caller's -- a caller who wants "route
+3V3, /usb_p and GND" has to read the board, group pads by net and emit uuids before it can ask
the question.  The board is already loaded on the server side, so that expansion belongs here.

Two things are resolved:

* ``nets`` -> ``net_pad_groups``.  Net names, ``net:<code>`` references and bare net codes all
  work, and the groups come back in the order the caller named them, because that order is a
  routability lever (see :func:`resolve_route_order`) and not a formatting detail.
* ``route_order`` -> net codes, so the detailed router can be told which net routes first
  without the caller having to know the board's internal net numbering.

Unknown or single-pad nets are refused rather than skipped: silently dropping a net from the
request is exactly the failure mode that makes a routing result read better than it is.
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
    caller gets an "unknown net" error naming it, which is recoverable, instead of routing the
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


def resolve_net_pad_groups(board: Path, nets: list[Any]) -> list[list[str]]:
    """Expand caller-named nets into pad-object-id groups, in the order they were named.

    Pads inside a group are ordered by ``(reference, number, object_id)`` so the same request
    against the same board always produces the same groups -- a replay that has to be
    byte-identical cannot depend on the board file's pad order.
    """
    if not nets:
        raise ValueError("nets must name at least one net")
    graph = read_pcb_graph(Path(board))
    grouped = _pads_by_net(graph)
    by_name = _net_codes_by_name(graph)
    unknown: list[str] = []
    resolved: list[int] = []
    for reference in nets:
        code = _resolve_one(reference, by_name, set(grouped))
        if code is None:
            unknown.append(str(reference))
        elif code in resolved:
            raise ValueError(f"net {reference!r} is named more than once in nets")
        else:
            resolved.append(code)
    if unknown:
        available = ", ".join(sorted(by_name)[:20])
        raise ValueError(f"no net on this board matches {unknown}; board nets include: {available}")
    groups: list[list[str]] = []
    thin: list[str] = []
    for code in resolved:
        pads = sorted(grouped[code],
                      key=lambda pad: (str(pad.get("reference") or ""), str(pad.get("number") or ""),
                                       str(pad.get("object_id") or "")))
        ids = [str(pad["object_id"]) for pad in pads]
        if len(ids) < 2:
            thin.append(f"{pads[0].get('net_name') if pads else code} ({len(ids)} pad)")
            continue
        groups.append(ids)
    if thin:
        raise ValueError("a routable net needs at least two pads; these do not: " + ", ".join(thin))
    return groups


def resolve_net_codes(board: Path, nets: list[Any]) -> list[int]:
    """Resolve caller-named nets (names, ``net:<code>`` references or bare codes)
    to net codes, in the order they were named.

    This is the net-scoped rip-up (and any other "name a set of nets" call) entry
    point: it returns codes for the *whole* nets, without the at-least-two-pads
    constraint that ``resolve_net_pad_groups`` applies, so a caller can clear the
    copper of a single-pad or copper-only net. Unknown nets are refused rather
    than silently dropped.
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


def resolve_route_order(board: Path, route_order: list[Any]) -> list[int]:
    """Resolve an explicit routing order into net codes.

    Order is the lever that decides which connection loses on a congested board, so a reference
    that matches nothing on the board is refused here rather than quietly dropped by the router.
    """
    graph = read_pcb_graph(Path(board))
    known = set(_pads_by_net(graph))
    by_name = _net_codes_by_name(graph)
    codes: list[int] = []
    unknown: list[str] = []
    for reference in route_order:
        code = _resolve_one(reference, by_name, known)
        if code is None:
            unknown.append(str(reference))
        elif code not in codes:
            codes.append(code)
    if unknown:
        raise ValueError(f"route_order names nets that are not on this board: {unknown}")
    return codes


def resolve_bus_groups(board: Path, bus_groups: list[list[Any]],
                       selected_codes: set[int] | None = None) -> list[list[int]]:
    """Resolve explicit bus blocks and reject ambiguous membership.

    A bus is deliberately caller-declared.  Net-name prefixes are not reliable enough to
    infer electrical membership, especially on boards with multiple chip-select or power
    branches.  ``selected_codes`` makes a group fail closed when it names a net outside the
    current routing request.
    """
    if not isinstance(bus_groups, list) or not bus_groups:
        raise ValueError("bus_groups must contain at least one group")
    graph = read_pcb_graph(Path(board))
    known = set(_pads_by_net(graph))
    by_name = _net_codes_by_name(graph)
    seen: set[int] = set()
    resolved: list[list[int]] = []
    for index, group in enumerate(bus_groups):
        if not isinstance(group, list) or len(group) < 2:
            raise ValueError(f"bus_groups[{index}] must contain at least two nets")
        block: list[int] = []
        for reference in group:
            code = _resolve_one(reference, by_name, known)
            if code is None:
                raise ValueError(f"bus_groups[{index}] names an unknown net: {reference!r}")
            if selected_codes is not None and code not in selected_codes:
                raise ValueError(f"bus_groups[{index}] names net {reference!r} outside the routing request")
            if code in seen or code in block:
                raise ValueError(f"bus net {reference!r} appears more than once")
            block.append(code)
        seen.update(block)
        resolved.append(block)
    return resolved
