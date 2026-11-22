"""Signal-path (xSignal) checks: a signal measured through its declared series elements.

The declarations come from ``pcb_guidance.signal_paths`` (pcb_guidance v3), written by the AI at
schematic time and frozen at Stage 5; nothing here infers a series element, a driver or a class.
Each path is walked over the board's copper: driver (or host) pad -> each series element's
driver-side pad, across the part, -> the next net ... -> every receiver.  Copper length is the
shortest track/arc path through the net's own copper (vias counted); a net whose copper does not
join the two pads makes the measurement undecided, never a pass.  A match group compares time, not
copper (``pcb_timing_budget``), so a measurement keeps its runs per layer and its via spans.

A declaration's evidence counts only when one of its ``evidence_refs`` resolves to a source of
the bound handoff (``source_ids``): an unresolved string never raises a check to ``must``.

Findings use the same shape as ``pcb_reference_plane``.  :func:`match_groups` is the one
measurement of a match group: the review's check and the length-tuning planner both read it.
"""

from __future__ import annotations

import heapq
import math
from typing import Any, NamedTuple

from ..core.geometry import (Arc, Point, closest_point_on_segment, copper_path, pad_contains_point,
                             position_xy, xy)
from .pcb_layer_roles import occupied_copper_layers
from .pcb_pad_aliases import PadAliasError, resolve_pad_ref
from .pcb_review_policy import SIGNAL_CLASS_WEIGHT, check_summary, class_level, thresholds
from .pcb_timing_budget import (LayerDelays, SkewBudget, judge, path_delay, skew_budget,
                                skew_uncertainty)
from ..sch.source_evidence import source_id_of_ref

SERIES_CHECK = "pcb.signal_path.series_termination"
XSIGNAL_CHECK = "pcb.signal_path.xsignal_length"
MATCH_CHECK = "pcb.signal_path.match_group"
BRANCH_CHECK = "pcb.signal_path.branch_stub"
SIGNAL_PATH_CHECKS = (SERIES_CHECK, XSIGNAL_CHECK, MATCH_CHECK, BRANCH_CHECK)
#: Measurement fields that are routing detail, not a finding's metrics.
_ROUTE_ONLY = {"objects", "runs", "via_spans"}

Node = tuple[str, float, float] | str


class CopperRoute(NamedTuple):
    length: float
    vias: int
    nodes: list[Node]
    objects: list[str]
    #: ``(layer, width or None for a pad's own stub, length)`` per stretch of the route.
    runs: list[tuple[str | None, float | None, float]]
    via_spans: list[tuple[str, str]]


def _key(layer: str, point: Point) -> Node:
    return (layer, round(point[0], 3), round(point[1], 3))


class NetCopper:
    """One net's copper as a weighted graph: track/arc ends per layer, vias across their span,
    and one node per pad joined to the ends that land on its copper.  Copper joins where it
    overlaps, as KiCad connects it: an end within half its width of a via, pad or another
    track's body."""

    def __init__(self, graph: dict[str, Any], net: str) -> None:
        objects, copper = graph["objects"], [str(layer) for layer in graph["board"]["copper_layers"]]
        self.edges: dict[Node, list[tuple[Node, float, str]]] = {}
        self.via_nodes: set[Node] = set()
        self.widths: dict[str, float] = {}
        ends: list[tuple[Node, Point, str, float]] = []
        segments: list[tuple[dict[str, Any], Node, Node]] = []
        for kind in ("tracks", "arcs"):
            for item in objects.get(kind, []):
                if item.get("net_name") != net:
                    continue
                path = copper_path(item)
                length = (path.radius * path.sweep if isinstance(path, Arc)
                          else math.dist(*path))
                start, end = xy(item["start"]), xy(item["end"])
                a, b = _key(item["layer"], start), _key(item["layer"], end)
                self._link(a, b, length, item["object_id"])
                self.widths[item["object_id"]] = float(item.get("width_mm") or 0.0)
                half = float(item.get("width_mm") or 0.0) / 2.0
                ends += [(a, start, item["layer"], half), (b, end, item["layer"], half)]
                if kind == "tracks":
                    segments.append((item, a, b))
        for key, point, layer, half in ends:
            for item, a, b in segments:
                if item["layer"] != layer or key in (a, b):
                    continue
                start, end = xy(item["start"]), xy(item["end"])
                foot = closest_point_on_segment(point, start, end)
                gap = math.dist(point, foot)
                if gap <= half + float(item.get("width_mm") or 0.0) / 2.0:
                    tap = _key(layer, foot)
                    self._link(key, tap, gap, item["object_id"])
                    self._link(tap, a, math.dist(foot, start), item["object_id"])
                    self._link(tap, b, math.dist(foot, end), item["object_id"])
        for via in objects.get("vias", []):
            if via.get("net_name") != net:
                continue
            centre, radius = position_xy(via), float(via.get("size_mm") or 0.0) / 2.0
            node = f"via:{via['object_id']}"
            for key, point, layer, half in ends:
                if (layer in occupied_copper_layers(via, copper)
                        and math.dist(point, centre) <= radius + half):
                    self._link(node, key, 0.0, via["object_id"])
            self.edges.setdefault(node, [])
            self.via_nodes.add(node)
        self.pads = {pad["object_id"]: pad for pad in objects.get("pads", [])
                     if pad.get("net_name") == net}
        for pad_id, pad in self.pads.items():
            layers = occupied_copper_layers(pad, copper)
            for key, point, layer, half in ends:
                if layer in layers and pad_contains_point(pad, point, half + 0.01):
                    self._link(pad_id, key, math.dist(point, position_xy(pad)), pad_id)

    def _link(self, a: Node, b: Node, length: float, object_id: str) -> None:
        self.edges.setdefault(a, []).append((b, length, object_id))
        self.edges.setdefault(b, []).append((a, length, object_id))

    def shortest(self, source: str, targets: set[Node]) -> CopperRoute | None:
        """The shortest copper path to the nearest target."""
        best: dict[Node, float] = {source: 0.0}
        previous: dict[Node, tuple[Node, str, float]] = {}
        queue: list[tuple[float, int, Node]] = [(0.0, 0, source)]
        counter = 0
        while queue:
            length, _, node = heapq.heappop(queue)
            if length > best.get(node, math.inf):
                continue
            if node in targets and node != source:
                nodes, objects, runs = [node], [], []
                while node in previous:
                    after = node
                    node, object_id, weight = previous[node]
                    nodes.append(node)
                    objects.append(object_id)
                    if weight > 0.0:
                        on = node if isinstance(node, tuple) else after
                        runs.append((on[0] if isinstance(on, tuple) else None,
                                     self.widths.get(object_id), weight))
                nodes.reverse()
                spans = [(before[0], after[0]) for before, item, after in zip(nodes, nodes[1:], nodes[2:])
                         if item in self.via_nodes and isinstance(before, tuple)
                         and isinstance(after, tuple) and before[0] != after[0]]
                # A via the route only passes through (a branch's T on the same layer) is no layer
                # change, so it is not one of the route's vias.
                return CopperRoute(length, len(spans), nodes, sorted(set(objects)), runs, spans)
            for other, weight, object_id in self.edges.get(node, []):
                if length + weight < best.get(other, math.inf):
                    best[other] = length + weight
                    previous[other] = (node, object_id, weight)
                    counter += 1
                    heapq.heappush(queue, (length + weight, counter, other))
        return None


def _pad(graph: dict[str, Any], alias: str, pads: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return pads[resolve_pad_ref(graph, alias)]


def _other_pad(pads_by_ref: dict[str, list[dict[str, Any]]], reference: str,
               pad: dict[str, Any]) -> dict[str, Any]:
    others = [item for item in pads_by_ref.get(reference, []) if item["object_id"] != pad["object_id"]
              and item.get("net_name")]
    if len(others) != 1:
        raise PadAliasError("ambiguous_pad", f"series element {reference} is not a two-pad part")
    return others[0]


class SignalBoard:
    def __init__(self, graph: dict[str, Any]) -> None:
        self.graph = graph
        self.pads = {pad["object_id"]: pad for pad in graph["objects"].get("pads", [])}
        self.by_ref: dict[str, list[dict[str, Any]]] = {}
        for pad in self.pads.values():
            self.by_ref.setdefault(str(pad.get("reference") or ""), []).append(pad)
        self._nets: dict[str, NetCopper] = {}

    def net(self, name: str) -> NetCopper:
        if name not in self._nets:
            self._nets[name] = NetCopper(self.graph, name)
        return self._nets[name]

    def route(self, start: dict[str, Any], end: dict[str, Any]) -> CopperRoute | None:
        if start.get("net_name") != end.get("net_name"):
            return None
        return self.net(str(start["net_name"])).shortest(start["object_id"], {end["object_id"]})


def _anchor(path: dict[str, Any]) -> str:
    return str(path.get("driver") or path.get("host") or "")


def walk(board: SignalBoard, path: dict[str, Any]) -> dict[str, Any]:
    """Resolve ``path`` on the board: the hop chain from the anchor to each receiver.

    ``{anchor, hops: [{series_ref, entry, exit}], receivers: [{alias, pad, legs}], nets}``;
    ``legs`` is the list of same-net (start pad, end pad) copper legs.  Raises PadAliasError
    when an alias or series element does not resolve.
    """
    anchor = _pad(board.graph, _anchor(path), board.pads)
    elements = list(path.get("series_elements") or [])
    hops, net, cursor, nets = [], anchor.get("net_name"), anchor, [anchor.get("net_name")]
    while elements:
        element = next((item for item in elements
                        if _pad(board.graph, f"{item['ref']}.{item['driver_side_pin']}",
                                board.pads).get("net_name") == net), None)
        if element is None:
            raise PadAliasError("no_such_pad", f"no remaining series element of {path['path_id']} "
                                               f"sits on net {net}")
        elements.remove(element)
        entry = _pad(board.graph, f"{element['ref']}.{element['driver_side_pin']}", board.pads)
        exit_pad = _other_pad(board.by_ref, element["ref"], entry)
        hops.append({"element": element, "from": cursor, "entry": entry, "exit": exit_pad})
        cursor, net = exit_pad, exit_pad.get("net_name")
        nets.append(net)
    receivers = []
    for alias in path.get("receivers") or []:
        pad = _pad(board.graph, alias, board.pads)
        if pad.get("net_name") != net:
            raise PadAliasError("no_such_pad", f"receiver {alias} of {path['path_id']} is not on "
                                               f"the chain's last net {net}")
        receivers.append({"alias": alias, "pad": pad})
    return {"anchor": anchor, "hops": hops, "receivers": receivers, "nets": nets, "end": cursor}


def _measure(board: SignalBoard, walked: dict[str, Any], receiver: dict[str, Any]) -> dict[str, Any]:
    legs = [(hop["from"], hop["entry"]) for hop in walked["hops"]] + [(walked["end"], receiver["pad"])]
    length, vias, objects, missing, runs, spans = 0.0, 0, [], [], [], []
    for start, end in legs:
        routed = board.route(start, end)
        if routed is None:
            missing.append(f"{start.get('reference')}.{start.get('number')}->"
                           f"{end.get('reference')}.{end.get('number')}")
            continue
        length += routed.length
        vias += routed.vias
        objects += routed.objects
        runs += routed.runs
        spans += routed.via_spans
    for hop in walked["hops"]:
        across = math.dist(position_xy(hop["entry"]), position_xy(hop["exit"]))
        length += across
        runs.append((None, None, across))
    straight = math.dist(position_xy(walked["anchor"]), position_xy(receiver["pad"]))
    return {"length_mm": round(length, 3), "via_count": vias, "straight_mm": round(straight, 3),
            "detour_ratio": round(length / straight, 3) if straight > 1e-6 else None,
            "missing_legs": missing, "objects": sorted(set(objects)), "runs": runs, "via_spans": spans}


def handoff_source_ids(documents: dict[str, dict[str, Any]] | None) -> frozenset[str]:
    """The source ids a bound handoff's ``source_refs`` declares."""
    items = ((documents or {}).get("source_refs") or {}).get("items") or []
    return frozenset(str(item["source_id"]) for item in items if item.get("source_id"))


def resolved_evidence(refs: Any, source_ids: frozenset[str]) -> bool:
    """Whether any of ``refs`` cites a source in ``source_ids``."""
    return any(isinstance(ref, str) and source_id_of_ref(ref) in source_ids for ref in refs or [])


def net_intent(graph: dict[str, Any], signal_paths: list[dict[str, Any]],
               source_ids: frozenset[str]) -> dict[str, dict[str, Any]]:
    """``{net name: {class, evidence, path_id}}`` of every net a declared path runs through; a
    net on several paths takes the highest-weighted class."""
    board, intent = SignalBoard(graph), {}
    for path in signal_paths:
        try:
            nets = walk(board, path)["nets"]
        except PadAliasError:
            continue
        record = {"class": path.get("class"),
                  "evidence": resolved_evidence(path.get("evidence_refs"), source_ids),
                  "path_id": path.get("path_id")}
        for net in nets:
            current = intent.get(net)
            if current is None or SIGNAL_CLASS_WEIGHT.get(record["class"], 1.0) > \
                    SIGNAL_CLASS_WEIGHT.get(current["class"], 1.0):
                intent[str(net)] = record
    return intent


def _box(points: list[Point], margin: float = 2.0) -> list[float]:
    xs, ys = zip(*points)
    return [round(min(xs) - margin, 4), round(min(ys) - margin, 4),
            round(max(xs) + margin, 4), round(max(ys) + margin, 4)]


def _finding(check_id: str, key: str, outcome: str, level: str, path: dict[str, Any],
             exceedance: float, points: list[Point], objects: list[str], pads: list[str],
             message: str, **measured: Any) -> dict[str, Any]:
    return {"finding_id": f"{check_id}.{path.get('path_id')}.{key}", "check_id": check_id,
            "outcome": outcome, "level": level, "net_name": None, "path_id": path.get("path_id"),
            "signal_class": path.get("class"), "exceedance": round(float(exceedance), 4),
            "bbox_mm": _box(points), "objects": objects, "pads": pads, "message": message,
            "measured": measured}


def _alias(pad: dict[str, Any]) -> str:
    return f"{pad.get('reference')}.{pad.get('number')}"


def _outside(budget_lo: float, budget_hi: float, delta: float, uncertainty: float) -> float:
    """How far past the budget a failing member lies, in budget widths."""
    width = max(budget_hi - budget_lo, 1.0)
    return max(budget_lo - (delta + uncertainty), (delta - uncertainty) - budget_hi, 0.0) / width


def evaluate_signal_paths(graph: dict[str, Any], guidance: dict[str, Any] | None,
                          source_ids: frozenset[str], stackup: dict[str, Any], *,
                          check_ids: set[str] | None = None) -> dict[str, Any]:
    """The four signal-path checks over ``guidance['signal_paths']``.

    ``guidance`` is ``None`` for a board-only entry (no semantic handoff), which makes every check
    ``not_applicable``; an empty path list is a handoff that declares no interface path.
    """
    selected = [key for key in SIGNAL_PATH_CHECKS if check_ids is None or key in check_ids]
    if guidance is None or not guidance.get("signal_paths"):
        reason = ("no semantic handoff is bound to this board (board-only entry)" if guidance is None
                  else "the semantic handoff declares no signal path")
        return {check_id: {"check_id": check_id, **check_summary([], not_applicable_reason=reason),
                           "findings": []} for check_id in selected}
    board = SignalBoard(graph)
    paths = list(guidance["signal_paths"])
    findings: dict[str, list[dict[str, Any]]] = {check_id: [] for check_id in selected}
    lengths: dict[str, dict[str, Any]] = {}
    series_limits, xsignal_limits = thresholds(SERIES_CHECK), thresholds(XSIGNAL_CHECK)
    stub_limit = thresholds(BRANCH_CHECK)["max_stub_mm"]
    for path in paths:
        level = class_level(path.get("class"), resolved_evidence(path.get("evidence_refs"), source_ids))
        try:
            walked = walk(board, path)
        except PadAliasError as exc:
            for check_id in (key for key in selected if key in {SERIES_CHECK, XSIGNAL_CHECK}):
                findings[check_id].append(_finding(
                    check_id, "unresolved", "unknown", level, path, 1.0, [(0.0, 0.0)], [], [],
                    f"Signal path {path.get('path_id')} does not resolve on this board: {exc}",
                    error_code=getattr(exc, "code", "")))
            continue
        anchor = walked["anchor"]
        for hop in walked["hops"] if SERIES_CHECK in selected else ():
            element = hop["element"]
            near = anchor if element.get("placement") == "near_driver" else None
            if near is None:
                near = min((item["pad"] for item in walked["receivers"]),
                           key=lambda pad: math.dist(position_xy(pad), position_xy(hop["entry"])),
                           default=None)
            if near is None:
                continue
            side = hop["entry"] if element.get("placement") == "near_driver" else hop["exit"]
            distance = math.dist(position_xy(near), position_xy(side))
            routed = board.route(near, side)
            limit, element_level = float(series_limits["max_distance_mm"]), "should"
            over = max(distance / limit, (routed[0] / series_limits["max_track_mm"]) if routed else 0)
            if over > 1.0:
                findings[SERIES_CHECK].append(_finding(
                    SERIES_CHECK, element["ref"], "fail", element_level, path, over - 1.0,
                    [position_xy(near), position_xy(side)], routed[3] if routed else [],
                    [_alias(near), _alias(side)],
                    f"{element['ref']} ({element.get('role')}) should sit {element.get('placement')} "
                    f"but is {distance:.1f} mm from {_alias(near)}"
                    + (f" ({routed[0]:.1f} mm of copper)." if routed else "."),
                    distance_mm=round(distance, 3),
                    track_mm=round(routed[0], 3) if routed else None, limit_mm=limit))
        measure_lengths = MATCH_CHECK in selected or XSIGNAL_CHECK in selected
        for receiver in walked["receivers"] if measure_lengths else ():
            measured = _measure(board, walked, receiver)
            metrics = {key: value for key, value in measured.items() if key not in _ROUTE_ONLY}
            lengths.setdefault(str(path.get("path_id")), measured)
            if XSIGNAL_CHECK not in selected:
                continue
            points = [position_xy(anchor), position_xy(receiver["pad"])]
            if measured["missing_legs"]:
                findings[XSIGNAL_CHECK].append(_finding(
                    XSIGNAL_CHECK, receiver["alias"], "unknown", level, path, 1.0, points,
                    measured["objects"], [_alias(anchor), receiver["alias"]],
                    f"{path.get('path_id')} to {receiver['alias']} has no copper on "
                    + ", ".join(measured["missing_legs"]) + "; its length cannot be measured.",
                    **metrics))
                continue
            ratio, extra = measured["detour_ratio"], measured["length_mm"] - measured["straight_mm"]
            if ratio and ratio > xsignal_limits["max_detour_ratio"] \
                    and extra > xsignal_limits["detour_floor_mm"]:
                findings[XSIGNAL_CHECK].append(_finding(
                    XSIGNAL_CHECK, receiver["alias"], "fail", "should", path,
                    ratio / xsignal_limits["max_detour_ratio"] - 1.0, points, measured["objects"],
                    [_alias(anchor), receiver["alias"]],
                    f"{path.get('path_id')} runs {measured['length_mm']} mm from {_alias(anchor)} to "
                    f"{receiver['alias']} over a {measured['straight_mm']} mm span (detour "
                    f"{ratio}x, {measured['via_count']} via(s)).", **metrics))
        if BRANCH_CHECK not in selected or not path.get("branches"):
            continue
        main_nodes = {node for hop in walked["hops"]
                      for node in ((board.route(hop["from"], hop["entry"]) or (0, 0, [], []))[2])}
        for receiver in walked["receivers"]:
            main_nodes |= set((board.route(walked["end"], receiver["pad"]) or (0, 0, [], []))[2])
        for branch in path.get("branches") or []:
            pads = [pad for pad in board.by_ref.get(str(branch.get("ref")), [])
                    if pad.get("net_name") in walked["nets"]]
            if not pads:
                findings[BRANCH_CHECK].append(_finding(
                    BRANCH_CHECK, str(branch.get("ref")), "unknown", "should", path, 1.0,
                    [position_xy(anchor)], [], [], f"Branch {branch.get('ref')} of "
                    f"{path.get('path_id')} has no pad on the path's nets."))
                continue
            pad = pads[0]
            stub = board.net(str(pad["net_name"])).shortest(pad["object_id"], main_nodes)
            if stub is None:
                findings[BRANCH_CHECK].append(_finding(
                    BRANCH_CHECK, str(branch.get("ref")), "unknown", "should", path, 1.0,
                    [position_xy(pad)], [], [_alias(pad)], f"Branch {_alias(pad)} of "
                    f"{path.get('path_id')} is not joined to the main path by copper."))
            elif stub[0] > stub_limit:
                findings[BRANCH_CHECK].append(_finding(
                    BRANCH_CHECK, str(branch.get("ref")), "fail", "should", path,
                    stub[0] / stub_limit - 1.0, [position_xy(pad), position_xy(anchor)], stub[3],
                    [_alias(pad)], f"{branch.get('role')} branch {_alias(pad)} leaves "
                    f"{path.get('path_id')} on a {stub[0]:.1f} mm stub ({stub[1]} via(s)).",
                    stub_mm=round(stub[0], 3), via_count=stub[1], limit_mm=stub_limit))
    groups = (match_groups(paths, lengths, source_ids, LayerDelays(stackup, graph["board"]["copper_layers"]))
              if MATCH_CHECK in selected else [])
    for group in groups:
        group_id, reference, budget = group["group_id"], group["reference_path"], group["budget"]
        for member in group["members"]:
            path, verdict = member["path"], member["verdict"]
            if member["path_id"] == reference or verdict == "pass":
                continue
            if verdict == "unknown":
                findings[MATCH_CHECK].append(_finding(
                    MATCH_CHECK, group_id, "unknown", group["level"], path, 1.0, [(0.0, 0.0)], [],
                    [], f"Match group {group_id}: reference path {reference} or member "
                    f"{member['path_id']} has no measured length.", group_id=group_id))
                continue
            delta, uncertainty = member["delta_ps"], member["uncertainty_ps"]
            findings[MATCH_CHECK].append(_finding(
                MATCH_CHECK, group_id, "fail" if verdict == "fail" else "unknown", group["level"],
                path, _outside(budget.lo_ps, budget.hi_ps, delta, uncertainty), [(0.0, 0.0)],
                member["objects"], [],
                f"{member['path_id']} is {delta:+.1f} ps ±{uncertainty:.1f} ps against {reference} "
                f"in match group {group_id}; the {budget.basis} budget is "
                f"{budget.lo_ps:+.1f} to {budget.hi_ps:+.1f} ps"
                + ("." if verdict == "fail" else ": the range straddles it, so it is undecided."),
                group_id=group_id, basis=budget.basis, delta_mm=member["delta_mm"], delta_ps=delta,
                uncertainty_ps=uncertainty, budget_lo_ps=round(budget.lo_ps, 1),
                budget_hi_ps=round(budget.hi_ps, 1)))
    for items in findings.values():
        for item in items:
            if item["bbox_mm"] == _box([(0.0, 0.0)]):
                item["bbox_mm"] = None
    return {check_id: {"check_id": check_id, **check_summary(items), "findings": items,
                       **({"lengths": {key: {name: value for name, value in row.items()
                                             if name not in ("runs", "via_spans")}
                                       for key, row in lengths.items()}}
                          if check_id == XSIGNAL_CHECK else {}),
                       **({"match_groups": [_group_summary(group) for group in groups]}
                          if check_id == MATCH_CHECK else {})}
            for check_id, items in findings.items()}


def _layer_change_vias(net: NetCopper, nodes: list[Node]) -> set[str]:
    return {str(item)[len("via:"):] for before, item, after in zip(nodes, nodes[1:], nodes[2:])
            if item in net.via_nodes and isinstance(before, tuple) and isinstance(after, tuple)
            and before[0] != after[0]}


def branch_only_vias(graph: dict[str, Any], paths: list[dict[str, Any]]) -> set[str]:
    """The vias where a declared branch's stub (pull-up, pull-down, test point) changes layer on
    its way to the path's driver-to-receiver copper, and that the main copper does not use.

    Only a declared branch counts: a via on an undeclared stub, or on copper with no route at all,
    is not here and keeps its net's level."""
    board, branch, main = SignalBoard(graph), set(), set()
    for path in paths:
        try:
            walked = walk(board, path)
        except PadAliasError:
            continue
        legs = [(hop["from"], hop["entry"]) for hop in walked["hops"]]
        legs += [(walked["end"], receiver["pad"]) for receiver in walked["receivers"]]
        main_nodes: set[Node] = set()
        # The layers the main copper passes each of its via nodes on.
        through: dict[Node, set[str]] = {}
        for start, end in legs:
            routed = board.route(start, end)
            if routed is not None:
                main_nodes |= set(routed.nodes)
                main |= _layer_change_vias(board.net(str(start["net_name"])), routed.nodes)
                for before, item, after in zip(routed.nodes, routed.nodes[1:], routed.nodes[2:]):
                    through.setdefault(item, set()).update(
                        node[0] for node in (before, after) if isinstance(node, tuple))
        for item in path.get("branches") or []:
            for pad in board.by_ref.get(str(item.get("ref")), []):
                if pad.get("net_name") not in walked["nets"]:
                    continue
                net = board.net(str(pad["net_name"]))
                stub = net.shortest(pad["object_id"], main_nodes)
                if stub is None:
                    continue
                branch |= _layer_change_vias(net, stub.nodes)
                # A stub that tees onto the trunk at one of the trunk's vias, arriving on a layer
                # the trunk does not use there, changes layer at that via too (rec10's SD_D3).
                end, arrival = stub.nodes[-1], stub.nodes[-2] if len(stub.nodes) > 1 else None
                if end in net.via_nodes and isinstance(arrival, tuple) and \
                        arrival[0] not in through.get(end, set()):
                    branch.add(str(end)[len("via:"):])
    return branch - main


def path_lengths(graph: dict[str, Any], paths: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each resolvable path's measurement to its first receiver (the length a match group
    compares), as the review measures it."""
    board, lengths = SignalBoard(graph), {}
    for path in paths:
        try:
            walked = walk(board, path)
        except PadAliasError:
            continue
        if walked["receivers"]:
            lengths[str(path.get("path_id"))] = _measure(board, walked, walked["receivers"][0])
    return lengths


def _group_summary(group: dict[str, Any]) -> dict[str, Any]:
    budget = group["budget"]
    return {"group_id": group["group_id"], "reference_path": group["reference_path"],
            "level": group["level"], "basis": budget.basis,
            "budget_ps": [round(budget.lo_ps, 1), round(budget.hi_ps, 1)],
            "internal_skew_ps": budget.internal_ps,
            "members": [{key: member[key] for key in ("path_id", "length_mm", "via_count", "delay_ps",
                                                      "delta_mm", "delta_ps", "uncertainty_ps", "verdict")}
                        for member in group["members"]]}


def _member(path: dict[str, Any], own: dict[str, Any], reference: dict[str, Any] | None,
            budget: SkewBudget, delays: LayerDelays) -> dict[str, Any]:
    """One member's row: ``verdict`` is ``unknown`` while its or the reference's copper is open."""
    row = {"path_id": path.get("path_id"), "path": path, "length_mm": None, "via_count": None,
           "delay_ps": None, "copper_ps": None, "via_ps": None, "ps_per_mm": None, "delta_mm": None,
           "delta_ps": None, "uncertainty_ps": None, "verdict": "unknown",
           "objects": own.get("objects") or []}
    if not own or own.get("missing_legs") or reference is None or reference.get("missing_legs"):
        return row
    copper, via = path_delay(delays, own["runs"], own["via_spans"])
    base_copper, base_via = path_delay(delays, reference["runs"], reference["via_spans"])
    delta = copper + via - base_copper - base_via
    uncertainty = skew_uncertainty(delays, budget, copper - base_copper, via - base_via)
    length = own["length_mm"]
    return {**row, "length_mm": length, "via_count": own["via_count"],
            "delay_ps": round(copper + via, 2), "copper_ps": copper, "via_ps": via,
            "ps_per_mm": copper / length if length > 0 else delays.nominal_per_mm,
            "delta_mm": round(length - reference["length_mm"], 6), "delta_ps": round(delta, 2),
            "uncertainty_ps": round(uncertainty, 2),
            "verdict": "pass" if path.get("path_id") == reference.get("path_id")
            else judge(budget, delta, uncertainty)}


def match_groups(paths: list[dict[str, Any]], lengths: dict[str, dict[str, Any]],
                 source_ids: frozenset[str], delays: LayerDelays) -> list[dict[str, Any]]:
    """Every match group: ``{group_id, reference_path, level, budget, members: [row]}``, one
    :func:`_member` row per path.  The level is the basis's, and ``must`` needs resolved evidence."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for path in paths:
        group = path.get("match_group")
        if isinstance(group, dict) and group.get("group_id"):
            groups.setdefault(str(group["group_id"]), []).append(path)
    out = []
    for group_id, members in groups.items():
        declared = members[0]["match_group"]
        reference = str(declared["reference_path"])
        budget = skew_budget(declared["timing"], delays, thresholds(MATCH_CHECK)["estimated_skew_fraction"])
        base = lengths.get(reference)
        base = {**base, "path_id": reference} if base else None
        out.append({"group_id": group_id, "reference_path": reference, "budget": budget,
                    "level": "must" if budget.level == "must"
                    and resolved_evidence(declared["evidence_refs"], source_ids) else "should",
                    "members": [_member(path, lengths.get(str(path.get("path_id"))) or {}, base,
                                        budget, delays) for path in members]})
    return out
