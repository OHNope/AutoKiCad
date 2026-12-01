from __future__ import annotations

import heapq
import math
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from .block_geometry import Box, _union, native_groups, resolve_rigid_block_scope
from .edits import PAPER_SIZES_MM, _same_point, _same_segment, _wire_segment
from .pins import list_sheet_pin_locations
from .presentation import _symbol_boxes
from .schematic import load, read_sheet_graph
from .shared_rail_split import shared_rail_split_operations
from ..core.sexpr_lite import child as _first, tag as _tag
from ..core.geometry import point_on_segment


GRID = 1.27


def _snap(value: float) -> float:
    return round(round(float(value) / GRID) * GRID, 4)


def _symbols(path: Path, members: list[str]) -> list[dict[str, Any]]:
    by_ref = {item["reference"]: item for item in read_sheet_graph(path)["symbols"] if not item["is_power_symbol"]}
    missing = sorted(set(members) - by_ref.keys())
    if missing:
        raise ValueError(f"unknown block members: {missing}")
    if len(set(members)) != len(members):
        raise ValueError("block members must be unique")
    return [by_ref[ref] for ref in members]


def layout_operations(path: Path, members: list[str], flow: str = "left_to_right",
                      origin: list[float] | None = None, spacing: float = 20.32) -> list[dict[str, Any]]:
    symbols = _symbols(path, members)
    if flow not in {"left_to_right", "right_to_left", "top_to_bottom", "bottom_to_top"}:
        raise ValueError("unsupported flow")
    spacing = _snap(max(float(spacing), GRID))
    if origin is None:
        origin = [min(item["position"][0] for item in symbols), min(item["position"][1] for item in symbols)]
    x0, y0 = _snap(origin[0]), _snap(origin[1])
    horizontal = flow in {"left_to_right", "right_to_left"}
    sign = -1 if flow in {"right_to_left", "bottom_to_top"} else 1
    operations = []
    for index, symbol in enumerate(symbols):
        position = [x0 + sign * spacing * index, y0] if horizontal else [x0, y0 + sign * spacing * index]
        operations.append({"op": "transform_symbol", "target": symbol["mcp_ref"], "arguments": {"position": [_snap(position[0]), _snap(position[1])]}})
    return operations


def align_operations(path: Path, members: list[str], axis: str, coordinate: float | None = None) -> list[dict[str, Any]]:
    symbols = _symbols(path, members)
    if axis not in {"x", "y"}:
        raise ValueError("axis must be x or y")
    index = 0 if axis == "x" else 1
    target = _snap(coordinate if coordinate is not None else sum(item["position"][index] for item in symbols) / len(symbols))
    return [{"op": "transform_symbol", "target": item["mcp_ref"], "arguments": {"position": [target, item["position"][1]] if axis == "x" else [item["position"][0], target]}} for item in symbols]


def distribute_operations(path: Path, members: list[str], axis: str, spacing: float | None = None) -> list[dict[str, Any]]:
    symbols = _symbols(path, members)
    if axis not in {"x", "y"}:
        raise ValueError("axis must be x or y")
    index = 0 if axis == "x" else 1
    ordered = sorted(symbols, key=lambda item: (item["position"][index], item["reference"]))
    if len(ordered) < 2:
        return []
    step = _snap(spacing) if spacing is not None else _snap((ordered[-1]["position"][index] - ordered[0]["position"][index]) / (len(ordered) - 1))
    if step < GRID:
        raise ValueError("spacing must be at least one grid step")
    start = ordered[0]["position"][index]
    result = []
    for offset, item in enumerate(ordered):
        position = list(item["position"])
        position[index] = _snap(start + offset * step)
        result.append({"op": "transform_symbol", "target": item["mcp_ref"], "arguments": {"position": position}})
    return result


def frame_geometry(path: Path, members: list[str], padding: float = 10.16,
                   symbol_half_extent: float = 7.62, title_gap: float = 5.08,
                   scope: dict[str, Any] | None = None) -> dict[str, list[float]]:
    """Fit presentation graphics to the resolved rigid closure, not just symbols."""
    if scope is not None:
        envelopes = [scope["envelope"]]
        if isinstance(scope.get("content_envelope"), list):
            envelopes.append(scope["content_envelope"])
        left = min(float(box[0]) for box in envelopes)
        top = min(float(box[1]) for box in envelopes)
        right = max(float(box[2]) for box in envelopes)
        bottom = max(float(box[3]) for box in envelopes)
        # Frame bounds must expand outward on the KiCad grid; nearest-grid rounding can clip
        # a long label or an NC marker by half a grid step.
        lower = lambda value: round(math.floor(float(value) / GRID) * GRID, 4)
        upper = lambda value: round(math.ceil(float(value) / GRID) * GRID, 4)
        start, end = [lower(left), lower(top)], [upper(right), upper(bottom)]
        return {"start": start, "end": end,
                "title_position": [_snap(start[0] + GRID), _snap(start[1] + 2 * GRID)]}
    symbols = _symbols(path, members)
    padding, extent = _snap(padding), _snap(symbol_half_extent)
    pins = [pin for pin in list_sheet_pin_locations(path) if pin["reference"] in members]
    points = [item["position"] for item in symbols] + [pin["position"] for pin in pins]
    left = min(point[0] for point in points) - extent - padding
    right = max(point[0] for point in points) + extent + padding
    top = min(point[1] for point in points) - extent - padding - _snap(title_gap)
    bottom = max(point[1] for point in points) + extent + padding
    start, end = [_snap(left), _snap(top)], [_snap(right), _snap(bottom)]
    return {"start": start, "end": end, "title_position": [_snap(start[0] + GRID), _snap(start[1] + 2 * GRID)]}


def scoped_block_operations(path: Path, block_id: str, title: str, members: list[str],
                            padding: float = 10.16, minimum_gap: float = 5.08,
                            style: str = "frame") -> dict[str, Any]:
    """Create one group over a frozen rigid scope, optionally adding title/frame graphics."""
    if style not in {"title_only", "frame", "group_only"}:
        raise ValueError("style must be title_only, frame or group_only")
    if not block_id or (style != "group_only" and not title):
        raise ValueError("block_id and a title for the selected style are required")
    scope = resolve_rigid_block_scope(path, members, block_id=block_id,
                                      padding=max(float(padding), 0.0))
    graph = read_sheet_graph(path)
    symbol_uuids = [str(item["uuid"]) for item in graph["symbols"]
                    if item["reference"] in scope["movable_references"] and item.get("uuid")]
    if len(symbol_uuids) != len(scope["movable_references"]):
        raise ValueError("every rigid-scope symbol requires a UUID before grouping")
    object_uuids = [object_uuid for kind, values in scope["selectors"].items()
                    if kind != "symbols" for object_uuid in values]
    existing_groups = native_groups(load(path), block_id)
    if len(existing_groups) > 1:
        raise ValueError(f"multiple native KiCad groups named {block_id}")
    operations: list[dict[str, Any]] = []
    graphic_uuids: list[str] = []
    geometry = frame_geometry(path, members, padding, scope=scope)
    existing_group = existing_groups[0] if existing_groups else None
    existing = existing_group["members"] if existing_group else set()
    graph_graphics = {str(item["uuid"]) for item in [*graph["texts"], *graph["rectangles"]] if item.get("uuid")}
    existing_graphics = existing.intersection(graph_graphics)
    required_scope = set(symbol_uuids).union(object_uuids)
    has_frame = bool(existing.intersection({str(item["uuid"]) for item in graph["rectangles"] if item.get("uuid")}))
    has_title = bool(existing.intersection({str(item["uuid"]) for item in graph["texts"] if item.get("uuid")}))
    if existing and required_scope.issubset(existing) and (style == "group_only" or
            (style == "title_only" and has_title) or (style == "frame" and has_frame and has_title)):
        return {"operations": [], "scope": scope, "style": style, "geometry": geometry,
                "group_members": sorted(existing), "minimum_gap": float(minimum_gap),
                "idempotent": True}
    if style == "frame" and not has_frame:
        frame_uuid = str(uuid.uuid4())
        operations.append({"op": "add_rectangle", "arguments": {
            "start": geometry["start"], "end": geometry["end"], "uuid": frame_uuid,
        }})
        graphic_uuids.append(frame_uuid)
    if style in {"title_only", "frame"} and not has_title:
        title_uuid = str(uuid.uuid4())
        operations.append({"op": "add_text", "arguments": {
            "text": title, "position": geometry["title_position"], "size": 1.27,
            "uuid": title_uuid,
        }})
        graphic_uuids.append(title_uuid)
    group_members = list(dict.fromkeys([*symbol_uuids, *object_uuids, *existing_graphics, *graphic_uuids]))
    if existing_group:
        if not existing_group["uuid"]:
            raise ValueError("existing native KiCad group requires a UUID for CAS update")
        operations.append({
            "op": "replace_group_members", "target": {"uuid": existing_group["uuid"]},
            "arguments": {"expected_members": sorted(existing), "members": group_members},
        })
    else:
        operations.append({"op": "add_group", "arguments": {
            "name": block_id, "members": group_members,
        }})
    return {"operations": operations, "scope": scope, "style": style,
            "geometry": geometry, "group_members": group_members,
            "minimum_gap": float(minimum_gap)}


def validate_block_regions(path: Path, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate AI-defined top-level blocks without moving their members; return their frames."""
    if not blocks:
        raise ValueError("at least one block is required")
    seen_members: set[str] = set()
    placements: list[dict[str, Any]] = []
    for block in blocks:
        block_level = block.get("block_level", "top_level")
        if block_level == "subfunction":
            if not block.get("parent_block_id"):
                raise ValueError("subfunction block requires parent_block_id")
            # Child metadata is laid out inside its parent closure and never competes for a
            # whole-sheet region or a peer visual frame.
            continue
        if block_level != "top_level":
            raise ValueError("block_level must be top_level or subfunction")
        block_id = str(block.get("block_id", "")).strip()
        members = block.get("members")
        if not block_id or not isinstance(members, list) or not members:
            raise ValueError("every block needs block_id and non-empty members")
        duplicates = seen_members.intersection(members)
        if duplicates:
            raise ValueError(f"members may belong to only one packed block: {sorted(duplicates)}")
        seen_members.update(members)
        _symbols(path, members)
        placements.append({"block_id": block_id, "members": members,
                           "frame": frame_geometry(path, members, float(block.get("padding", 10.16)))})
    return placements


def wired_block_region_layout_plan(path: Path, blocks: list[dict[str, Any]],
                                   origin: list[float] | None = None,
                                   horizontal_gap: float = 12.7,
                                   vertical_gap: float = 12.7,
                                   sheet_bounds: list[float] | None = None) -> dict[str, Any]:
    """Pack rigid blocks by declared row/order, or wrap rows within the sheet when none has a row."""
    if not blocks:
        raise ValueError("at least one block is required")
    normalized: list[dict[str, Any]] = []
    owned = {kind: set() for kind in ("symbols", "wires", "labels", "junctions", "no_connects", "texts", "rectangles")}
    for index, block in enumerate(blocks):
        block_level = block.get("block_level", "top_level")
        if block_level == "subfunction":
            if not block.get("parent_block_id"):
                raise ValueError("subfunction block requires parent_block_id")
            continue
        if block_level != "top_level":
            raise ValueError("block_level must be top_level or subfunction")
        block_id = str(block.get("block_id", "")).strip()
        members = block.get("members")
        if not block_id or not isinstance(members, list) or not members:
            raise ValueError("every block needs block_id and non-empty members")
        scope = resolve_rigid_block_scope(path, members, block_id=block_id,
                                          padding=float(block.get("padding", 2.54)))
        if scope["conflicts"]:
            raise ValueError(
                f"{block_id}: direct cross-block wires must become boundary labels before reflow"
            )
        for kind, values in scope["selectors"].items():
            duplicates = owned[kind].intersection(values)
            if duplicates:
                raise ValueError(f"rigid block scopes overlap for {kind}: {sorted(duplicates)}")
            owned[kind].update(values)
        # ``translate_schematic_objects`` acts on the frozen selector set, but the
        # public patch-plan contract still needs one normal object reference as its
        # target.  Anchor it to the first user-named member rather than synthesising
        # a block-only locator (which is not a valid ObjectRef in MCP responses).
        anchor = _symbols(path, members)[0]["mcp_ref"]
        normalized.append({"block_id": block_id, "row": block.get("row"),
                           "order": float(block["order"]) if block.get("order") is not None else float(index),
                           "scope": scope, "anchor": anchor, "selectors": scope["selectors"],
                           "envelope": scope["envelope"]})
    split = shared_rail_split_operations(path, [item["scope"] for item in normalized])
    for item in normalized:
        extra = split["added"].get(item["block_id"])
        if extra:
            selectors = item["selectors"]
            item["selectors"] = {**selectors, "symbols": [*selectors["symbols"], *extra["symbols"]],
                                 "wires": [*selectors["wires"], *extra["wires"]]}
            item["envelope"] = list(_union([tuple(item["envelope"]), *extra["boxes"]]))

    x0, y0 = ([_snap(value) for value in origin] if origin is not None else
              [_snap(min(item["envelope"][0] for item in normalized)),
               _snap(min(item["envelope"][1] for item in normalized))])
    if sheet_bounds is not None:
        if len(sheet_bounds) != 4:
            raise ValueError("sheet_bounds must be [left, top, right, bottom]")
        left, top, right, bottom = (float(value) for value in sheet_bounds)
        if left >= right or top >= bottom:
            raise ValueError("sheet_bounds must have positive width and height")
    else:
        left = top = right = bottom = 0.0

    # Explicit rows win; with none given, wrap rows at the usable sheet width.
    row_mode = "explicit" if any(item["row"] is not None for item in normalized) else "auto_wrap"
    if row_mode == "explicit":
        for item in normalized:
            item["row"] = int(item["row"] or 0)
    else:
        wrap_right = right if sheet_bounds is not None else _page_width(path) - _PAGE_MARGIN_MM
        x, row = x0, 0
        for item in sorted(normalized, key=lambda value: (value["order"], value["block_id"])):
            envelope = item["envelope"]
            width = float(envelope[2]) - float(envelope[0])
            if x0 + width > wrap_right + 1e-6:
                raise ValueError(f"{item['block_id']}: block is wider than the sheet "
                                 f"({round(width, 2)} mm from x={x0} past x={wrap_right})")
            if x > x0 and x + width > wrap_right + 1e-6:
                x, row = x0, row + 1
            item["row"] = row
            x = _snap(x + width + float(horizontal_gap))

    operations: list[dict[str, Any]] = list(split["operations"])
    placements: list[dict[str, Any]] = []
    rows: dict[int, list[dict[str, Any]]] = {}
    for item in normalized:
        rows.setdefault(item["row"], []).append(item)
    y = y0
    for row in sorted(rows):
        x, height = x0, 0.0
        for item in sorted(rows[row], key=lambda value: (value["order"], value["block_id"])):
            envelope = item["envelope"]
            width = float(envelope[2]) - float(envelope[0])
            block_height = float(envelope[3]) - float(envelope[1])
            delta = [_snap(x - float(envelope[0])), _snap(y - float(envelope[1]))]
            placed = [float(envelope[0]) + delta[0], float(envelope[1]) + delta[1],
                      float(envelope[2]) + delta[0], float(envelope[3]) + delta[1]]
            if sheet_bounds is not None and (placed[0] < left - 1e-6 or placed[1] < top - 1e-6 or
                                             placed[2] > right + 1e-6 or placed[3] > bottom + 1e-6):
                raise ValueError(f"{item['block_id']}: reflow exceeds sheet_bounds "
                                 f"(row {row}, placed {[round(value, 2) for value in placed]})")
            operations.append({"op": "translate_schematic_objects", "target": item["anchor"], "arguments": {
                "selectors": item["selectors"], "delta": delta,
                "block_id": item["block_id"],
            }})
            placements.append({"block_id": item["block_id"], "row": row, "delta": delta,
                               "object_counts": item["scope"]["counts"]})
            x = _snap(x + width + float(horizontal_gap))
            height = max(height, block_height)
        y = _snap(y + height + float(vertical_gap))
    return {"operations": operations, "placements": placements,
            "obstacle_count": 0, "sheet_bounds": sheet_bounds, "row_mode": row_mode,
            "shared_rail_splits": split["splits"]}


_PAGE_MARGIN_MM = 12.7


def _page_width(path: Path) -> float:
    paper = _first(load(path), "paper")
    size = str(paper[1]) if paper is not None and len(paper) > 1 else "A4"
    return PAPER_SIZES_MM.get(size, PAPER_SIZES_MM["A4"])[0]


def route_operations(wires: list[dict[str, Any]]) -> list[dict[str, Any]]:
    operations = []
    for wire in wires:
        start, end = wire["start"], wire["end"]
        if start == end or (start[0] != end[0] and start[1] != end[1]):
            raise ValueError("block internal wires must be non-zero orthogonal segments")
        operations.append({"op": "add_wire", "arguments": {"start": [_snap(v) for v in start], "end": [_snap(v) for v in end]}})
    return operations


def _resolve_pin(pins: list[dict[str, Any]], reference: str, pin_id: str) -> dict[str, Any]:
    matches = [pin for pin in pins if pin["reference"] == reference and
               (pin["number"] == str(pin_id) or pin["name"] == str(pin_id))]
    if len(matches) != 1:
        raise ValueError(f"pin target must resolve exactly once: {reference}/{pin_id}")
    return matches[0]


def local_label_cleanup(path: Path, terminals: list[dict[str, str]], net: str,
                         max_stub_length: float = 5.08) -> list[dict[str, Any]]:
    root, pins = load(path), list_sheet_pin_locations(path)
    operations: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[float, ...]]] = set()
    for terminal in terminals:
        pin = _resolve_pin(pins, terminal["reference"], terminal["pin"])
        point = pin["position"]
        for item in root[1:]:
            if not isinstance(item, list) or not item:
                continue
            tag, at = _tag(item[0]), _first(item, "at")
            if tag not in {"label", "global_label", "hierarchical_label"} or str(item[1]) != net or not at:
                continue
            label_point = [float(at[1]), float(at[2])]
            candidate = None
            if _same_point(tuple(point), tuple(label_point)):
                candidate = None
            else:
                for wire in root[1:]:
                    if not isinstance(wire, list):
                        continue
                    segment = _wire_segment(wire)
                    if not segment or not _same_segment(segment, (tuple(point), tuple(label_point))):
                        continue
                    length = abs(point[0] - label_point[0]) + abs(point[1] - label_point[1])
                    if length <= max_stub_length and (point[0] == label_point[0] or point[1] == label_point[1]):
                        candidate = segment
                        break
                if candidate is None:
                    continue
            label_key = ("label", tuple(label_point))
            if label_key not in seen:
                operations.append({"op": "delete_label", "target": {"locator": {"text": net, "position": label_point}}})
                seen.add(label_key)
            if candidate:
                wire_key = ("wire", tuple(candidate[0] + candidate[1]))
                if wire_key not in seen:
                    operations.append({"op": "delete_wire", "target": {"locator": {"start": list(candidate[0]), "end": list(candidate[1])}}})
                    seen.add(wire_key)
    return operations


def _orthogonal_tree(points: list[list[float]], outward_angle: float,
                     corridor: float = 2.54,
                     terminal_angles: list[float] | None = None,
                     obstacles: list[tuple[float, float, float, float]] | None = None) -> list[dict[str, Any]]:
    if len(points) < 2:
        raise ValueError("a local net requires at least two terminals")
    angles = terminal_angles or [outward_angle] * len(points)
    if len(angles) != len(points):
        raise ValueError("terminal_angles must match local-net terminals")

    def outward(point: list[float], angle: float) -> list[float]:
        angle = int(angle) % 360
        delta = {0: (corridor, 0.0), 90: (0.0, -corridor),
                 180: (-corridor, 0.0), 270: (0.0, corridor)}.get(angle)
        if delta is None:
            raise ValueError(f"pin outward angle must be cardinal: {angle}")
        return [_snap(point[0] + delta[0]), _snap(point[1] + delta[1])]

    exits = [outward(point, angle) for point, angle in zip(points, angles)]
    segments: list[tuple[list[float], list[float]]] = []
    segments.extend((point, exit_point) for point, exit_point in zip(points, exits))

    blocked_boxes = obstacles or []

    def blocked(point: tuple[float, float], allowed: set[tuple[float, float]]) -> bool:
        if point in allowed:
            return False
        return any(box[0] < point[0] < box[2] and box[1] < point[1] < box[3]
                   for box in blocked_boxes)

    def find_path(start: list[float], targets: set[tuple[float, float]]) -> list[list[float]]:
        start_key = (_snap(start[0]), _snap(start[1]))
        if start_key in targets:
            return [list(start_key)]
        relevant = [box for box in blocked_boxes
                    if min([start_key[0]] + [item[0] for item in targets]) - 20.32 <= box[2] and
                    max([start_key[0]] + [item[0] for item in targets]) + 20.32 >= box[0] and
                    min([start_key[1]] + [item[1] for item in targets]) - 20.32 <= box[3] and
                    max([start_key[1]] + [item[1] for item in targets]) + 20.32 >= box[1]]
        xs = [start_key[0]] + [item[0] for item in targets] + [value for box in relevant for value in (box[0], box[2])]
        ys = [start_key[1]] + [item[1] for item in targets] + [value for box in relevant for value in (box[1], box[3])]
        bounds = (min(xs) - 10.16, min(ys) - 10.16, max(xs) + 10.16, max(ys) + 10.16)
        allowed = targets | {start_key}
        directions = ((GRID, 0.0), (0.0, GRID), (-GRID, 0.0), (0.0, -GRID))

        def heuristic(point: tuple[float, float]) -> float:
            return min(abs(point[0] - target[0]) + abs(point[1] - target[1]) for target in targets)

        queue: list[tuple[float, float, float, float]] = [(heuristic(start_key), 0.0, *start_key)]
        costs = {start_key: 0.0}
        previous: dict[tuple[float, float], tuple[float, float]] = {}
        reached = None
        while queue:
            _, cost, x, y = heapq.heappop(queue)
            current = (x, y)
            if cost != costs.get(current):
                continue
            if current in targets:
                reached = current
                break
            for dx, dy in directions:
                neighbor = (_snap(x + dx), _snap(y + dy))
                if not (bounds[0] <= neighbor[0] <= bounds[2] and bounds[1] <= neighbor[1] <= bounds[3]):
                    continue
                if blocked(neighbor, allowed):
                    continue
                new_cost = cost + GRID
                if new_cost + 1e-9 >= costs.get(neighbor, float("inf")):
                    continue
                costs[neighbor] = new_cost
                previous[neighbor] = current
                heapq.heappush(queue, (new_cost + heuristic(neighbor), new_cost, *neighbor))
        if reached is None:
            raise ValueError(f"no obstacle-free orthogonal route from {start_key} to local tree")
        path = [reached]
        while path[-1] != start_key:
            path.append(previous[path[-1]])
        path.reverse()
        return [[item[0], item[1]] for item in path]

    def compress_path(path: list[list[float]]) -> list[list[float]]:
        if len(path) < 3:
            return path
        compressed = [path[0]]
        previous_direction = None
        for index in range(1, len(path)):
            direction = (round(path[index][0] - path[index - 1][0], 4),
                         round(path[index][1] - path[index - 1][1], 4))
            if previous_direction is not None and direction != previous_direction:
                compressed.append(path[index - 1])
            previous_direction = direction
        compressed.append(path[-1])
        return compressed

    tree_nodes = {tuple(exits[0])}
    for exit_point in exits[1:]:
        path = find_path(exit_point, tree_nodes)
        compact = compress_path(path)
        segments.extend((compact[index], compact[index + 1]) for index in range(len(compact) - 1))
        tree_nodes.update(tuple(item) for item in path)

    unique: list[dict[str, Any]] = []
    keys: set[tuple[tuple[float, float], tuple[float, float]]] = set()
    for start, end in segments:
        start, end = [_snap(v) for v in start], [_snap(v) for v in end]
        if start == end:
            continue
        key = tuple(sorted((tuple(start), tuple(end))))
        if key in keys:
            continue
        keys.add(key)
        unique.append({"op": "add_wire", "arguments": {"start": start, "end": end}})
    return unique


def constrained_block_plan(path: Path, anchor: dict[str, str],
                           placement_intents: list[dict[str, Any]],
                           local_nets: list[dict[str, Any]],
                           distance: float = 15.24, lane_spacing: float = 7.62,
                           replace_local_labels: bool = True,
                           allow_rotation: bool = False,
                           avoid_symbol_overlap: bool = False,
                           symbol_clearance: float = 2.54,
                           max_placement_rings: int = 8) -> dict[str, Any]:
    """Compile semantic pin-side intent into deterministic move and wire operations."""
    pins = list_sheet_pin_locations(path)
    symbols = {s["reference"]: s for s in read_sheet_graph(path)["symbols"]}
    anchor_pin = _resolve_pin(pins, anchor["reference"], anchor["pin"])
    cleanup: list[dict[str, Any]] = []
    if replace_local_labels:
        for net in local_nets:
            cleanup.extend(local_label_cleanup(path, net["terminals"], net["net"]))

    moves: list[dict[str, Any]] = []
    deltas: dict[str, tuple[float, float]] = {}
    rotations: dict[str, float] = {}
    transforms: dict[str, tuple[list[float], float]] = {}
    boxes = {item["reference"]: item["box"] for item in _symbol_boxes(path)}
    movable = {str(intent.get("reference", "")) for intent in placement_intents}
    occupied = [box for reference, box in boxes.items() if reference not in movable]

    def transformed_pin(pin: dict[str, Any], center: list[float], angle: float) -> tuple[list[float], float]:
        symbol = symbols[pin["reference"]]
        old_center = symbol["position"]
        old_angle = float(symbol.get("angle", 0.0))
        delta = math.radians(-(angle - old_angle))
        dx, dy = pin["position"][0] - old_center[0], pin["position"][1] - old_center[1]
        rotated = [dx * math.cos(delta) - dy * math.sin(delta),
                   dx * math.sin(delta) + dy * math.cos(delta)]
        return ([_snap(center[0] + rotated[0]), _snap(center[1] + rotated[1])],
                (float(pin["outward_angle"]) + angle - old_angle) % 360)

    def current_pin(pin: dict[str, Any]) -> tuple[list[float], float]:
        transform = transforms.get(pin["reference"])
        if transform is None:
            return list(pin["position"]), float(pin["outward_angle"])
        return transformed_pin(pin, transform[0], transform[1])

    def candidate_box(reference: str, center: list[float], angle: float) -> Box:
        old = boxes.get(reference)
        if old is None:
            return center[0] - 2.54, center[1] - 2.54, center[0] + 2.54, center[1] + 2.54
        half_x = (old[2] - old[0]) / 2
        half_y = (old[3] - old[1]) / 2
        old_angle = float(symbols[reference].get("angle", 0.0))
        if round((angle - old_angle) / 90) % 2:
            half_x, half_y = half_y, half_x
        return center[0] - half_x, center[1] - half_y, center[0] + half_x, center[1] + half_y

    def overlaps(box: Box) -> bool:
        gap = max(0.0, float(symbol_clearance))
        return any(not (box[2] + gap <= other[0] or other[2] + gap <= box[0] or
                           box[3] + gap <= other[1] or other[3] + gap <= box[1])
                   for other in occupied)

    for index, intent in enumerate(placement_intents):
        reference = intent["reference"]
        if reference == anchor["reference"] or reference not in symbols:
            raise ValueError(f"invalid dependent reference: {reference}")
        served = _resolve_pin(pins, intent.get("served_reference", anchor["reference"]), intent.get("served_pin", anchor["pin"]))
        terminal = _resolve_pin(pins, reference, intent["terminal_pin"])
        side = intent["side"]
        if side not in {"left", "right", "above", "below"}:
            raise ValueError(f"unsupported side: {side}")
        order = float(intent.get("order", index))
        d = _snap(float(intent.get("distance", distance)))
        lane_step = _snap(float(intent.get("lane_spacing", lane_spacing)))
        center = list(symbols[reference]["position"])
        old_angle = float(symbols[reference].get("angle", 0.0))
        served_position, served_angle = current_pin(served)
        preferred_angle = (old_angle + served_angle + 180.0 -
                           float(terminal["outward_angle"])) % 360
        angles = [old_angle]
        if allow_rotation:
            angles = list(dict.fromkeys(
                round(value % 360, 4)
                for value in (preferred_angle, old_angle, old_angle + 90,
                              old_angle + 180, old_angle + 270)
            ))
        new_center: list[float] | None = None
        new_angle = old_angle
        for ring in range(max(0, int(max_placement_rings)) + 1):
            lane_indices = [0] if ring == 0 else [ring, -ring]
            for lane_index in lane_indices:
                lane = _snap((order + lane_index) * lane_step)
                radial = _snap(d + ring * lane_step)
                target_pin = {
                    "left": [_snap(served_position[0] - radial), _snap(served_position[1] + lane)],
                    "right": [_snap(served_position[0] + radial), _snap(served_position[1] + lane)],
                    "above": [_snap(served_position[0] + lane), _snap(served_position[1] - radial)],
                    "below": [_snap(served_position[0] + lane), _snap(served_position[1] + radial)],
                }[side]
                for candidate_angle in angles:
                    terminal_at_origin, _ = transformed_pin(terminal, center, candidate_angle)
                    candidate_center = [
                        _snap(center[0] + target_pin[0] - terminal_at_origin[0]),
                        _snap(center[1] + target_pin[1] - terminal_at_origin[1]),
                    ]
                    if avoid_symbol_overlap and overlaps(
                            candidate_box(reference, candidate_center, candidate_angle)):
                        continue
                    new_center, new_angle = candidate_center, candidate_angle
                    break
                if new_center is not None:
                    break
            if new_center is not None:
                break
        if new_center is None:
            raise ValueError(
                f"no non-overlapping placement candidate for {reference} "
                f"within {max_placement_rings} grid rings"
            )
        deltas[reference] = (new_center[0] - center[0], new_center[1] - center[1])
        rotations[reference] = new_angle
        transforms[reference] = (new_center, new_angle)
        occupied.append(candidate_box(reference, new_center, new_angle))
        arguments: dict[str, Any] = {"position": new_center}
        if new_angle != old_angle:
            arguments["angle"] = new_angle
        moves.append({"op": "transform_symbol", "target": symbols[reference]["mcp_ref"],
                      "arguments": arguments})

    routes: list[dict[str, Any]] = []
    route_evidence: list[dict[str, Any]] = []
    route_obstacles = [(
        box[0] - 0.635, box[1] - 0.635, box[2] + 0.635, box[3] + 0.635,
    ) for box in occupied]
    for net in local_nets:
        resolved = [_resolve_pin(pins, item["reference"], item["pin"]) for item in net["terminals"]]
        primary_index = int(net.get("primary_terminal", 0))
        primary = resolved[primary_index]
        resolved = [primary] + resolved[:primary_index] + resolved[primary_index + 1:]
        points = []
        angles = []
        for pin in resolved:
            position, outward = current_pin(pin)
            points.append(position)
            angles.append(outward)
        net_routes = _orthogonal_tree(points, primary["outward_angle"],
                                      float(net.get("corridor", 2.54)), angles,
                                      route_obstacles if avoid_symbol_overlap else [])
        routes.extend(net_routes)
        annotation = None
        if replace_local_labels and bool(net.get("preserve_net_name", True)) and net_routes:
            annotation = list(net_routes[0]["arguments"]["end"])
            routes.append({"op": "add_label", "arguments": {
                "text": net["net"], "position": annotation,
                "angle": primary["outward_angle"], "label_type": net.get("label_type", "label"),
            }})
        route_evidence.append({"net": net["net"], "terminals": points,
                               "primary": {"reference": primary["reference"], "pin": primary["number"]},
                               "segments": [op["arguments"] for op in net_routes],
                               "name_annotation": annotation})
    return {"operations": cleanup + moves + routes, "placements": deltas,
            "rotations": rotations, "routes": route_evidence, "anchor": anchor_pin}


def _required_pin_key(item: dict[str, Any]) -> tuple[str, str]:
    """Accept a canonical pin mcp_ref while retaining the v1 flat pin reference."""
    target = item.get("mcp_ref", item)
    if not isinstance(target, dict):
        raise ValueError("required pin must be an object or pin mcp_ref")
    if target.get("kind") not in {None, "pin"}:
        raise ValueError("required pin mcp_ref must have kind=pin")
    locator = target.get("locator", target)
    if not isinstance(locator, dict):
        raise ValueError("required pin locator must be an object")
    reference = str(locator.get("reference") or "").strip()
    pin = str(locator.get("pin_number") or locator.get("pin") or "").strip()
    if not reference or not pin:
        raise ValueError("required pin needs locator.reference and locator.pin_number")
    return reference, pin


def unused_pin_plan(path: Path, required_pins: list[dict[str, Any]], references: list[str] | None = None,
                    expected_nc_pins: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Plan NC markers on unused ordinary pins.

    ``expected_nc_pins`` are pins the connectivity contract declares ``expected_nc``.  Such a pin
    is marked even when it is a visible ``power_out`` pin or belongs to an excluded component
    class: an unused module supply output has no other way to be declared unused.  A declared pin
    that is ``power_in``, hidden, connected or also required fails the whole plan.
    """
    graph = read_sheet_graph(path)
    required = {_required_pin_key(item) for item in required_pins}
    declared_nc = {_required_pin_key(item) for item in expected_nc_pins or []}
    if declared_nc & required:
        raise ValueError(f"expected_nc_pin_also_required: {sorted(declared_nc & required)}")
    all_pins = list_sheet_pin_locations(path)
    pins = [pin for pin in all_pins if pin["reference"] in references] if references else all_pins
    wire_segments = [(wire["start"], wire["end"]) for wire in graph["wires"]]
    label_terminals = {
        tuple(item["position"]) for item in graph["labels"] if item["position"]
    }
    no_connect_terminals = {
        tuple(item["position"]) for item in graph["no_connects"] if item["position"]
    }
    # Co-location is evaluated over every pin on the sheet, not only the caller's `references`
    # scope, so a power symbol attached to a scoped pin still counts as evidence.
    pins_by_position: dict[tuple[float, float], list[dict[str, Any]]] = {}
    for pin in all_pins:
        pins_by_position.setdefault(tuple(pin["position"]), []).append(pin)
    symbols = {item["reference"]: item for item in graph["symbols"]}
    power_references = {
        str(item.get("reference") or "") for item in graph["symbols"]
        if str(item.get("lib_id") or "").startswith("power:")
        and str(item.get("lib_id") or "") != "power:PWR_FLAG"
    }
    excluded_prefixes = ("Device:R", "Device:C", "Device:L", "Device:Fuse", "Switch:", "Connector")
    operations, skipped, required_proof = [], [], []
    resolved_required: set[tuple[str, str]] = set()
    resolved_declared: set[tuple[str, str]] = set()
    for pin in pins:
        key_number, key_name = (pin["reference"], pin["number"]), (pin["reference"], pin["name"])
        position = tuple(pin["position"])
        label_evidence = position in label_terminals
        wire_evidence = any(
            point_on_segment(pin["position"], *segment) for segment in wire_segments
        )
        nc_collision = position in no_connect_terminals
        stacked = len(pins_by_position[position]) > 1
        # A power symbol placed directly on a pin is a real net attachment in KiCad, with no wire
        # or label involved.  Treating it as "not connected" both reported a false error on
        # required pins and would have let an NC marker be planned onto a driven pin.
        power_symbol_evidence = any(
            other["reference"] in power_references
            for other in pins_by_position[position]
            if other["reference"] != pin["reference"]
        )
        connected = label_evidence or wire_evidence or power_symbol_evidence
        if key_number in required or key_name in required:
            resolved_required.update(item for item in (key_number, key_name) if item in required)
            evidence = [
                kind for kind, present in (
                    ("wire", wire_evidence), ("label_terminal", label_evidence),
                    ("power_symbol_direct_attachment", power_symbol_evidence),
                ) if present
            ]
            required_proof.append({
                "reference": pin["reference"], "pin": pin["number"],
                "connected": connected, "position": pin["position"],
                "evidence": evidence,
                "connection_mode": (
                    f"stacked_{evidence[0]}" if stacked and evidence
                    else evidence[0] if evidence else "none"
                ),
                "stacked_pin_count": len(pins_by_position[position]),
                "hidden": bool(pin["hidden"]), "electrical_type": pin["type"],
                "no_connect_collision": nc_collision,
            })
            if nc_collision:
                raise ValueError(
                    f"required_pin_has_no_connect: {pin['reference']} pin {pin['number']}"
                )
            if not connected:
                raise ValueError(
                    f"required_pin_not_connected: {pin['reference']} pin {pin['number']} has no "
                    "wire, label terminal or directly attached power symbol at its position"
                )
            continue
        if key_number in declared_nc:
            resolved_declared.add(key_number)
            problem = ("expected_nc_power_in_pin" if pin["type"] == "power_in"
                       else "expected_nc_hidden_pin" if pin["hidden"]
                       else "expected_nc_pin_connected" if connected else None)
            if problem:
                raise ValueError(f"{problem}: {pin['reference']} pin {pin['number']} cannot take a "
                                 "contract no-connect marker")
            if nc_collision:
                skipped.append({"reference": pin["reference"], "pin": pin["number"],
                                "reason": "already_no_connect"})
            else:
                operations.append({"op": "add_no_connect", "arguments": {"position": pin["position"]}})
            continue
        if connected:
            continue
        lib_id = str(symbols.get(pin["reference"], {}).get("lib_id") or "")
        if lib_id.startswith(excluded_prefixes):
            skipped.append({"reference": pin["reference"], "pin": pin["number"],
                            "reason": "component_class_excluded", "lib_id": lib_id})
            continue
        if pin["hidden"] or pin["type"] in {"power_in", "power_out"}:
            skipped.append({"reference": pin["reference"], "pin": pin["number"], "reason": "hidden_or_power_pin"})
            continue
        operations.append({"op": "add_no_connect", "arguments": {"position": pin["position"]}})
    unresolved_required = sorted(required - resolved_required)
    if unresolved_required:
        raise ValueError(f"required_pin_target_not_found: {unresolved_required}")
    if declared_nc - resolved_declared:
        raise ValueError(f"expected_nc_pin_not_found: {sorted(declared_nc - resolved_declared)}")
    created_by_ref = Counter(
        pin["reference"] for operation in operations for pin in pins
        if pin["position"] == operation["arguments"]["position"]
    )
    pin_count_by_ref = Counter(pin["reference"] for pin in pins)
    if any(created_by_ref[reference] == pin_count_by_ref[reference] for reference in created_by_ref):
        raise ValueError("bulk no-connect would mark every pin on a component")
    return {"operations": operations, "skipped": skipped, "required": sorted(required),
            "required_pins_connection_proof": required_proof,
            "expected_nc_pins": [list(item) for item in sorted(declared_nc)],
            "component_class_exclusions": [item for item in skipped if item["reason"] == "component_class_excluded"],
            "nc_objects_planned": [operation["arguments"] for operation in operations],
            "required_pin_nc_collision": any(
                item["no_connect_collision"] for item in required_proof
            )}
