"""The eleven signal-path, reference-plane, stackup and power checks of one board, run together.

``run_board_checks`` reads the same inputs ``review_dependencies`` fingerprints (the board, its
stackup and the semantic handoff through ``board_semantic_documents``) and returns one verdict per
check plus the per-net signal intent the triage ranks by.  The post-fill analysis runs here for
every plane net and its islands and copper necks fold into ``pcb.reference_plane.via_slot``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.net_names import is_ground_net_name, is_rail_net_name
from .pcb_layer_roles import board_stackup
from .pcb_postfill import analyze_postfill
from .pcb_reference_plane import (ReferenceCopper, VIA_SLOT_CHECK, adjacent_coverage,
                                  signal_over_power, split_crossing, transition, via_slot)
from .pcb_review_policy import check_summary
from .pcb_review_triage import reference_blocks
from .pcb_semantic_inputs import board_semantic_documents, semantic_power_tree
from .pcb_signal_paths import evaluate_signal_paths, handoff_source_ids, branch_only_vias, net_intent
from .pcb_entry_current import evaluate_entry_current
from .pcb_via_current import evaluate_via_current, rails_with_budgets


FIX_KIND = {
    "pcb.signal_path.series_termination": "footprint_move",
    "pcb.signal_path.xsignal_length": "reroute",
    "pcb.signal_path.match_group": "reroute",
    "pcb.signal_path.branch_stub": "footprint_move",
    "pcb.reference_plane.adjacent_coverage": "zone_repair",
    "pcb.reference_plane.transition": "add_return_via",
    "pcb.reference_plane.split_crossing": "reroute",
    "pcb.reference_plane.via_slot": "zone_repair",
    "pcb.stackup.signal_over_power": "manual_review",
    "pcb.power.via_current": "add_return_via",
    "pcb.power.entry_current": "pad_zone_connection",
}


def _postfill_findings(board: Path, copper: ReferenceCopper) -> tuple[list[dict[str, Any]],
                                                                       list[dict[str, Any]]]:
    reports, findings = [], []
    for net in sorted(copper.zone_nets):
        if not (is_ground_net_name(net) or is_rail_net_name(net)):
            continue
        report = analyze_postfill(board, net, signal_net_names=[])
        reports.append({key: report.get(key) for key in (
            "success", "reference_net", "status", "reason", "findings", "filled_polygon_count")})
        for polygon in report.get("polygons", []) if report.get("success") else []:
            kinds = [kind for kind, hit in (("island", polygon["island"]),
                                            ("neck", polygon["neck_below_requirement"])) if hit]
            for kind in kinds:
                box = polygon["bounds_mm"]
                findings.append({
                    "finding_id": f"{VIA_SLOT_CHECK}.postfill.{kind}.{polygon['zone_id']}."
                                  f"{polygon['layer']}.{len(findings)}",
                    "check_id": VIA_SLOT_CHECK, "outcome": "fail", "level": "should",
                    "net_name": net, "signal_class": None, "exceedance": 1.0,
                    "bbox_mm": ([box["min_x_mm"], box["min_y_mm"], box["max_x_mm"], box["max_y_mm"]]
                                if isinstance(box, dict) else box),
                    "objects": [polygon["zone_id"]], "pads": [],
                    "message": (f"{net} fill on {polygon['layer']} is an island with no same-net "
                                "contact." if kind == "island" else
                                f"{net} fill on {polygon['layer']} necks to "
                                f"{polygon['estimated_minimum_neck_mm']} mm."),
                    "measured": {"postfill": kind, "layer": polygon["layer"],
                                 "neck_mm": polygon["estimated_minimum_neck_mm"]}})
    return reports, findings


def run_board_checks(board: Path, graph: dict[str, Any], *, via_plating_mm: float | None = None,
                     semantic_anchor: Path | None = None, project_board: Path | None = None,
                     check_ids: set[str] | None = None,
                     coupling_evidence: frozenset[str] = frozenset()) -> dict[str, Any]:
    """``{checks: {check_id: verdict}, net_intent, reference_blocks, postfill, stackup}`` for
    ``board`` and its graph; ``reference_blocks`` names the Stage 4 block of each footprint for
    the region triage."""
    board = Path(board)
    documents = board_semantic_documents(semantic_anchor or board)
    guidance = documents.get("pcb_guidance") if documents else None
    signal_paths = list((guidance or {}).get("signal_paths") or [])
    source_ids = handoff_source_ids(documents)
    intent = net_intent(graph, signal_paths, source_ids)
    stackup = board_stackup(board)
    copper = ReferenceCopper(graph, stackup)
    power_tree = rails_with_budgets(project_board or board, semantic_power_tree(documents) if documents else None)
    selected = set(FIX_KIND) if check_ids is None else check_ids
    checks = {}
    if any(key.startswith("pcb.signal_path.") for key in selected):
        checks.update(evaluate_signal_paths(graph, guidance, source_ids, stackup, check_ids=selected))
    providers = {
        "pcb.reference_plane.adjacent_coverage": lambda: adjacent_coverage(graph, copper, intent),
        "pcb.reference_plane.transition": lambda: transition(
            graph, copper, intent, branch_only_vias(graph, signal_paths), coupling_evidence),
        "pcb.reference_plane.split_crossing": lambda: split_crossing(graph, copper, intent),
        "pcb.stackup.signal_over_power": lambda: signal_over_power(graph, copper),
        "pcb.power.via_current": lambda: evaluate_via_current(graph, stackup, power_tree, via_plating_mm),
        "pcb.power.entry_current": lambda: evaluate_entry_current(graph, stackup, power_tree, via_plating_mm),
    }
    checks.update({key: measure() for key, measure in providers.items() if key in selected})
    postfill = []
    if VIA_SLOT_CHECK in selected:
        postfill, extra = _postfill_findings(board, copper)
        slots = via_slot(graph, copper)
        findings = slots["findings"] + extra
        checks[VIA_SLOT_CHECK] = {**slots, **check_summary(findings), "findings": findings}
    return {"schema_version": "pcb_board_checks.v2", "checks": checks, "net_intent": intent,
            "reference_blocks": reference_blocks(documents) if documents else {},
            "postfill": postfill,
            "stackup": {"status": stackup["status"], "copper": copper.copper,
                        "dielectric_known": bool(copper.dielectric)}}
