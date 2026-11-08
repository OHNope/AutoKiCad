"""Single-ended length tuning of the bound handoff's match groups.

A match group (``pcb_guidance.signal_paths[].match_group``) holds every member within
``window_mm`` of its reference path.  Length is only ever added, so the planner picks the group's
target ``T = max(reference, longest - window / 2)`` and asks the routing engine to add
``T - length`` to every path shorter than ``T - window / 2`` (the reference too, when the
longest member is past the window).  Lengths are measured by
:func:`pcb_signal_paths.match_groups`, the review's own measurement, so the planner and the
review cannot disagree; the apply measures the staged copper again and rejects a result that
measures differently from the plan.

The engine (``tune_length``) puts chamfered bumps on the tracks the measured path runs over,
clear of every other net and of the net's own copper.  A path it cannot bring inside the window
stays in the plan's ``groups`` with ``short_mm`` and the engine's reason; such a plan fails
unless ``partial_ok``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.hash_utils import file_sha256
from ..core.outcome import CheckEvidence, PlanEnvelope
from .pcb_board import read_pcb_graph
from .pcb_design_rules import design_rules_fingerprint
from .pcb_plan_apply import not_applicable, plan_staged
from .pcb_routing_engine import (call, engine_rules, require_engine_capability, routing_timeout_s)
from .pcb_routing_rules import resolve_routing_rules
from .pcb_semantic_inputs import board_semantic_documents
from .pcb_signal_paths import handoff_source_ids, match_groups, path_lengths
from .pcb_workspace_tx import StagedApply

#: A residual this small is inside any window the planner aims at.
_TOLERANCE_MM = 0.05


def _targets(group: dict[str, Any]) -> tuple[float | None, list[dict[str, Any]]]:
    """The group's target length and each member's need (``None`` target: undecidable)."""
    window = group["window_mm"]
    lengths = [row["length_mm"] for row in group["members"]]
    if window is None or any(length is None for length in lengths):
        return None, []
    target = max(float(group["reference_length_mm"]), max(lengths) - float(window) / 2.0)
    needs = [{"path_id": row["path_id"], "length_mm": row["length_mm"],
              "need_mm": round(target - row["length_mm"], 4), "objects": row["objects"]}
             for row in group["members"] if row["length_mm"] < target - float(window) / 2.0]
    return target, needs


def _within(group: dict[str, Any], predicted: dict[str, float]) -> list[dict[str, Any]]:
    """Members predicted outside the window against the predicted reference."""
    reference = predicted[str(group["reference_path"])]
    return [{"path_id": path_id, "delta_mm": round(length - reference, 4)}
            for path_id, length in predicted.items()
            if abs(length - reference) > float(group["window_mm"]) + 1e-6]


def plan_length_tuning(board: Path, *, group_ids: list[str] | None, max_height_mm: float,
                       partial_ok: bool) -> dict[str, Any]:
    """Plan meanders that bring each match group inside its window (see the module doc)."""
    require_engine_capability("tune_length")
    graph = read_pcb_graph(board)
    documents = board_semantic_documents(board)
    guidance = documents.get("pcb_guidance") if documents else None
    if not guidance:
        raise KicadAutoError("semantic_handoff_missing",
                             "length tuning reads the match groups of the bound semantic handoff; "
                             "this board has none (board-only entry)")
    paths = list(guidance.get("signal_paths") or [])
    groups = match_groups(paths, path_lengths(graph, paths), handoff_source_ids(documents))
    if group_ids:
        unknown = sorted(set(group_ids) - {group["group_id"] for group in groups})
        if unknown:
            raise KicadAutoError("unknown_match_group", f"no match group {unknown[0]!r} in the "
                                 "bound handoff", known=sorted(g["group_id"] for g in groups))
        groups = [group for group in groups if group["group_id"] in group_ids]
    tracks = {item["object_id"] for item in graph["objects"].get("tracks", [])}
    requests, rows = [], []
    for group in groups:
        target, needs = _targets(group)
        rows.append({"group_id": group["group_id"], "reference_path": group["reference_path"],
                     "window_mm": group["window_mm"], "level": group["level"],
                     "target_mm": None if target is None else round(target, 4),
                     "before": {row["path_id"]: row["length_mm"] for row in group["members"]},
                     "needs": [{key: need[key] for key in ("path_id", "length_mm", "need_mm")}
                               for need in needs]})
        for need in needs:
            requests.append({"path_id": str(need["path_id"]), "need_mm": need["need_mm"],
                             "track_ids": [item for item in need["objects"] if item in tracks]})
    answer = {"paths": [], "operations": []}
    if requests:
        rules = resolve_routing_rules(board, graph)
        answer = call("tune_length", {"board_graph": graph,
                                      "rules": engine_rules(rules, board, graph),
                                      "paths": requests, "max_height_mm": max_height_mm},
                      timeout_s=routing_timeout_s())
    gained = {str(row["path_id"]): row for row in answer["paths"]}
    outside, tuned = [], 0
    for row, group in zip(rows, groups):
        if row["target_mm"] is None:
            row["status"] = "unknown"
            row["reason"] = "a window, the reference or a member has no measured length"
            outside.append(row["group_id"])
            continue
        predicted = {str(path_id): float(length) + float(
            (gained.get(str(path_id)) or {}).get("added_mm") or 0.0)
            for path_id, length in row["before"].items()}
        for need in row["needs"]:
            engine = gained.get(str(need["path_id"])) or {}
            need.update({"added_mm": engine.get("added_mm"), "short_mm": engine.get("short_mm"),
                         "bumps": engine.get("bumps"), "reason": engine.get("reason")})
            tuned += int(bool(engine.get("bumps")))
        row["predicted"] = {key: round(value, 4) for key, value in predicted.items()}
        row["outside_window"] = _within(group, predicted)
        row["status"] = "within_window" if not row["outside_window"] else "outside_window"
        if row["outside_window"]:
            outside.append(row["group_id"])
    success = not outside
    plan: dict[str, Any] = {
        "success": success, "status": "planned" if success else "constraint_not_met",
        "schema_version": "pcb_length_tuning_plan.v1", "groups": rows,
        "operations": answer["operations"],
        "context": {"board_hash": (graph.get("source") or {}).get("sha256"),
                    "design_rules_sha256": design_rules_fingerprint(board)}}
    if not success:
        plan["failure_kind"] = "constraint"
        plan["failure_reason"] = ("match group(s) " + ", ".join(outside) + " stay outside their "
                                  "window; see groups[].needs[] for what each path lacks and why")
        plan["completion_gate"] = {"partial_ok": partial_ok, "routed_connection_count": tuned}
    return plan


def prepare_length_tuning(root: Path, manifest: dict[str, Any], candidate: Path,
                          envelope: PlanEnvelope) -> StagedApply:
    """A stored tuning plan, staged; the staged copper is measured again by the review's walker
    and must give the lengths the plan predicted."""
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

    def detail(_staged: Path, _graph: dict[str, Any]) -> dict[str, Any]:
        return {"length_tuning": [{key: group.get(key) for key in
                                   ("group_id", "status", "predicted", "outside_window")}
                                  for group in plan["groups"]]}

    return plan_staged(envelope, judges={"match_group": judge}, detail=detail)
