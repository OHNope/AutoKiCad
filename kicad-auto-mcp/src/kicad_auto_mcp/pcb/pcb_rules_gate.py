"""The mechanical check planned and hand-written copper passes: judged once under the project rules.

:func:`copper_findings` runs added tracks, arcs and vias through ``check_copper``, the only
clearance model.  A plan's copper is judged before the plan is stored (:func:`require_rules_model`)
and a patch's copper on its staged board (``app.pcb_copper_write``).  KiCad DRC stays the final
judge: a clearance it still reports on copper that passed here is labelled
``rules_model_divergence`` (:func:`label_divergence`).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from .pcb_board import read_pcb_graph
from .pcb_copper_legality import check_copper
from .pcb_routing_rules import resolve_routing_rules

#: Operations that put copper on the board.
COPPER_ADDITION_OPS = frozenset({"add_track", "add_via", "add_arc_track"})



def named_net_codes(graph: dict[str, Any], operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``operations`` with every net given as ``graph``'s code (the patch contract takes either)."""
    codes = {str(net.get("name")): int(net["code"]) for net in graph["objects"].get("nets") or []}
    return [{**op, "arguments": {**op["arguments"], "net": codes[op["arguments"]["net_name"]]}}
            if op["arguments"].get("net") is None else op for op in operations]


def copper_findings(board: Path, operations: list[dict[str, Any]],
                    graph: dict[str, Any] | None = None, *,
                    removed_object_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """The findings on ``operations``' added copper under the project rules of ``board``, less
    ``removed_object_ids``; empty when every item holds."""
    adds = [op for op in operations if op.get("op") in COPPER_ADDITION_OPS]
    if not adds:
        return []
    graph = graph if graph is not None else read_pcb_graph(board)
    verdict = check_copper(board, graph, named_net_codes(graph, adds),
                           rules=resolve_routing_rules(board, graph),
                           removed_object_ids=removed_object_ids)
    return list(verdict.get("findings") or [])


def require_rules_model(board: Path, planner: str, operations: list[dict[str, Any]]) -> None:
    """Refuse a plan whose copper is illegal under the project rules."""
    findings = copper_findings(board, operations)
    if findings:
        rules = sorted({str(f.get("kind")) for f in findings})
        raise KicadAutoError(
            "rules_model_divergence",
            f"{planner} planned copper the rules model refuses ({', '.join(rules)}): the planner "
            "and the rules model disagree", planner=planner, rules=rules, findings=findings[:10],
            finding_count=len(findings))


_KICAD_RULE = re.compile(r"\((?P<rule>[^()]*?)\s+clearance\s+(?P<required>[0-9.]+)\s*mm;\s*"
                         r"actual\s+(?P<actual>[0-9.]+)\s*mm\)")


def label_divergence(violation: dict[str, Any]) -> dict[str, Any] | None:
    """KiCad's clearance finding on copper the rules model passed, with the rule KiCad named
    (``netclass 'DP_CSI_A_CLK'``, ``rule 'x'``) parsed from its text; None for other findings."""
    if violation.get("type") not in {"clearance", "hole_clearance", "copper_edge_clearance"}:
        return None
    text = str(violation.get("description") or "")
    match = _KICAD_RULE.search(text)
    return {"label": "rules_model_divergence", "kicad_type": violation.get("type"),
            "kicad_rule": match.group("rule").strip() if match else None,
            "required_mm": float(match.group("required")) if match else None,
            "actual_mm": float(match.group("actual")) if match else None,
            "description": text}
