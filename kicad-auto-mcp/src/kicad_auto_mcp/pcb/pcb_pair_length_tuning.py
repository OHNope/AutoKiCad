"""Match-group tuning of differential pairs: the group's pairs re-routed together to one length.

Single-ended bumps on one lane of a pair break its coupling and its skew, and a pair nested
inside another (two connectors on one edge, both opening the same way: every pair a U round the
next one in) has no room for bumps at all -- the pair outside hugs it.  So a group whose members
are differential pairs is tuned by routing its pairs again, all of them, each with a length
target: the pair router lengthens the coupled body with bumps on both lanes (no skew added) and
tunes the skew as usual (``route_pair`` ``length_target_mm``).  Pairs route innermost first --
the shortest span between their two ends -- each an obstacle to the next, so a pair outside
routes round the bumps of the pairs inside; a pair's bumps keep clear, past them, the width of
every pair still to route (``length_headroom_mm``), so those pairs pass over them instead of
detouring round other parts.

The target is the reference path's length as the review measures it.  It is not known until the
pairs route (the outer pairs grow round the inner pairs' bumps), so the plan routes in passes:
the first without targets, then each pass aims every pair at the longest length any pair reached
on its own (its length less what its bumps added) in the pass before, until the group passes its
budget, the target stops growing or ``PASSES`` run out.  The engine's lengths and the review's
differ by how a lane enters its pad; each pair's target carries that offset from the pass before.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.geometry import xy
from .pcb_pair_routing import (graph_with_operations, pair_legs, pair_skew_limit_mm,
                               require_pair_coupling)
from .pcb_routing import graph_without_net_copper, pair_net_codes, route_pair
from .pcb_routing_gates import require_fine_vias_settled
from .pcb_routing_policy import resolve_groups
from .pcb_signal_paths import SignalBoard, match_groups, path_lengths, walk
from .pcb_special_routing import pair_rules, special_route_design_rules
from .pcb_timing_budget import LayerDelays

#: Routing passes: one untargeted, then targeted ones.
PASSES = 8
#: A target that grew less than this since the pass before has converged.
CONVERGED_MM = 0.02


def _pair_specs(board: Path, graph: dict[str, Any], pairs: list[dict[str, Any]],
                clearance_mm: float | None) -> list[dict[str, Any]]:
    """Each pair resolved for the router: pad groups, rules, skew limit, span between its ends."""
    pads = {pad["object_id"]: pad for pad in graph["objects"]["pads"]}
    specs = []
    for entry in pairs:
        profile = entry["profile"]
        if profile.get("kind") != "differential_pair":
            raise KicadAutoError("invalid_request", "pairs[].profile must be a differential_pair "
                                 f"profile, got {profile.get('kind')!r}")
        require_pair_coupling(profile, "pairs[].profile")
        groups = resolve_groups(board, entry.get("net_pad_groups"), None)
        if len(pair_legs(profile, groups)) != 1:
            raise KicadAutoError("invalid_request", "pair length tuning routes two pads per "
                                 "polarity; a v2 pair tree is not supported here")
        if entry.get("allow_vias", True):
            require_fine_vias_settled(board, graph)
        rules = special_route_design_rules(board, profile, groups, track_width_mm=None,
                                           clearance_mm=clearance_mm, via_size_mm=None,
                                           via_drill_mm=None)["values"]
        (p_a, p_b), (n_a, n_b) = ([xy(pads[pad_id]["position"]) for pad_id in group]
                                  for group in groups)
        span = math.dist(((p_a[0] + n_a[0]) / 2, (p_a[1] + n_a[1]) / 2),
                         ((p_b[0] + n_b[0]) / 2, (p_b[1] + n_b[1]) / 2))
        specs.append({"profile": profile, "groups": groups, "rules": rules,
                      "layer": entry.get("layer", "auto"), "allow_vias": entry.get("allow_vias", True),
                      "limit": pair_skew_limit_mm(board, profile), "span": span,
                      "nets": pair_net_codes(graph, groups),
                      "net_names": {str(pads[pad_id].get("net_name")) for group in groups
                                    for pad_id in group},
                      "router_rules": pair_rules(board, graph, groups, rules["clearance_mm"])})
    return sorted(specs, key=lambda spec: spec["span"])


def _members(graph: dict[str, Any], group: dict[str, Any], specs: list[dict[str, Any]]
             ) -> dict[str, int]:
    """``{path_id: index of the pair it runs on}``; every member must run on a given pair."""
    board, owner = SignalBoard(graph), {}
    for row in group["members"]:
        nets = {str(net) for net in walk(board, row["path"])["nets"]}
        found = [index for index, spec in enumerate(specs) if nets & spec["net_names"]]
        if len(found) != 1:
            raise KicadAutoError("invalid_request", f"match group {group['group_id']!r} member "
                                 f"{row['path_id']!r} runs on {len(found)} of the given pairs; "
                                 "pairs must cover every member, each on one pair")
        owner[str(row["path_id"])] = found[0]
    return owner


def _route_pass(board: Path, base: dict[str, Any], specs: list[dict[str, Any]],
                targets: list[tuple[float, float] | None], max_height_mm: float
                ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Every pair routed in order over ``base``: the graph with their copper, the operations and
    each pair's router answer."""
    graph, operations, answers = base, [], []
    for index, (spec, target) in enumerate(zip(specs, targets)):
        profile, rules = spec["profile"], spec["rules"]
        # Room for every pair still to route round this one: its width and a clearance.
        headroom = sum(float(outer["profile"]["target_spacing_mm"]) + outer["rules"]["track_width_mm"]
                       + outer["rules"]["clearance_mm"] for outer in specs[index + 1:])
        answer = route_pair(
            board, spec["groups"], rules["track_width_mm"], rules["clearance_mm"],
            float(profile["target_spacing_mm"]), layer=spec["layer"],
            allow_vias=spec["allow_vias"], via_size_mm=rules["via_size_mm"],
            via_drill_mm=rules["via_drill_mm"], skew_limit_mm=spec["limit"],
            escape_radius_mm=float(profile.get("escape_radius_mm", 0.0)),
            neck_width_mm=profile.get("minimum_track_width_mm"), board_graph=graph,
            length_target_mm=target, length_bump_height_mm=max_height_mm if target else None,
            length_headroom_mm=headroom, **spec["router_rules"])
        answers.append(answer)
        if not answer.get("success"):
            return graph, operations, answers
        added = [op for op in answer["operations"] if op.get("op") in ("add_track", "add_via")]
        graph = graph_with_operations(graph, added)
        operations += added
    return graph, operations, answers


def _summary(spec: dict[str, Any], answer: dict[str, Any], measured: dict[str, float]
             ) -> dict[str, Any]:
    metrics = answer.get("metrics") or {}
    names = [route.get("net_name") for route in answer.get("routes") or []]
    return {"nets": names, "routed": bool(answer.get("success")),
            "lengths_mm": metrics.get("lengths_mm"), "skew_mm": metrics.get("skew_mm"),
            "skew_limit_mm": round(spec["limit"], 4), "via_counts": metrics.get("via_counts"),
            "length_tuning": answer.get("length_tuning"), "measured_mm": measured,
            **({} if answer.get("success") else {"failure_reason": answer.get("failure_reason")})}


def plan_pair_tuning(board: Path, graph: dict[str, Any], group: dict[str, Any],
                     paths: list[dict[str, Any]], source_ids: frozenset[str], delays: LayerDelays,
                     pairs: list[dict[str, Any]], *, clearance_mm: float | None,
                     max_height_mm: float) -> dict[str, Any]:
    """Route ``group``'s pairs again until they meet its budget (see the module doc).

    Returns ``{"operations", "group", "pairs", "passes", "failure", "pad_pairs"}``: the removal
    of the pairs' copper and their new copper, the group as the review measures the result, one
    row per pair and per pass, why it is not inside the budget (``None`` when it is) and the pad
    pairs the copper must join.
    """
    specs = _pair_specs(board, graph, pairs, clearance_mm)
    owner = _members(graph, group, specs)
    codes = set().union(*(spec["nets"] for spec in specs))
    removal = [{"op": f"remove_{kind[:-1]}", "target": {"object_id": item["object_id"]}}
               for kind in ("tracks", "vias") for item in graph["objects"].get(kind, [])
               if int(item.get("net") or 0) in codes]
    base = graph_without_net_copper(graph, codes)
    budget = group["budget"]
    targets: list[tuple[float, float] | None] = [None] * len(specs)
    target, passes, last = None, [], None
    for _ in range(PASSES):
        routed, operations, answers = _route_pass(board, base, specs, targets, max_height_mm)
        measured = path_lengths(routed, paths)
        lengths = {path_id: (measured.get(path_id) or {}).get("length_mm") for path_id in owner}
        rows = [_summary(spec, answer, {path_id: lengths[path_id] for path_id, index in owner.items()
                                        if index == k})
                for k, (spec, answer) in enumerate(zip(specs, answers))]
        judged = next(item for item in match_groups(paths, measured, source_ids, delays)
                      if item["group_id"] == group["group_id"])
        verdicts = {row["path_id"]: row["verdict"] for row in judged["members"]}
        passes.append({"target_mm": target, "pairs": rows, "verdicts": verdicts})
        last = (operations, judged, rows)
        if len(answers) < len(specs) or not answers[-1].get("success"):
            failed = rows[len(answers) - 1]
            return {"operations": [], "group": judged, "pairs": rows, "passes": passes,
                    "failure": f"pair {failed['nets']} did not route: {failed.get('failure_reason')}",
                    "pad_pairs": []}
        skewed = [row["nets"] for row, spec in zip(rows, specs)
                  if float(row["skew_mm"] or 0.0) > spec["limit"] + 1e-6]
        if all(verdict == "pass" for verdict in verdicts.values()) and not skewed:
            break
        # Each pair's own length (what its bumps did not add), as the review measures it.
        own, offsets = [], []
        for row, answer in zip(rows, answers):
            walker = [value for value in row["measured_mm"].values() if value is not None]
            mean = sum(walker) / len(walker)
            engine = sum(row["lengths_mm"]) / 2
            added = float((answer.get("length_tuning") or {}).get("added_mm") or 0.0)
            own.append(mean - added)
            offsets.append(engine - mean)
        wanted = max([*own, target or 0.0])
        if target is not None and wanted - target < CONVERGED_MM:
            break
        target = round(wanted, 4)
        half = budget.hi_ps / max(row["ps_per_mm"] for row in judged["members"]
                                  if row["ps_per_mm"]) / 4
        targets = [(round(target + offset - half, 4), round(target + offset + half, 4))
                   for offset in offsets]
    operations, judged, rows = last
    open_rows = [row for row in judged["members"] if row["verdict"] != "pass"]
    skewed = [row["nets"] for row, spec in zip(rows, specs)
              if float(row["skew_mm"] or 0.0) > spec["limit"] + 1e-6]
    failure = None
    if open_rows or skewed:
        failure = "; ".join(
            [f"{row['path_id']} {row['verdict']} ({row['delta_ps']} ps)" for row in open_rows]
            + [f"pair {nets} skew past its limit" for nets in skewed])
    return {"operations": removal + operations, "group": judged, "pairs": rows,
            "passes": passes, "failure": failure,
            "pad_pairs": [[group[0], pad] for spec in specs for group in spec["groups"]
                          for pad in group[1:]]}
