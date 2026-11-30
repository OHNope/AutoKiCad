"""Same-net collinear track overlap: commit-time normalization, review report and cleanup plan.

Two same-net straight segments on one layer whose centerlines are collinear and whose spans
overlap are the same copper counted twice.  KiCad DRC does not flag them (same net), connectivity
is unaffected, but every length statistic that sums segments -- per-net routed length, pair skew,
length tuning -- over-counts by the overlap.  The sc035hgs rework showed both producers: a
negotiated plan whose multi-pad spanning tree emitted two stems from one pad in the same
direction (``59.15->60.4`` and ``59.15->61.775``), and an edit that added a long straight over an
existing shorter one (CSI_DATA1N, 53.03 mm summed for 28.797 mm of copper).

Coverage rule used everywhere here: a segment is *covered* by same-net, same-layer, collinear
copper whose width is at least its own (a wider collinear track fully contains a narrower one
over their shared span).  Narrower copper never covers wider copper, so a deliberate widening
pass is reported but never trimmed away.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Any, Iterable

OFFSET_TOL_MM = 1e-4
LENGTH_TOL_MM = 1e-4
WIDTH_TOL_MM = 1e-6


@dataclass(frozen=True)
class TrackSeg:
    object_id: str
    net: str
    layer: str
    start: tuple[float, float]
    end: tuple[float, float]
    width: float
    locked: bool = False

    @property
    def length(self) -> float:
        return math.hypot(self.end[0] - self.start[0], self.end[1] - self.start[1])


def _xy(value: Any) -> tuple[float, float]:
    if isinstance(value, dict):
        return float(value["x_mm"]), float(value["y_mm"])
    return float(value[0]), float(value[1])


def track_seg_from_graph(item: dict[str, Any]) -> TrackSeg | None:
    """A straight track record from ``pcb_graph.v1`` (MCP or review extractor) as a TrackSeg."""
    try:
        start, end = _xy(item["start"]), _xy(item["end"])
        width = float(item.get("width_mm") or 0.0)
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    net = item.get("net")
    return TrackSeg(object_id=str(item.get("object_id") or item.get("kicad_uuid") or ""),
                    net=str(net if net is not None else item.get("net_name") or ""),
                    layer=str(item.get("layer") or ""), start=start, end=end, width=width,
                    locked=bool(item.get("locked")))


def _span_on(seg: TrackSeg, other: TrackSeg) -> tuple[float, float] | None:
    """``other``'s span along ``seg`` (clipped to ``[0, len]``) when the two are collinear."""
    length = seg.length
    if length <= LENGTH_TOL_MM:
        return None
    ux, uy = (seg.end[0] - seg.start[0]) / length, (seg.end[1] - seg.start[1]) / length

    def along(p: tuple[float, float]) -> float:
        return (p[0] - seg.start[0]) * ux + (p[1] - seg.start[1]) * uy

    def offset(p: tuple[float, float]) -> float:
        return abs((p[0] - seg.start[0]) * uy - (p[1] - seg.start[1]) * ux)

    if offset(other.start) > OFFSET_TOL_MM or offset(other.end) > OFFSET_TOL_MM:
        return None
    a, b = along(other.start), along(other.end)
    low, high = max(0.0, min(a, b)), min(length, max(a, b))
    return (low, high) if high - low > LENGTH_TOL_MM else None


def _merge(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for low, high in sorted(spans):
        if merged and low <= merged[-1][1] + LENGTH_TOL_MM:
            merged[-1] = (merged[-1][0], max(merged[-1][1], high))
        else:
            merged.append((low, high))
    return merged


def _gaps(length: float, covered: list[tuple[float, float]]) -> list[tuple[float, float]]:
    gaps: list[tuple[float, float]] = []
    cursor = 0.0
    for low, high in covered:
        if low - cursor > LENGTH_TOL_MM:
            gaps.append((cursor, low))
        cursor = max(cursor, high)
    if length - cursor > LENGTH_TOL_MM:
        gaps.append((cursor, length))
    return gaps


def _point_at(seg: TrackSeg, t: float) -> tuple[float, float]:
    length = seg.length
    if t <= LENGTH_TOL_MM:
        return seg.start
    if t >= length - LENGTH_TOL_MM:
        return seg.end
    return (seg.start[0] + (seg.end[0] - seg.start[0]) * t / length,
            seg.start[1] + (seg.end[1] - seg.start[1]) * t / length)


def _can_cover(cover: TrackSeg, seg: TrackSeg) -> bool:
    return (cover.net == seg.net and cover.layer == seg.layer
            and cover.width >= seg.width - WIDTH_TOL_MM
            and (cover.locked or not seg.locked))


def uncovered_pieces(seg: TrackSeg, others: Iterable[TrackSeg]) -> dict[str, Any]:
    """Split ``seg`` into the pieces no covering copper in ``others`` already provides.

    ``action`` is ``keep`` (nothing covers it), ``skip`` (fully covered) or ``trim`` (``pieces``
    lists the uncovered sub-segments, endpoints snapped to ``seg``'s own ends).  Same-net
    collinear copper that is narrower and overlaps ``seg`` is listed in ``overlaps_narrower``.
    """
    spans: list[tuple[float, float]] = []
    covered_by: list[str] = []
    narrower: list[str] = []
    for other in others:
        if other.net != seg.net or other.layer != seg.layer:
            continue
        span = _span_on(seg, other)
        if span is None:
            continue
        if _can_cover(other, seg):
            spans.append(span)
            covered_by.append(other.object_id)
        elif other.width < seg.width - WIDTH_TOL_MM:
            narrower.append(other.object_id)
    result: dict[str, Any] = {"action": "keep", "pieces": [(seg.start, seg.end)],
                              "covered_by": covered_by, "overlaps_narrower": narrower}
    if not spans:
        return result
    gaps = _gaps(seg.length, _merge(spans))
    if not gaps:
        result.update(action="skip", pieces=[])
    else:
        result.update(action="trim", pieces=[(_point_at(seg, low), _point_at(seg, high))
                                              for low, high in gaps])
    return result


def _round(value: float) -> float:
    return round(value, 6)


def collinear_overlap_report(tracks: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Find same-net, same-layer collinear straight segments whose spans overlap.

    Per net the report gives the summed segment length, the union (actual copper centerline)
    length and their difference.  Groups are connected sets of mutually overlapping collinear
    segments; ``covered`` lists members wholly inside other same-or-wider members.
    """
    records = [(item, track_seg_from_graph(item)) for item in tracks if isinstance(item, dict)]
    segs = [(item, seg) for item, seg in records if seg is not None and seg.length > LENGTH_TOL_MM]
    by_key: dict[tuple[str, str], list[tuple[dict[str, Any], TrackSeg]]] = {}
    net_totals: dict[str, float] = {}
    net_names: dict[str, str] = {}
    for item, seg in segs:
        by_key.setdefault((seg.net, seg.layer), []).append((item, seg))
        net_totals[seg.net] = net_totals.get(seg.net, 0.0) + seg.length
        net_names.setdefault(seg.net, str(item.get("net_name") or ""))

    groups: list[dict[str, Any]] = []
    for (net, layer), members in sorted(by_key.items()):
        parents = list(range(len(members)))

        def find(index: int) -> int:
            while parents[index] != index:
                parents[index] = parents[parents[index]]
                index = parents[index]
            return index

        boxes = [(min(s.start[0], s.end[0]), min(s.start[1], s.end[1]),
                  max(s.start[0], s.end[0]), max(s.start[1], s.end[1])) for _, s in members]
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = boxes[i], boxes[j]
                if (a[0] > b[2] + OFFSET_TOL_MM or b[0] > a[2] + OFFSET_TOL_MM
                        or a[1] > b[3] + OFFSET_TOL_MM or b[1] > a[3] + OFFSET_TOL_MM):
                    continue
                if _span_on(members[i][1], members[j][1]) is not None:
                    parents[find(j)] = find(i)
        clusters: dict[int, list[int]] = {}
        for index in range(len(members)):
            clusters.setdefault(find(index), []).append(index)
        for indices in clusters.values():
            if len(indices) < 2:
                continue
            cluster = [members[index][1] for index in indices]
            axis = max(cluster, key=lambda s: s.length)
            # Every member is collinear with the longest one, so projecting onto its infinite
            # line (not clipped to it) measures the union exactly.
            ux = (axis.end[0] - axis.start[0]) / axis.length
            uy = (axis.end[1] - axis.start[1]) / axis.length
            spans = []
            for seg in cluster:
                a = (seg.start[0] - axis.start[0]) * ux + (seg.start[1] - axis.start[1]) * uy
                b = (seg.end[0] - axis.start[0]) * ux + (seg.end[1] - axis.start[1]) * uy
                spans.append((min(a, b), max(a, b)))
            union = sum(high - low for low, high in _merge(spans))
            summed = sum(seg.length for seg in cluster)
            covered = []
            for seg in cluster:
                piece = uncovered_pieces(seg, [other for other in cluster if other is not seg])
                if piece["action"] == "skip":
                    covered.append({"object_id": seg.object_id, "length_mm": _round(seg.length),
                                    "covered_by": piece["covered_by"]})
            groups.append({
                "net": net, "net_name": net_names.get(net, ""), "layer": layer,
                "object_ids": [seg.object_id for seg in cluster],
                "segments": [{"object_id": seg.object_id,
                              "start": [_round(seg.start[0]), _round(seg.start[1])],
                              "end": [_round(seg.end[0]), _round(seg.end[1])],
                              "width_mm": seg.width, "length_mm": _round(seg.length)}
                             for seg in cluster],
                "summed_length_mm": _round(summed), "union_length_mm": _round(union),
                "overlap_mm": _round(summed - union), "covered": covered,
            })

    per_net: dict[str, dict[str, Any]] = {}
    for group in groups:
        entry = per_net.setdefault(group["net"], {
            "net": group["net"], "net_name": group["net_name"],
            "summed_length_mm": _round(net_totals[group["net"]]), "overlap_mm": 0.0,
            "group_count": 0, "layers": []})
        entry["overlap_mm"] += group["overlap_mm"]
        entry["group_count"] += 1
        if group["layer"] not in entry["layers"]:
            entry["layers"].append(group["layer"])
    nets = []
    for entry in per_net.values():
        entry["overlap_mm"] = _round(entry["overlap_mm"])
        entry["union_length_mm"] = _round(entry["summed_length_mm"] - entry["overlap_mm"])
        nets.append(entry)
    nets.sort(key=lambda entry: (-entry["overlap_mm"], entry["net_name"], entry["net"]))
    return {
        "schema_version": "pcb_track_overlap.v1",
        "status": "fail" if groups else "pass",
        "summary": {"overlap_group_count": len(groups), "affected_net_count": len(nets),
                    "covered_segment_count": sum(len(group["covered"]) for group in groups),
                    "total_overlap_mm": _round(sum(group["overlap_mm"] for group in groups)),
                    "tracks_examined": len(segs)},
        "nets": nets, "groups": groups,
        "limitations": ["Straight segments only; arcs and zone copper are not examined."],
    }


def _at_junctions(seg: TrackSeg, junctions: set[tuple[float, float]]) -> list[TrackSeg]:
    """Partition at actual KiCad nodes, preserving the board coordinates of branch endpoints."""
    inside = [p for p in junctions if p not in (seg.start, seg.end)
              and math.dist(seg.start, p) < seg.length and math.dist(seg.end, p) < seg.length
              and abs((p[0] - seg.start[0]) * (seg.end[1] - seg.start[1])
                      - (p[1] - seg.start[1]) * (seg.end[0] - seg.start[0]))
              <= 1e-9 * seg.length]
    points = [seg.start, *sorted(inside, key=lambda p: math.dist(seg.start, p)), seg.end]
    return [replace(seg, start=a, end=b) for a, b in zip(points, points[1:])]


def plan_collinear_overlap_cleanup(tracks: Iterable[dict[str, Any]],
                                   nets: Iterable[Any] | None = None, *,
                                   arcs: Iterable[dict[str, Any]] = (),
                                   vias: Iterable[dict[str, Any]] = ()) -> dict[str, Any]:
    """Collapse overlap groups to their union, retaining explicit nodes at track branches.

    KiCad flags an endpoint touching the middle of a track as dangling. Split covering tracks
    at shared junctions before subtracting their copper. Keep locked members intact.
    """
    items = list(tracks)
    by_id = {item["object_id"]: item for item in items}
    nodes: dict[tuple[str, str, tuple[float, float]], set[str]] = defaultdict(set)
    for item in [*items, *arcs]:
        for end in ("start", "end"):
            nodes[str(item["net"]), item["layer"], _xy(item[end])].add(item["object_id"])
    via_nodes = {(str(v["net"]), _xy(v["position"])) for v in vias}
    report = collinear_overlap_report(items)
    wanted = {str(net) for net in nets} if nets is not None else None
    removals: list[dict[str, Any]] = []
    additions: list[dict[str, Any]] = []
    touched: list[dict[str, Any]] = []
    for group in report["groups"]:
        if wanted is not None and group["net"] not in wanted and group["net_name"] not in wanted:
            continue
        ids = set(group["object_ids"])
        members = [track_seg_from_graph(by_id[oid]) for oid in ids]
        members.sort(key=lambda s: (not s.locked, -s.width, -s.length, s.object_id))
        junctions = {p for seg in members for p in (seg.start, seg.end)
                     if nodes[seg.net, seg.layer, p] - ids or (seg.net, p) in via_nodes}
        locked = [seg for seg in members if seg.locked]
        fixed = {seg.object_id for seg in locked}
        # add_track subtracts existing copper at write time. A branch node inside a locked
        # cover therefore needs an original segment ending there, even after cleanup.
        for point in sorted(junctions):
            if any(point in (seg.start, seg.end) for seg in members if seg.object_id in fixed):
                continue
            anchors = [seg for seg in members if point in (seg.start, seg.end) and any(
                _can_cover(cover, seg) and len(_at_junctions(cover, {point})) > 1 for cover in locked)]
            if anchors:
                fixed.add(min(anchors, key=lambda seg: (seg.length, seg.object_id)).object_id)
        kept = [seg for seg in members if seg.object_id in fixed]
        removed_ids: list[str] = []
        for seg in members:
            if seg.object_id in fixed:
                continue
            pieces = []
            for part in _at_junctions(seg, junctions):
                result = uncovered_pieces(part, kept)
                pieces.extend(replace(part, start=a, end=b) for a, b in result["pieces"])
            kept.extend(pieces)
            if pieces == [seg]:
                continue
            item = by_id[seg.object_id]
            removals.append({"op": "remove_track", "target": {
                "object_id": seg.object_id, "kicad_uuid": item.get("kicad_uuid")}})
            removed_ids.append(seg.object_id)
            for part in pieces:
                arguments = {"start": list(map(_round, part.start)), "end": list(map(_round, part.end)),
                             "width_mm": seg.width, "layer": seg.layer}
                if item.get("net_name"):
                    arguments["net_name"] = item["net_name"]
                else:
                    arguments["net"] = int(seg.net)
                additions.append({"op": "add_track", "arguments": arguments})
        touched.append({"net": group["net"], "net_name": group["net_name"],
                        "layer": group["layer"], "removed_object_ids": removed_ids,
                        "locked_object_ids": [seg.object_id for seg in members if seg.locked],
                        "summed_length_mm": group["summed_length_mm"],
                        "union_length_mm": group["union_length_mm"]})
    return {"operations": removals + additions, "groups": touched, "report": report}
