"""The one plan/apply contract every PCB workspace mutation follows.

A plan tool owns every planning parameter.  It solves against a board, and the application layer
stores the complete plan as an immutable ``plan:<kind>:<digest>`` envelope beside that board
(``app.pcb_plans``).  When the board is a workspace candidate, the plan is solved under the
workspace's own bound constraints, so it is replayable there.

An apply tool takes only ``plan_id`` plus apply-time arguments.  Inside the writer lock the
envelope is loaded and checked (integrity, kind, not yet consumed, dependencies, freshness), and
the ``prepare_*`` here turns its body into the staged operations, judges and records.  An apply
never solves, so a preview and the apply that follows it are the same operations by construction.

:data:`PLAN_BINDINGS` is the single table of planner -> apply pairs, with each kind's
dependencies; the plan store registers its kinds, and the capability manifest derives its pairs
from the plan store's registry.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.fileio import json_text
from ..core.hash_utils import canonical_json_bytes, file_sha256, sha256_ref
from ..core.outcome import CheckEvidence, PlanEnvelope
from .pcb_board import read_pcb_graph
from .pcb_design_rules import design_rules_fingerprint
from .pcb_displacement import build_pad_distance_report
from .pcb_routing_rules import resolve_routing_rules
from .pcb_semantic_inputs import (
    _persist_workspace_placement_constraints,
    _placement_resolution_failure,
    _resolve_workspace_placement_constraints,
)
from .pcb_stitching_vias import plan_stitching_vias
from .pcb_via_tiers import via_for_net
from .pcb_workspace_manifest import workspace_of
from .pcb_workspace_tx import StagedApply


@dataclass(frozen=True)
class PlanBinding:
    """One planner -> apply pair: the plan kind and what it depends on."""

    planner: str
    kind: str
    dependencies: tuple[str, ...] = ("design_rules",)


#: Apply tool -> the planner whose plan it replays, with the dependencies the plan is bound to.
#: Every kind is exact: it applies to the board it was planned on.
PLAN_BINDINGS: dict[str, PlanBinding] = {
    "refine_pcb_workspace_pad_distance": PlanBinding(
        "plan_pcb_pad_distance_refinement", "pad-distance-refinement",
        ("design_rules", "placement_constraints")),
    "stitch_pcb_workspace_vias": PlanBinding("plan_pcb_stitching_vias", "stitching-vias"),
    "layout_pcb_workspace": PlanBinding("plan_pcb_initial_layout", "initial-layout",
                                        ("generation_input", "placement_constraints")),
    "apply_pcb_power_distribution_rules": PlanBinding(
        "plan_pcb_power_distribution", "power-distribution", ("project_rules",)),
}


def plan_dependencies(binding: PlanBinding, board: Path, plan: dict[str, Any]
                      ) -> dict[str, str]:
    """The dependency fingerprints a plan of ``binding`` is bound to, read from ``board`` now.

    Called at plan time to stamp the envelope and at apply time to compare against it.
    """
    values: dict[str, str] = {}
    for name in binding.dependencies:
        if name == "design_rules":
            values[name] = design_rules_fingerprint(board)
        elif name == "placement_constraints":
            workspace = workspace_of(board)
            bound = ((workspace[1].get("placement_constraints") or {}).get("sha256")
                     if workspace else None)
            values[name] = str(bound or (plan.get("context") or {}).get(
                "placement_constraints_sha256") or "none")
        elif name == "generation_input":
            values[name] = str((plan.get("generation_input_artifact_ref") or {}).get("sha256")
                               or "none")
        elif name == "project_rules":
            project = board.with_suffix(".kicad_pro")
            values[name] = file_sha256(project) if project.is_file() else "none"
    return values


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


def _bind_context(plan: dict[str, Any], board: Path, **extra: Any) -> dict[str, Any]:
    context = plan.setdefault("context", {})
    context["board_hash"] = file_sha256(board)
    context.update({key: value for key, value in extra.items() if value is not None})
    return plan


def plan_stitching(board: Path, *, net_name: str, spacing_mm: float | None,
                   max_concern_frequency_hz: float | None, via_size_mm: float,
                   via_drill_mm: float, layers: list[str] | None,
                   keepout_polygons_mm: list[list[list[float]]] | None,
                   priority_footprint_refs: list[str] | None,
                   pattern: Any) -> dict[str, Any]:
    """Plan GND stitching vias as replayable operations (the vias, then a zone refill)."""
    via_size_mm, via_drill_mm, fine = via_for_net(board, net_name, via_size_mm, via_drill_mm)
    plan = plan_stitching_vias(
        board, net_name=net_name, gnd_code=None, spacing_mm=spacing_mm,
        max_concern_frequency_hz=max_concern_frequency_hz,
        edge_ring_enabled=pattern.edge_ring_enabled,
        edge_ring_margin_mm=pattern.edge_ring_margin_mm,
        priority_footprint_refs=priority_footprint_refs,
        via_size_mm=via_size_mm, via_drill_mm=via_drill_mm, layers=layers,
        keepout_polygons_mm=keepout_polygons_mm,
        include_board_keepout_objects=pattern.include_board_keepout_objects,
        rules=resolve_routing_rules(board, read_pcb_graph(board)))
    vias = [{"op": "add_via", "arguments": {
        "at": [float(x), float(y)], "size_mm": via_size_mm, "drill_mm": via_drill_mm,
        "layers": plan["via"]["layers"],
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
                                              "pour_layers", "via", "unserved_layer_changes")}
    summary["layer_change_target_count"] = len(plan.get("layer_change_targets", []))
    summary["unserved_layer_change_count"] = len(plan.get("unserved_layer_changes", []))
    if plan.get("fine_via"):
        summary["fine_via"] = plan["fine_via"]
    return summary


# --------------------------------------------------------------------------- apply side
#
# Each ``prepare_*`` returns the family's ``prepare(root, manifest, candidate)`` for
# ``app.pcb_apply.apply_staged``: it runs inside the writer lock on the freshly opened workspace,
# loads and re-checks the plan, and says how the staged board is judged and recorded.  None of
# them writes anything.


def plan_staged(envelope: PlanEnvelope, **fields: Any) -> StagedApply:
    """A staged apply of the stored plan's operations, bound to its id and digest."""
    return StagedApply(operations=list(envelope.body.get("operations") or []),
                       plan_id=envelope.plan_id, plan_digest=envelope_digest(envelope),
                       planner=envelope.planner, **fields)


def envelope_digest(envelope: PlanEnvelope) -> str:
    return sha256_ref(canonical_json_bytes(
        {key: value for key, value in envelope.model_dump(mode="json").items()
         if key != "plan_id"}))


def not_applicable(envelope: PlanEnvelope) -> StagedApply:
    """A stored plan that may not be applied: nothing is staged."""
    plan = envelope.body
    return StagedApply(operations=[], plan_id=envelope.plan_id,
                       plan_digest=envelope_digest(envelope), planner=envelope.planner,
                       not_applicable={"reason": "plan_failed",
                                       "plan_status": plan.get("status") or "constraint_not_met"})


def prepare_pad_distance_plan(root: Path, manifest: dict[str, Any], candidate: Path,
                              envelope: PlanEnvelope) -> StagedApply:
    """A pad-distance shortening plan, with the distances before and after."""
    plan = envelope.body
    if plan.get("success") is not True:
        return not_applicable(envelope)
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

    return plan_staged(envelope, detail=detail, attach=attach)


def prepare_stitching_plan(_root: Path, _manifest: dict[str, Any], _candidate: Path,
                           envelope: PlanEnvelope) -> StagedApply:
    """A stitching plan: its vias and the zone refill."""
    plan = envelope.body
    if plan.get("success") is not True:
        return not_applicable(envelope)
    summary = {"stitching": stitching_summary(plan)}
    return plan_staged(envelope, detail=lambda _staged, _graph: summary)


__all__ = [
    "PLAN_BINDINGS", "PlanBinding", "envelope_digest", "not_applicable",
    "plan_dependencies", "plan_placement_constraints", "plan_staged", "plan_stitching",
    "prepare_pad_distance_plan", "prepare_stitching_plan", "stitching_summary",
]
