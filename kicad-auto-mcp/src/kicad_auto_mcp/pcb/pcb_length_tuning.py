"""Single-ended length tuning of the bound handoff's match groups.

A match group's budget is in time (``pcb_timing_budget``), measured by
:func:`pcb_signal_paths.match_groups`, the review's own measurement, so the planner and the review
cannot disagree.  Length is only ever added, and only the least that puts every member inside the
budget: a member goes to the budget's edge, never to the reference, and a group already inside
asks for nothing.  A group whose uncertainty leaves it no window cannot be proved by tuning, so it
asks for nothing either and says so.  The apply measures the staged copper again and rejects a
result that measures differently from the plan.

The engine (``tune_length``) puts chamfered bumps on the tracks the measured path runs over,
clear of every other net and of the net's own copper.  A path it cannot bring inside the budget
stays in the plan's ``groups`` with ``short_mm`` and the engine's reason; such a plan fails
unless ``partial_ok``.

A group whose members are differential pairs is tuned with ``pairs`` (their routing profiles):
the pairs are routed again together, innermost first, each lengthened with coupled bumps
(:mod:`pcb_pair_length_tuning`).  Either way the apply also proves the touched pads joined.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.hash_utils import file_sha256
from ..core.outcome import CheckEvidence, PlanEnvelope
from .pcb_board import read_pcb_graph
from .pcb_pair_length_tuning import plan_pair_tuning
from .pcb_routing_review import check_pad_connectivity_many
from .pcb_design_rules import design_rules_fingerprint
from .pcb_plan_apply import not_applicable, plan_staged
from .pcb_routing_engine import (call, engine_rules, require_engine_capability, routing_timeout_s)
from .pcb_routing_rules import resolve_routing_rules
from .pcb_semantic_inputs import board_semantic_documents
from .pcb_layer_roles import board_stackup
from .pcb_signal_paths import SignalBoard, handoff_source_ids, match_groups, path_lengths, walk
from .pcb_timing_budget import (LayerDelays, judge, planning_margin, required_additions,
                                skew_uncertainty)
from .pcb_workspace_tx import StagedApply

#: A residual this small is inside any budget the planner aims at.
_TOLERANCE_MM = 0.05


def _needs(group: dict[str, Any], delays: LayerDelays) -> list[dict[str, Any]] | None:
    """What each member must gain; ``None`` when no tuning can prove the group."""
    rows, budget = group["members"], group["budget"]
    if all(row["verdict"] == "pass" for row in rows):
        return []
    base = next(row for row in rows if row["path_id"] == group["reference_path"])
    added = required_additions(budget, group["reference_path"], {
        row["path_id"]: (row["delay_ps"], 0.0 if row is base else
                         planning_margin(delays, budget, row["via_ps"] - base["via_ps"])
                         + _TOLERANCE_MM * row["ps_per_mm"]) for row in rows})
    if added is None:
        return None
    return [{"path_id": row["path_id"], "length_mm": row["length_mm"],
             "need_mm": round(added[row["path_id"]] / row["ps_per_mm"], 4), "objects": row["objects"]}
            for row in rows if added[row["path_id"]] > 1e-6]


def _predict(group: dict[str, Any], delays: LayerDelays, gained: dict[str, dict[str, Any]]
             ) -> tuple[dict[str, float], list[dict[str, Any]]]:
    """Each member's length after the bumps, and the members that would still not pass."""
    rows, budget = group["members"], group["budget"]
    def after(row: dict[str, Any]) -> float:
        return float((gained.get(row["path_id"]) or {}).get("added_mm") or 0.0)
    base = next(row for row in rows if row["path_id"] == group["reference_path"])
    base_copper = base["copper_ps"] + after(base) * base["ps_per_mm"]
    open_rows = []
    for row in rows:
        if row is base:
            continue
        copper = row["copper_ps"] + after(row) * row["ps_per_mm"]
        delta = copper + row["via_ps"] - base_copper - base["via_ps"]
        uncertainty = skew_uncertainty(delays, budget, copper - base_copper, row["via_ps"] - base["via_ps"])
        verdict = judge(budget, delta, uncertainty)
        if verdict != "pass":
            open_rows.append({"path_id": row["path_id"], "delta_ps": round(delta, 2),
                              "uncertainty_ps": round(uncertainty, 2), "verdict": verdict})
    return {row["path_id"]: round(row["length_mm"] + after(row), 4) for row in rows}, open_rows


def plan_length_tuning(board: Path, *, group_ids: list[str] | None, max_height_mm: float,
                       partial_ok: bool, pairs: list[dict[str, Any]] | None = None,
                       clearance_mm: float | None = None) -> dict[str, Any]:
    """Plan the least meanders that bring each match group inside its budget (see the module doc)."""
    require_engine_capability("tune_length")
    graph = read_pcb_graph(board)
    documents = board_semantic_documents(board)
    guidance = documents.get("pcb_guidance") if documents else None
    if not guidance:
        raise KicadAutoError("semantic_handoff_missing",
                             "length tuning reads the match groups of the bound semantic handoff; "
                             "this board has none (board-only entry)")
    paths = list(guidance.get("signal_paths") or [])
    delays = LayerDelays(board_stackup(board), graph["board"]["copper_layers"])
    groups = match_groups(paths, path_lengths(graph, paths), handoff_source_ids(documents), delays)
    if group_ids:
        unknown = sorted(set(group_ids) - {group["group_id"] for group in groups})
        if unknown:
            raise KicadAutoError("unknown_match_group", f"no match group {unknown[0]!r} in the "
                                 "bound handoff", known=sorted(g["group_id"] for g in groups))
        groups = [group for group in groups if group["group_id"] in group_ids]
    if pairs:
        if len(groups) != 1:
            raise KicadAutoError("invalid_request", "pairs tune one match group: name it in "
                                 "group_ids", groups=sorted(g["group_id"] for g in groups))
        return _pair_plan(board, graph, groups[0], paths, handoff_source_ids(documents), delays,
                          pairs, clearance_mm=clearance_mm, max_height_mm=max_height_mm,
                          partial_ok=partial_ok)
    tracks = {item["object_id"] for item in graph["objects"].get("tracks", [])}
    requests, rows, pad_pairs = [], [], []
    for group in groups:
        budget = group["budget"]
        measured = all(row["verdict"] != "unknown" for row in group["members"])
        needs = _needs(group, delays) if measured else []
        rows.append({"group_id": group["group_id"], "reference_path": group["reference_path"],
                     "level": group["level"], "basis": budget.basis,
                     "budget_ps": [round(budget.lo_ps, 1), round(budget.hi_ps, 1)],
                     "before": {row["path_id"]: row["length_mm"] for row in group["members"]},
                     "needs": [{key: need[key] for key in ("path_id", "length_mm", "need_mm")}
                               for need in needs or []],
                     "status": "planned" if measured else "unknown"})
        for need in needs or []:
            requests.append({"path_id": str(need["path_id"]), "need_mm": need["need_mm"],
                             "track_ids": [item for item in need["objects"] if item in tracks]})
            member = next(row for row in group["members"] if row["path_id"] == need["path_id"])
            pad_pairs += _legs(SignalBoard(graph), member["path"])
    answer = {"paths": [], "operations": []}
    if requests:
        rules = resolve_routing_rules(board, graph)
        answer = call("tune_length", {"board_graph": graph,
                                      "rules": engine_rules(rules, board, graph),
                                      "paths": requests, "max_height_mm": max_height_mm,
                                      # Bumps that would seal a pad are judged as routing does.
                                      "escape": {"neck": True}},
                      timeout_s=routing_timeout_s())
    gained = {str(row["path_id"]): row for row in answer["paths"]}
    outside, tuned = [], 0
    for row, group in zip(rows, groups):
        if row["status"] == "unknown":
            row["reason"] = "a member or the reference has no measured length"
            outside.append(row["group_id"])
            continue
        for need in row["needs"]:
            engine = gained.get(str(need["path_id"])) or {}
            need.update({"added_mm": engine.get("added_mm"), "short_mm": engine.get("short_mm"),
                         "bumps": engine.get("bumps"), "reason": engine.get("reason")})
            tuned += int(bool(engine.get("bumps")))
        row["predicted"], row["outside_budget"] = _predict(group, delays, gained)
        verdicts = {item["verdict"] for item in row["outside_budget"]}
        row["status"] = ("outside_budget" if "fail" in verdicts
                         else "undetermined" if verdicts else "within_budget")
        if row["status"] == "outside_budget" or (row["status"] == "undetermined"
                                                 and row["level"] == "must"):
            outside.append(row["group_id"])
    success = not outside
    plan: dict[str, Any] = {
        "success": success, "status": "planned" if success else "constraint_not_met",
        "schema_version": "pcb_length_tuning_plan.v1", "groups": rows,
        "operations": answer["operations"], "pad_pairs": pad_pairs,
        "context": {"board_hash": (graph.get("source") or {}).get("sha256"),
                    "design_rules_sha256": design_rules_fingerprint(board)}}
    if not success:
        plan["failure_kind"] = "constraint"
        plan["failure_reason"] = ("match group(s) " + ", ".join(outside) + " do not pass their "
                                  "budget; see groups[].outside_budget and groups[].needs[]")
        plan["completion_gate"] = {"partial_ok": partial_ok, "routed_connection_count": tuned}
    return plan


def _legs(board: SignalBoard, path: dict[str, Any]) -> list[list[str]]:
    """The same-net pad pairs a tuned path runs over: anchor to the first series part, part to
    part, the last to its first receiver."""
    walked = walk(board, path)
    ends = [walked["anchor"]] + [pad for hop in walked["hops"] for pad in (hop["entry"], hop["exit"])]
    ends.append(walked["receivers"][0]["pad"])
    return [[ends[k]["object_id"], ends[k + 1]["object_id"]] for k in range(0, len(ends), 2)]


def _pair_plan(board: Path, graph: dict[str, Any], group: dict[str, Any],
               paths: list[dict[str, Any]], source_ids: frozenset[str], delays: LayerDelays,
               pairs: list[dict[str, Any]], *, clearance_mm: float | None, max_height_mm: float,
               partial_ok: bool) -> dict[str, Any]:
    """The pair mode's plan, in the shape of the single-ended one plus ``pairs`` and ``passes``."""
    tuned = plan_pair_tuning(board, graph, group, paths, source_ids, delays, pairs,
                             clearance_mm=clearance_mm, max_height_mm=max_height_mm)
    judged, budget = tuned["group"], group["budget"]
    row = {"group_id": group["group_id"], "reference_path": group["reference_path"],
           "level": group["level"], "basis": budget.basis,
           "budget_ps": [round(budget.lo_ps, 1), round(budget.hi_ps, 1)],
           "before": {member["path_id"]: member["length_mm"] for member in group["members"]},
           "predicted": {member["path_id"]: member["length_mm"] for member in judged["members"]},
           "outside_budget": [{key: member[key] for key in ("path_id", "delta_ps", "uncertainty_ps",
                                                            "verdict")}
                              for member in judged["members"] if member["verdict"] != "pass"],
           "pairs": tuned["pairs"], "passes": len(tuned["passes"]),
           "status": "within_budget" if tuned["failure"] is None else "outside_budget"}
    success = tuned["failure"] is None
    plan: dict[str, Any] = {
        "success": success, "status": "planned" if success else "constraint_not_met",
        "schema_version": "pcb_length_tuning_plan.v1", "groups": [row],
        "operations": tuned["operations"],
        "pad_pairs": tuned["pad_pairs"],
        "context": {"board_hash": (graph.get("source") or {}).get("sha256"),
                    "design_rules_sha256": design_rules_fingerprint(board)}}
    if not success:
        plan["failure_kind"] = "constraint"
        plan["failure_reason"] = f"match group {group['group_id']}: {tuned['failure']}"
        plan["completion_gate"] = {"partial_ok": partial_ok,
                                   "routed_connection_count": len(tuned["pairs"])}
    return plan


def prepare_length_tuning(root: Path, manifest: dict[str, Any], candidate: Path,
                          envelope: PlanEnvelope) -> StagedApply:
    """A stored tuning plan, staged; the staged copper is measured again by the review's walker
    and must give the lengths the plan predicted, and must still join every pad pair the plan
    rerouted or bumped."""
    plan = envelope.body
    if not envelope.result.applicable or not plan.get("operations"):
        return not_applicable(envelope)
    if (plan.get("context") or {}).get("design_rules_sha256") != design_rules_fingerprint(candidate):
        raise KicadAutoError("plan_stale", "the tuning plan was solved under different design "
                             "rules; plan again", binding="design_rules",
                             planner="plan_pcb_length_tuning")

    def judge(staged: Path, graph: dict[str, Any]) -> CheckEvidence:
        documents = board_semantic_documents(candidate)
        paths = list((documents.get("pcb_guidance") or {}).get("signal_paths") or [])
        measured = path_lengths(graph, paths)
        drift = []
        for group in plan["groups"]:
            for path_id, length in (group.get("predicted") or {}).items():
                now = (measured.get(path_id) or {}).get("length_mm")
                if now is None or abs(float(now) - float(length)) > _TOLERANCE_MM:
                    drift.append({"path_id": path_id, "predicted_mm": length, "measured_mm": now})
        return CheckEvidence(
            check="match_group", status="rejected" if drift else "verified",
            subject={"board": file_sha256(staged)}, provider="kicad-auto",
            counts={"paths": sum(len(g.get("predicted") or {}) for g in plan["groups"]),
                    "drift": len(drift)},
            detail={"check_id": "pcb.signal_path.match_group.tuned", "drift": drift})

    def joined(staged: Path, _graph: dict[str, Any]) -> CheckEvidence:
        checks = check_pad_connectivity_many(staged, [tuple(pair) for pair in plan["pad_pairs"]])
        connected = all(check["connected"] for check in checks)
        return CheckEvidence(
            check="connectivity", status="verified" if connected else "rejected",
            subject={"board": file_sha256(staged)}, provider="routing-review",
            counts={"pairs": len(checks), "open": sum(not check["connected"] for check in checks)},
            detail={"check_id": "pcb.connectivity.pair_length_tuning", "pad_checks": checks})

    def detail(_staged: Path, _graph: dict[str, Any]) -> dict[str, Any]:
        return {"length_tuning": [{key: group.get(key) for key in
                                   ("group_id", "status", "predicted", "outside_budget")}
                                  for group in plan["groups"]]}

    return plan_staged(envelope, judges={"match_group": judge, "connectivity": joined},
                       detail=detail)
