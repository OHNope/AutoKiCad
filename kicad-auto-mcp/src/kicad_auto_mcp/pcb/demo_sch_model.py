"""Schematic states for demo videos: every drawn object of the root sheet with its identity and
extent, and the diff between two recorded states.

The diff is the evidence the camera works from: objects that appeared or changed are where the
story is, objects that kept their identity but moved are moves (grouped by displacement, so a
block that moved as one is one move), and objects that disappeared are only context.
Extents are millimetres on the sheet, from the calibrated geometry in ``sch.symbol_geometry``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.sexpr_lite import child, tag
from ..sch.schematic import load
from ..sch.symbol_geometry import label_box, placed_symbol_geometry, union

Box = tuple[float, float, float, float]
_POINT_RADIUS = {"junction": 0.8, "no_connect": 0.8, "text": 2.5}
_LABELS = {"label", "global_label", "hierarchical_label"}


@dataclass(frozen=True)
class Item:
    uuid: str
    kind: str
    box: Box
    anchor: tuple[float, float]
    look: tuple[Any, ...]            # what it shows, apart from where


@dataclass(frozen=True)
class Move:
    dx: float
    dy: float
    old: Box
    new: Box
    uuids: tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.uuids)


@dataclass
class SheetDiff:
    added: list[Item]
    removed: list[Item]
    changed: list[Item]              # same object drawn differently (rotated, fields moved, ...)
    moves: list[Move]

    @property
    def amount(self) -> int:
        return len(self.added) + len(self.removed) + len(self.changed) + sum(m.count for m in self.moves)


def _xy(node: list[Any] | None) -> tuple[float, float] | None:
    return (float(node[1]), float(node[2])) if node and len(node) > 2 else None


def _uuid(node: list[Any]) -> str | None:
    found = child(node, "uuid")
    return str(found[1]) if found and len(found) > 1 else None


def items(sheet: Path) -> dict[str, Item]:
    """Every drawn object of a sheet that has an identity, keyed by uuid."""
    root = load(sheet)
    out: dict[str, Item] = {}
    pose = {}                                     # orientation is part of how a symbol looks
    for node in root[1:]:
        if isinstance(node, list) and node and tag(node[0]) == "symbol" and _uuid(node):
            at, mirror = child(node, "at"), child(node, "mirror")
            pose[_uuid(node)] = (float(at[3]) if at and len(at) > 3 else 0.0,
                                 str(mirror[1]) if mirror and len(mirror) > 1 else "")
    for symbol in placed_symbol_geometry(root):
        if not symbol["uuid"]:
            continue
        fields = tuple((f["name"], f["text"], f["box"]) for f in symbol["fields"])
        box = union([symbol["extent"], *(f["box"] for f in symbol["fields"])])
        out[symbol["uuid"]] = Item(symbol["uuid"], "symbol", box, tuple(symbol["position"]),
                                   (symbol["lib_id"], symbol["reference"], pose.get(symbol["uuid"]),
                                    tuple((name, text) for name, text, _ in fields)))
    for node in root[1:]:
        if not isinstance(node, list) or not node:
            continue
        kind, uuid = tag(node[0]), _uuid(node)
        if not uuid:
            continue
        if kind in ("wire", "bus"):
            pts = child(node, "pts")
            points = [_xy(p) for p in pts[1:]] if pts else []
            points = [p for p in points if p]
            if points:
                xs, ys = [p[0] for p in points], [p[1] for p in points]
                out[uuid] = Item(uuid, kind, (min(xs) - 0.3, min(ys) - 0.3, max(xs) + 0.3, max(ys) + 0.3),
                                 points[0], (len(points),))
        elif kind in _LABELS:
            box = label_box(node)
            at = _xy(child(node, "at"))
            if box and at:
                out[uuid] = Item(uuid, kind, box, at, (str(node[1]),))
        elif kind == "rectangle":
            start, end = _xy(child(node, "start")), _xy(child(node, "end"))
            if start and end:
                out[uuid] = Item(uuid, kind, (min(start[0], end[0]), min(start[1], end[1]),
                                              max(start[0], end[0]), max(start[1], end[1])), start,
                                 (round(abs(end[0] - start[0]), 2), round(abs(end[1] - start[1]), 2)))
        elif kind in _POINT_RADIUS:
            at = _xy(child(node, "at"))
            if at:
                r = _POINT_RADIUS[kind]
                look = (str(node[1]),) if kind == "text" and len(node) > 1 else ()
                out[uuid] = Item(uuid, kind, (at[0] - r, at[1] - r, at[0] + r, at[1] + r), at, look)
    return out


def diff(prev: dict[str, Item], cur: dict[str, Item]) -> SheetDiff:
    added = [item for key, item in cur.items() if key not in prev]
    removed = [item for key, item in prev.items() if key not in cur]
    changed, shifted = [], {}
    for key in prev.keys() & cur.keys():
        a, b = prev[key], cur[key]
        dx, dy = round(b.anchor[0] - a.anchor[0], 2), round(b.anchor[1] - a.anchor[1], 2)
        if (dx or dy) and a.look == b.look:      # same drawing, somewhere else: a move
            shifted.setdefault((dx, dy), []).append((a, b))
        elif dx or dy or a.box != b.box or a.look != b.look:
            changed.append(b)
    moves = [Move(dx, dy, union([a.box for a, _ in pairs]), union([b.box for _, b in pairs]),
                  tuple(b.uuid for _, b in pairs)) for (dx, dy), pairs in shifted.items()]
    return SheetDiff(added, removed, changed, moves)


__all__ = ["Item", "Move", "SheetDiff", "items", "diff"]
