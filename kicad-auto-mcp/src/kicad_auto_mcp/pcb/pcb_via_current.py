"""``pcb.power.via_current``: enough vias where a budgeted power rail changes layer.

A rail's vias within ``cluster_radius_mm`` of each other form one layer-transition site, and each
site is held to the rail's whole continuous current (conservative: parallel sites are not credited).
One via's capacity is the IPC-2221 internal-conductor fit ``I = 0.024 * dT^0.44 * A^0.725`` over the
plated barrel ring ``A = pi * (drill + t) * t`` (mil^2).  A finding is ``must`` only when every input
has a source: a non-estimated rail budget with evidence, the budget's temperature rise, the via
drill (the board), the barrel length (a declared stackup) and the plating thickness (a project
config or user value); with any default in play it is ``should``.

The budgets are the ones the rails were sized for: ``apply_pcb_power_distribution_rules`` records
them in the project's ``kicad_auto.power_budgets`` (:func:`rails_with_budgets`), and a rail
without that record keeps its semantic power tree budget.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..core.fileio import load_project_document
from ..core.geometry import DisjointSet, position_xy
from .pcb_review_policy import check_summary, thresholds

VIA_CURRENT_CHECK = "pcb.power.via_current"
_MM_TO_MIL = 39.3701
_IPC_INTERNAL_K = 0.024


def via_capacity_a(drill_mm: float, plating_mm: float, temperature_rise_c: float) -> float:
    area_mil2 = math.pi * (drill_mm + plating_mm) * plating_mm * _MM_TO_MIL ** 2
    return _IPC_INTERNAL_K * temperature_rise_c ** 0.44 * area_mil2 ** 0.725


def rails_with_budgets(board: Path, power_tree: dict[str, Any] | None) -> dict[str, Any] | None:
    """The power tree whose rails carry the budgets the board was sized for: the project's
    ``kicad_auto.power_budgets`` record first, else the rail's semantic ``power_budget``."""
    project = Path(board).with_suffix(".kicad_pro")
    owned = load_project_document(project).get("kicad_auto") if project.is_file() else None
    applied = (owned or {}).get("power_budgets") if isinstance(owned, dict) else None
    if not applied:
        return power_tree
    rails = {str(rail.get("net") or "").lstrip("/"): dict(rail)
             for rail in (power_tree or {}).get("rails", [])}
    for net, budget in applied.items():
        rail = rails.setdefault(net.lstrip("/"), {"net": net})
        rail["power_budget"] = {key: value for key, value in budget.items() if value is not None}
    return {**(power_tree or {}), "rails": list(rails.values())}


def evaluate_via_current(graph: dict[str, Any], stackup: dict[str, Any],
                         power_tree: dict[str, Any] | None,
                         via_plating_mm: float | None = None) -> dict[str, Any]:
    """Per budgeted rail and transition site: vias present against vias the current needs."""
    limits = thresholds(VIA_CURRENT_CHECK)
    rails = [rail for rail in (power_tree or {}).get("rails", [])
             if isinstance(rail.get("power_budget"), dict)]
    if not rails:
        return {"check_id": VIA_CURRENT_CHECK, **check_summary([], not_applicable_reason=(
            "no semantic power tree is bound" if power_tree is None
            else "no rail declares a power_budget")), "findings": [], "rails": []}
    plating = via_plating_mm if via_plating_mm else limits["default_plating_mm"]
    length_sourced = stackup.get("status") == "read" and stackup.get("board_thickness_mm")
    findings, rows = [], []
    for rail in rails:
        net, budget = str(rail.get("net") or "").lstrip("/"), rail["power_budget"]
        current = float(budget["continuous_current_a"])
        rise = float(budget.get("temperature_rise_c") or limits["default_temperature_rise_c"])
        sourced = (budget.get("current_basis") != "estimated" and bool(budget.get("evidence_refs"))
                   and bool(budget.get("temperature_rise_c")) and bool(via_plating_mm)
                   and bool(length_sourced))
        vias = [via for via in graph["objects"].get("vias", [])
                if str(via.get("net_name") or "").lstrip("/") == net]
        sites: DisjointSet[str] = DisjointSet(via["object_id"] for via in vias)
        for index, via in enumerate(vias):
            for other in vias[index + 1:]:
                if math.dist(position_xy(via), position_xy(other)) <= limits["cluster_radius_mm"]:
                    sites.union(via["object_id"], other["object_id"])
        groups: dict[str, list[dict[str, Any]]] = {}
        for via in vias:
            groups.setdefault(sites.find(via["object_id"]), []).append(via)
        for members in groups.values():
            drill = min(float(via.get("drill_mm") or 0.0) for via in members)
            capacity = via_capacity_a(drill, plating, rise)
            needed = math.ceil(current / capacity) if capacity > 0 else math.inf
            points = [position_xy(via) for via in members]
            row = {"net_name": net, "via_count": len(members), "vias_needed": needed,
                   "via_capacity_a": round(capacity, 3), "drill_mm": drill, "plating_mm": plating,
                   "temperature_rise_c": rise, "current_a": current, "inputs_sourced": sourced}
            rows.append(row)
            if len(members) >= needed:
                continue
            xs, ys = zip(*points)
            findings.append({
                "finding_id": f"{VIA_CURRENT_CHECK}.{net}.{members[0]['object_id']}",
                "check_id": VIA_CURRENT_CHECK, "outcome": "fail",
                "level": "must" if sourced else "should", "net_name": net, "signal_class": None,
                "exceedance": round(needed / len(members) - 1.0, 4),
                "bbox_mm": [min(xs) - 2.0, min(ys) - 2.0, max(xs) + 2.0, max(ys) + 2.0],
                "objects": [via["object_id"] for via in members], "pads": [],
                "message": (f"{net} carries {current} A through {len(members)} via(s) here; at "
                            f"{capacity:.2f} A per {drill} mm via ({plating} mm plating, "
                            f"{rise} C rise) it needs {needed}."),
                "measured": row})
    return {"check_id": VIA_CURRENT_CHECK, **check_summary(findings), "findings": findings,
            "rails": rows}
