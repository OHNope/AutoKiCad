"""``pcb.power.entry_current``: the copper that joins a power source pad can carry the rail.

Every rail's whole current enters the board at its ``source_pins`` (a supply connector, a
regulator output), and an external supply's ground pads on the same part carry it back.  The
narrowest copper there is often not a track but a zone's thermal spokes: a through-hole power
pin on a plane joins it through four bridges a few tenths of a millimetre wide.

The connection is measured, not inferred from settings: on each copper layer the pad occupies,
points on a ring just outside the pad (half the thermal gap out) are tested against the pad net's
own filled zone polygons and tracks, so the copper crossing the ring is the width of spokes, a
solid flood or tracks alike.  Each layer's width carries the IPC-2221 conductor fit
``I = k * dT^0.44 * A^0.725`` (``A`` in mil^2; ``k`` 0.048 on an outer layer, 0.024 inside) at
that layer's copper thickness, vias inside the pad add their barrel capacity, and the sum is held
to the rail's continuous current.  The fit is for long conductors and is conservative over a
spoke a few tenths long.

A finding is ``must`` only when every input has a source: a non-estimated budget with evidence,
its temperature rise and a declared stackup.  A source pad whose rail declares no budget is
``unknown``: the copper it measured is reported with nothing to hold it to.
"""

from __future__ import annotations

import math
from typing import Any

from ..core.geometry import (PadPolygon, PadStroke, Point, cross, pad_contains_point,
                             pad_copper_outlines, point_in_polygon, point_segment_distance,
                             polygon_edges, polygon_points, polygon_twice_area, position_xy)
from .pcb_layer_roles import occupied_copper_layers
from .pcb_review_policy import check_summary, thresholds
from .pcb_via_current import via_capacity_a

ENTRY_CURRENT_CHECK = "pcb.power.entry_current"
_MM_TO_MIL = 39.3701
_IPC_K = {"outer": 0.048, "inner": 0.024}


def conductor_capacity_a(width_mm: float, thickness_mm: float, temperature_rise_c: float,
                         outer: bool) -> float:
    area_mil2 = width_mm * thickness_mm * _MM_TO_MIL ** 2
    if area_mil2 <= 0.0:
        return 0.0
    return _IPC_K["outer" if outer else "inner"] * temperature_rise_c ** 0.44 * area_mil2 ** 0.725


def _ring(pad: dict[str, Any], offset: float, step: float) -> list[Point]:
    """Points about every ``step`` mm just outside the pad's copper, ``offset`` beyond each of its
    outlines; a point that lands on another outline of the same pad is not outside the pad."""
    points: list[Point] = []
    for outline in pad_copper_outlines(pad):
        if isinstance(outline, PadPolygon):
            polygon = list(outline.points)
            reach = (outline.radius + offset) * (1.0 if polygon_twice_area(polygon) > 0 else -1.0)
            for (x0, y0), (x1, y1) in polygon_edges(polygon):
                length = math.dist((x0, y0), (x1, y1))
                count = max(1, int(length / step))
                if length > 1e-9:
                    nx, ny = (y1 - y0) / length * reach, (x0 - x1) / length * reach
                    points += [(x0 + (x1 - x0) * i / count + nx, y0 + (y1 - y0) * i / count + ny)
                               for i in range(count)]
            continue
        if isinstance(outline, PadStroke):
            arc = outline.path
            for radius in (arc.radius - outline.radius - offset, arc.radius + outline.radius + offset):
                count = int(radius * arc.sweep / step) if radius > 0 else 0
                points += [(arc.center[0] + radius * math.cos(arc.start + arc.sweep * i / count),
                            arc.center[1] + radius * math.sin(arc.start + arc.sweep * i / count))
                           for i in range(count)]
            continue
        hx, hy, radius = outline.half_x, outline.half_y, outline.radius + offset
        theta = math.radians(outline.rotation_deg)
        cos, sin = math.cos(theta), math.sin(theta)
        local: list[Point] = []
        for (x0, y0), (x1, y1), (cx, cy), start in (
                ((-hx, -hy - radius), (hx, -hy - radius), (hx, -hy), -90.0),
                ((hx + radius, -hy), (hx + radius, hy), (hx, hy), 0.0),
                ((hx, hy + radius), (-hx, hy + radius), (-hx, hy), 90.0),
                ((-hx - radius, hy), (-hx - radius, -hy), (-hx, -hy), 180.0)):
            length = math.dist((x0, y0), (x1, y1))
            count = int(length / step)
            local += [(x0 + (x1 - x0) * i / count, y0 + (y1 - y0) * i / count)
                      for i in range(count)] if count else []
            corner = int(math.pi / 2.0 * radius / step)
            local += [(cx + radius * math.cos(math.radians(start + 90.0 * i / corner)),
                       cy + radius * math.sin(math.radians(start + 90.0 * i / corner)))
                      for i in range(corner)] if corner else []
        points += [(outline.center[0] + x * cos + y * sin, outline.center[1] - x * sin + y * cos)
                   for x, y in local]
    return [point for point in points if not pad_contains_point(pad, point, offset / 2.0)]


def _same_net(item: dict[str, Any], net: str) -> bool:
    return str(item.get("net_name") or "").lstrip("/") == net


def connected_width_mm(graph: dict[str, Any], pad: dict[str, Any], layer: str,
                       step: float) -> tuple[float, float]:
    """``(width, ring offset)``: the pad net's copper crossing a ring just outside the pad."""
    net = str(pad.get("net_name") or "").lstrip("/")
    objects = graph["objects"]
    zones = [zone for zone in objects.get("zones", []) if _same_net(zone, net)
             and layer in (zone.get("layers") or [zone.get("layer")])]
    gap = float(pad.get("thermal_gap_mm") or max(
        [float(zone.get("thermal_gap_mm") or 0.0) for zone in zones] + [0.2]))
    offset = gap / 2.0
    ring = _ring(pad, offset, step)
    if not ring:
        return 0.0, offset
    inside = [False] * len(ring)
    for zone in zones:
        for filled in zone.get("filled_polygons") or []:
            if filled.get("layer") == layer:
                inside = [a or b for a, b in zip(inside, _inside_flags(
                    ring, polygon_points(filled["outline"])))]
    tracks = [((float(t["start"]["x_mm"]), float(t["start"]["y_mm"])),
               (float(t["end"]["x_mm"]), float(t["end"]["y_mm"])), float(t["width_mm"]) / 2.0)
              for t in objects.get("tracks", []) if t.get("layer") == layer and _same_net(t, net)]
    for index, point in enumerate(ring):
        if not inside[index]:
            inside[index] = any(point_segment_distance(point, a, b) <= half for a, b, half in tracks)
    return sum(inside) * step, offset


def _inside_flags(ring: list[Point], polygon: list[Point]) -> list[bool]:
    """Whether each ring point lies in ``polygon``: one full containment test at the first point,
    then a flip at every polygon edge the closed ring crosses (only edges near the ring count)."""
    if len(polygon) < 3:
        return [False] * len(ring)
    xs, ys = [x for x, _ in ring], [y for _, y in ring]
    low_x, low_y, high_x, high_y = min(xs), min(ys), max(xs), max(ys)
    edges = [(a, b) for a, b in polygon_edges(polygon)
             if max(a[0], b[0]) >= low_x and min(a[0], b[0]) <= high_x
             and max(a[1], b[1]) >= low_y and min(a[1], b[1]) <= high_y]
    state = point_in_polygon(ring[0], polygon, include_boundary=True)
    flags = [state]
    for a, b in zip(ring, ring[1:]):
        if sum(cross(a, b, c) * cross(a, b, d) < 0 and cross(c, d, a) * cross(c, d, b) < 0
               for c, d in edges) % 2:
            state = not state
        flags.append(state)
    return flags


def _source_entries(power_tree: dict[str, Any]) -> list[dict[str, Any]]:
    """``{reference, pin, net, current, budget, external}`` per rail source pin, plus the ground
    return of every external supply part."""
    entries, returns = [], {}
    for rail in power_tree.get("rails", []):
        net = str(rail.get("net") or "").lstrip("/")
        budget = rail.get("power_budget") if isinstance(rail.get("power_budget"), dict) else None
        current = float(budget["continuous_current_a"]) if budget else None
        for source in rail.get("source_pins") or []:
            external = source.get("role") == "external_supply"
            entries.append({"reference": str(source["reference"]), "pin": str(source["pin"]),
                            "net": net, "current": current, "budgets": [budget], "external": external})
            if external:
                returns.setdefault(str(source["reference"]), []).append((current, budget))
    ground = str(power_tree.get("ground_net") or "").lstrip("/")
    for reference, sources in returns.items():
        currents = [current for current, _ in sources]
        entries.append({"reference": reference, "pin": None, "net": ground,
                        "current": None if None in currents else sum(currents),
                        "budgets": [budget for _, budget in sources], "external": True})
    return entries


def _sourced(budgets: list[dict[str, Any] | None]) -> bool:
    return all(budget and budget.get("current_basis") != "estimated" and budget.get("evidence_refs")
               and budget.get("temperature_rise_c") for budget in budgets)


def evaluate_entry_current(graph: dict[str, Any], stackup: dict[str, Any],
                           power_tree: dict[str, Any] | None,
                           via_plating_mm: float | None = None) -> dict[str, Any]:
    """Per rail source pad: the current its joining copper carries against the rail's budget."""
    limits = thresholds(ENTRY_CURRENT_CHECK)
    entries = _source_entries(power_tree) if power_tree else []
    if not entries:
        return {"check_id": ENTRY_CURRENT_CHECK, **check_summary([], not_applicable_reason=(
            "no semantic power tree is bound" if power_tree is None
            else "no rail in the power tree names a source pin")), "findings": [], "pads": []}
    copper_layers = [str(layer) for layer in graph["board"].get("copper_layers") or []]
    rows_by_name = {row["name"]: row for row in stackup.get("layers") or []
                    if row.get("kind") == "copper"}
    stackup_read = stackup.get("status") == "read" and all(
        rows_by_name.get(layer, {}).get("thickness_mm") for layer in copper_layers)
    plating = via_plating_mm or limits["default_plating_mm"]
    pads = graph["objects"].get("pads", [])
    findings, rows = [], []
    for entry in entries:
        matches = [pad for pad in pads if pad.get("reference") == entry["reference"]
                   and (pad.get("number") == entry["pin"] if entry["pin"] is not None
                        else str(pad.get("net_name") or "").lstrip("/") == entry["net"])
                   and str(pad.get("net_name") or "").lstrip("/") == entry["net"]]
        budgets = [budget for budget in entry["budgets"] if budget]
        rise = min([float(budget.get("temperature_rise_c") or limits["default_temperature_rise_c"])
                    for budget in budgets] or [limits["default_temperature_rise_c"]])
        sourced = bool(budgets) and _sourced(entry["budgets"]) and stackup_read
        if not matches:
            name = f"{entry['reference']}.{entry['pin'] or entry['net']}"
            findings.append({
                "finding_id": f"{ENTRY_CURRENT_CHECK}.{name}", "check_id": ENTRY_CURRENT_CHECK,
                "outcome": "unknown", "level": "should", "net_name": entry["net"],
                "signal_class": None, "exceedance": None, "bbox_mm": None, "objects": [],
                "pads": [name], "message": (f"the power tree's source {name} ({entry['net']}) "
                                            "has no pad on that net on the board."),
                "measured": None})
        for pad in matches:
            layers, capacity = [], 0.0
            for layer in [name for name in copper_layers
                          if name in occupied_copper_layers(pad, copper_layers)]:
                width, offset = connected_width_mm(graph, pad, layer, limits["ring_step_mm"])
                outer = layer in (copper_layers[0], copper_layers[-1])
                thickness = float(rows_by_name.get(layer, {}).get("thickness_mm") or (
                    limits["default_outer_copper_mm"] if outer else limits["default_inner_copper_mm"]))
                amps = conductor_capacity_a(width, thickness, rise, outer)
                capacity += amps
                layers.append({"layer": layer, "width_mm": round(width, 3),
                               "ring_offset_mm": round(offset, 3), "copper_mm": thickness,
                               "capacity_a": round(amps, 3)})
            vias = [via for via in graph["objects"].get("vias", []) if _same_net(via, entry["net"])
                    and pad_contains_point(pad, position_xy(via))]
            capacity += sum(via_capacity_a(float(via.get("drill_mm") or 0.0), plating, rise)
                            for via in vias)
            name = f"{pad['reference']}.{pad['number']}"
            row = {"pad": name, "net_name": entry["net"], "current_a": entry["current"],
                   "capacity_a": round(capacity, 3), "temperature_rise_c": rise,
                   "vias_in_pad": len(vias), "layers": layers, "inputs_sourced": sourced}
            rows.append(row)
            if entry["current"] is not None and capacity >= entry["current"]:
                continue
            x, y = position_xy(pad)
            widths = ", ".join(f"{item['layer']} {item['width_mm']} mm" for item in layers
                               if item["width_mm"])
            unbudgeted = entry["current"] is None
            findings.append({
                "finding_id": f"{ENTRY_CURRENT_CHECK}.{name}",
                "check_id": ENTRY_CURRENT_CHECK, "outcome": "unknown" if unbudgeted else "fail",
                "level": "must" if sourced and not unbudgeted else "should",
                "net_name": entry["net"], "signal_class": None,
                "exceedance": None if unbudgeted else round(
                    entry["current"] / capacity - 1.0 if capacity else 1.0, 4),
                "bbox_mm": [x - 3.0, y - 3.0, x + 3.0, y + 3.0],
                "objects": [pad["object_id"]], "pads": [name],
                "message": (f"{name} ({entry['net']}) is where "
                            + ("the rail enters" if entry["pin"] is not None
                               else "the supply's current returns")
                            + "; its copper "
                            f"({widths or 'none'}) carries about {capacity:.2f} A at {rise} C rise"
                            + (", but the rail declares no power_budget to hold it to."
                               if unbudgeted else f", below the rail's {entry['current']} A.")),
                "measured": row})
    return {"check_id": ENTRY_CURRENT_CHECK, **check_summary(findings), "findings": findings,
            "pads": rows}
