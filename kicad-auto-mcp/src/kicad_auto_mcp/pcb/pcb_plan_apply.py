"""The one plan/apply contract every PCB workspace mutation follows.

A plan tool owns every planning parameter.  It solves against a board and persists the complete
plan as a content-addressed artifact beside that board (``plan_artifact.artifact_id``).  When the
board is a workspace candidate, the plan is solved under the workspace's own bound constraints, so
it is replayable there.

An apply tool takes only the plan reference plus apply-time arguments (``workspace_path``,
``plan_id``, ``expected_plan_sha256``, ``dry_run``, ``run_drc``, response shaping).  It loads the
artifact from inside the workspace, checks its content digest, its planner kind and the candidate
board hash it was solved against, re-verifies every rule/constraint fingerprint the plan was
stamped with, replays the stored operations as one patch and runs the post-apply gate.  It never
solves, so a preview and the apply that follows it are the same operations by construction.

:data:`PLAN_BINDINGS` is the single table of planner -> apply pairs; the apply tools use it to
refuse a plan from the wrong planner and the capability manifest derives its pairs from it.
"""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..core.errors import KicadAutoError
from ..core.fileio import json_text
from ..core.hash_utils import file_sha256
from ..core.outcome import CheckEvidence
from .pcb_board import read_pcb_graph
from .pcb_board_constraints import (
    project_edge_clearance_floor,
    resolve_workspace_board_routing_constraints,
    verify_plan_board_routing_constraints,
)
from .pcb_design_rules import copy_board_with_rules, design_rules_fingerprint
from .pcb_displacement import build_pad_distance_report
from .pcb_plane_fanout import plan_plane_fanout
from .pcb_route_plans import load_workspace_plan, workspace_plan_digest
from .pcb_routing_review import check_pad_connectivity_many
from .pcb_routing import route_negotiated_signals
from .pcb_routing_engine import routing_timeout_s, seal_check
from .pcb_routing_policy import require_sized_power_rails
from .pcb_routing_rules import resolve_route_rules, resolve_routing_rules, routing_design_rules
from .pcb_semantic_inputs import (
    _persist_workspace_placement_constraints,
    _placement_resolution_failure,
    _resolve_workspace_placement_constraints,
)
from .pcb_stitching_vias import plan_stitching_vias
from .pcb_via_tiers import via_for_net
from .pcb_style import compile_style_profile
from .pcb_workspace_manifest import workspace_of
from .pcb_workspace_tx import StagedApply, write_board_operations
from .response_profiles import _route_plan_compact, persist_json_artifact, plan_artifact_ref


@dataclass(frozen=True)
class PlanBinding:
    """One planner -> apply pair and the artifact kind the planner persists."""

    planner: str
    kind: str


#: Apply tool -> the planner whose artifact it replays.  Layout and power distribution keep
#: their own plan stores (``plans/<plan_id>.json`` and the board-side distribution artifact).
PLAN_BINDINGS: dict[str, PlanBinding] = {
    "route_pcb_workspace_signal": PlanBinding("plan_pcb_signal_route", "pcb-signal-route-plan"),
    "route_pcb_workspace_multilayer_signal": PlanBinding(
        "plan_pcb_multilayer_signal_route", "pcb-multilayer-route-plan"),
    "route_pcb_workspace_net": PlanBinding("plan_pcb_multi_pad_route", "pcb-multi-pad-route-plan"),
    "route_pcb_workspace_negotiated": PlanBinding(
        "plan_pcb_negotiated_routes", "pcb-negotiated-route-plan"),
    "route_pcb_workspace_special": PlanBinding("plan_pcb_special_routes", "pcb-special-route-plan"),
    "repair_pcb_workspace_local_displacement": PlanBinding(
        "plan_pcb_local_displacement", "pcb-local-displacement-plan"),
    "repair_pcb_workspace_joint_displacement": PlanBinding(
        "plan_pcb_joint_displacement", "pcb-joint-displacement-plan"),
    "repair_pcb_workspace_placement_loop": PlanBinding(
        "plan_pcb_placement_repair_loop", "pcb-placement-repair-loop-plan"),
    "refine_pcb_workspace_pad_distance": PlanBinding(
        "plan_pcb_pad_distance_refinement", "pcb-pad-distance-refinement-plan"),
    "stitch_pcb_workspace_vias": PlanBinding("plan_pcb_stitching_vias", "pcb-stitching-via-plan"),
    "fanout_pcb_workspace_plane_vias": PlanBinding("plan_pcb_plane_fanout", "pcb-plane-fanout-plan"),
    "layout_pcb_workspace": PlanBinding("plan_pcb_initial_layout", "pcb_layout_plan.v1"),
    "apply_pcb_power_distribution_rules": PlanBinding(
        "plan_pcb_power_distribution", "pcb-power-distribution"),
}

_FILL_ZONES = {"op": "fill_zones"}


# --------------------------------------------------------------------------- plan side


def plan_placement_constraints(board: Path, graph: dict[str, Any],
                               explicit: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Placement constraints a displacement plan is solved under.

    On a workspace candidate this is the fresh semantic closure plus ``explicit``, persisted and
    bound to the workspace; a closure the workspace requires but cannot resolve fails closed with
    ``failure``.  On any other board ``explicit`` is used as given.
    """
    workspace = workspace_of(board)
    if workspace is None:
        return {"constraints": explicit, "sha256": None}
    root, manifest = workspace
    resolved = _resolve_workspace_placement_constraints(root, manifest, graph, explicit)
    if resolved["semantic_required"] and (
            not resolved["constraints"] or resolved["critical_diagnostics"]):
        reason = ("placement_constraints_missing" if not resolved["constraints"]
                  else "placement_constraints_diagnostic")
        return {"failure": _placement_resolution_failure(root, manifest, resolved, reason)}
    _persist_workspace_placement_constraints(root, manifest, resolved)
    return {"constraints": resolved["constraints"], "sha256": resolved["constraints_sha256"]}


def persist_plan(board: Path, kind: str, plan: dict[str, Any]) -> dict[str, Any]:
    """Persist ``plan`` beside ``board`` and return the model-facing ``plan_artifact`` ref.

    Only a successful plan is applicable; any other plan is kept as evidence, with no replay
    hash and ``applicable: false``.
    """
    reference = plan_artifact_ref(persist_json_artifact(board.parent, kind, plan))
    if plan.get("success") is not True:
        reference.pop("sha256", None)
        reference["applicable"] = False
    return reference


def _bind_context(plan: dict[str, Any], board: Path, **extra: Any) -> dict[str, Any]:
    context = plan.setdefault("context", {})
    context["board_hash"] = file_sha256(board)
    context.update({key: value for key, value in extra.items() if value is not None})
    return plan


def plan_with_reroute(board: Path, *, groups: list[list[str]],
                      placement_constraints: list[dict[str, Any]] | None,
                      rules: Any, allow_vias: bool, reroute: Any,
                      grid_mm: float,
                      style_profile: dict[str, Any] | None,
                      plan_moves: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    """Plan a footprint repair and the reroute of every net it disturbs, as one replayable plan.

    ``plan_moves(constraints, routing_rules, compiled_style)`` runs the displacement planner; its
    moves are applied to a scratch copy and the affected nets are rerouted there with
    ``copper_mode="replace"`` (the moved footprints' old copper is stale).  One
    :class:`RoutingRules` resolution feeds the planner's coarse feedback and the reroute.  The
    plan holds the moves followed by the reroute copper, stamped with the routing and placement
    bindings the replay re-verifies.
    """
    graph = read_pcb_graph(board)
    placement = plan_placement_constraints(board, graph, placement_constraints)
    if "failure" in placement:
        return {**placement["failure"], "operations": []}
    routing_rules = resolve_route_rules(board, graph, rules)
    require_sized_power_rails(graph, groups, routing_rules.design_rules,
                               rules.net_track_widths_mm)
    compiled = compile_style_profile(style_profile) if style_profile is not None else None
    moves = plan_moves(placement["constraints"], routing_rules, compiled)
    if not moves.get("success"):
        return _bind_context({**moves, "operations": []}, board,
                             placement_constraints_sha256=placement["sha256"])
    affected = moves.get("affected_net_pad_groups") or []
    if affected:
        with tempfile.TemporaryDirectory(prefix="kicad-auto-repair-reroute-") as temp_dir:
            scratch = Path(temp_dir) / board.name
            copy_board_with_rules(board, scratch)
            write_board_operations(scratch, moves["operations"])
            routing = route_negotiated_signals(
                scratch, affected, grid_mm=min(grid_mm, 0.5), layer=reroute.layer,
                allow_vias=allow_vias, topology_strategy=reroute.topology_strategy,
                allow_diagonal=reroute.allow_diagonal, copper_mode="replace", rules=routing_rules,
            )
    else:
        routing = {"success": True, "status": "no_incident_net", "operations": []}
    rerouted = routing.get("success") is True
    plan = {
        **moves,
        "success": rerouted,
        "status": moves.get("status", "planned") if rerouted else "reroute_failed",
        "move_operations": moves["operations"],
        "routing": routing,
        "operations": [*moves["operations"], *(routing.get("operations") or [])] if rerouted else [],
    }
    routing_rules.stamp(plan, board)
    return _bind_context(plan, board, placement_constraints_sha256=placement["sha256"])


def displacement_plan_receipt(plan: dict[str, Any]) -> dict[str, Any]:
    """The model-facing view of a repair plan: the moves in full, the reroute as a verdict."""
    receipt = {key: value for key, value in plan.items()
               if key not in {"routing", "move_operations", "operations", "context"}}
    receipt["operations"] = plan.get("move_operations", plan.get("operations", []))
    routing = plan.get("routing")
    if isinstance(routing, dict):
        receipt["routing"] = _route_plan_compact(routing, include_operations=False)
    return receipt


def plan_stitching(board: Path, *, net_name: str, spacing_mm: float | None,
                   max_concern_frequency_hz: float | None, via_size_mm: float,
                   via_drill_mm: float, layers: list[str] | None,
                   keepout_polygons_mm: list[list[list[float]]] | None,
                   priority_footprint_refs: list[str] | None,
                   pattern: Any) -> dict[str, Any]:
    """Plan GND stitching vias as replayable operations (the vias, then a zone refill)."""
    rules = routing_design_rules(board, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm)
    via_size_mm, via_drill_mm, fine = via_for_net(board, net_name, via_size_mm, via_drill_mm)
    plan = plan_stitching_vias(
        board, net_name=net_name, gnd_code=None, spacing_mm=spacing_mm,
        max_concern_frequency_hz=max_concern_frequency_hz,
        signal_via_proximity_mm=pattern.signal_layer_change_vias_proximity_mm,
        edge_ring_enabled=pattern.edge_ring_enabled,
        edge_ring_margin_mm=pattern.edge_ring_margin_mm,
        priority_footprint_refs=priority_footprint_refs,
        via_size_mm=via_size_mm, via_drill_mm=via_drill_mm, layers=layers,
        keepout_polygons_mm=keepout_polygons_mm,
        include_board_keepout_objects=pattern.include_board_keepout_objects,
        clearance_mm=float(rules["values"]["clearance_mm"]),
        min_hole_to_hole_mm=float(rules["values"]["min_hole_to_hole_mm"]),
        min_hole_clearance_mm=float(rules["values"]["min_hole_clearance_mm"]))
    vias = [{"op": "add_via", "arguments": {
        "at": [float(x), float(y)], "size_mm": via_size_mm, "drill_mm": via_drill_mm,
        "layers": list(plan.get("target_layers") or ["F.Cu", "B.Cu"]),
        "net": plan.get("gnd_code"), "via_type": "through",
    }} for x, y in plan.get("points") or []] if plan.get("success") else []
    plan["operations"] = [*vias, _FILL_ZONES] if vias else []
    if fine:
        plan["fine_via"] = fine
    if plan.get("success"):
        plan["status"] = "planned" if vias else "nothing_to_do"
    return _bind_context(plan, board, design_rules_sha256=design_rules_fingerprint(board))


def stitching_summary(plan: dict[str, Any]) -> dict[str, Any]:
    summary = {key: plan.get(key) for key in ("spacing", "count", "region_counts", "dropped",
                                              "pour_layers", "via")}
    if plan.get("fine_via"):
        summary["fine_via"] = plan["fine_via"]
    return summary


def plan_fanout(board: Path, *, net_name: str, via_size_mm: float | None,
                via_drill_mm: float | None, track_width_mm: float | None, max_reach_mm: float,
                pad_aliases: list[str] | None, cluster_mm: float, degraded_stub_mm: float,
                high_speed_keepout: Any) -> dict[str, Any]:
    """Plan a plane net's stubs and vias as replayable operations (then a zone refill).

    The router's enclosure check judges the planned stubs and vias, so no via takes the last way
    out of another net's pad.
    """
    values = routing_design_rules(board, via_size_mm=via_size_mm,
                                  via_drill_mm=via_drill_mm)["values"]
    graph = read_pcb_graph(board)
    rules = resolve_routing_rules(board, graph)
    keepout = high_speed_keepout
    size, drill, fine = via_for_net(board, net_name, float(values["via_size_mm"]),
                                    float(values["via_drill_mm"]))
    plan = plan_plane_fanout(
        board, net_name, via_size_mm=size, via_drill_mm=drill,
        clearance_mm=float(values["clearance_mm"]),
        min_hole_to_hole_mm=float(values["min_hole_to_hole_mm"]),
        min_hole_clearance_mm=float(values["min_hole_clearance_mm"]),
        edge_clearance_mm=project_edge_clearance_floor(board)[0],
        track_width_mm=track_width_mm, max_reach_mm=max_reach_mm, pad_aliases=pad_aliases,
        cluster_mm=cluster_mm, degraded_stub_mm=degraded_stub_mm,
        high_speed_keepout_nets=keepout.nets if keepout else None,
        high_speed_keepout_mm=keepout.keepout_mm if keepout else None,
        high_speed_keepout_exempt_nets=keepout.exempt_nets if keepout else None,
        seal_check=lambda groups: seal_check(board, graph, groups, rules=rules,
                                             timeout_s=routing_timeout_s()))
    if plan.get("operations"):
        plan["operations"] = [*plan["operations"], _FILL_ZONES]
    if fine:
        plan["fine_via"] = fine
    return _bind_context(plan, board, design_rules_sha256=design_rules_fingerprint(board))


# --------------------------------------------------------------------------- apply side
#
# Each ``prepare_*`` returns the family's ``prepare(root, manifest, candidate)`` for
# ``app.pcb_apply.apply_staged``: it runs inside the writer lock on the freshly opened workspace,
# loads and re-checks the plan, and says how the staged board is judged and recorded.  None of
# them writes anything.


def require_plan_kind(plan_id: str, apply_tool: str) -> PlanBinding:
    """Refuse a ``plan_id`` that is not an artifact of ``apply_tool``'s own planner."""
    binding = PLAN_BINDINGS[apply_tool]
    name = Path(str(plan_id).removeprefix("artifact:")).name
    if not re.fullmatch(rf"{re.escape(binding.kind)}-[0-9a-f]{{20}}\.json", name):
        raise ValueError(f"plan_id must be the plan_artifact.artifact_id returned by "
                         f"{binding.planner}; got {plan_id!r}")
    return binding


def load_plan(root: Path, candidate: Path, plan_id: str, expected_plan_sha256: str | None,
              apply_tool: str) -> dict[str, Any]:
    """Load a stored plan for ``apply_tool``: right planner, intact content, this candidate."""
    binding = require_plan_kind(plan_id, apply_tool)
    return load_workspace_plan(root, plan_id, expected_plan_sha256, candidate,
                                tool=binding.planner)


def plan_staged(root: Path, plan_id: str, apply_tool: str, plan: dict[str, Any],
                **fields: Any) -> StagedApply:
    """A staged apply of ``plan``'s operations, bound to the plan's id and digest."""
    return StagedApply(operations=list(plan.get("operations") or []), plan_id=plan_id,
                       plan_digest=workspace_plan_digest(root, plan_id),
                       planner=PLAN_BINDINGS[apply_tool].planner, **fields)


def not_applicable(root: Path, plan_id: str, apply_tool: str, plan: dict[str, Any],
                   reason: str | None = None, message: str | None = None) -> StagedApply:
    """A stored plan that may not be applied: nothing is staged."""
    if reason is None:
        style_failed = (plan.get("routing_style_gate") or {}).get("status") == "fail"
        reason = "routing_style_gate_failed" if style_failed else "plan_failed"
    refusal = {"reason": reason, "plan_status": plan.get("status") or "constraint_not_met"}
    if message:
        refusal["message"] = message
    return plan_staged(root, plan_id, apply_tool, {"operations": []}, not_applicable=refusal)


def _verify_routing_binding(root: Path, manifest: dict[str, Any], candidate: Path,
                            plan: dict[str, Any]) -> None:
    constraints, edge_clearance = resolve_workspace_board_routing_constraints(
        root, manifest, read_pcb_graph(candidate))
    verify_plan_board_routing_constraints(plan, constraints, edge_clearance, board=candidate)


def _verify_design_rules(candidate: Path, plan: dict[str, Any]) -> None:
    planned = (plan.get("context") or {}).get("design_rules_sha256")
    if planned != design_rules_fingerprint(candidate):
        raise KicadAutoError("plan_stale", "plan was solved under different project design "
                             "rules; plan again against the current rules",
                             binding="design_rules")


def _verify_placement_binding(manifest: dict[str, Any], plan: dict[str, Any]) -> None:
    planned = (plan.get("context") or {}).get("placement_constraints_sha256")
    bound = (manifest.get("placement_constraints") or {}).get("sha256")
    if planned != bound:
        raise KicadAutoError("plan_stale", "workspace placement constraints changed since the "
                             "plan; plan again", binding="placement_constraints")


def connectivity_judge(check_id: str, pairs: Callable[[], list[tuple[str, str]]],
                       accept: Callable[[list[dict[str, Any]]], bool] | None = None,
                       **fields: Any) -> Callable[[Path, dict[str, Any]], CheckEvidence]:
    """A judge that checks ``pairs()`` on the staged board in one batch.

    ``accept(checks)`` decides acceptance (default: every pair connected); the checks and
    ``fields`` are the evidence detail the patch records.
    """
    def judge(staged: Path, _graph: dict[str, Any]) -> CheckEvidence:
        wanted = pairs()
        checks = check_pad_connectivity_many(staged, wanted) if wanted else []
        connected = all(item["connected"] for item in checks)
        accepted = accept(checks) if accept is not None else connected
        return CheckEvidence(
            check="connectivity", status="verified" if accepted else "rejected",
            subject={"board": file_sha256(staged)}, provider="routing-review",
            counts={"pairs": len(checks),
                    "open": sum(1 for item in checks if not item["connected"])},
            detail={"check_id": check_id, "connected": connected, "pad_checks": checks,
                    **fields})
    return judge


def attach_connectivity(suffix: str, **record: Any
                        ) -> Callable[[str, dict[str, CheckEvidence], Path, dict[str, Any]],
                                      tuple[dict[str, bytes], dict[str, Any]]]:
    """Persist the accepted connectivity evidence beside the patch and bind it in the record."""
    def attach(patch_id: str, evidence: dict[str, CheckEvidence], staged: Path,
               _graph: dict[str, Any]) -> tuple[dict[str, bytes], dict[str, Any]]:
        detail = dict(evidence["connectivity"].detail)
        detail["board_hash"] = file_sha256(staged)
        name = f"{patch_id}-{suffix}.json"
        return ({name: json_text(detail).encode("utf-8")},
                {"target_connectivity": {"check_id": detail["check_id"],
                                         "connected": detail["connected"], "artifact": name,
                                         "board_hash": detail["board_hash"]}, **record})
    return attach


def _group_pairs(groups: list[list[str]]) -> list[tuple[str, str]]:
    return [(group[0], pad) for group in groups for pad in group[1:]]


def prepare_two_pad_plan(plan_id: str, expected_plan_sha256: str | None, apply_tool: str):
    """A signal or multilayer plan; the copper stays only if its two pads are joined."""
    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        plan = load_plan(root, candidate, plan_id, expected_plan_sha256, apply_tool)
        if plan.get("success") is not True:
            return not_applicable(root, plan_id, apply_tool, plan)
        _verify_routing_binding(root, manifest, candidate, plan)
        return plan_staged(
            root, plan_id, apply_tool, plan,
            judges={"connectivity": connectivity_judge(
                "pcb.connectivity.target_pads",
                lambda: [(plan["start_pad_id"], plan["end_pad_id"])])},
            attach=attach_connectivity("connectivity"))
    return prepare


def prepare_net_plan(plan_id: str, expected_plan_sha256: str | None):
    """A multi-pad plan; a spanning tree with any open edge is never applied."""
    tool = "route_pcb_workspace_net"

    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        plan = load_plan(root, candidate, plan_id, expected_plan_sha256, tool)
        if plan.get("success") is not True:
            return not_applicable(root, plan_id, tool, plan)
        if plan.get("unrouted_connections"):
            return not_applicable(root, plan_id, tool, plan, reason="incomplete_route")
        _verify_routing_binding(root, manifest, candidate, plan)
        return plan_staged(
            root, plan_id, tool, plan,
            judges={"connectivity": connectivity_judge(
                "pcb.connectivity.target_net", lambda: _group_pairs([plan["pad_ids"]]),
                root_pad_id=plan["pad_ids"][0])},
            attach=attach_connectivity("net-connectivity"))
    return prepare


#: Repair apply tool -> the manifest patch key its replay records.
_REPAIR_PATCH_KEYS = {
    "repair_pcb_workspace_local_displacement": "local_displacement",
    "repair_pcb_workspace_joint_displacement": "joint_displacement",
    "repair_pcb_workspace_placement_loop": "placement_repair_loop",
}


def prepare_repair_plan(plan_id: str, expected_plan_sha256: str | None, apply_tool: str):
    """A footprint repair plus its reroute, judged on every affected net."""
    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        plan = load_plan(root, candidate, plan_id, expected_plan_sha256, apply_tool)
        if plan.get("success") is not True:
            return not_applicable(root, plan_id, apply_tool, plan)
        _verify_placement_binding(manifest, plan)
        _verify_routing_binding(root, manifest, candidate, plan)
        key = _REPAIR_PATCH_KEYS[apply_tool]
        groups = plan.get("affected_net_pad_groups") or []
        routing = plan.get("routing")
        return plan_staged(
            root, plan_id, apply_tool, plan,
            judges={"connectivity": connectivity_judge(
                f"pcb.connectivity.{key}_closure", lambda: _group_pairs(groups),
                blast_radius=plan.get("blast_radius"))},
            attach=attach_connectivity(f"{key.replace('_', '-')}-connectivity",
                                       **{key: {"planner": plan.get("planner"),
                                                "plan_id": plan_id}}),
            detail=lambda _staged, _graph: (
                {"routing": _route_plan_compact(routing, include_operations=False)}
                if isinstance(routing, dict) else {}))
    return prepare


def prepare_pad_distance_plan(plan_id: str, expected_plan_sha256: str | None):
    """A pad-distance shortening plan, with the distances before and after."""
    tool = "refine_pcb_workspace_pad_distance"

    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        plan = load_plan(root, candidate, plan_id, expected_plan_sha256, tool)
        if plan.get("success") is not True:
            return not_applicable(root, plan_id, tool, plan)
        _verify_placement_binding(manifest, plan)
        _verify_design_rules(candidate, plan)
        before = build_pad_distance_report(read_pcb_graph(candidate))

        def detail(_staged: Path, graph: dict[str, Any]) -> dict[str, Any]:
            result = {"distance_report_before": before, "stop_reason": plan.get("stop_reason")}
            if graph:
                result["distance_report_after"] = build_pad_distance_report(graph)
            return result

        def attach(_patch_id: str, _evidence: dict[str, CheckEvidence], _staged: Path,
                   graph: dict[str, Any]) -> tuple[dict[str, bytes], dict[str, Any]]:
            report = build_pad_distance_report(graph)
            return {"pad-distance-report.json": json_text(report).encode("utf-8")}, {}

        return plan_staged(root, plan_id, tool, plan, detail=detail, attach=attach)
    return prepare


_FANOUT_SUMMARY_ROWS = 24


def plane_fanout_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """Counts plus one small row per pad that did not get a clean planned via."""
    pads = [row for row in plan.get("pads") or [] if isinstance(row, dict)]
    open_rows = []
    for row in pads:
        if row.get("status") in ("planned", "already_served"):
            continue  # counted in ``counts``; only rows that need a decision are listed
        item = {"pad": row.get("pad"), "status": row.get("status")}
        for key in ("stub_beyond_pad_mm", "reason"):
            if row.get(key) is not None:
                item[key] = row[key]
        if isinstance(row.get("blocked_by"), dict) and row["blocked_by"]:
            item["blocked_by"] = dict(list(row["blocked_by"].items())[:3])
        open_rows.append(item)
    # Unserved and degraded first: those are what the caller has to act on.
    rank = {"unserved": 0, "degraded": 1, "skipped": 2}
    open_rows.sort(key=lambda item: rank.get(str(item.get("status")), 4))
    summary = {"net_name": plan.get("net_name"), "counts": plan.get("counts"),
               "vias_planned": plan.get("vias_planned"),
               "planned_count": sum(1 for row in pads if row.get("status") == "planned"),
               "pads": open_rows[:_FANOUT_SUMMARY_ROWS]}
    if len(open_rows) > _FANOUT_SUMMARY_ROWS:
        summary["pads_truncated"] = len(open_rows) - _FANOUT_SUMMARY_ROWS
    if plan.get("high_speed_keepout"):
        summary["high_speed_keepout"] = plan["high_speed_keepout"]
    if plan.get("fine_via"):
        summary["fine_via"] = plan["fine_via"]
    return summary


def prepare_via_plan(plan_id: str, expected_plan_sha256: str | None, apply_tool: str):
    """A stitching or plane-fanout plan: its vias/stubs and the zone refill."""
    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        plan = load_plan(root, candidate, plan_id, expected_plan_sha256, apply_tool)
        if plan.get("success") is not True:
            return not_applicable(root, plan_id, apply_tool, plan)
        _verify_design_rules(candidate, plan)
        summary = ({"stitching": stitching_summary(plan)}
                   if apply_tool == "stitch_pcb_workspace_vias"
                   else {"plane_fanout": plane_fanout_summary(plan)})
        return plan_staged(root, plan_id, apply_tool, plan,
                           detail=lambda _staged, _graph: summary)
    return prepare


__all__ = [
    "PLAN_BINDINGS", "PlanBinding", "attach_connectivity", "connectivity_judge",
    "displacement_plan_receipt", "load_plan", "not_applicable", "persist_plan", "plan_fanout",
    "plan_placement_constraints", "plan_staged", "plan_stitching", "plan_with_reroute",
    "prepare_net_plan", "prepare_pad_distance_plan", "prepare_repair_plan",
    "prepare_two_pad_plan", "prepare_via_plan", "require_plan_kind", "stitching_summary",
]
