"""Region triage for a PCB review: which few regions the model reads as pictures.

Every open finding of ``run_board_checks`` that has a ``bbox_mm`` becomes an item; the item's box
grows by ``margin_mm`` and items whose grown boxes overlap merge into one region, as long as the
merged region stays within ``max_region_span_mm`` and ``max_region_findings``.  A finding with
``bbox_mm: None`` is board-level: it is reported, never placed in a region.  A region is named
after the Stage 4 functional block most of its footprints belong to, when the semantic handoff
says so.

Ranking: a region holding a blocker (a ``must`` finding that failed or could not be decided)
always comes first and its blockers do not score.  Every other finding scores
``severity_weight[level] x SIGNAL_CLASS_WEIGHT[class] x exceedance``.  Each net in a region adds
``SIGNAL_CLASS_WEIGHT[class] x (1 - confidence)``, where ``confidence`` is the routing-review
per-net confidence (geometric deductions, Rust ``evaluate_route_quality``) minus the electrical
deductions this module adds (return path, plane damage, series termination).  A net whose
combined confidence is low also gets a routing item of its own, boxed around the objects the
routing review blames, so a badly routed net with no check finding still lands in a region.

The ``top_k`` regions get a render (pads of the involved nets lettered with ``U1.27`` aliases,
the involved copper highlighted) and a small JSON slice of their findings; the rest are only
reported.  Triage ranks; it never changes a check's status or the gate.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from ..core.errors import KicadAutoError, ProviderUnavailable
from ..core.geometry import Box, Point, position_xy, xy
from .pcb_layer_roles import occupied_copper_layers
from .pcb_render import TRIAGE_WIDTH_PX, render_pcb_region
from .pcb_review_policy import SIGNAL_CLASS_WEIGHT, TRIAGE_POLICY
from .pcb_routing_review import evaluate_route_quality

TRIAGE_SCHEMA = "pcb_review_triage.v1"
ROUTE_ITEM_CHECK = "pcb.routing.route_confidence"
OVERVIEW_WIDTH_PX = 600
#: Which electrical deduction each check's findings count toward.
_DEDUCTION_KIND = {
    "pcb.reference_plane.adjacent_coverage": "return_path",
    "pcb.reference_plane.transition": "return_path",
    "pcb.reference_plane.split_crossing": "return_path",
    "pcb.reference_plane.via_slot": "plane_damage",
    "pcb.signal_path.series_termination": "series_termination",
}
_CONFIDENCE_BANDS = ((0.8, "high"), (0.5, "medium"))


def reference_blocks(documents: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """``{footprint reference: [Stage 4 block ids]}`` from the bound semantic handoff."""
    by_object = {str(item.get("object_ref_id")): item["reference"]
                 for item in (documents.get("object_refs") or {}).get("items", [])
                 if isinstance(item, dict) and isinstance(item.get("reference"), str)}
    blocks: dict[str, set[str]] = {}
    for item in (documents.get("semantic_manifest") or {}).get("items", []):
        if not isinstance(item, dict) or not item.get("block_id"):
            continue
        for member in item.get("member_object_refs") or []:
            if member in by_object:
                blocks.setdefault(by_object[member], set()).add(str(item["block_id"]))
    return {reference: sorted(ids) for reference, ids in sorted(blocks.items())}


class _Objects:
    """Graph objects by id: net, copper layers, points, and the pad alias of a pad."""

    def __init__(self, graph: dict[str, Any]) -> None:
        self.copper = [str(layer) for layer in graph["board"].get("copper_layers") or []]
        self.rows: dict[str, dict[str, Any]] = {}
        self.net_objects: dict[str, list[str]] = {}
        objects = graph["objects"]
        for kind in ("tracks", "arcs"):
            for item in objects.get(kind, []):
                points = [xy(item["start"]), xy(item["end"])] + (
                    [xy(item["mid"])] if isinstance(item.get("mid"), dict) else [])
                self._add(item, points, {str(item["layer"])}, 0.0)
        for via in objects.get("vias", []):
            self._add(via, [position_xy(via)], occupied_copper_layers(via, self.copper),
                      float(via.get("size_mm") or 0.0) / 2.0)
        for pad in objects.get("pads", []):
            size = pad.get("size") or {}
            radius = max(float(size.get("x_mm") or 0.0), float(size.get("y_mm") or 0.0)) / 2.0
            row = self._add(pad, [position_xy(pad)], occupied_copper_layers(pad, self.copper),
                            radius)
            if pad.get("reference") and pad.get("number"):
                row["alias"] = f"{pad['reference']}.{pad['number']}"
            row["reference"] = str(pad.get("reference") or "")
        for zone in objects.get("zones", []):
            self.rows[str(zone["object_id"])] = {
                "net": str(zone.get("net_name") or ""), "points": [], "radius": 0.0,
                "layers": {str(layer) for layer in zone.get("layers") or [zone.get("layer")]
                           if str(layer) in self.copper}}

    def _add(self, item: dict[str, Any], points: list[Point], layers: set[str],
             radius: float) -> dict[str, Any]:
        net = str(item.get("net_name") or "")
        row = {"net": net, "points": points, "layers": set(layers), "radius": radius}
        self.rows[str(item["object_id"])] = row
        if net:
            self.net_objects.setdefault(net, []).append(str(item["object_id"]))
        return row

    def box(self, object_ids: Iterable[str]) -> Box | None:
        rows = [self.rows[oid] for oid in object_ids if oid in self.rows and self.rows[oid]["points"]]
        if not rows:
            return None
        xs = [x + sign * row["radius"] for row in rows for x, _ in row["points"] for sign in (-1, 1)]
        ys = [y + sign * row["radius"] for row in rows for _, y in row["points"] for sign in (-1, 1)]
        return min(xs), min(ys), max(xs), max(ys)


def read_route_confidence(board: Path) -> tuple[dict[str, Any] | None, str]:
    """(routing-review result, "") for ``board``, or ``(None, reason)`` when the review binary is
    not available; triage then ranks on the electrical deductions alone and says so."""
    try:
        return evaluate_route_quality(Path(board)), ""
    except KicadAutoError as exc:
        if exc.code not in {"provider_unavailable", "routing_binary_stale"}:
            raise
        return None, str(exc)


def _grow(box: Box, margin: float) -> Box:
    return box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin


def _union(a: Box, b: Box) -> Box:
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def _overlaps(a: Box, b: Box) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def _span(box: Box) -> float:
    return max(box[2] - box[0], box[3] - box[1])


def _class_weight(signal_class: str | None) -> float:
    return SIGNAL_CLASS_WEIGHT.get(signal_class, 1.0)


def _band(confidence: float) -> str:
    return next((name for floor, name in _CONFIDENCE_BANDS if confidence >= floor), "low")


def _finding_nets(finding: dict[str, Any], objects: _Objects) -> list[str]:
    """The nets a finding is about: its objects' nets, or its own ``net_name`` without objects.
    (A via slot's plane-damage deduction goes to the signals crossing it, not to these.)"""
    nets = {objects.rows[oid]["net"] for oid in finding.get("objects") or []
            if oid in objects.rows and objects.rows[oid]["net"]}
    if not nets and finding.get("net_name"):
        nets.add(str(finding["net_name"]))
    return sorted(nets)


def net_confidence(findings: list[dict[str, Any]], objects: _Objects,
                   route_quality: dict[str, Any] | None,
                   net_intent: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per net: routing-review confidence, the electrical deductions and their combination.

    ``route_quality`` is the Rust ``evaluate_route_quality`` result (``None`` when it could not
    run: every net then starts from 1.0 and the triage records why)."""
    weights = TRIAGE_POLICY["electrical_deductions"]
    counts: dict[str, Counter[str]] = {}
    for finding in findings:
        kind = _DEDUCTION_KIND.get(finding["check_id"])
        if kind is None:
            continue
        nets = (finding["measured"].get("crossing_nets") or [] if kind == "plane_damage"
                else _finding_nets(finding, objects))
        for net in nets:
            counts.setdefault(str(net), Counter())[kind] += 1
    routed = {str(row.get("net_name")): row for row in (route_quality or {}).get("per_net", [])}
    rows = {}
    for net in sorted(set(counts) | {name for name, row in routed.items()
                                     if float(row.get("confidence", 1.0)) < 1.0}):
        route = routed.get(net) or {}
        base = float(route.get("confidence", 1.0))
        deductions = {kind: round(min(count * weights[kind][0], weights[kind][1]), 6)
                      for kind, count in (counts.get(net) or {}).items()}
        value = round(max(0.0, base - sum(deductions.values())), 6)
        rows[net] = {"net_name": net, "route_confidence": route.get("confidence"),
                     "route_deductions": route.get("confidence_deductions") or {},
                     "electrical_deductions": deductions, "confidence": value,
                     "band": _band(value),
                     "signal_class": (net_intent.get(net) or {}).get("class"),
                     "route_objects": sorted({oid for ids in (route.get("objects") or {}).values()
                                              for oid in ids})}
    return rows


def _items(checks: dict[str, Any], objects: _Objects,
           confidence: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]],
                                                           list[dict[str, Any]]]:
    """(regional items, board-level findings).  A regional item carries its box and score."""
    severity = TRIAGE_POLICY["severity_weight"]
    items, board_level = [], []
    for check in checks.values():
        for finding in check.get("findings") or []:
            if finding["outcome"] not in {"fail", "unknown"}:
                continue
            if not finding.get("bbox_mm"):
                board_level.append(finding)
                continue
            blocker = finding["level"] == "must"
            # An unknown finding has no exceedance when nothing bounds it (a rail without a
            # power_budget); it ranks at the floor.
            exceedance = finding["exceedance"] if finding["exceedance"] is not None else 0.0
            ids =[oid for oid in finding.get("objects") or [] if oid in objects.rows]
            items.append({
                "finding": finding, "box": tuple(float(v) for v in finding["bbox_mm"]),
                "blocker": blocker,
                "score": 0.0 if blocker else severity[finding["level"]]
                * _class_weight(finding.get("signal_class")) * max(float(exceedance), 0.1),
                "nets": _finding_nets(finding, objects),
                "pads": sorted(set(finding.get("pads") or [])
                               | {objects.rows[oid]["alias"] for oid in ids
                                  if objects.rows[oid].get("alias")}),
                "layers": sorted({layer for oid in ids for layer in objects.rows[oid]["layers"]}
                                 | {p["layer"] for p in finding["measured"].get("affected_planes", [])}
                                 | ({finding["measured"]["layer"]}
                                    if finding["measured"].get("layer") else set())),
                "zones": finding["check_id"] == "pcb.reference_plane.via_slot"})
    for net, row in confidence.items():
        if row["confidence"] >= TRIAGE_POLICY["route_item_below"]:
            continue
        ids = row["route_objects"] or objects.net_objects.get(net, [])
        box = objects.box(ids)
        if box is None:
            continue
        items.append({
            "finding": {"finding_id": f"{ROUTE_ITEM_CHECK}.{net}", "check_id": ROUTE_ITEM_CHECK,
                        "outcome": "fail", "level": "should", "net_name": net,
                        "signal_class": row["signal_class"], "exceedance": 1.0 - row["confidence"],
                        "bbox_mm": [round(v, 4) for v in box], "objects": ids, "pads": [],
                        "message": f"{net} routes with confidence {row['confidence']} "
                                   f"({row['band']}).", "measured": row},
            "box": box, "blocker": False, "score": 0.0, "nets": [net], "pads": [],
            "layers": sorted({layer for oid in ids if oid in objects.rows
                              for layer in objects.rows[oid]["layers"]}), "zones": False})
    return items, board_level


def _cluster(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Greedy merge, worst items first, under the span and size caps; then merge regions that
    still overlap until nothing changes.  Two regions covering mostly the same area merge past
    the size cap: split, they would render the same view twice."""
    margin = TRIAGE_POLICY["margin_mm"]
    max_span, max_items = TRIAGE_POLICY["max_region_span_mm"], TRIAGE_POLICY["max_region_findings"]

    def fits(region: dict[str, Any], box: Box, count: int) -> bool:
        return _overlaps(region["grown"], _grow(box, margin)) \
            and _span(_union(region["box"], box)) <= max_span \
            and len(region["items"]) + count <= max_items

    def same_area(region: dict[str, Any], box: Box) -> bool:
        a, b = _grow(region["box"], margin), _grow(box, margin)
        inter = max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
        smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
        return smaller > 0 and inter / smaller >= 0.5 and _span(_union(region["box"], box)) <= max_span

    regions: list[dict[str, Any]] = []
    for item in sorted(items, key=lambda row: (not row["blocker"], -row["score"])):
        target = next((region for region in regions if fits(region, item["box"], 1)), None)
        if target is None:
            regions.append({"box": item["box"], "grown": _grow(item["box"], margin),
                            "items": [item]})
            continue
        target["box"] = _union(target["box"], item["box"])
        target["grown"] = _grow(target["box"], margin)
        target["items"].append(item)
    changed = True
    while changed:
        changed = False
        for index, region in enumerate(regions):
            other = next((candidate for candidate in regions[index + 1:]
                          if fits(region, candidate["box"], len(candidate["items"]))
                          or same_area(region, candidate["box"])), None)
            if other is not None:
                region["box"] = _union(region["box"], other["box"])
                region["grown"] = _grow(region["box"], margin)
                region["items"] += other["items"]
                regions.remove(other)
                changed = True
                break
    return regions


def _region_name(box: Box, objects: _Objects, blocks: dict[str, list[str]]) -> tuple[
        str | None, list[str]]:
    references = sorted({row["reference"] for row in objects.rows.values()
                         if row.get("reference") and row["points"]
                         and box[0] <= row["points"][0][0] <= box[2]
                         and box[1] <= row["points"][0][1] <= box[3]})
    votes = Counter(block for reference in references for block in blocks.get(reference, []))
    return (votes.most_common(1)[0][0] if votes else None), references


def triage_regions(checks_report: dict[str, Any], graph: dict[str, Any],
                   route_quality: dict[str, Any] | None = None,
                   route_quality_error: str = "") -> dict[str, Any]:
    """Rank the review's findings into regions; the first ``top_k`` are for the model.

    ``checks_report`` is ``run_board_checks``' result (its ``checks``, ``net_intent`` and
    ``reference_blocks``); ``route_quality`` the routing-review result for the same board, or
    ``None`` with ``route_quality_error`` when the review binary could not run.
    """
    objects = _Objects(graph)
    checks = checks_report["checks"]
    findings = [finding for check in checks.values() for finding in check.get("findings") or []
                if finding["outcome"] in {"fail", "unknown"}]
    confidence = net_confidence(findings, objects, route_quality, checks_report["net_intent"])
    items, board_level = _items(checks, objects, confidence)
    blocks = checks_report.get("reference_blocks") or {}
    regions = []
    for region in _cluster(items):
        nets = sorted({net for item in region["items"] for net in item["nets"]})
        score = sum(item["score"] for item in region["items"]) + sum(
            _class_weight(confidence[net]["signal_class"]) * (1.0 - confidence[net]["confidence"])
            for net in nets if net in confidence)
        block, references = _region_name(region["box"], objects, blocks)
        layers = sorted({layer for item in region["items"] for layer in item["layers"]},
                        key=lambda name: objects.copper.index(name)
                        if name in objects.copper else len(objects.copper))
        regions.append({
            "block_id": block, "references": references,
            "bbox_mm": [round(value, 4) for value in region["box"]],
            "blocker": any(item["blocker"] for item in region["items"]),
            "score": round(score, 4), "nets": nets,
            "pads": sorted({pad for item in region["items"] for pad in item["pads"]}),
            "layers": layers, "zones": any(item["zones"] for item in region["items"]),
            "checks": dict(Counter(item["finding"]["check_id"] for item in region["items"])),
            "findings": [item["finding"]["finding_id"] for item in region["items"]],
            "slice": {"findings": [{key: item["finding"].get(key) for key in (
                "finding_id", "check_id", "outcome", "level", "net_name", "signal_class",
                "exceedance", "pads", "message", "measured")} for item in region["items"]],
                "net_confidence": [confidence[net] for net in nets if net in confidence]}})
    regions.sort(key=lambda row: (not row["blocker"], -row["score"]))
    for index, region in enumerate(regions, 1):
        region["region_id"] = f"R{index}"
        region["name"] = region["block_id"] or f"region-{index}"
    top_k = TRIAGE_POLICY["top_k"]
    return {"schema_version": TRIAGE_SCHEMA, "top_k": top_k,
            "route_quality": "read" if route_quality is not None else "unavailable",
            "route_quality_error": route_quality_error,
            "regions": regions[:top_k],
            "reported_regions": [{key: region[key] for key in (
                "region_id", "name", "bbox_mm", "blocker", "score", "nets", "checks", "findings")}
                for region in regions[top_k:]],
            "board_level": [{key: finding.get(key) for key in (
                "finding_id", "check_id", "outcome", "level", "message")}
                for finding in board_level],
            "net_confidence": sorted(confidence.values(), key=lambda row: row["confidence"])}


def _render_box(box: list[float], minimum: float = 6.0) -> list[float]:
    """The region grown to at least ``minimum`` mm on each side, centred."""
    cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
    half_w = max(box[2] - box[0], minimum) / 2.0 + 1.0
    half_h = max(box[3] - box[1], minimum) / 2.0 + 1.0
    return [round(cx - half_w, 4), round(cy - half_h, 4), round(cx + half_w, 4), round(cy + half_h, 4)]


def render_triage(board: Path, triage: dict[str, Any], graph: dict[str, Any],
                  output_dir: Path) -> dict[str, Any]:
    """One render per top region plus a low-resolution board overview with the regions boxed.

    A renderer that is not installed is recorded on the render (``error``), never raised: the
    renders are the model's input, not gate evidence."""
    copper = [str(layer) for layer in graph["board"].get("copper_layers") or []]
    renders = []
    for region in triage["regions"]:
        layers = [layer for layer in region["layers"] if layer in copper] or copper[:1] + copper[-1:]
        row: dict[str, Any] = {"region_id": region["region_id"], "layers": layers}
        try:
            shot = render_pcb_region(
                board, region_mm=_render_box(region["bbox_mm"]), layers=layers,
                annotate={"footprints": True, "pads": region["pads"], "nets": region["nets"],
                          "tracks": False, "highlight": True},
                output_dir=output_dir, width_px=TRIAGE_WIDTH_PX, zones=region["zones"])
            row.update({"region_mm": shot["region_mm"], "output": shot["output"],
                        "labeled": shot["labeled"]})
        except (ProviderUnavailable, OSError, ValueError) as exc:
            row["error"] = str(exc)
        renders.append(row)
    overview: dict[str, Any] = {"layers": copper[:1] + copper[-1:]}
    outline = graph["board"].get("outline_bbox")
    if outline:
        try:
            shot = render_pcb_region(
                board, region_mm=[outline["min_x_mm"] - 1.0, outline["min_y_mm"] - 1.0,
                                  outline["max_x_mm"] + 1.0, outline["max_y_mm"] + 1.0],
                layers=overview["layers"],
                annotate={"footprints": False, "pad_clearance": False,
                          "regions": [{"label": region["region_id"], "bbox_mm": region["bbox_mm"]}
                                      for region in triage["regions"]]},
                output_dir=output_dir, width_px=OVERVIEW_WIDTH_PX, courtyard=False)
            overview.update({"region_mm": shot["region_mm"], "output": shot["output"]})
        except (ProviderUnavailable, OSError, ValueError) as exc:
            overview["error"] = str(exc)
    else:
        overview["error"] = "the board has no closed Edge.Cuts outline to frame"
    return {"regions": renders, "overview": overview}


__all__ = ["TRIAGE_SCHEMA", "reference_blocks", "read_route_confidence", "net_confidence",
           "triage_regions", "render_triage"]
