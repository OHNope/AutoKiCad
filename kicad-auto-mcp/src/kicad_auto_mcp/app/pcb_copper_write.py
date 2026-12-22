"""The copper write: the agent decides every track, arc and via, and this checks what it drew.

:func:`prepare_copper_patch` stages a patch that adds copper.  Its preview and its commit measure
the same staged board: the added copper against the rules model, the pad pairs it had to join, and
the joined pad pairs of its nets that came apart.  A preview reports the measurement; a commit
requires it, with KiCad's own DRC (``policies.COPPER_WRITE_APPLY``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..core.errors import KicadAutoError
from ..core.hash_utils import file_sha256
from ..core.outcome import CheckEvidence
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_connectivity_analysis import joined_by_fill
from ..pcb.pcb_copper_legality import sealed_pads
from ..pcb.pcb_net_selection import resolve_net_codes
from ..pcb.pcb_pad_aliases import build_pcb_object_alias_registry, resolve_pad_refs
from ..pcb.pcb_patch_macros import prepare_patch
from ..pcb.pcb_route_responses import shape_route_response_object_ids
from ..pcb.pcb_routing_gates import require_fine_vias_settled
from ..pcb.pcb_routing_policy import require_sized_power_rails
from ..pcb.pcb_routing_review import check_pad_connectivity_many
from ..pcb.pcb_routing_rules import resolve_routing_rules
from ..pcb.pcb_rules_gate import COPPER_ADDITION_OPS, copper_findings, named_net_codes
from ..pcb.pcb_workspace_tx import StagedApply

PadPair = tuple[str, str]
_COPPER_KINDS = ("tracks", "arcs", "vias")
#: How many findings and pad pairs of each kind a response lists; the counts are always complete.
_LISTED = 20


def adds_copper(operations: list[dict[str, Any]]) -> bool:
    return any(operation.get("op") in COPPER_ADDITION_OPS for operation in operations)


def _required_pairs(graph: dict[str, Any], must_join: list[list[str]]) -> list[PadPair]:
    """``must_join`` as pad ids; each entry is two pads of one net."""
    nets = {str(pad["object_id"]): int(pad.get("net") or 0) for pad in graph["objects"]["pads"]}
    pairs = []
    for refs in must_join:
        if len(refs) != 2:
            raise KicadAutoError("invalid_request", "each must_join entry names two pads",
                                 must_join=refs)
        start, end = resolve_pad_refs(graph, refs)
        if nets[start] <= 0 or nets[start] != nets[end]:
            raise KicadAutoError("invalid_request", f"must_join {refs} are not pads of one net",
                                 must_join=refs)
        pairs.append((start, end))
    return pairs


def _net_pairs(graph: dict[str, Any], codes: set[int]) -> list[PadPair]:
    """The first pad of each net against each of its other pads."""
    by_net: dict[int, list[str]] = {}
    for pad in graph["objects"]["pads"]:
        if int(pad.get("net") or 0) in codes:
            by_net.setdefault(int(pad["net"]), []).append(str(pad["object_id"]))
    return [(pads[0], pad) for _, pads in sorted(by_net.items()) for pad in pads[1:]]


def _joined(board: Path, graph: dict[str, Any], pairs: list[PadPair]) -> set[PadPair]:
    """The pairs one piece of copper joins: tracks, arcs and vias, or a filled zone."""
    if not pairs:
        return set()
    checks = check_pad_connectivity_many(board, pairs, board_graph=graph)
    joined = {pair for pair, check in zip(pairs, checks) if check["connected"]}
    return joined | joined_by_fill(graph, [pair for pair in pairs if pair not in joined])


def _copper(graph: dict[str, Any]) -> dict[str, str]:
    """Every track, arc and via: KiCad UUID -> object id."""
    return {str(item["kicad_uuid"]): str(item["object_id"])
            for kind in _COPPER_KINDS for item in graph["objects"][kind]}


def _operation_indexes(requested: list[dict[str, Any]], added: list[dict[str, Any]]
                       ) -> list[int | None]:
    """Where each added item stands in the caller's operation list (``None`` for one a macro
    expanded into)."""
    pending = [(index, item) for index, item in enumerate(requested)
               if item.get("op") in COPPER_ADDITION_OPS]
    indexes: list[int | None] = []
    for item in added:
        if pending and item == pending[0][1]:
            indexes.append(pending.pop(0)[0])
        else:
            indexes.append(None)
    return indexes


def prepare_copper_patch(operations: list[dict[str, Any]], must_join: list[list[str]]
                         ) -> Callable[[Path, dict[str, Any], Path], StagedApply]:
    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        patch = prepare_patch(operations)(root, manifest, candidate)
        graph = read_pcb_graph(candidate)
        names = {int(net["code"]): str(net["name"]) for net in graph["objects"]["nets"]}
        # By name from here on: the staged board's native save may renumber the nets.
        requested = [item for item in patch.operations if item.get("op") in COPPER_ADDITION_OPS]
        added = [{**item, "arguments": {
            **{key: value for key, value in item["arguments"].items() if key != "net"},
            "net_name": item["arguments"].get("net_name") or names[int(item["arguments"]["net"])]}}
            for item in requested]
        tracked = sorted({item["arguments"]["net_name"] for item in added if item["op"] != "add_via"})
        require_sized_power_rails(candidate, graph,
                                  set(resolve_net_codes(candidate, tracked)) if tracked else set())
        if any(item["op"] == "add_via" for item in added):
            require_fine_vias_settled(candidate, graph)
        indexes = _operation_indexes(operations, requested)
        written = {code for code, name in names.items()
                   if name in {item["arguments"]["net_name"] for item in added}}
        required = _required_pairs(graph, must_join)
        joined_before = _joined(candidate, graph, _net_pairs(graph, written))
        before = _copper(graph)
        measured: dict[str, Any] = {}

        def measure(staged: Path, staged_graph: dict[str, Any]) -> dict[str, Any]:
            """The added copper judged on the staged board: its moves, removals and rule changes
            are in, and the added items are judged as if not drawn yet."""
            drawn = [object_id for uuid, object_id in _copper(staged_graph).items()
                     if uuid not in before]
            findings = [{**{key: value for key, value in finding.items() if key != "operation_index"},
                         "operation_index": indexes[finding["operation_index"]]}
                        for finding in copper_findings(staged, added, staged_graph,
                                                       removed_object_ids=drawn)]
            joined = _joined(staged, staged_graph, sorted(joined_before | set(required)))
            measured.update(
                findings=findings, opened=sorted(joined_before - joined),
                not_joined=[pair for pair in required if pair not in joined],
                sealed=sealed_pads(staged, staged_graph, named_net_codes(staged_graph, added),
                                   rules=resolve_routing_rules(staged, staged_graph),
                                   removed_object_ids=drawn))
            report = {
                "clear": not (findings or measured["opened"] or measured["not_joined"]),
                "finding_count": len(findings), "findings": findings[:_LISTED],
                **{f"{name}_count": len(measured[name]) for name in ("opened", "not_joined")},
                **{name: [list(pair) for pair in measured[name][:_LISTED]]
                   for name in ("opened", "not_joined")},
                "sealed_pad_count": len(measured["sealed"]),
                "sealed_pads": [{"by_net": item["by_net_name"], "pad": item["pad_id"],
                                 "net_name": item["net_name"]}
                                for item in measured["sealed"][:_LISTED]]}
            return shape_route_response_object_ids(
                staged, report, build_pcb_object_alias_registry(staged_graph))

        patch_detail = patch.detail

        def detail(staged: Path, staged_graph: dict[str, Any]) -> dict[str, Any]:
            own = patch_detail(staged, staged_graph) if patch_detail else {}
            return {**own, "copper": measure(staged, staged_graph)}

        # ``detail`` has measured the staged board by the time a judge runs (``app.pcb_apply``).
        def judge_rules(staged: Path, _graph: dict[str, Any]) -> CheckEvidence:
            return CheckEvidence(
                check="copper_rules", status="rejected" if measured["findings"] else "verified",
                subject={"board": file_sha256(staged)}, provider="routing-review",
                counts={"findings": len(measured["findings"])},
                detail={"findings": measured["findings"]})

        def judge_connectivity(staged: Path, _graph: dict[str, Any]) -> CheckEvidence:
            broken = measured["opened"] or measured["not_joined"]
            return CheckEvidence(
                check="connectivity", status="rejected" if broken else "verified",
                subject={"board": file_sha256(staged)}, provider="routing-review",
                counts={"required": len(required), "not_joined": len(measured["not_joined"]),
                        "opened": len(measured["opened"])},
                detail={"check_id": "pcb.connectivity.copper_write",
                        "required": required, "not_joined": measured["not_joined"],
                        "opened": measured["opened"]})

        patch.detail = detail
        patch.judges = {"copper_rules": judge_rules, "connectivity": judge_connectivity}
        return patch
    return prepare


__all__ = ["adds_copper", "prepare_copper_patch"]
