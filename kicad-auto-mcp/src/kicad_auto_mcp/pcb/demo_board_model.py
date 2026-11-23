"""Board states for demo videos: geometry from the board graph, the diff between two recorded
states, the ratsnest of what is still unrouted, and the order in which new copper is drawn on.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph

Pt = tuple[float, float]
Box = tuple[float, float, float, float]


def rotate(dx: float, dy: float, degrees: float) -> Pt:
    """KiCad rotation (degrees counter-clockwise on a y-down board)."""
    a = math.radians(degrees)
    return dx * math.cos(a) + dy * math.sin(a), -dx * math.sin(a) + dy * math.cos(a)


def _pt(point: dict[str, Any]) -> Pt:
    return point["x_mm"], point["y_mm"]


@dataclass(frozen=True)
class Footprint:
    ref: str
    x: float
    y: float
    rot: float
    courtyard: tuple[tuple[Pt, ...], ...]          # footprint-local polygons


@dataclass(frozen=True)
class Pad:
    ref: str
    number: str
    net: str
    shape: str
    size: Pt
    local: Pt
    rel_rot: float                                  # pad rotation relative to its footprint
    rratio: float
    drill: float | None
    layers: frozenset[str]


@dataclass(frozen=True)
class Track:
    a: Pt
    b: Pt
    width: float
    layer: str
    net: str

    @property
    def length(self) -> float:
        return math.dist(self.a, self.b)

    def key(self) -> tuple[Any, ...]:
        ends = sorted([(round(self.a[0], 3), round(self.a[1], 3)), (round(self.b[0], 3), round(self.b[1], 3))])
        return self.layer, self.net, round(self.width, 3), *ends


@dataclass(frozen=True)
class Via:
    x: float
    y: float
    size: float
    drill: float
    net: str

    def key(self) -> tuple[Any, ...]:
        return self.net, round(self.x, 3), round(self.y, 3)


@dataclass(frozen=True)
class Zone:
    layer: str
    net: str
    polygons: tuple[tuple[Pt, ...], ...]           # filled copper

    def key(self) -> tuple[Any, ...]:
        total = sum(x + y for poly in self.polygons for x, y in poly)
        return self.layer, self.net, len(self.polygons), round(total, 2)


Pose = tuple[float, float, float]


@dataclass
class BoardState:
    copper: list[str]
    layer_types: dict[str, str]
    outline: list[tuple[Pt, ...]]
    footprints: dict[str, Footprint]
    pads: list[Pad]
    tracks: list[Track]
    vias: list[Via]
    zones: list[Zone]
    _poses: dict[str, Pose] = field(default_factory=dict)

    @classmethod
    def read(cls, board: Path) -> "BoardState":
        graph = read_pcb_graph(board)
        info, objects = graph["board"], graph["objects"]
        copper = list(info["copper_layers"])
        geometry = info.get("outline_geometry") or {}
        outline = [tuple(_pt(p) for p in poly) for poly in
                   [geometry.get("outer") or [], *(geometry.get("cutouts") or [])] if poly]
        footprints, by_id = {}, {}
        for fp in objects["footprints"]:
            envelope = (fp.get("placement_envelope") or {}).get("geometry") or {}
            polys = tuple(tuple(_pt(p) for p in poly) for poly in envelope.get("polygons") or [])
            footprints[fp["reference"]] = Footprint(fp["reference"], fp["position"]["x_mm"],
                                                    fp["position"]["y_mm"], fp["rotation_deg"], polys)
            by_id[fp["object_id"]] = fp
        pads = []
        for pad in objects["pads"]:
            fp = by_id[pad["footprint_id"]]
            layers = {layer for layer in pad["layers"] if layer.endswith(".Cu")}
            layers = set(copper) if "*.Cu" in layers else layers
            drill = pad.get("drill") or None
            pads.append(Pad(pad["reference"], str(pad["number"]), pad["net_name"] or "", pad["shape"],
                            _pt(pad["size"]), _pt(pad["local_position"]),
                            pad["rotation_deg"] - fp["rotation_deg"], pad.get("roundrect_rratio") or 0.0,
                            min(drill["x_mm"], drill["y_mm"]) if drill else None, frozenset(layers)))
        tracks = [Track(_pt(t["start"]), _pt(t["end"]), t["width_mm"], t["layer"], t["net_name"] or "")
                  for t in objects["tracks"]]
        vias = [Via(*_pt(v["position"]), v["size_mm"], v["drill_mm"], v["net_name"] or "")
                for v in objects["vias"]]
        zones = [Zone(fill["layer"], z["net_name"] or "", (tuple(_pt(p) for p in fill["outline"]),))
                 for z in objects["zones"] for fill in z.get("filled_polygons") or []]
        merged: dict[tuple[str, str], list[tuple[Pt, ...]]] = {}
        for zone in zones:
            merged.setdefault((zone.layer, zone.net), []).extend(zone.polygons)
        return cls(copper, dict(info.get("copper_layer_types") or {}), outline, footprints, pads,
                   tracks, vias, [Zone(layer, net, tuple(polys)) for (layer, net), polys in merged.items()])

    # ------------------------------------------------------------ geometry

    def pose(self, ref: str, poses: dict[str, Pose] | None = None) -> Pose:
        if poses and ref in poses:
            return poses[ref]
        fp = self.footprints[ref]
        return fp.x, fp.y, fp.rot

    def pad_at(self, pad: Pad, poses: dict[str, Pose] | None = None) -> tuple[float, float, float]:
        x, y, rot = self.pose(pad.ref, poses)
        dx, dy = rotate(*pad.local, rot)
        return x + dx, y + dy, rot + pad.rel_rot

    def bounds(self) -> Box | None:
        points = [p for poly in self.outline for p in poly]
        if not points:
            for fp in self.footprints.values():
                points += [(fp.x + dx, fp.y + dy) for poly in fp.courtyard
                           for dx, dy in (rotate(x, y, fp.rot) for x, y in poly)] or [(fp.x, fp.y)]
        if not points:
            return None
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        return min(xs), min(ys), max(xs), max(ys)

    def footprint_box(self, ref: str, pose: Pose | None = None) -> Box:
        fp = self.footprints[ref]
        x, y, rot = pose or (fp.x, fp.y, fp.rot)
        points = [(x + dx, y + dy) for poly in fp.courtyard for dx, dy in (rotate(px, py, rot) for px, py in poly)]
        points = points or [(x - 0.5, y - 0.5), (x + 0.5, y + 0.5)]
        return (min(p[0] for p in points), min(p[1] for p in points),
                max(p[0] for p in points), max(p[1] for p in points))

    def pins(self, net: str) -> list[str]:
        return sorted({f"{pad.ref}.{pad.number}" for pad in self.pads if pad.net == net},
                      key=_pin_order)


def _pin_order(pin: str) -> tuple[Any, ...]:
    ref, _, number = pin.partition(".")
    head = ref.rstrip("0123456789")
    tail = ref[len(head):]
    return head, int(tail) if tail else 0, int(number) if number.isdigit() else 0, number


def union(boxes: list[Box]) -> Box | None:
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


# ------------------------------------------------------------------ diff

@dataclass
class BoardDiff:
    outline: bool
    added: list[str]                     # footprints new on the board
    moved: list[str]                     # footprints whose pose changed
    tracks_added: list[Track]
    tracks_removed: list[Track]
    vias_added: list[Via]
    vias_removed: list[Via]
    zones_added: list[Zone]              # a pour on a layer and net that had none
    zones_refilled: list[Zone]           # an existing pour filled again (copper moved around it)
    zones_removed: list[Zone]            # previous fills that are gone or were refilled

    @property
    def empty(self) -> bool:
        return not (self.outline or self.added or self.moved or self.tracks_added or self.tracks_removed
                    or self.vias_added or self.vias_removed or self.zones_added or self.zones_refilled
                    or self.zones_removed)

    @property
    def routed_nets(self) -> list[str]:
        nets = {t.net for t in self.tracks_added} | {v.net for v in self.vias_added if self.tracks_added}
        return sorted(net for net in nets if net)

    def region(self, prev: BoardState, cur: BoardState) -> Box | None:
        boxes: list[Box] = []
        for t in self.tracks_added + self.tracks_removed:
            boxes.append((min(t.a[0], t.b[0]), min(t.a[1], t.b[1]), max(t.a[0], t.b[0]), max(t.a[1], t.b[1])))
        for v in self.vias_added + self.vias_removed:
            boxes.append((v.x - v.size, v.y - v.size, v.x + v.size, v.y + v.size))
        for ref in self.moved:
            boxes += [prev.footprint_box(ref), cur.footprint_box(ref)]
        for ref in self.added:
            boxes.append(cur.footprint_box(ref))
        refilled = {(z.layer, z.net) for z in self.zones_refilled}
        for zone in self.zones_added + [z for z in self.zones_removed if (z.layer, z.net) not in refilled]:
            points = [p for poly in zone.polygons for p in poly]
            boxes.append((min(p[0] for p in points), min(p[1] for p in points),
                          max(p[0] for p in points), max(p[1] for p in points)))
        if self.outline:
            box = cur.bounds()
            if box:
                boxes.append(box)
        return union(boxes)


def _outline_key(state: BoardState) -> tuple[Any, ...]:
    """Outline identity at 0.01 mm: arc sampling differs between saves of the same outline."""
    def area(poly: tuple[Pt, ...]) -> float:
        return abs(sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1]))) / 2
    box = state.bounds() if state.outline else None
    return (len(state.outline), tuple(round(v, 2) for v in box) if box else None,
            tuple(round(area(poly), 1) for poly in state.outline))


def diff(prev: BoardState | None, cur: BoardState) -> BoardDiff:
    if prev is None:
        prev = BoardState(cur.copper, cur.layer_types, [], {}, [], [], [], [])
    old_tracks = {t.key() for t in prev.tracks}
    new_tracks = {t.key() for t in cur.tracks}
    old_vias = {v.key() for v in prev.vias}
    new_vias = {v.key() for v in cur.vias}
    old_zones = {z.key() for z in prev.zones}
    old_pours = {(z.layer, z.net) for z in prev.zones}
    new_zones = {z.key() for z in cur.zones}
    moved = [ref for ref, fp in cur.footprints.items() if ref in prev.footprints and
             (abs(fp.x - prev.footprints[ref].x) > 1e-3 or abs(fp.y - prev.footprints[ref].y) > 1e-3
              or abs(fp.rot - prev.footprints[ref].rot) > 1e-3)]
    return BoardDiff(
        outline=_outline_key(prev) != _outline_key(cur),
        added=[ref for ref in cur.footprints if ref not in prev.footprints],
        moved=moved,
        tracks_added=[t for t in cur.tracks if t.key() not in old_tracks],
        tracks_removed=[t for t in prev.tracks if t.key() not in new_tracks],
        vias_added=[v for v in cur.vias if v.key() not in old_vias],
        vias_removed=[v for v in prev.vias if v.key() not in new_vias],
        zones_added=[z for z in cur.zones if (z.layer, z.net) not in old_pours],
        zones_refilled=[z for z in cur.zones if z.key() not in old_zones and (z.layer, z.net) in old_pours],
        zones_removed=[z for z in prev.zones if z.key() not in new_zones],
    )


# ------------------------------------------------------------------ connectivity

def _inside_pad(state: BoardState, pad: Pad, point: Pt, poses: dict[str, Pose] | None,
                grow: float = 0.02) -> bool:
    x, y, rot = state.pad_at(pad, poses)
    dx, dy = rotate(point[0] - x, point[1] - y, -rot)
    return abs(dx) <= pad.size[0] / 2 + grow and abs(dy) <= pad.size[1] / 2 + grow


def _seg_dist(p: Pt, a: Pt, b: Pt) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    length2 = vx * vx + vy * vy
    u = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / length2))
    return math.dist(p, (a[0] + u * vx, a[1] + u * vy))


def _in_poly(point: Pt, poly: tuple[Pt, ...]) -> bool:
    x, y = point
    inside = False
    for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1]):
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def ratsnest(state: BoardState, poses: dict[str, Pose] | None = None,
             tracks: list[Track] | None = None, vias: list[Via] | None = None,
             zones: list[Zone] | None = None) -> list[tuple[str, int, int]]:
    """Unrouted connections as ``(net, pad_index, pad_index)``: a minimum spanning tree between
    the copper islands of each net, joined at their closest pads."""
    tracks = state.tracks if tracks is None else tracks
    vias = state.vias if vias is None else vias
    zones = state.zones if zones is None else zones
    edges: list[tuple[str, int, int]] = []
    by_net: dict[str, list[int]] = {}
    for index, pad in enumerate(state.pads):
        if pad.net and pad.layers:
            by_net.setdefault(pad.net, []).append(index)
    for net, pad_ids in by_net.items():
        if len(pad_ids) < 2:
            continue
        net_tracks = [t for t in tracks if t.net == net]
        net_vias = [v for v in vias if v.net == net]
        net_zones = [z for z in zones if z.net == net]
        n_p, n_t, n_v = len(pad_ids), len(net_tracks), len(net_vias)
        parent = list(range(n_p + n_t + n_v + len(net_zones)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def join(i: int, j: int) -> None:
            parent[find(i)] = find(j)

        if n_t or n_v or net_zones:
            centres = [state.pad_at(state.pads[i], poses)[:2] for i in pad_ids]
            for k, t in enumerate(net_tracks):
                for end in (t.a, t.b):
                    for p, i in enumerate(pad_ids):
                        if t.layer in state.pads[i].layers and _inside_pad(state, state.pads[i], end, poses):
                            join(n_p + k, p)
                    for m, other in enumerate(net_tracks):
                        if m != k and other.layer == t.layer and _seg_dist(end, other.a, other.b) <= other.width / 2 + 0.01:
                            join(n_p + k, n_p + m)
                    for m, v in enumerate(net_vias):
                        if math.dist(end, (v.x, v.y)) <= v.size / 2 + 0.01:
                            join(n_p + k, n_p + n_t + m)
            for m, v in enumerate(net_vias):
                for p, i in enumerate(pad_ids):
                    if _inside_pad(state, state.pads[i], (v.x, v.y), poses):
                        join(n_p + n_t + m, p)
            for z, zone in enumerate(net_zones):
                node = n_p + n_t + n_v + z
                for p, i in enumerate(pad_ids):
                    if zone.layer in state.pads[i].layers and any(_in_poly(centres[p], poly) for poly in zone.polygons):
                        join(node, p)
                for m, v in enumerate(net_vias):
                    if any(_in_poly((v.x, v.y), poly) for poly in zone.polygons):
                        join(node, n_p + n_t + m)
                for k, t in enumerate(net_tracks):
                    if t.layer == zone.layer and any(_in_poly(t.a, poly) for poly in zone.polygons):
                        join(node, n_p + k)
        islands: dict[int, list[int]] = {}
        for p, i in enumerate(pad_ids):
            islands.setdefault(find(p), []).append(i)
        groups = list(islands.values())
        if len(groups) < 2:
            continue
        where = {i: state.pad_at(state.pads[i], poses)[:2] for i in pad_ids}
        tree, rest = [groups[0]], groups[1:]
        while rest:
            best = None
            for g, group in enumerate(rest):
                for i in group:
                    for member in tree:
                        for j in member:
                            d = math.dist(where[i], where[j])
                            if best is None or d < best[0]:
                                best = (d, g, i, j)
            _, g, i, j = best  # type: ignore[misc]
            edges.append((net, j, i))
            tree.append(rest.pop(g))
    return edges


def airwire_length(state: BoardState, edges: list[tuple[str, int, int]],
                   poses: dict[str, Pose] | None = None) -> float:
    return sum(math.dist(state.pad_at(state.pads[i], poses)[:2], state.pad_at(state.pads[j], poses)[:2])
               for _, i, j in edges)


# ------------------------------------------------------------------ draw-on order

@dataclass(frozen=True)
class Stroke:
    track: Track          # oriented in drawing direction
    start: float          # fraction of its net's drawing
    end: float


def strokes(state: BoardState, tracks: list[Track]) -> list[Stroke]:
    """Order a net's new segments as one pen would draw them, from a pad outward."""
    if not tracks:
        return []
    remaining = list(tracks)
    ordered: list[Track] = []
    pad_points = [state.pad_at(p)[:2] for p in state.pads if p.net == tracks[0].net]

    def near_pad(point: Pt) -> float:
        return min((math.dist(point, q) for q in pad_points), default=0.0)

    while remaining:
        seed = min(remaining, key=lambda t: min(near_pad(t.a), near_pad(t.b)))
        start = seed.a if near_pad(seed.a) <= near_pad(seed.b) else seed.b
        stack = [start]
        while stack:
            point = stack[-1]
            nxt = next((t for t in remaining if math.dist(t.a, point) < 0.02 or math.dist(t.b, point) < 0.02), None)
            if nxt is None:
                stack.pop()
                continue
            remaining.remove(nxt)
            oriented = nxt if math.dist(nxt.a, point) < 0.02 else Track(nxt.b, nxt.a, nxt.width, nxt.layer, nxt.net)
            ordered.append(oriented)
            stack.append(oriented.b)
    total = sum(t.length for t in ordered) or 1.0
    out, acc = [], 0.0
    for t in ordered:
        out.append(Stroke(t, acc / total, (acc + t.length) / total))
        acc += t.length
    return out


def via_reveal(vias: list[Via], net_strokes: list[Stroke]) -> dict[Via, float]:
    """When, as a fraction of its net's drawing, each new via appears."""
    reveal = {}
    for via in vias:
        hits = [s.end for s in net_strokes if math.dist(s.track.b, (via.x, via.y)) <= via.size / 2 + 0.02]
        hits += [s.start for s in net_strokes if math.dist(s.track.a, (via.x, via.y)) <= via.size / 2 + 0.02]
        reveal[via] = min(hits) if hits else 1.0
    return reveal


__all__ = ["Pt", "Box", "Pose", "Footprint", "Pad", "Track", "Via", "Zone", "BoardState",
           "BoardDiff", "Stroke", "rotate", "diff", "ratsnest", "airwire_length", "strokes",
           "via_reveal", "union"]
