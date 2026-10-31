"""Whether a stored plan still fits a candidate that changed somewhere else.

A plan is solved against one candidate board.  Binding it to that board's hash alone made every
open plan stale after any apply, so a run had to plan and apply strictly one at a time, even for
nets on opposite sides of the board.  What a plan depends on is local: the objects within reach of
the copper it adds and the footprints it moves, everything on the nets it touches, and the objects
it targets.  Each apply keeps the board it replaced (``snapshots/``, gzipped, bounded), so a plan
whose board hash no longer matches is re-checked by comparing that neighbourhood on the board it
was solved against and on the candidate now.  Design rules and placement constraints are still
bound exactly, and the post-apply DRC and connectivity gates still run on every apply.

The reach is the farthest the plan's rules keep two conductors apart, which the planner stamps as
``context.clearance_reach_mm`` (``RoutingRules.clearance_reach_mm``), or a zone's own clearance if
that is larger.  Every box already holds its conductor's full copper (half widths, via discs,
exact arc extents), so the gap between two boxes is a gap between copper.  A plan without a
stamped reach has no reliable neighbourhood and is bound to its exact board.
"""

from __future__ import annotations

import gzip
import math
from pathlib import Path
from typing import Any

from ..core.geometry import copper_path, pad_world_bbox, path_points
from ..core.hash_utils import canonical_json_sha256, digest_hex
from .pcb_board import read_pcb_graph

SNAPSHOT_DIR = "snapshots"
SNAPSHOT_LIMIT = 24

Box = tuple[float, float, float, float]

_KINDS = ("pads", "tracks", "arcs", "vias", "footprints", "zones", "keepouts", "board_edges")
# Views derived from the whole board, not the objects themselves: zone fill results (the apply
# refills) and footprint placement envelopes (they read every other object's copper).
_DERIVED_KEYS = {"filled", "filled_polygon_count", "filled_polygons", "envelopes",
                 "placement_envelope"}
_COPPER_OPS = {"add_track", "add_arc_track", "add_via"}
_TARGET_OPS = {"remove_track", "remove_arc_track", "remove_via", "update_track_width",
               "set_copper_locked"}
_FOOTPRINT_OPS = {"move_footprint", "rotate_footprint", "place_footprint"}
_NEUTRAL_OPS = {"fill_zones"}


def object_bbox(kind: str, item: dict[str, Any]) -> Box | None:
    """A conservative board-space bounding box of one graph object."""
    if kind == "pads":
        if item.get("position") and item.get("size"):
            return pad_world_bbox(item)
    if kind == "footprints":
        bbox = item.get("bbox")
        if isinstance(bbox, dict):
            keys = ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm")
            if all(isinstance(bbox.get(key), (int, float)) for key in keys):
                return tuple(float(bbox[key]) for key in keys)  # type: ignore[return-value]
        point = item.get("position") or {}
        if point:
            x, y = float(point["x_mm"]), float(point["y_mm"])
            return (x, y, x, y)
    if kind in {"tracks", "arcs"}:
        if isinstance(item.get("start"), dict) and isinstance(item.get("end"), dict):
            radius = float(item.get("width_mm") or 0) / 2
            points = path_points(copper_path(item))
            xs, ys = [point[0] for point in points], [point[1] for point in points]
            return (min(xs) - radius, min(ys) - radius, max(xs) + radius, max(ys) + radius)
    if kind == "vias":
        point, radius = item.get("position") or {}, float(item.get("size_mm") or 0) / 2
        if point:
            x, y = float(point["x_mm"]), float(point["y_mm"])
            return (x - radius, y - radius, x + radius, y + radius)
    outline = item.get("outline")
    if isinstance(outline, list) and outline:
        points = [point for point in outline if isinstance(point, dict) and "x_mm" in point and "y_mm" in point]
        if points:
            xs, ys = [float(point["x_mm"]) for point in points], [float(point["y_mm"]) for point in points]
            return (min(xs), min(ys), max(xs), max(ys))
    return None


def boxes_intersect(left: Box | None, right: Box) -> bool:
    if left is None:
        return False
    return not (left[2] < right[0] or left[0] > right[2] or left[3] < right[1] or left[1] > right[3])


# --- snapshots ---------------------------------------------------------------------------------


def keep_snapshot(root: Path, board: Path, board_sha256: str) -> None:
    """Keep ``board`` (about to be replaced) so plans solved against it can be re-checked."""
    directory = root / SNAPSHOT_DIR
    directory.mkdir(exist_ok=True)
    path = directory / f"{digest_hex(board_sha256)}.kicad_pcb.gz"
    if not path.is_file():
        path.write_bytes(gzip.compress(board.read_bytes(), compresslevel=6))
    kept = sorted(directory.glob("*.kicad_pcb.gz"), key=lambda item: item.stat().st_mtime)
    for stale in kept[:-SNAPSHOT_LIMIT]:
        stale.unlink(missing_ok=True)


def _snapshot_graph(root: Path, board_sha256: str) -> dict[str, Any] | None:
    path = root / SNAPSHOT_DIR / f"{digest_hex(board_sha256)}.kicad_pcb.gz"
    if not path.is_file():
        return None
    scratch = root / SNAPSHOT_DIR / f"{digest_hex(board_sha256)}.kicad_pcb"
    scratch.write_bytes(gzip.decompress(path.read_bytes()))
    try:
        return read_pcb_graph(scratch)
    finally:
        scratch.unlink(missing_ok=True)


# --- neighbourhood -----------------------------------------------------------------------------


def _xy(value: Any) -> tuple[float, float]:
    return float(value[0]), float(value[1])


def _grow(box: Box, margin: float) -> Box:
    return (box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin)


def _find(graph: dict[str, Any], target: dict[str, Any], kinds: tuple[str, ...]
          ) -> tuple[str, dict[str, Any]] | None:
    wanted = {str(target.get(key)) for key in ("object_id", "kicad_uuid") if target.get(key)}
    for kind in kinds:
        for item in graph["objects"].get(kind, []):
            if str(item.get("object_id")) in wanted or str(item.get("kicad_uuid")) in wanted:
                return kind, item
    return None


def plan_neighbourhood(operations: list[dict[str, Any]], graph: dict[str, Any], reach_mm: float
                       ) -> dict[str, Any] | None:
    """The boxes, nets and objects a plan's operations depend on, or None when not local.

    ``graph`` is the board the plan was solved against and ``reach_mm`` how far its rules keep
    copper apart.  An operation this cannot bound (zones, outline, keepouts) makes the plan
    depend on the whole board.
    """
    boxes: list[Box] = []
    nets: set[int] = set()
    targets: set[str] = set()
    for operation in operations:
        kind = operation.get("op")
        arguments = operation.get("arguments") or {}
        target = operation.get("target") or {}
        if kind in _NEUTRAL_OPS:
            continue
        if kind in _COPPER_OPS:
            if kind == "add_via":
                x, y = _xy(arguments["at"])
                radius = float(arguments["size_mm"]) / 2
                boxes.append((x - radius, y - radius, x + radius, y + radius))
            else:
                wire = {key: dict(zip(("x_mm", "y_mm"), _xy(arguments[key])))
                        for key in ("start", "mid", "end") if key in arguments}
                box = object_bbox("arcs", {**wire, "width_mm": arguments.get("width_mm")})
                if box is None:
                    return None
                boxes.append(box)
            if arguments.get("net") is not None:
                nets.add(int(arguments["net"]))
        elif kind in _TARGET_OPS or kind in _FOOTPRINT_OPS:
            found = _find(graph, target, ("footprints",) if kind in _FOOTPRINT_OPS
                          else ("tracks", "arcs", "vias"))
            if found is None:
                return None
            object_kind, item = found
            box = object_bbox(object_kind, item)
            if box is None:
                return None
            targets.add(str(item["object_id"]))
            boxes.append(box)
            if object_kind == "footprints":
                # Wherever the footprint lands and however it turns, it stays within its
                # half-diagonal of the new origin.
                origin = item["position"]
                position = arguments.get("position")
                x, y = (_xy(position) if position is not None
                        else (float(origin["x_mm"]), float(origin["y_mm"])))
                reach = math.hypot(box[2] - box[0], box[3] - box[1]) / 2 + math.hypot(
                    float(origin["x_mm"]) - (box[0] + box[2]) / 2,
                    float(origin["y_mm"]) - (box[1] + box[3]) / 2)
                boxes.append((x - reach, y - reach, x + reach, y + reach))
                nets.update(int(pad["net"]) for pad in graph["objects"].get("pads", [])
                            if pad.get("footprint_id") == item["object_id"] and pad.get("net"))
            elif item.get("net") is not None:
                nets.add(int(item["net"]))
        else:
            return None
    nets.discard(0)
    return {"boxes": [_grow(box, reach_mm) for box in boxes], "nets": nets, "targets": targets}


def neighbourhood_digest(graph: dict[str, Any], neighbourhood: dict[str, Any]) -> str:
    """Hash every object of ``graph`` that a plan with ``neighbourhood`` depends on."""
    rows = []
    for kind in _KINDS:
        for item in graph["objects"].get(kind, []):
            box = object_bbox(kind, item)
            if (str(item.get("object_id")) in neighbourhood["targets"]
                    or (kind != "footprints" and item.get("net") in neighbourhood["nets"])
                    or any(boxes_intersect(box, region) for region in neighbourhood["boxes"])):
                rows.append([kind, {key: value for key, value in item.items()
                                    if key not in _DERIVED_KEYS}])
    rows.sort(key=canonical_json_sha256)
    return canonical_json_sha256(rows)


def _zone_clearance(graph: dict[str, Any]) -> float:
    """The largest clearance a zone of ``graph`` keeps for itself."""
    return max((float(zone.get("clearance_mm") or 0.0) for zone in graph["objects"].get("zones", [])),
               default=0.0)


def plan_fits_candidate(root: Path, plan: dict[str, Any], candidate: Path) -> bool:
    """Whether everything ``plan`` depends on is unchanged between its board and ``candidate``."""
    context = plan.get("context") or {}
    planned, reach = context.get("board_hash"), context.get("clearance_reach_mm")
    if (not planned or isinstance(reach, bool) or not isinstance(reach, (int, float))
            or not math.isfinite(reach) or reach < 0):
        return False
    before = _snapshot_graph(root, str(planned))
    if before is None:
        return False
    after = read_pcb_graph(candidate)
    operations = [*(plan.get("ripup_operations") or []), *(plan.get("operations") or [])]
    neighbourhood = plan_neighbourhood(
        operations, before, max(float(reach), _zone_clearance(before), _zone_clearance(after)))
    if neighbourhood is None:
        return False
    return neighbourhood_digest(before, neighbourhood) == neighbourhood_digest(after, neighbourhood)


__all__ = ["boxes_intersect", "keep_snapshot", "neighbourhood_digest", "object_bbox",
           "plan_fits_candidate", "plan_neighbourhood"]
