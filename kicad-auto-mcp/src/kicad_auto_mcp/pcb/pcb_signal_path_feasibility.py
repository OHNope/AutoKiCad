"""What the placement already decides about a signal path's strong constraints.

pcb-review judges a routed path's match window, layer changes and reference (``pcb_signal_paths``,
``pcb_reference_plane``).  Some of that is settled by the poses alone, before any copper:

- **tuning debt**: a path is never shorter than its octilinear pad-to-pad chain (series parts
  crossed pad to pad), so a match group whose lower bounds already fall outside its skew budget
  (``pcb_timing_budget``) must gain at least the difference by meanders;
- **layer change unavoidable**: the path's pads (anchor, every series part, every receiver) share
  no copper layer, so the route must change layer;
- **endpoint under a foreign body**: a path pad lies inside another footprint's courtyard, so the
  route leaves it under that body.

These are diagnostics and a cost the agent can lower by moving parts; they never decide a pose
and never block the gate.  The level is the review's (a ``must`` needs resolved evidence).
"""

from __future__ import annotations

import math
from typing import Any

from ..core.geometry import point_in_polygon, position_xy
from .pcb_layer_roles import occupied_copper_layers
from .pcb_pad_aliases import PadAliasError
from .pcb_review_policy import class_level, thresholds
from .pcb_signal_paths import MATCH_CHECK, SignalBoard, resolved_evidence, walk
from .pcb_timing_budget import LayerDelays, required_additions, skew_budget


def _octilinear(a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
    return max(dx, dy) + (math.sqrt(2) - 1) * min(dx, dy)


def _alias(pad: dict[str, Any]) -> str:
    return f"{pad.get('reference')}.{pad.get('number')}"


def signal_path_feasibility(graph: dict[str, Any], guidance: dict[str, Any] | None,
                            source_ids: frozenset[str], stackup: dict[str, Any],
                            courtyards: dict[str, list[list[tuple[float, float]]]]
                            ) -> dict[str, Any]:
    """``{paths: [...], match_groups: [...], findings: [...], tuning_debt_mm}``.

    ``courtyards``: per footprint reference, its placed courtyard polygons.
    """
    paths = list((guidance or {}).get("signal_paths") or [])
    if not paths:
        return {"status": "not_applicable", "paths": [], "match_groups": [], "findings": [],
                "tuning_debt_mm": 0.0}
    board = SignalBoard(graph)
    copper = [str(layer) for layer in graph["board"]["copper_layers"]]
    rows, findings, bounds = [], [], {}
    for path in paths:
        path_id = str(path.get("path_id"))
        level = class_level(path.get("class"), resolved_evidence(path.get("evidence_refs"), source_ids))
        try:
            walked = walk(board, path)
        except PadAliasError as exc:
            rows.append({"path_id": path_id, "status": "unresolved", "reason": str(exc)})
            continue
        pads = [walked["anchor"], *[pad for hop in walked["hops"] for pad in (hop["entry"], hop["exit"])],
                *[receiver["pad"] for receiver in walked["receivers"]]]
        receiver = walked["receivers"][0]["pad"] if walked["receivers"] else None
        bound = None
        if receiver is not None:
            legs = [(hop["from"], hop["entry"]) for hop in walked["hops"]] + [(walked["end"], receiver)]
            bound = sum(_octilinear(position_xy(a), position_xy(b)) for a, b in legs) + sum(
                math.dist(position_xy(hop["entry"]), position_xy(hop["exit"])) for hop in walked["hops"])
            bounds[path_id] = bound
        common = set(copper)
        for pad in pads:
            common &= occupied_copper_layers(pad, copper)
        row = {"path_id": path_id, "class": path.get("class"), "level": level,
               "lower_bound_mm": None if bound is None else round(bound, 3),
               "common_layers": sorted(common, key=copper.index)}
        rows.append(row)
        if not common:
            findings.append({"kind": "layer_change_unavoidable", "path_id": path_id, "level": level,
                             "pads": [_alias(pad) for pad in pads],
                             "message": f"{path_id}'s pads share no copper layer: its route must "
                                        "change layer wherever the parts sit."})
        for pad in pads:
            point = position_xy(pad)
            for reference, polygons in courtyards.items():
                if reference == pad.get("reference"):
                    continue
                if any(point_in_polygon(point, polygon, include_boundary=True) for polygon in polygons):
                    findings.append({"kind": "endpoint_under_foreign_body", "path_id": path_id,
                                     "level": level, "pad": _alias(pad), "footprint": reference,
                                     "message": f"{_alias(pad)} of {path_id} lies under "
                                                f"{reference}'s courtyard."})
    groups, debt = [], 0.0
    for path in paths:
        group = path.get("match_group")
        if not isinstance(group, dict) or not group.get("group_id"):
            continue
        entry = next((item for item in groups if item["group_id"] == group["group_id"]), None)
        if entry is None:
            entry = {"group_id": group["group_id"], "timing": group["timing"],
                     "reference_path": group["reference_path"], "members": []}
            groups.append(entry)
        entry["members"].append(str(path.get("path_id")))
    delays = LayerDelays(stackup, copper)
    per_mm = delays.nominal_per_mm
    for entry in groups:
        budget = skew_budget(entry.pop("timing"), delays, thresholds(MATCH_CHECK)["estimated_skew_fraction"])
        entry.update(basis=budget.basis, budget_ps=[round(budget.lo_ps, 1), round(budget.hi_ps, 1)])
        reference = str(entry["reference_path"])
        members = sorted(set(entry["members"]) | {reference})
        known = {member: bounds[member] for member in members if member in bounds}
        if len(known) != len(members):
            entry["status"] = "unknown"
            continue
        entry["lower_bounds_mm"] = {key: round(value, 3) for key, value in known.items()}
        added = required_additions(budget, reference, {
            key: (value * per_mm, 0.0 if key == reference else budget.internal_ps)
            for key, value in known.items()})
        if added is None:
            entry["status"] = "undetermined"
            continue
        entry["tuning_debt_mm"] = {key: round(value / per_mm, 3) for key, value in added.items()
                                   if value > 1e-6}
        entry["status"] = "ok"
        debt += sum(entry["tuning_debt_mm"].values())
    return {"status": "evaluated", "paths": rows, "match_groups": groups, "findings": findings,
            "tuning_debt_mm": round(debt, 3)}
