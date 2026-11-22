from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from .schematic import dumps, load
from ..core.errors import KicadAutoError
from ..core.sexpr_lite import Symbol, child as _first, children as _children, tag as _tag
from ..core.profiling import stage
from ..core.fileio import write_text_atomic

Point = tuple[float, float]
Segment = tuple[Point, Point]
EPS = 1e-6


def _p(value: list[float]) -> Point:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("point must be [x, y]")
    return round(float(value[0]), 4), round(float(value[1]), 4)


def _same_point(a: Point, b: Point) -> bool:
    return abs(a[0] - b[0]) <= EPS and abs(a[1] - b[1]) <= EPS


def _same_segment(a: Segment, b: Segment) -> bool:
    return (_same_point(a[0], b[0]) and _same_point(a[1], b[1])) or (_same_point(a[0], b[1]) and _same_point(a[1], b[0]))


def _wire_segment(item: list[Any]) -> Segment | None:
    if not item or _tag(item[0]) != "wire":
        return None
    pts = _first(item, "pts")
    xy = list(_children(pts, "xy")) if pts else []
    if len(xy) < 2:
        return None
    return ((float(xy[0][1]), float(xy[0][2])), (float(xy[1][1]), float(xy[1][2])))


def _on(point: Point, segment: Segment) -> bool:
    (x, y), ((x1, y1), (x2, y2)) = point, segment
    cross = (x - x1) * (y2 - y1) - (y - y1) * (x2 - x1)
    return abs(cross) <= EPS and min(x1, x2) - EPS <= x <= max(x1, x2) + EPS and min(y1, y2) - EPS <= y <= max(y1, y2) + EPS


def _intersects(a: Segment, b: Segment) -> bool:
    def orient(p: Point, q: Point, r: Point) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    values = (orient(a[0], a[1], b[0]), orient(a[0], a[1], b[1]), orient(b[0], b[1], a[0]), orient(b[0], b[1], a[1]))
    if values[0] * values[1] < -EPS and values[2] * values[3] < -EPS:
        return True
    return any(abs(v) <= EPS and _on(p, s) for v, p, s in ((values[0], b[0], a), (values[1], b[1], a), (values[2], a[0], b), (values[3], a[1], b)))


def _wire(a: Point, b: Point) -> list[Any]:
    return [Symbol("wire"), [Symbol("pts"), [Symbol("xy"), a[0], a[1]], [Symbol("xy"), b[0], b[1]]], [Symbol("stroke"), [Symbol("width"), 0], [Symbol("type"), Symbol("default")]], [Symbol("uuid"), str(uuid.uuid4())]]


def _write_schematic(path: Path, root: list[Any]) -> None:
    with stage("write"):
        write_text_atomic(path, dumps(root))


def reroute(path: Path, scope: dict[str, Any], dry_run: bool = True) -> dict[str, Any]:
    root = load(path)
    raw_wires = scope.get("wires") if isinstance(scope, dict) else None
    if not isinstance(raw_wires, list) or not raw_wires:
        raise ValueError("scope.wires must contain exact existing {start,end} segments")
    requested = [(_p(item["start"]), _p(item["end"])) for item in raw_wires]
    existing = [segment for item in root[1:] if isinstance(item, list) and (segment := _wire_segment(item))]
    missing = [segment for segment in requested if not any(_same_segment(segment, old) for old in existing)]
    if missing:
        raise KicadAutoError("stale_scope", "requested wires are absent from the schematic",
                             missing=missing, changed=False)

    plan: list[dict[str, Any]] = []
    for requested_segment in requested:
        start, end = requested_segment
        if _same_point(start, end):
            raise KicadAutoError("zero_length_wire", "cannot reroute a wire with coincident endpoints",
                                 changed=False)
        if abs(start[0] - end[0]) <= EPS or abs(start[1] - end[1]) <= EPS:
            plan.append({"old": requested_segment, "new": [requested_segment], "changed": False})
            continue
        candidates = [(end[0], start[1]), (start[0], end[1])]
        chosen: list[Segment] | None = None
        for bend in candidates:
            candidate = [(start, bend), (bend, end)]
            collision = False
            for other in existing:
                if any(_same_segment(other, selected) for selected in requested):
                    continue
                for segment in candidate:
                    if not _intersects(segment, other):
                        continue
                    shared_outer = any(_same_point(point, outer) for point in segment for outer in other if point in requested_segment)
                    if not shared_outer:
                        collision = True
            if not collision:
                chosen = candidate
                break
        if chosen is None:
            raise KicadAutoError("incidental_junction_risk", "both bends intersect unselected wires",
                                 wire=requested_segment, changed=False)
        plan.append({"old": requested_segment, "new": chosen, "changed": True})

    result = {"success": True, "dry_run": dry_run, "changed": any(item["changed"] for item in plan), "preserved_outer_endpoints": True, "plan": plan}
    if dry_run or not result["changed"]:
        return result

    new_root = [root[0]]
    for item in root[1:]:
        old = _wire_segment(item) if isinstance(item, list) else None
        match = next((entry for entry in plan if old and entry["changed"] and _same_segment(old, entry["old"])), None)
        if match:
            new_root.extend(_wire(*segment) for segment in match["new"])
        else:
            new_root.append(item)
    _write_schematic(path, new_root)
    result["requires_recheck"] = ["parse", "netlist_topology_fingerprint", "orphan_wires", "erc"]
    return result
