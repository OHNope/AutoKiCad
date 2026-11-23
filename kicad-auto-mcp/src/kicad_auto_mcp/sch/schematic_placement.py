from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from ..core.hash_utils import canonical_json_sha256


GRID = 1.27
# Hidden symbol property that persists Stage 4 ``placement_intent.block_id``; Stage 5 reads it
# back as the generated partition (``semantic_presentation.stage4_block_partition``).
LAYOUT_BLOCK_ID_PROPERTY = "kicad_auto_layout_block_id"
SHEET_BOUNDS = (12.7, 12.7, 284.48, 197.0)
# Room between an outward-facing pin tip and the drawing frame for what later attaches there: a
# power symbol, a label, or a local bypass capacitor with its GND symbol.
PIN_ATTACHMENT_CLEARANCE = 12.7
MEMBER_GAP = 12.7
BLOCK_GAP = 20.32
ROW_GAP = 20.32
# The Stage 6 block frame around a block's drawn content: a margin on three sides, the title band
# above, and the least gap between two frames.  Stage 4 spaces block regions by these so the
# frames Stage 6 fits never overlap (rec10: J2/J3 6.35 mm inside U1's frame).
FRAME_MARGIN = 2 * GRID
FRAME_TITLE_BAND = 3 * GRID
MIN_FRAME_GAP = 5.08
# Usable drawing bounds per KiCad paper size, smallest first.  ``auto_expand`` walks this list
# from the file's current paper upward; ``fixed`` uses the current paper only.
SHEET_SIZES: tuple[tuple[str, tuple[float, float, float, float]], ...] = (
    ("A4", SHEET_BOUNDS),
    ("A3", (12.7, 12.7, 407.67, 284.48)),
    ("A2", (12.7, 12.7, 581.66, 407.67)),
    ("A1", (12.7, 12.7, 829.31, 581.66)),
    ("A0", (12.7, 12.7, 1177.29, 829.31)),
)


def _snap_up(value: float) -> float:
    return round(math.ceil(float(value) / GRID - 1e-9) * GRID, 4)


def _grid_value(value: float) -> float:
    return round(round(float(value) / GRID) * GRID, 4)


def _bbox(start: list[float], end: list[float]) -> list[float]:
    return [round(min(start[0], end[0]), 4), round(min(start[1], end[1]), 4),
            round(max(start[0], end[0]), 4), round(max(start[1], end[1]), 4)]


def _overlaps(first: list[float], second: list[float]) -> bool:
    if len(first) != 4 or len(second) != 4:
        return False
    return (first[0] < second[2] - 1e-6 and first[2] > second[0] + 1e-6 and
            first[1] < second[3] - 1e-6 and first[3] > second[1] + 1e-6)


def symbol_half_extents(symbol: dict[str, Any], angle: float = 0) -> tuple[float, float]:
    """Return conservative, grid-quantized half extents from installed symbol pins."""
    pins = symbol.get("pins") or []
    half_width = max([5.08, *(abs(float(pin.get("x", 0))) + float(pin.get("length", 0)) + 2.54
                             for pin in pins)])
    half_height = max([5.08, *(abs(float(pin.get("y", 0))) + float(pin.get("length", 0)) + 2.54
                              for pin in pins)])
    normalized_angle = float(angle) % 360
    if normalized_angle not in {0.0, 90.0, 180.0, 270.0}:
        raise ValueError("initial symbol layout supports only orthogonal angles")
    if normalized_angle in {90.0, 270.0}:
        half_width, half_height = half_height, half_width
    return _snap_up(half_width), _snap_up(half_height)


def _pin_tips(member: dict[str, Any]) -> list[tuple[float, float, float, float]]:
    """``(dx, dy, ox, oy)`` per pin: tip offset from the symbol origin and outward unit vector.

    Library pins are authored Y-up with ``angle`` pointing from the tip into the body; the
    schematic is Y-down and the symbol may be rotated, exactly as ``_placement_obstacles`` maps
    pin positions.
    """
    angle = math.radians(-float(member.get("angle", 0)))
    cos, sin = math.cos(angle), math.sin(angle)
    tips = []
    for pin in member.get("pins") or []:
        local_x, local_y = float(pin.get("x", 0)), -float(pin.get("y", 0))
        pin_angle = math.radians(float(pin.get("angle", 0)) + 180.0)
        out_x, out_y = math.cos(pin_angle), -math.sin(pin_angle)
        tips.append((local_x * cos - local_y * sin, local_x * sin + local_y * cos,
                     out_x * cos - out_y * sin, out_x * sin + out_y * cos))
    return tips


def _attachment_reach(block: dict[str, Any]) -> tuple[float, float, float, float]:
    """How far past ``block``'s region its outward pin attachments reach (left, top, right,
    bottom): ``PIN_ATTACHMENT_CLEARANCE`` beyond each outward-facing pin tip.

    A member's region is its conservative body box, so a pin tip may sit a few millimetres inside
    it; any member could land on any edge, so the tightest member sets each side.
    """
    needed = [0.0, 0.0, 0.0, 0.0]
    for member in block["members"]:
        half_width, half_height = float(member["half_width"]), float(member["half_height"])
        for dx, dy, ox, oy in _pin_tips(member):
            for side, facing, gap in ((0, ox < -0.5, half_width + dx), (1, oy < -0.5, half_height + dy),
                                      (2, ox > 0.5, half_width - dx), (3, oy > 0.5, half_height - dy)):
                if facing:
                    needed[side] = max(needed[side], PIN_ATTACHMENT_CLEARANCE - gap)
    left, top, right, bottom = (_snap_up(value) for value in needed)
    return left, top, right, bottom


def _edge_insets(blocks: list[dict[str, Any]]) -> tuple[float, float, float, float]:
    """How far inside the sheet bounds block regions start so outward pin tips keep
    ``PIN_ATTACHMENT_CLEARANCE`` to the frame (left, top, right, bottom)."""
    reaches = [_attachment_reach(block) for block in blocks]
    left, top, right, bottom = (max(reach[side] for reach in reaches) for side in range(4))
    return left, top, right, bottom


def _frame_reach(block: dict[str, Any]) -> tuple[float, float, float, float]:
    """How far the block's Stage 6 frame reaches past its region (left, top, right, bottom)."""
    left, top, right, bottom = _attachment_reach(block)
    return left + FRAME_MARGIN, top + FRAME_TITLE_BAND, right + FRAME_MARGIN, bottom + FRAME_MARGIN


def _block_gap(left: dict[str, Any], right: dict[str, Any]) -> float:
    """Region gap between two blocks side by side in a physical row: their frames stay apart."""
    return max(BLOCK_GAP, _snap_up(_frame_reach(left)[2] + _frame_reach(right)[0] + MIN_FRAME_GAP))


def _row_gap(upper: list[dict[str, Any]], lower: list[dict[str, Any]]) -> float:
    """Gap between two physical rows: the deepest frame below ``upper`` and the tallest above
    ``lower`` stay apart."""
    below = max(_frame_reach(block)[3] for block in upper)
    above = max(_frame_reach(block)[1] for block in lower)
    return max(ROW_GAP, _snap_up(below + above + MIN_FRAME_GAP))


def _row_width(row_blocks: list[dict[str, Any]]) -> float:
    return sum(float(block["width"]) for block in row_blocks) + sum(
        _block_gap(first, second) for first, second in zip(row_blocks, row_blocks[1:]))


def _build_blocks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not items:
        raise ValueError("at least one symbol is required")
    references: set[str] = set()
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    block_keys: dict[str, tuple[int, int, str]] = {}
    member_orders: dict[str, set[int]] = defaultdict(set)
    for item in items:
        reference = str(item.get("reference") or "").strip()
        if not reference or reference in references:
            raise ValueError("initial layout requires unique non-empty symbol references")
        references.add(reference)
        if "position" in item:
            raise ValueError("caller-authored symbol coordinates are forbidden; provide placement_intent")
        intent = item.get("placement_intent")
        if not isinstance(intent, dict):
            raise ValueError(f"placement_intent is required for {reference}")
        block_id = str(intent.get("block_id") or "").strip()
        if not block_id:
            raise ValueError(f"placement_intent.block_id is required for {reference}")
        try:
            row, order, member_order = int(intent["row"]), int(intent["order"]), int(intent["member_order"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"placement_intent row/order/member_order must be integers for {reference}") from exc
        if min(row, order, member_order) < 0:
            raise ValueError("placement intent ordering values must be non-negative")
        flow = str(intent.get("flow") or "left_to_right")
        if flow not in {"left_to_right", "top_to_bottom"}:
            raise ValueError("initial placement flow must be left_to_right or top_to_bottom")
        key = (row, order, flow)
        if block_id in block_keys and block_keys[block_id] != key:
            raise ValueError(f"inconsistent placement intent for block {block_id}")
        if member_order in member_orders[block_id]:
            raise ValueError(f"duplicate member_order in block {block_id}")
        block_keys[block_id] = key
        member_orders[block_id].add(member_order)
        groups[block_id].append({**item, "member_order": member_order})

    blocks: list[dict[str, Any]] = []
    for block_id, members in groups.items():
        row, order, flow = block_keys[block_id]
        ordered = sorted(members, key=lambda item: (item["member_order"], item["reference"]))
        if flow == "left_to_right":
            width = sum(2 * float(item["half_width"]) for item in ordered) + MEMBER_GAP * (len(ordered) - 1)
            height = max(2 * float(item["half_height"]) for item in ordered)
        else:
            width = max(2 * float(item["half_width"]) for item in ordered)
            height = sum(2 * float(item["half_height"]) for item in ordered) + MEMBER_GAP * (len(ordered) - 1)
        blocks.append({"block_id": block_id, "row": row, "order": order, "flow": flow,
                       "members": ordered, "width": _snap_up(width), "height": _snap_up(height)})
    return sorted(blocks, key=lambda block: (block["row"], block["order"], block["block_id"]))


def _positions_for_region(block: dict[str, Any], region: dict[str, Any]) -> list[dict[str, Any]]:
    x, top = region["start"]
    placements: list[dict[str, Any]] = []
    member_x, member_y = x, top
    for member in block["members"]:
        half_width, half_height = float(member["half_width"]), float(member["half_height"])
        if block["flow"] == "left_to_right":
            position = [_grid_value(member_x + half_width), _grid_value(top + float(block["height"]) / 2)]
            member_x = _grid_value(member_x + 2 * half_width + MEMBER_GAP)
        else:
            position = [_grid_value(x + float(block["width"]) / 2), _grid_value(member_y + half_height)]
            member_y = _grid_value(member_y + 2 * half_height + MEMBER_GAP)
        placements.append({"reference": member["reference"], "position": position,
                           "block_id": block["block_id"], "row": block["row"],
                           "order": block["order"], "member_order": member["member_order"]})
    return placements


def _placement_obstacles(block: dict[str, Any], region: dict[str, Any],
                         placements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    members = {str(member["reference"]): member for member in block["members"]}
    result = [{"kind": "functional_block_region", "block_id": block["block_id"],
               "row": block["row"], "order": block["order"], "bbox": region["bbox"]}]
    for placement in placements:
        member = members[placement["reference"]]
        x, y = placement["position"]
        half_width, half_height = float(member["half_width"]), float(member["half_height"])
        result.append({"kind": "symbol", "reference": placement["reference"],
                       "bbox": [x - half_width, y - half_height, x + half_width, y + half_height]})
        angle = math.radians(-float(member.get("angle", 0)))
        for pin in member.get("pins", []):
            local_x, local_y = float(pin.get("x", 0)), -float(pin.get("y", 0))
            pin_x = round(x + local_x * math.cos(angle) - local_y * math.sin(angle), 4)
            pin_y = round(y + local_x * math.sin(angle) + local_y * math.cos(angle), 4)
            result.append({"kind": "pin_endpoint", "reference": placement["reference"],
                           "pin": str(pin.get("number") or ""),
                           "bbox": [pin_x - GRID / 2, pin_y - GRID / 2,
                                    pin_x + GRID / 2, pin_y + GRID / 2]})
        # The writer creates visible Reference and Value fields at these offsets.  Reserve a
        # conservative text rectangle now, rather than discovering a collision after write.
        for field, field_y in (("Reference", y - 2.54), ("Value", y + 2.54)):
            width = _snap_up(max(2.54, len(str(placement["reference"])) * 0.9))
            result.append({"kind": "field", "reference": placement["reference"], "field": field,
                           "bbox": [x - width / 2, field_y - 0.635, x + width / 2, field_y + 0.635]})
    return result


def _row_candidate(row_blocks: list[dict[str, Any]], physical_index: int,
                   x: float, y: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]],
                                                  list[dict[str, Any]]]:
    """Compile one physical row at a candidate sheet location.

    The caller supplies only semantic ordering.  This helper is deliberately internal: it lets an
    incremental batch reuse an unoccupied part of the existing sheet without reintroducing
    caller-authored coordinates.
    """
    height = _snap_up(max(float(block["height"]) for block in row_blocks))
    regions: list[dict[str, Any]] = []
    placements: list[dict[str, Any]] = []
    obstacles: list[dict[str, Any]] = []
    cursor = _grid_value(x)
    for index, block in enumerate(row_blocks):
        region = {"block_id": block["block_id"], "row": block["row"], "order": block["order"],
                  "physical_row": physical_index, "start": [cursor, _grid_value(y)],
                  "end": [_grid_value(cursor + float(block["width"])), _grid_value(y + height)],
                  "bbox": _bbox([cursor, _grid_value(y)],
                                [_grid_value(cursor + float(block["width"])), _grid_value(y + height)])}
        block_placements = _positions_for_region(block, region)
        regions.append(region)
        placements.extend(block_placements)
        obstacles.extend(_placement_obstacles(block, region, block_placements))
        if index + 1 < len(row_blocks):
            cursor = _grid_value(cursor + float(block["width"]) + _block_gap(block, row_blocks[index + 1]))
    return regions, placements, obstacles


def _first_fit_existing_sheet(row_blocks: list[dict[str, Any]], physical_index: int,
                              bounds: tuple[float, float, float, float],
                              obstacles: list[dict[str, Any]]) -> tuple[
                                  list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]
                              ] | None:
    """Return the deterministic first grid-aligned vacant region for a new physical row.

    Existing functional blocks remain locked.  Before extending below their collective bounding
    box, incremental placement may use a large blank region that is already inside the A4 sheet.
    This is an occupancy test over the exact geometry the writer will add, not a caller-directed
    coordinate selection.
    """
    height = _snap_up(max(float(block["height"]) for block in row_blocks))
    width = _row_width(row_blocks)
    if width > bounds[2] - bounds[0] + 1e-6 or height > bounds[3] - bounds[1] + 1e-6:
        return None
    max_x = _grid_value(bounds[2] - width)
    max_y = _grid_value(bounds[3] - height)
    y = _grid_value(bounds[1])
    while y <= max_y + 1e-6:
        x = _grid_value(bounds[0])
        while x <= max_x + 1e-6:
            regions, placements, candidate_obstacles = _row_candidate(row_blocks, physical_index, x, y)
            if not any(_overlaps(candidate["bbox"], obstacle.get("bbox", []))
                       for candidate in candidate_obstacles for obstacle in obstacles):
                return regions, placements, candidate_obstacles
            x = _grid_value(x + GRID)
        y = _grid_value(y + GRID)
    return None


_ADJACENT_RINGS = 12


def _adjacent_fit(block: dict[str, Any], region_bbox: list[float],
                  bounds: tuple[float, float, float, float],
                  obstacles: list[dict[str, Any]]) -> tuple[
                      list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]
                  ] | None:
    """Place members added to an existing block right beside that block's region.

    A later batch that adds a member to a block (a test pad reopened into ``topology_write``) used
    to be packed as a new row wherever the sheet had room, far from its block, which then made
    the block's rigid scope span the gap.  Candidate regions ring the existing one at
    ``MEMBER_GAP`` and grow outward one grid step per ring; the one that grows the block's
    bounding box least wins, and it must be inside the sheet and clear of every obstacle.
    """
    width, height = float(block["width"]), float(block["height"])
    x0, y0, x1, y1 = (float(value) for value in region_bbox)
    reach = MEMBER_GAP + _ADJACENT_RINGS * GRID + max(width, height)
    nearby = [item for item in obstacles if len(item.get("bbox") or []) == 4 and _overlaps(
        item["bbox"], [x0 - reach, y0 - reach, x1 + reach, y1 + reach])]
    starts: set[tuple[float, float]] = set()
    for ring in range(_ADJACENT_RINGS):
        gap = MEMBER_GAP + ring * GRID
        left, right = _grid_value(x0 - gap - width), _snap_up(x1 + gap)
        top, bottom = _grid_value(y0 - gap - height), _snap_up(y1 + gap)
        y = _grid_value(y0 - height)
        while y <= y1 + 1e-6:
            starts.update({(left, y), (right, y)})
            y = _grid_value(y + GRID)
        x = _grid_value(x0 - width)
        while x <= x1 + 1e-6:
            starts.update({(x, top), (x, bottom)})
            x = _grid_value(x + GRID)

    def cost(start: tuple[float, float]) -> tuple[float, float, float, float]:
        union = (min(x0, start[0]), min(y0, start[1]),
                 max(x1, start[0] + width), max(y1, start[1] + height))
        centre = (start[0] + width / 2 - (x0 + x1) / 2, start[1] + height / 2 - (y0 + y1) / 2)
        return ((union[2] - union[0]) * (union[3] - union[1]), abs(centre[0]) + abs(centre[1]),
                start[1], start[0])

    for x, y in sorted(starts, key=cost):
        if (x < bounds[0] - 1e-6 or y < bounds[1] - 1e-6 or x + width > bounds[2] + 1e-6
                or y + height > bounds[3] + 1e-6):
            continue
        regions, placements, candidate_obstacles = _row_candidate([block], 0, x, y)
        if not any(_overlaps(candidate["bbox"], obstacle["bbox"])
                   for candidate in candidate_obstacles for obstacle in nearby):
            for region in regions:
                region["placement"] = "adjacent_to_existing_block"
                region.pop("physical_row", None)
            return regions, placements, candidate_obstacles
    return None


def preflight_initial_symbol_layout(items: list[dict[str, Any]], *,
                                    existing_obstacles: dict[str, Any] | None = None,
                                    input_snapshot_ref: str | None = None,
                                    layout_policy: str = "adaptive",
                                    allow_auto_reflow: bool = True,
                                    sheet_size_policy: str = "auto_expand") -> dict[str, Any]:
    """Pack semantic rows into dynamic physical bands; never treat row as a fixed slot."""
    if layout_policy not in {"adaptive", "strict"}:
        raise ValueError("layout_policy must be adaptive or strict")
    if sheet_size_policy not in {"fixed", "auto_expand"}:
        raise ValueError("sheet_size_policy must be fixed or auto_expand")
    blocks = _build_blocks(items)
    snapshot = existing_obstacles or {}
    obstacles = [dict(item) for item in snapshot.get("obstacles", [])]
    existing_regions = [dict(item) for item in snapshot.get("block_regions", [])]
    requested = [{"block_id": block["block_id"], "row": block["row"], "order": block["order"],
                  "member_order": [member["member_order"] for member in block["members"]]} for block in blocks]
    names = [name for name, _ in SHEET_SIZES]
    current_paper = str(snapshot.get("paper") or "A4")
    start = names.index(current_paper) if current_paper in names else 0
    sizes = list(SHEET_SIZES[start:]) if sheet_size_policy == "auto_expand" else [SHEET_SIZES[start]]
    collisions: list[dict[str, Any]] = []
    by_row: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for block in blocks:
        by_row[int(block["row"])].append(block)

    def pack_rows(width: float) -> tuple[list[tuple[int, list[dict[str, Any]]]], list[dict[str, Any]]]:
        """Pack semantic rows into physical rows for one sheet width; issues are per-width."""
        packed: list[tuple[int, list[dict[str, Any]]]] = []
        issues: list[dict[str, Any]] = []
        for semantic_row, row_blocks in sorted(by_row.items()):
            current: list[dict[str, Any]] = []
            used = 0.0
            for block in sorted(row_blocks, key=lambda item: (item["order"], item["block_id"])):
                needed = float(block["width"]) + (_block_gap(current[-1], block) if current else 0.0)
                if float(block["width"]) > width + 1e-6:
                    issues.append({"code": "block_width_exceeded", "block_id": block["block_id"],
                                   "width": block["width"], "available_width": round(width, 4),
                                   "recovery_action": "split the functional block or use flow=top_to_bottom",
                                   "message": "functional block is wider than the largest permitted sheet"})
                    continue
                if current and used + needed > width + 1e-6:
                    if not allow_auto_reflow or layout_policy == "strict":
                        issues.append({"code": "semantic_row_width_exceeded", "row": semantic_row,
                                       "block_ids": [item["block_id"] for item in current] + [block["block_id"]],
                                       "message": "semantic row needs automatic reflow but policy forbids it",
                                       "recovery_action": "set allow_auto_reflow=true"})
                    else:
                        packed.append((semantic_row, current))
                        current, used, needed = [], 0.0, float(block["width"])
                current.append(block)
                used += needed
            if current:
                packed.append((semantic_row, current))
        return packed, issues

    # Try each permitted sheet smallest first and keep the first one that holds every block in
    # both width and height.  Issues are only reported for the sheet finally chosen (the largest
    # permitted one when none fits), never accumulated from smaller sheets that were passed over.
    inset = _edge_insets(blocks)

    def placement_bounds(sheet: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        return (sheet[0] + inset[0], sheet[1] + inset[1], sheet[2] - inset[2], sheet[3] - inset[3])

    for chosen_name, sheet_bounds in sizes:
        bounds = placement_bounds(sheet_bounds)
        physical_rows, out_of_bounds = pack_rows(bounds[2] - bounds[0])
        rows = [row for _, row in physical_rows]
        required_height = sum(max(float(block["height"]) for block in row) for row in rows) + sum(
            _row_gap(upper, lower) for upper, lower in zip(rows, rows[1:])) + (ROW_GAP if rows else 0.0)
        if not out_of_bounds and required_height <= bounds[3] - bounds[1] + 1e-6:
            break
    if required_height > bounds[3] - bounds[1] + 1e-6:
        out_of_bounds.append({"code": "sheet_capacity_exceeded", "required_height": _snap_up(required_height),
                              "available_height": _snap_up(bounds[3] - bounds[1]), "sheet_size": chosen_name,
                              "sheet_size_policy": sheet_size_policy,
                              "recovery_action": ("split the batch into sheets" if sheet_size_policy == "auto_expand"
                                                  else "use sheet_size_policy=auto_expand or split the batch into sheets"),
                              "message": f"no permitted sheet (largest {chosen_name}) can contain the reflowed functional blocks"})

    candidate_regions: list[dict[str, Any]] = []
    placements: list[dict[str, Any]] = []
    row_reports: list[dict[str, Any]] = []
    # Members joining a block that already exists on the sheet go beside that block.
    regions_by_block = {str(region["block_id"]): region for region in existing_regions
                        if isinstance(region.get("bbox"), list) and len(region["bbox"]) == 4}
    adjacent: set[str] = set()
    for block in blocks:
        region = regions_by_block.get(block["block_id"])
        fit = _adjacent_fit(block, region["bbox"], bounds, obstacles) if region else None
        if fit is None:
            continue
        block_regions, block_placements, new_obstacles = fit
        candidate_regions.extend(block_regions)
        placements.extend(block_placements)
        obstacles.extend(new_obstacles)
        adjacent.add(block["block_id"])
    physical_rows = [(semantic_row, [block for block in row if block["block_id"] not in adjacent])
                     for semantic_row, row in physical_rows]
    physical_rows = [(semantic_row, row) for semantic_row, row in physical_rows if row]
    # Existing symbols are immutable to this write API.  Prefer a vacant, grid-aligned A4 region
    # for each new functional row; only then continue below their occupied extent.  The latter is
    # retained as the deterministic fallback when no in-sheet region is large enough.
    y = _grid_value(max([bounds[1], *(float(region["bbox"][3]) + ROW_GAP
                                          for region in existing_regions
                                          if isinstance(region.get("bbox"), list) and len(region["bbox"]) == 4)]))
    has_existing_geometry = bool(snapshot.get("obstacles"))
    used_first_fit = False
    for physical_index, (semantic_row, row_blocks) in enumerate(physical_rows):
        height = _snap_up(max(float(block["height"]) for block in row_blocks))
        first_fit = (_first_fit_existing_sheet(row_blocks, physical_index, bounds, obstacles)
                     if has_existing_geometry else None)
        if first_fit is not None:
            regions, block_placements, new_obstacles = first_fit
            used_first_fit = True
        else:
            regions, block_placements, new_obstacles = _row_candidate(row_blocks, physical_index, bounds[0], y)
        row_bbox = [min(region["bbox"][0] for region in regions),
                    min(region["bbox"][1] for region in regions),
                    max(region["bbox"][2] for region in regions),
                    max(region["bbox"][3] for region in regions)] if regions else [
                        bounds[0], y, bounds[2], _grid_value(y + height)
                    ]
        row_reports.append({"row": semantic_row, "physical_row": physical_index, "height": height,
                            "region": row_bbox, "block_ids": [block["block_id"] for block in row_blocks]})
        for region in regions:
            candidate_regions.append(region)
        placements.extend(block_placements)
        for candidate in new_obstacles:
            for obstacle in obstacles:
                if _overlaps(candidate["bbox"], obstacle.get("bbox", [])):
                    collisions.append({"code": "geometry_collision", "block_id": candidate.get("block_id"),
                                       "candidate": {key: candidate.get(key) for key in ("kind", "reference", "field", "bbox")},
                                       "existing": obstacle, "recovery_action": "run whole-sheet reflow before adding to this occupied schematic",
                                       "message": "planned geometry overlaps a locked existing object"})
        obstacles.extend(new_obstacles)
        following = physical_rows[physical_index + 1][1] if physical_index + 1 < len(physical_rows) else None
        y = _grid_value(max(y, row_bbox[3]) + (_row_gap(row_blocks, following) if following else ROW_GAP))

    success = not out_of_bounds and not collisions
    layout = {"schema_version": "initial_schematic_layout.v2", "grid_mm": GRID,
              "sheet_bounds": list(sheet_bounds), "placement_bounds": list(bounds),
              "sheet_size": chosen_name, "layout_policy": layout_policy,
              "allow_auto_reflow": allow_auto_reflow, "sheet_size_policy": sheet_size_policy,
              "reflow_reason": "dynamic_row_height_and_semantic_row_packing",
              "incremental_placement_strategy": "first_fit_existing_sheet" if used_first_fit else "below_existing_extent",
              "input_snapshot_ref": input_snapshot_ref,
              "placements": sorted(placements, key=lambda item: item["reference"]),
              "block_regions": [{key: value for key, value in region.items() if key != "bbox"}
                                for region in candidate_regions]}
    plan_hash_payload = {"snapshot": input_snapshot_ref, "layout": layout,
                         "candidate_regions": candidate_regions}
    layout["layout_plan_sha256"] = canonical_json_sha256(plan_hash_payload)
    return {"schema_version": "batch_schematic_symbol_layout_preflight.v1", "success": success,
            "input_snapshot_ref": input_snapshot_ref,
            "existing_obstacles": snapshot.get("obstacles", []), "existing_block_regions": existing_regions,
            "requested_row_order": requested, "requested_row/order": requested,
            "layout": layout, "blocks": [{key: value for key, value in block.items() if key != "members"}
                                             | {"references": [member["reference"] for member in block["members"]]}
                                             for block in blocks],
            "rows": row_reports,
            "candidate_regions": candidate_regions, "suggested_rows": [],
            "collisions": collisions, "out_of_bounds": out_of_bounds,
            "requires_whole_sheet_reflow": bool((collisions or out_of_bounds) and snapshot.get("obstacles")),
            "reflow_applied": success and (len(physical_rows) != len({row for row, _ in physical_rows})
                                            or chosen_name != sizes[0][0])}
