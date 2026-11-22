"""Reference-plane checks over the board's real copper.

The reference under a signal is whatever filled copper sits on the adjacent copper layer at that
point, read from the zones' ``filled_polygons`` and the board's own stack order and dielectric
thicknesses.  Layer roles are never consulted, so a mixed-net plane layer, a pour split into
several nets and a 2-layer board are all judged by the copper that is actually there.  A sample
inside the signal's own via or through-hole pad antipad is not a reference gap.

Every check returns per-object findings ``{finding_id, check_id, outcome: fail|unknown, level,
net_name, signal_class, exceedance, bbox_mm, objects, message, measured}`` and a
``check_summary`` verdict; nothing here guesses a pass from a nearby same-net via.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterable

from ..core.geometry import (Arc, DisjointSet, Point, copper_path, point_in_polygon,
                             point_polygon_distance, polygon_points, polygon_twice_area,
                             position_xy, segments_intersect)
from ..core.net_names import is_ground_net_name, is_rail_net_name
from .pcb_layer_roles import occupied_copper_layers
from .pcb_review_policy import check_summary, class_level, thresholds

COVERAGE_CHECK = "pcb.reference_plane.adjacent_coverage"
TRANSITION_CHECK = "pcb.reference_plane.transition"
SPLIT_CHECK = "pcb.reference_plane.split_crossing"
VIA_SLOT_CHECK = "pcb.reference_plane.via_slot"
STACKUP_CHECK = "pcb.stackup.signal_over_power"
#: Per net and layer, at most this many gap findings; the rest are counted.
MAX_GAPS_PER_NET_LAYER = 20
_ANTIPAD_MARGIN_MM = 0.05


def _bbox(points: Iterable[Point], margin: float = 0.0) -> list[float]:
    xs, ys = zip(*points)
    return [round(min(xs) - margin, 4), round(min(ys) - margin, 4),
            round(max(xs) + margin, 4), round(max(ys) + margin, 4)]


def _in_box(box: list[float], point: Point) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


class ReferenceCopper:
    """Filled copper per layer and the stack adjacency of the board."""

    def __init__(self, graph: dict[str, Any], stackup: dict[str, Any]) -> None:
        self.copper = [str(layer) for layer in graph["board"].get("copper_layers") or []]
        self.fills: dict[str, list[tuple[str, list[Point], list[float]]]] = {}
        self.clearance: dict[str, float] = {}
        self.unfilled: set[str] = set()
        for zone in graph["objects"].get("zones", []):
            name = str(zone.get("net_name") or "")
            layers = [str(layer) for layer in zone.get("layers") or [zone.get("layer")]
                      if str(layer) in self.copper]
            if not name or not layers:
                continue
            for layer in layers:
                self.clearance[layer] = max(self.clearance.get(layer, 0.0),
                                            float(zone.get("clearance_mm") or 0.0))
            fills = zone.get("filled_polygons") or []
            if not fills:
                self.unfilled.update(layers)
            for fill in fills:
                points = polygon_points(fill.get("outline") or [])
                if fill.get("island") or len(points) < 3:
                    continue
                self.fills.setdefault(str(fill["layer"]), []).append((name, points, _bbox(points)))
        self.zone_nets = {name for fills in self.fills.values() for name, _, _ in fills}
        self.zone_nets |= {str(zone.get("net_name")) for zone in graph["objects"].get("zones", [])
                           if zone.get("net_name")}
        self.dielectric = self._dielectric(stackup)

    def _dielectric(self, stackup: dict[str, Any]) -> dict[tuple[str, str], float]:
        gaps: dict[tuple[str, str], float] = {}
        previous, running = None, 0.0
        for row in stackup.get("layers") or []:
            if row["kind"] == "copper":
                if previous is not None:
                    gaps[(previous, row["name"])] = gaps[(row["name"], previous)] = running
                previous, running = row["name"], 0.0
            elif row["kind"] in {"core", "prepreg"} and row.get("thickness_mm") is not None:
                running += float(row["thickness_mm"])
        return gaps

    def adjacent(self, layer: str) -> list[str]:
        """The copper layers next to ``layer`` in stack order, thinner dielectric first."""
        if layer not in self.copper:
            return []
        index = self.copper.index(layer)
        neighbours = [self.copper[i] for i in (index - 1, index + 1) if 0 <= i < len(self.copper)]
        return sorted(neighbours, key=lambda other: self.dielectric.get((layer, other), math.inf))

    def net_at(self, layer: str, point: Point) -> str | None:
        for name, points, box in self.fills.get(layer, []):
            if _in_box(box, point) and point_in_polygon(point, points, include_boundary=True):
                return name
        return None

    def reference(self, layer: str, point: Point) -> tuple[str, str] | None:
        """``(reference layer, net)`` of the nearest adjacent layer with copper at ``point``."""
        for other in self.adjacent(layer):
            name = self.net_at(other, point)
            if name:
                return other, name
        return None

    def touches(self, layer: str, net: str, point: Point, radius: float) -> bool:
        return any(name == net and point_polygon_distance(point, points) <= radius + 0.01
                   for name, points, box in self.fills.get(layer, [])
                   if box[0] - radius <= point[0] <= box[2] + radius
                   and box[1] - radius <= point[1] <= box[3] + radius)

    def area_by_net(self, layer: str) -> dict[str, float]:
        areas: Counter[str] = Counter()
        for name, points, _ in self.fills.get(layer, []):
            areas[name] += abs(polygon_twice_area(points)) / 2.0
        return dict(areas)


def is_signal_net(name: str, copper: ReferenceCopper) -> bool:
    return bool(name) and not is_ground_net_name(name) and not is_rail_net_name(name) \
        and name not in copper.zone_nets


def sample_path(item: dict[str, Any], step: float) -> tuple[list[Point], float]:
    """Evenly spaced points along a track or arc centreline (both ends included) and its length."""
    path = copper_path(item)
    if isinstance(path, Arc):
        length = path.radius * path.sweep
        count = max(1, math.ceil(length / step))
        return [(path.center[0] + path.radius * math.cos(path.start + path.sweep * i / count),
                 path.center[1] + path.radius * math.sin(path.start + path.sweep * i / count))
                for i in range(count + 1)], length
    (x0, y0), (x1, y1) = path
    length = math.hypot(x1 - x0, y1 - y0)
    count = max(1, math.ceil(length / step))
    return [(x0 + (x1 - x0) * i / count, y0 + (y1 - y0) * i / count)
            for i in range(count + 1)], length


def own_antipads(graph: dict[str, Any], copper: ReferenceCopper) -> dict[str, list[tuple[Point, float]]]:
    """Per net, the holes its own vias and through-hole pads punch into every plane."""
    clearance = max(copper.clearance.values(), default=0.0) + _ANTIPAD_MARGIN_MM
    holes: dict[str, list[tuple[Point, float]]] = {}
    for via in graph["objects"].get("vias", []):
        holes.setdefault(str(via.get("net_name") or ""), []).append(
            (position_xy(via), float(via.get("size_mm") or 0.0) / 2.0 + clearance))
    for pad in graph["objects"].get("pads", []):
        if pad.get("pad_type") == "thru_hole":
            size = pad.get("size") or {}
            radius = max(float(size.get("x_mm") or 0.0), float(size.get("y_mm") or 0.0)) / 2.0
            holes.setdefault(str(pad.get("net_name") or ""), []).append(
                (position_xy(pad), radius + clearance))
    return holes


def _signal_items(graph: dict[str, Any], copper: ReferenceCopper) -> list[dict[str, Any]]:
    return [item for kind in ("tracks", "arcs") for item in graph["objects"].get(kind, [])
            if is_signal_net(str(item.get("net_name") or ""), copper)]


def _intent(net_intent: dict[str, dict[str, Any]], net: str) -> tuple[str | None, bool]:
    intent = net_intent.get(net) or {}
    return intent.get("class"), bool(intent.get("evidence"))


def _finding(check_id: str, key: str, outcome: str, level: str, net: str | None,
             signal_class: str | None, exceedance: float, box: list[float],
             objects: list[str], message: str, **measured: Any) -> dict[str, Any]:
    return {"finding_id": f"{check_id}.{key}", "check_id": check_id, "outcome": outcome,
            "level": level, "net_name": net, "signal_class": signal_class,
            "exceedance": round(float(exceedance), 4), "bbox_mm": box, "objects": objects,
            "message": message, "measured": measured}


def _unfilled_reason(copper: ReferenceCopper, layers: Iterable[str]) -> str:
    missing = sorted(set(layers) & copper.unfilled)
    return (f"zones on {', '.join(missing)} carry no filled copper; refill the zones before "
            "judging the reference plane") if missing else ""


def reference_samples(copper: ReferenceCopper, item: dict[str, Any], step: float,
                      holes: list[tuple[Point, float]], only_net: str | None = None
                      ) -> tuple[list[tuple[Point, tuple[str, str] | None, bool]], float]:
    """``[(point, reference or None, excluded)]`` along ``item`` and its length.

    ``excluded`` marks a sample inside the signal's own antipad; ``only_net`` restricts the
    reference to one net (the postfill analysis' reference net)."""
    points, length = sample_path(item, step)
    rows = []
    for point in points:
        excluded = any(math.dist(point, centre) <= radius for centre, radius in holes)
        reference = copper.reference(str(item["layer"]), point)
        if only_net is not None and reference is not None and reference[1] != only_net:
            reference = next(((layer, only_net) for layer in copper.adjacent(str(item["layer"]))
                              if copper.net_at(layer, point) == only_net), None)
        rows.append((point, reference, excluded))
    return rows, length


def adjacent_coverage(graph: dict[str, Any], copper: ReferenceCopper,
                      net_intent: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Signal length over adjacent-layer filled copper, the reference nets, and the gaps."""
    limits = thresholds(COVERAGE_CHECK)
    step, min_gap = limits["sample_step_mm"], limits["min_gap_mm"]
    items = _signal_items(graph, copper)
    holes = own_antipads(graph, copper)
    used_layers = {str(item["layer"]) for item in items}
    reason = _unfilled_reason(copper, {adj for layer in used_layers for adj in copper.adjacent(layer)})
    nets: dict[str, dict[str, Any]] = {}
    findings: list[dict[str, Any]] = []
    gaps_per: Counter[tuple[str, str]] = Counter()
    for item in items:
        net, layer = str(item["net_name"]), str(item["layer"])
        rows, length = reference_samples(copper, item, step, holes.get(net, []))
        summary = nets.setdefault(net, {"net_name": net, "length_mm": 0.0, "uncovered_mm": 0.0,
                                        "by_reference": Counter()})
        summary["length_mm"] += length
        piece = length / max(1, len(rows) - 1)
        run: list[Point] = []
        for index, (point, reference, excluded) in enumerate(rows + [((0.0, 0.0), ("", ""), True)]):
            if index < len(rows) and index > 0:
                summary["by_reference"][reference[1] if reference else "none"] += piece
            if reference is None and not excluded:
                run.append(point)
                continue
            gap = piece * max(0, len(run) - 1) + (piece if run else 0.0)
            if run:
                summary["uncovered_mm"] += gap
            if run and gap >= min_gap:
                gaps_per[(net, layer)] += 1
                if gaps_per[(net, layer)] <= MAX_GAPS_PER_NET_LAYER:
                    signal_class, _ = _intent(net_intent, net)
                    findings.append(_finding(
                        COVERAGE_CHECK, f"{item['object_id']}.{len(findings)}", "fail", "should",
                        net, signal_class, gap / min_gap, _bbox(run, 0.5), [item["object_id"]],
                        f"{net} on {layer} runs {gap:.2f} mm with no filled copper on the "
                        f"adjacent layer ({', '.join(copper.adjacent(layer)) or 'none'}).",
                        gap_mm=round(gap, 3), layer=layer))
            run = []
    for summary in nets.values():
        summary["by_reference"] = {name: round(value, 3)
                                   for name, value in summary["by_reference"].items()}
        summary["length_mm"] = round(summary["length_mm"], 3)
        summary["uncovered_mm"] = round(summary["uncovered_mm"], 3)
    return {"check_id": COVERAGE_CHECK, **check_summary(findings, unknown_reason=reason),
            "findings": findings, "nets": sorted(nets.values(), key=lambda row: row["net_name"]),
            "truncated_gaps": sum(max(0, count - MAX_GAPS_PER_NET_LAYER)
                                  for count in gaps_per.values())}


def split_crossing(graph: dict[str, Any], copper: ReferenceCopper,
                   net_intent: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A signal whose local reference net changes under it on one layer (crossing a split)."""
    step = thresholds(SPLIT_CHECK)["sample_step_mm"]
    items = _signal_items(graph, copper)
    holes = own_antipads(graph, copper)
    reason = _unfilled_reason(copper, {adj for item in items
                                       for adj in copper.adjacent(str(item["layer"]))})
    findings = []
    for item in items:
        net = str(item["net_name"])
        rows, _ = reference_samples(copper, item, step, holes.get(net, []))
        covered = [(point, reference) for point, reference, excluded in rows
                   if reference is not None and not excluded]
        for (first, before), (second, after) in zip(covered, covered[1:]):
            if before[1] == after[1]:
                continue
            signal_class, evidence = _intent(net_intent, net)
            findings.append(_finding(
                SPLIT_CHECK, f"{item['object_id']}.{len(findings)}", "fail",
                class_level(signal_class, evidence), net, signal_class, 1.0,
                _bbox([first, second], 1.0), [item["object_id"]],
                f"{net} on {item['layer']} crosses from {before[1]} ({before[0]}) to "
                f"{after[1]} ({after[0]}) reference copper.",
                layer=str(item["layer"]), from_reference=list(before), to_reference=list(after)))
    return {"check_id": SPLIT_CHECK, **check_summary(findings, unknown_reason=reason),
            "findings": findings}


def _reference_around(copper: ReferenceCopper, layer: str, centre: Point,
                      radius: float) -> tuple[str, str] | None:
    """The reference most samples on a ring around a via see (the via's own antipad excluded)."""
    seen = Counter()
    for k in range(8):
        angle = k * math.tau / 8
        reference = copper.reference(layer, (centre[0] + radius * math.cos(angle),
                                             centre[1] + radius * math.sin(angle)))
        if reference is not None:
            seen[reference] += 1
    return seen.most_common(1)[0][0] if seen else None


def _via_signal_layers(graph: dict[str, Any], via: dict[str, Any]) -> list[str]:
    centre, radius = position_xy(via), float(via.get("size_mm") or 0.0) / 2.0 + 0.01
    layers = set()
    for kind in ("tracks", "arcs"):
        for item in graph["objects"].get(kind, []):
            if item.get("net_name") != via.get("net_name"):
                continue
            for end in ("start", "end"):
                if math.dist(position_xy({"position": item[end]}), centre) <= radius:
                    layers.add(str(item["layer"]))
    return sorted(layers)


def _coupling_capacitors(graph: dict[str, Any], nets: tuple[str, str], centre: Point,
                         radius: float) -> list[str]:
    by_ref: dict[str, list[dict[str, Any]]] = {}
    for pad in graph["objects"].get("pads", []):
        by_ref.setdefault(str(pad.get("reference") or ""), []).append(pad)
    found = []
    for reference, pads in by_ref.items():
        names = {str(pad.get("net_name") or "") for pad in pads}
        if len(pads) == 2 and names == set(nets) and any(
                math.dist(position_xy(pad), centre) <= radius for pad in pads):
            found.append(reference)
    return sorted(found)


@dataclass
class TransitionTarget:
    via: dict
    layers: tuple[str, str]
    centre: Point
    before: tuple[str, str] | None
    after: tuple[str, str] | None

    @property
    def key(self) -> str:
        return f"{self.via['object_id']}.{self.layers[0]}-{self.layers[1]}"

    @property
    def finding_id(self) -> str:
        return f"{TRANSITION_CHECK}.{self.key}"

    def unserved_reason(self, stitching_net: str) -> str | None:
        if self.before is None or self.after is None:
            return "no_reference_plane"
        if self.before[1] != self.after[1]:
            return "needs_coupling_capacitor"
        if self.before[1] != stitching_net:
            return "different_plane_net"
        return None


def transition_targets(graph: dict, copper: ReferenceCopper) -> Iterable[TransitionTarget]:
    vias = graph["objects"].get("vias", [])
    for via in vias:
        net = str(via.get("net_name") or "")
        if not is_signal_net(net, copper):
            continue
        layers = _via_signal_layers(graph, via)
        if len(layers) < 2:
            continue
        centre = position_xy(via)
        ring = float(via.get("size_mm") or 0.0) / 2.0 + max(copper.clearance.values(),
                                                           default=0.0) + 0.15
        for index, first in enumerate(layers):
            for second in layers[index + 1:]:
                before = _reference_around(copper, first, centre, ring)
                after = _reference_around(copper, second, centre, ring)
                if before is not None and before == after:
                    continue
                yield TransitionTarget(via, (first, second), centre, before, after)


def return_via_serves(target: TransitionTarget, copper: ReferenceCopper, via: dict) -> bool:
    net = via.get("net_name")
    if target.unserved_reason(net) is not None:
        return False
    position = position_xy(via)
    planes = {target.before[0], target.after[0]}
    return (math.dist(position, target.centre) <= thresholds(TRANSITION_CHECK)["return_radius_mm"]
            and planes <= occupied_copper_layers(via, copper.copper)
            and all(copper.touches(layer, net, position, via["size_mm"] / 2) for layer in planes))


def transition(graph: dict[str, Any], copper: ReferenceCopper,
               net_intent: dict[str, dict[str, Any]], branch_vias: set[str],
               coupling_evidence: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Whether the return current can follow a signal through each of its layer changes.

    A via only a declared branch's stub uses (``branch_vias``: a pull-up, pull-down or test point
    on its way to the driver-to-receiver copper) carries little signal current: it is at most
    ``should``.  Every other via keeps its net's level.

    Same reference plane on both sides: pass.  Two planes of the same net: pass only when a via
    of that net within ``return_radius_mm`` spans both planes and touches the fill on both.  Two
    different reference nets: a two-pad capacitor between them within the radius is a coupling
    path, which passes only with evidence (``coupling_evidence``) and is undecided otherwise; no
    coupling path fails.  A side with no reference copper around the via is undecided.
    """
    radius = thresholds(TRANSITION_CHECK)["return_radius_mm"]
    findings = []
    vias = graph["objects"].get("vias", [])
    for target in transition_targets(graph, copper):
        via, centre, key = target.via, target.centre, target.key
        first, second = target.layers
        before, after = target.before, target.after
        net = via["net_name"]
        box = _bbox([centre], radius)
        signal_class, evidence = _intent(net_intent, net)
        level = "should" if via["object_id"] in branch_vias else class_level(signal_class, evidence)
        if before is None or after is None:
            side = first if before is None else second
            findings.append(_finding(
                TRANSITION_CHECK, key, "unknown", level, net, signal_class, 1.0, box,
                [via["object_id"]], f"{net} changes {first}->{second} at a via with no "
                f"reference copper around it on the layer next to {side}.",
                case="reference_missing", before=before, after=after))
            continue
        if before[1] == after[1]:
            if any(return_via_serves(target, copper, other) for other in vias):
                continue
            findings.append(_finding(
                TRANSITION_CHECK, key, "fail", level, net, signal_class, 1.0, box,
                [via["object_id"]], f"{net} moves from {before[1]} on {before[0]} to "
                f"{after[1]} on {after[0]}; no {before[1]} via within {radius} mm joins "
                "both planes.", case="same_net_planes_unjoined", before=before,
                after=after))
            continue
        capacitors = _coupling_capacitors(graph, (before[1], after[1]), centre, radius)
        if capacitors and set(capacitors) & coupling_evidence:
            continue
        outcome = "unknown" if capacitors else "fail"
        findings.append(_finding(
            TRANSITION_CHECK, key, outcome, level, net, signal_class, 1.0, box,
            [via["object_id"]], f"{net} changes reference from {before[1]} to "
            f"{after[1]} at {first}->{second}; " + (
                f"capacitor(s) {', '.join(capacitors)} couple the two nets nearby but "
                "nothing shows they carry the return at the signal's frequency."
                if capacitors else "no coupling path between the two reference nets "
                f"within {radius} mm."),
            case="reference_net_change", before=before, after=after,
            coupling_capacitors=capacitors))
    return {"check_id": TRANSITION_CHECK, **check_summary(findings), "findings": findings}


@dataclass
class _PlaneViaGroup:
    ids: list[str]
    plane: tuple[str, str]
    web_mm: float
    slot_mm: float
    crossing: set[str]
    box: list[float]
    exceedance: float


def via_slot(graph: dict[str, Any], copper: ReferenceCopper) -> dict[str, Any]:
    """Narrow copper webs between foreign-net antipads in a plane, the slots they chain into,
    and the signals on adjacent layers that cross a slot."""
    limits = thresholds(VIA_SLOT_CHECK)
    min_web, min_slot = limits["min_web_mm"], limits["min_slot_mm"]
    vias = graph["objects"].get("vias", [])
    connected = DisjointSet(via["object_id"] for via in vias)
    layer_groups = []
    signal_items = _signal_items(graph, copper)
    for layer, fills in sorted(copper.fills.items()):
        clearance = copper.clearance.get(layer, 0.0)
        for plane_net in sorted({name for name, _, _ in fills}):
            holes = []
            for via in graph["objects"].get("vias", []):
                if via.get("net_name") == plane_net or layer not in occupied_copper_layers(
                        via, copper.copper):
                    continue
                radius = float(via.get("size_mm") or 0.0) / 2.0 + clearance
                if copper.touches(layer, plane_net, position_xy(via), radius + 0.1):
                    holes.append((via, position_xy(via), radius))
            joined: DisjointSet[str] = DisjointSet(via["object_id"] for via, _, _ in holes)
            webs = {}
            for index, (via, centre, radius) in enumerate(holes):
                for other, other_centre, other_radius in holes[index + 1:]:
                    web = math.dist(centre, other_centre) - radius - other_radius
                    if web >= min_web:
                        continue
                    joined.union(via["object_id"], other["object_id"])
                    connected.union(via["object_id"], other["object_id"])
                    for oid in (via["object_id"], other["object_id"]):
                        webs[oid] = min(webs.get(oid, web), web)
            groups: dict[str, list[tuple[dict[str, Any], Point, float]]] = {}
            for hole in holes:
                groups.setdefault(joined.find(hole[0]["object_id"]), []).append(hole)
            for members in groups.values():
                if len(members) < 2:
                    continue
                length = max(math.dist(a[1], b[1]) + a[2] + b[2]
                             for a in members for b in members)
                crossing = {str(item["net_name"]) for item in signal_items
                            if length >= min_slot and str(item["layer"]) in copper.adjacent(layer)
                            and any(segments_intersect(*_ends(item), a[1], b[1])
                                    for a in members for b in members if a is not b)}
                ids = [hole[0]["object_id"] for hole in members]
                web = min(webs[oid] for oid in ids)
                severity = (min_web - max(web, 0.0)) / min_web
                slot = length if length >= min_slot else 0
                box = _bbox([hole[1] for hole in members], max(hole[2] for hole in members))
                layer_groups.append(_PlaneViaGroup(ids, (layer, plane_net), web, slot, crossing, box,
                                     max(severity, slot / min_slot * (2 if crossing else 1))))
    groups_by_root = {}
    for group in layer_groups:
        groups_by_root.setdefault(connected.find(group.ids[0]), []).append(group)
    findings = []
    for rows in groups_by_root.values():
        ids = sorted({oid for row in rows for oid in row.ids})
        planes = sorted({row.plane for row in rows})
        web = min(row.web_mm for row in rows)
        slot = max(row.slot_mm for row in rows)
        box = [fn(row.box[i] for row in rows) for i, fn in enumerate((min, min, max, max))]
        findings.append(_finding(
            VIA_SLOT_CHECK, ids[0], "fail", "should",
            planes[0][1] if len({net for _, net in planes}) == 1 else None, None,
            max(row.exceedance for row in rows), box, ids,
            f"{len(ids)} via antipads narrow the plane web to {web:.2f} mm"
            + (f" and form a {slot:.2f} mm slot." if slot else "."),
            affected_planes=[{"layer": layer, "plane_net": net} for layer, net in planes],
            via_ids=ids, web_mm=round(web, 4), slot=bool(slot),
            **({"slot_mm": round(slot, 3)} if slot else {}),
            crossing_nets=sorted({net for row in rows for net in row.crossing})))
    findings.sort(key=lambda item: item["finding_id"])
    return {"check_id": VIA_SLOT_CHECK, **check_summary(findings), "findings": findings}


def _ends(item: dict[str, Any]) -> tuple[Point, Point]:
    return position_xy({"position": item["start"]}), position_xy({"position": item["end"]})


def signal_over_power(graph: dict[str, Any], copper: ReferenceCopper) -> dict[str, Any]:
    """One finding per outer signal layer whose adjacent plane is mostly a power net's copper."""
    if len(copper.copper) < 2:
        return {"check_id": STACKUP_CHECK, **check_summary(
            [], not_applicable_reason="a single copper layer has no adjacent plane"), "findings": []}
    used = {str(item["layer"]) for item in _signal_items(graph, copper)}
    findings, layers = [], []
    for outer in (copper.copper[0], copper.copper[-1]):
        adjacent = copper.adjacent(outer)[0]
        areas = copper.area_by_net(adjacent)
        dominant = max(areas, key=areas.__getitem__) if areas else None
        layers.append({"layer": outer, "adjacent": adjacent,
                       "area_by_net_mm2": {name: round(value, 2) for name, value in areas.items()},
                       "dominant_net": dominant})
        if outer in used and dominant and not is_ground_net_name(dominant) \
                and is_rail_net_name(dominant):
            findings.append(_finding(
                STACKUP_CHECK, outer, "fail", "should", dominant, None, 1.0,
                None, [],
                f"Signals on {outer} reference {adjacent}, which is mostly {dominant} copper; "
                "a ground plane next to the outer signal layer gives every signal a ground return.",
                layer=outer, adjacent=adjacent))
    return {"check_id": STACKUP_CHECK, **check_summary(findings), "findings": findings,
            "layers": layers}


#: What a clock or high-speed net's copper off its ground reference pays per unit length, and
#: what a via that changes its reference net costs (mm of track), in the router's cost model.
REFERENCE_TRACK_FACTOR = 1.0
REFERENCE_VIA_CHANGE_MM = 8.0
#: The via ring the router samples, past the zone clearance (the transition check's own margin).
_ROUTER_VIA_RADIUS_MM = 0.3


def routing_reference_term(graph: dict[str, Any], stackup: dict[str, Any],
                           nets: list[int]) -> dict[str, Any] | None:
    """The router's ``cost.references`` (``routing_reference_planes.v1``) for ``nets``.

    Per copper layer, the fills of its adjacent layers in :meth:`ReferenceCopper.adjacent`
    order: the first region holding a point is that point's reference, exactly
    :meth:`ReferenceCopper.reference`.  Each net prefers the ground net with the most filled
    copper.  A layer next to an unfilled zone is left out (its reference is unknown, so the
    router prices nothing there).  ``None`` when there is nothing to price: no such net or no
    ground fill.
    """
    copper = ReferenceCopper(graph, stackup)
    codes = {str(row["name"]): int(row["code"]) for row in graph["objects"].get("nets", [])}
    areas: Counter[str] = Counter()
    for layer in copper.copper:
        for name, area in copper.area_by_net(layer).items():
            if is_ground_net_name(name):
                areas[name] += area
    if not nets or not areas:
        return None
    ground = codes.get(areas.most_common(1)[0][0])
    if ground is None:
        return None
    layers: dict[str, list[dict[str, Any]]] = {}
    for layer in copper.copper:
        if set(copper.adjacent(layer)) & copper.unfilled:
            continue
        regions = [{"net": codes[name], "polygon_mm": [list(point) for point in points]}
                   for other in copper.adjacent(layer)
                   for name, points, _ in copper.fills.get(other, []) if name in codes]
        if regions:
            layers[layer] = regions
    return {"schema_version": "routing_reference_planes.v1", "coordinate_system": "board_mm",
            "layers": layers, "nets": {str(code): ground for code in sorted(set(nets))},
            "track_factor": REFERENCE_TRACK_FACTOR, "via_change_mm": REFERENCE_VIA_CHANGE_MM,
            "via_ring_mm": _ROUTER_VIA_RADIUS_MM + max(copper.clearance.values(), default=0.0)
            + 0.15}
