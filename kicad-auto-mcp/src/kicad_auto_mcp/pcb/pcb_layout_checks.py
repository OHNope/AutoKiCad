"""Deterministic placement and track measurements in the shared PCB finding format."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.hash_utils import sha256_hex
from ..sch.footprint_pad_roles import (is_ground_or_no_net, mechanical_pad_net_finding,
                                       shared_number_mechanical_pads)
from .pcb_pin_field_confirmations import apply_pin_field_confirmations, pin_field_confirmations
from .pcb_placement_fanout import unchecked_pin_fields
from .connector_access import review_component_roles
from .pcb_body_spacing import (courtyard_status, describe_pair, measure_assembly_bodies,
                               spacing_assumptions, spacing_status)
from .pcb_check_report import CheckReport
from .pcb_footprint_wrap import detect_footprint_wraps
from .pcb_routing_review import board_style_gate
from .pcb_track_overlap import collinear_overlap_report

STYLE = "pcb.routing.style_gate"
ROLES = "pcb.placement.component_roles"
ESCAPE = "pcb.placement.pin_field_escape"
PADS = "pcb.footprint.mechanical_pad_nets"
SPACING = "pcb.assembly.body_spacing"
COURTYARD = "pcb.footprint.courtyard_sanity"
OVERLAP = "pcb.routing.collinear_overlap"
WRAP = "pcb.routing.footprint_wrap"

def mechanical_pad_findings(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Judge every footprint of a `pcb_graph.v1` graph by its lands' own board nets."""
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    pads_by_footprint: dict[str, list[dict[str, Any]]] = {}
    for pad in graph["objects"]["pads"]:
        pads_by_footprint.setdefault(pad["footprint_id"], []).append(pad)
    result = []
    for footprint_id, pads in pads_by_footprint.items():
        footprint = footprints.get(footprint_id, {})
        library_id = footprint.get("library_id", "")
        rows = [{"number": pad["number"],
                 "position": [pad["local_position"]["x_mm"], pad["local_position"]["y_mm"]],
                 "size": [pad["size"]["x_mm"], pad["size"]["y_mm"]]} for pad in pads]
        for candidate in shared_number_mechanical_pads(rows, footprint_name=library_id):
            land = pads[candidate["pad_index"]]
            if is_ground_or_no_net(land.get("net_name")):
                continue
            finding = mechanical_pad_net_finding(
                candidate, reference=footprint.get("reference", "?"), footprint=library_id,
                net_name=land["net_name"])
            result.append({**finding, "pad_object_id": land["object_id"],
                           "footprint_object_id": footprint_id})
    return result


PIN_FIELD_LIMITATIONS = [
    "The escape capacity of a 3+-row pad array is never evaluated; an accepted array passes on "
    "the user's recorded acceptance, not on a fan-out proof.",
    "An array is the placement gate's pad lattice: an interior pad with a neighbour on all four "
    "sides whose routed net differs from a neighbour's, so an all-one-net thermal grid is not one.",
]


def pin_field_report(board: Path, board_graph: dict[str, Any]) -> dict[str, Any]:
    """Review ``board`` from its pcb_graph.v1 ``board_graph``."""
    arrays = unchecked_pin_fields(board_graph)
    apply_pin_field_confirmations(arrays, pin_field_confirmations(board, board_graph))
    return {"schema_version": "pcb_pin_field_escape_review.v1",
            "status": "fail" if any(item["blocking"] for item in arrays) else "pass",
            "arrays": arrays, "limitations": PIN_FIELD_LIMITATIONS}


def placement_checks(report: CheckReport, board: Path, anchor: Path, roles: dict | None,
                     min_gap: float, graph: dict, selected: set[str]) -> None:
    if ROLES in selected:
        access = review_component_roles(graph, roles)
        report.evidence["pcb_component_roles.json"] = access
        report.check(ROLES, access["status"], labels=[f"{r['reference']}:{r['code']}" for r in access["findings"]])
        for row in access["findings"]:
            report.finding(ROLES, f"{ROLES}.{row['reference'] or 'board'}.{row['code']}", row["message"],
                           "placement_repair", row["suggested_action"], level=row["level"],
                           objects=[row["object_id"]] if row["object_id"] else [])
    if ESCAPE in selected:
        arrays = pin_field_report(anchor, graph)
        report.evidence["pcb_pin_field_escape.json"] = arrays
        report.check(ESCAPE, arrays["status"], labels=[r["reference"] for r in arrays["arrays"] if r["blocking"]])
        for row in arrays["arrays"]:
            report.finding(ESCAPE, f"{ESCAPE}.{row['reference']}", row["message"],
                           "user_confirmation" if row["blocking"] else "none",
                           "Prove the fan-out or record the user's acceptance." if row["blocking"]
                           else "Retain the accepted escape risk.", level="must" if row["blocking"] else "should",
                           outcome="unknown" if row["blocking"] else "pass", objects=[row["footprint_id"]])
    if PADS in selected:
        pads = mechanical_pad_findings(graph)
        report.evidence["pcb_mechanical_pads.json"] = pads
        report.check(PADS, "fail" if any(r["blocking"] for r in pads) else "pass")
        for row in pads:
            oid = f"pcb.footprint.mechanical_pad.{row['reference']}.{row['pin']}.{row['pad']['pad_index']}"
            report.finding(PADS, oid, row["reason"], "footprint_library_fix", row["suggested_action"],
                           level=row["level"], nets=[row["net"]],
                           objects=[row["pad_object_id"], row["footprint_object_id"]])
    if {SPACING, COURTYARD} & selected:
        bodies = measure_assembly_bodies(board, min_gap)
        report.evidence["pcb_assembly_bodies.json"] = bodies
        for key, status in ((SPACING, spacing_status(bodies)), (COURTYARD, courtyard_status(bodies))):
            if key not in selected:
                continue
            labels = ([describe_pair(row) for row in bodies["violations"]] if key == SPACING else
                      [f"{row['library_id']}:{issue['code']}" for row in bodies["courtyard_findings"]
                       for issue in row["findings"]])
            report.check(key, "unknown" if status == "error" else status, labels=labels,
                         mode="shadow" if status == "error" else "qualified",
                         reason=bodies.get("error", ""), level="must" if key == SPACING else "should")
        if SPACING in selected:
            for row in bodies["violations"]:
                report.finding(SPACING, f"{SPACING}.{'-'.join(row['refs'])}", describe_pair(row),
                               "footprint_move", f"Separate the bodies by at least {min_gap:g} mm.",
                               objects=row["footprint_ids"])
            if bodies["status"] == "error":
                report.finding(SPACING, f"{SPACING}.provider_error", bodies["error"], "manual_review",
                               "Restore body-spacing evidence.", outcome="unknown")
            report.checks[SPACING]["assumptions"] = spacing_assumptions(bodies)
        if COURTYARD in selected:
            for row in bodies["courtyard_findings"]:
                report.finding(COURTYARD, f"pcb.footprint.courtyard.{row['library_id']}",
                               ", ".join(f["code"] for f in row["findings"]), "footprint_library_fix",
                               "Correct the library courtyard.", level="should", objects=row["footprint_ids"])


def routing_checks(report: CheckReport, board: Path, graph: dict, selected: set[str]) -> None:
    if STYLE in selected:
        try:
            gate = board_style_gate(graph)
        except KicadAutoError as exc:
            report.check(STYLE, "unknown", reason=str(exc), mode="shadow")
        else:
            report.check(STYLE, gate["status"])
            for kind in ("right_angle_bend", "non_octilinear_track"):
                for row in gate[kind]:
                    ids = row["objects"] if kind == "right_angle_bend" else [row["object_id"]]
                    identity = sha256_hex("|".join(ids))[:16]
                    report.finding(STYLE, f"{STYLE}.{kind}.{identity}", kind.replace("_", " "),
                                   "reroute", "Reroute with 45-degree chamfers.", objects=ids)
    if OVERLAP in selected:
        overlap = collinear_overlap_report(graph["objects"]["tracks"])
        report.evidence["pcb_track_overlap.json"] = overlap
        report.check(OVERLAP, overlap["status"], level="should",
                     labels=[r["net_name"] for r in overlap["nets"]])
        for row in overlap["nets"]:
            ids = [oid for g in overlap["groups"] if g["net"] == row["net"] for oid in g["object_ids"]]
            report.finding(OVERLAP, f"{OVERLAP}.net.{row['net']}", f"{row['overlap_mm']} mm double-counted.",
                           "merge_collinear_tracks", "Merge overlapping tracks.", objects=ids,
                           nets=[row["net_name"]], level="should")
    if WRAP in selected:
        try:
            wraps = detect_footprint_wraps(board, graph=graph)
        except Exception as exc:
            wraps = {"schema_version": "pcb_footprint_wrap.v1", "error": str(exc), "wraps": []}
        report.evidence["pcb_footprint_wrap.json"] = wraps
        report.check(WRAP, "unknown" if "error" in wraps else "fail" if wraps["wraps"] else "pass",
                     reason=wraps.get("error", ""), level="should", mode="shadow")
        for row in wraps["wraps"]:
            report.finding(WRAP, f"{WRAP}.{row['reference']}.net-{row['net']}",
                           f"{row['net_name']} wraps {row['reference']}.", "footprint_wrap_agent_decision",
                           "Inspect the wrap and reroute or adjust placement.", level="should",
                           nets=[row["net_name"]], objects=row["hugging_tracks"], box=row["region_mm"])
