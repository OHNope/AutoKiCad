"""Forced crossings for declared lanes that escape between the same two footprints."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from ..core.geometry import Point, place_point, position_xy
from ..core.net_names import is_ground_net_name
from .pcb_layer_roles import PLANE_ROLES, board_layer_roles
from .pcb_pad_aliases import build_pcb_pad_alias_registry
from .pcb_placement_geometry import _rotation_candidates
from .pcb_reference_plane import TRANSITION_CHECK, ReferenceCopper
from .pcb_review_policy import thresholds
from .pcb_signal_paths import match_groups
from .pcb_timing_budget import LayerDelays
from .pcb_zones import pour_zones


@dataclass
class Lane:
    points: dict[str, Point]
    paths: list[tuple[dict, str]] = field(default_factory=list)


def _centre(points) -> Point:
    xs, ys = zip(*points)
    return sum(xs) / len(xs), sum(ys) / len(ys)


def _groups(graph, pairs, paths):
    pads = {p["object_id"]: p for p in graph["objects"]["pads"]}
    groups = defaultdict(dict)
    pair_terminals = {}
    pair_names = Counter(pair["pair_id"] for pair in pairs)
    for pair in pairs:
        ports = pair["end_ports"]
        if len(ports) != 2 or ports[0]["reference"] == ports[1]["reference"]:
            continue
        ends = tuple(sorted(p["reference"] for p in ports))
        points = {}
        for port in ports:
            ids = (port["positive_pad"], port["negative_pad"])
            points[port["reference"]] = _centre(position_xy(pads[i]) for i in ids)
        lane = Lane(points)
        name = pair["pair_id"] if pair_names[pair["pair_id"]] == 1 else "/".join(pair["nets"])
        groups[ends][name] = lane
        for polarity in ("positive_pad", "negative_pad"):
            pair_terminals[frozenset(port[polarity] for port in ports)] = lane
    matched = [p for p in paths if p.get("match_group")]
    aliases = build_pcb_pad_alias_registry(graph)["by_pad_alias"] if matched else {}
    for path in matched:
        for receiver in path["receivers"]:
            terminals = [aliases.get(alias, []) for alias in (path.get("driver") or path["host"], receiver)]
            if any(len(candidates) != 1 for candidates in terminals):
                continue
            ids = [candidates[0] for candidates in terminals]
            lane = pair_terminals.get(frozenset(ids))
            if lane is None:
                points = {pads[i]["reference"]: position_xy(pads[i]) for i in ids}
                if len(points) != 2:
                    continue
                name = path["path_id"]
                if len(path["receivers"]) > 1:
                    name = f"{name}@{receiver}"
                lane = Lane(points)
                group = groups[tuple(sorted(points))]
                if name in group:
                    name = f"path:{name}"
                group[name] = lane
            lane.paths.append((path, receiver))
    return groups


def _order(a: dict, b: dict):
    ax, ay = _centre(a.values())
    bx, by = _centre(b.values())
    # KiCad's Y grows down. This normal points left looking from A to B.
    normal = (by - ay, ax - bx)
    projections = [{k: round(x * normal[0] + y * normal[1], 9) for k, (x, y) in end.items()}
                   for end in (a, b)]
    # Ties force no crossing: break them in the other end's order.
    first, second = projections
    order_a = sorted(a, key=lambda k: (first[k], second[k], k))
    order_b = sorted(b, key=lambda k: (second[k], first[k], k))
    rank = {lane: i for i, lane in enumerate(order_b)}
    inversions = sum(rank[p] > rank[q] for i, p in enumerate(order_a) for q in order_a[i + 1:])
    return order_a, order_b, inversions


def _hopping(a, b, lanes):
    """Weighted LIS: keep most lanes, then most matched lanes, then most total span."""
    best = {}
    rank = {lane: i for i, lane in enumerate(b)}
    for name in a:
        score, kept = max((entry for prev, entry in best.items() if rank[prev] < rank[name]),
                          default=((0, 0, 0.0), ()))
        lane = lanes[name]
        best[name] = ((score[0] + 1, score[1] + bool(lane.paths),
                       score[2] + math.dist(*lane.points.values())), (*kept, name))
    kept = set(max(best.values())[1])
    return [name for name in a if name not in kept]


def _timing(lanes, counts, paths, delays, equal):
    """Use the review's signed reference-path comparison with zero copper mismatch."""
    # Review measures each matched path to its first receiver.
    via_counts = {path["path_id"]: counts[name] for name, lane in lanes.items()
                  for path, receiver in lane.paths if receiver == path["receivers"][0]}
    group_ids = {path["match_group"]["group_id"] for lane in lanes.values() for path, _ in lane.paths}
    members = [p for p in paths if (p.get("match_group") or {}).get("group_id") in group_ids]
    spans = (delays.copper[0], delays.copper[-1])
    lengths = {}
    for path in members:
        count = 2 if equal else via_counts.get(path["path_id"], 0)
        lengths[path["path_id"]] = {"runs": [], "length_mm": 0, "via_count": count,
                                    "via_spans": [spans] * count}
    result = {}
    for group in match_groups(members, lengths, frozenset(), delays):
        budget = group["budget"]
        rows = [{key: member[key] for key in ("path_id", "verdict", "delta_ps", "uncertainty_ps")}
                for member in group["members"]]
        for row in rows:
            if row["verdict"] == "unknown":
                row["verdict"] = "undetermined"
        verdicts = {r["verdict"] for r in rows}
        result[group["group_id"]] = {
            "verdict": next(v for v in ("fail", "undetermined", "pass") if v in verdicts),
            "reference_path": group["reference_path"], "budget_ps": [budget.lo_ps, budget.hi_ps],
            "members": rows}
    return result


def _consequences(graph, stackup, lanes, hopping, paths):
    counts = {name: 2 if name in hopping else 0 for name in lanes}
    roles = board_layer_roles(graph)
    delays = LayerDelays(stackup, roles)
    copper = ReferenceCopper(graph, stackup)
    signal_layers = [delays.copper[0], delays.copper[-1]]
    zone_nets = defaultdict(set)
    for zone in pour_zones(graph):
        if zone.get("net_name"):
            for layer in zone.get("layers") or [zone.get("layer")]:
                zone_nets[layer].add(zone["net_name"])
    refs = [next((other for other in copper.adjacent(layer)
                  if roles[other] in PLANE_ROLES or zone_nets[other]), None)
            for layer in signal_layers]
    transitions = None if None in refs else int(refs[0] != refs[1]) * sum(counts.values())
    ground_vias = None
    return_path = "undetermined"
    if transitions == 0:
        ground_vias, return_path = 0, "same_plane"
    elif transitions:
        nets = [zone_nets[ref] for ref in refs]
        distinct_nets = all(nets) and nets[0] != nets[1]
        ground_planes = all(is_ground_net_name(next(iter(names))) if names else roles[ref] == "ground_plane"
                            for names, ref in zip(nets, refs))
        power_to_ground = {roles[ref] for ref in refs} == {"ground_plane", "power_plane"}
        if any(len(names) > 1 for names in nets):
            return_path = "depends_on_local_fill"
        elif ground_planes and not distinct_nets:
            ground_vias, return_path = transitions, "ground_stitch"
        elif distinct_nets or power_to_ground:
            ground_vias, return_path = 0, "coupling_path_required"
        elif all(nets) and nets[0] == nets[1]:
            ground_vias, return_path = 0, "reference_net_stitch"
    return {"via_counts": counts,
            "match_groups": {"hop_only": _timing(lanes, counts, paths, delays, False),
                             "equal_vias": _timing(lanes, counts, paths, delays, True)},
            "transition": {"signal_layers": signal_layers, "reference_layers": refs,
                           "reference_changes": transitions, "gnd_vias_needed": ground_vias,
                           "return_path": return_path,
                           "return_radius_mm": thresholds(TRANSITION_CHECK)["return_radius_mm"]}}


def lane_order_findings(graph: dict, pairs: list[dict], paths: list[dict], stackup: dict) -> list[dict]:
    footprints = {fp["reference"]: fp for fp in graph["objects"]["footprints"]}
    findings = []
    for ends, lanes in sorted(_groups(graph, pairs, paths).items()):
        if len(lanes) < 2:
            continue
        points = [{name: lane.points[end] for name, lane in lanes.items()} for end in ends]
        a, b, inversions = _order(*points)
        if not inversions:
            continue
        hopping = _hopping(a, b, lanes)
        alternatives = []
        for i, end in enumerate(ends):
            fp = footprints[end]
            if fp["layer"] != "F.Cu":
                continue
            origin = position_xy(fp)
            allowed = _rotation_candidates(fp, fp)
            for angle in (90, 180, 270):
                trial = points.copy()
                trial[i] = {k: place_point(x - origin[0], y - origin[1], origin, angle)
                            for k, (x, y) in points[i].items()}
                _, _, cost = _order(*trial)
                if cost < inversions:
                    rotation = (fp["rotation_deg"] + angle) % 360
                    alternatives.append({"footprint": end, "rotation_deg": rotation,
                                         "inversions": cost, "fixed": rotation not in allowed})
        findings.append({"kind": "lane_order_crossing", "blocking": False,
                         "group_id": "/".join(ends), "footprints": list(ends), "lanes": sorted(lanes),
                         "order_a": a, "order_b": b, "inversions": inversions,
                         "suggested_hopping_lanes": hopping,
                         "pose_alternatives": sorted(alternatives, key=lambda p: (p["inversions"], p["fixed"])),
                         "consequences": _consequences(graph, stackup, lanes, hopping, paths),
                         "basis": "Project both ends onto the same left normal from centroid A to B. "
                                  "Tied projections allow either order. For direct escapes between ends, "
                                  "inversions count minimum crossings and n minus LIS counts hopping lanes. "
                                  "Among minimum sets prefer unmatched lanes, then shorter total span. "
                                  "Far-side escapes are excluded. Hops use through vias between outer layers "
                                  "with tunable copper delay.",
                         "message": f"{ends[0]} to {ends[1]} forces {inversions} single-layer crossing(s)."})
    return findings
