"""The mechanical check every stored copper plan passes: the engine judges its copper once.

Every planner places copper under ``RoutingRules`` and the routing engine is the only clearance
model; this gate runs a plan's added tracks, arcs and vias through the engine's ``check_copper``
under the full project rules (its ripups removed) before the plan is stored.  A finding means the
planner and the rules model disagree, named by planner and rule, and the plan is refused.  KiCad
DRC stays the final judge: a clearance it still reports on gated copper is labelled
``rules_model_divergence`` (:func:`label_divergence`).
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from .pcb_board import read_pcb_graph
from .pcb_design_rules import copy_board_with_rules
from .pcb_routing_engine import check_copper, routing_timeout_s
from .pcb_routing_rules import rebind_net_codes, resolve_routing_rules
from .pcb_workspace_tx import write_board_operations

ADDS = frozenset({"add_track", "add_arc_track", "add_via"})
_REMOVES = {"remove_track": ("tracks",), "remove_arc_track": ("arcs",), "remove_via": ("vias",)}
_COPPER = ADDS | set(_REMOVES) | {"fill_zones"}


def _removed_ids(graph: dict[str, Any], operations: list[dict[str, Any]]) -> list[str]:
    """Engine object ids of the copper ``operations`` rip up (a target names a uuid or an id)."""
    objects = graph.get("objects") or {}
    by_uuid = {str(item.get("kicad_uuid")): str(item.get("object_id"))
               for kind in ("tracks", "arcs", "vias") for item in objects.get(kind) or []}
    removed = []
    for op in operations:
        if op.get("op") in _REMOVES:
            target = op.get("target") or {}
            removed.append(str(target.get("object_id") or by_uuid.get(str(target.get("kicad_uuid")))))
    return removed


def copper_findings(board: Path, operations: list[dict[str, Any]],
                    graph: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The engine's findings on ``operations``' added copper under the project rules of
    ``board``; empty when every item holds."""
    adds = [op for op in operations if op.get("op") in ADDS]
    if not adds:
        return []
    moves = [op for op in operations if op.get("op") not in _COPPER]
    if not moves:
        graph = graph if graph is not None else read_pcb_graph(board)
        return _findings(board, graph, adds, _removed_ids(graph, operations))
    # A repair plan's copper is routed on its moved footprints: judge it on the moved board,
    # whose native save may renumber the nets.
    source = graph if graph is not None else read_pcb_graph(board)
    with tempfile.TemporaryDirectory(prefix="rules-gate-") as scratch:
        staged = copy_board_with_rules(board, Path(scratch) / board.name)
        write_board_operations(staged, moves)
        graph = read_pcb_graph(staged)
        codes = rebind_net_codes(source, graph)
        adds = [{**op, "arguments": {**op["arguments"], "net": codes[int(op["arguments"]["net"])]}}
                if "net" in op["arguments"] else op for op in adds]
        return _findings(staged, graph, adds, _removed_ids(graph, operations))


def _findings(board: Path, graph: dict[str, Any], adds: list[dict[str, Any]],
              removed: list[str]) -> list[dict[str, Any]]:
    # An operation may name its net instead of its code (the patch contract takes either).
    codes = {str(net.get("name")): int(net["code"]) for net in graph["objects"].get("nets") or []}
    adds = [{**op, "arguments": {**op["arguments"], "net": codes[op["arguments"]["net_name"]]}}
            if "net" not in op["arguments"] else op for op in adds]
    verdict = check_copper(board, graph, adds, rules=resolve_routing_rules(board, graph),
                           removed_object_ids=removed, timeout_s=routing_timeout_s())
    return list(verdict.get("findings") or [])


def require_rules_model(board: Path, planner: str, operations: list[dict[str, Any]]) -> None:
    """Refuse a plan whose copper the engine finds illegal under the project rules."""
    findings = copper_findings(board, operations)
    if findings:
        rules = sorted({str(f.get("kind")) for f in findings})
        raise KicadAutoError(
            "rules_model_divergence",
            f"{planner} planned copper the rules model refuses ({', '.join(rules)}): the planner "
            "and the engine disagree", planner=planner, rules=rules, findings=findings[:10],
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
