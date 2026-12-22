"""Analyze pad-aware PCB connectivity and geometric congestion regions.

Pair connectivity ("are these two pads joined") is ``routing-review``'s single check, shared by the
MCP tool and every transaction gate.  This module answers the whole-net question the open
connection and congestion reports need: which groups of a net's pads are already joined.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..core.geometry import (Box, DisjointSet, copper_path, pad_copper_outlines,
                             pad_outline_distance, pad_world_half_extents, path_distance,
                             path_points, point_in_polygon, polygon_points, segments_intersect, xy)
from .pcb_displacement import _net_mst_edges
from .pcb_layer_roles import occupied_copper_layers
from .pcb_pad_aliases import (
    build_pcb_object_alias_registry,
    pcb_object_alias_for_object_id,
)
from .pcb_postfill import FilledPolygonIndex, filled_polygon_contacts
from .pcb_spatial_diagnostics import (
    connection_spatial_context_shaped,
    obstacle_shaped,
)
from ..core.net_names import is_rail_net_name

#: Coordinates written by KiCad round-trip at micrometre precision; joins within this are exact.
_JOIN_TOLERANCE_MM = 1e-6
#: Candidate boxes grow by this much on every side: far beyond the join tolerance, so float
#: rounding can never drop a pair the exact predicates would join.
_CANDIDATE_MARGIN_MM = 1e-3


def copper_layer_names(graph: dict[str, Any]) -> list[str]:
    """The board's copper layer names, from the graph's board block."""
    return [str(item) for item in (graph.get("board", {}).get("copper_layers") or [])]


def _copper_touch(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Same-layer copper overlaps when the centrelines pass within the combined half-widths."""
    if str(left.get("layer", "")) != str(right.get("layer", "")):
        return False
    reach = (float(left.get("width_mm", 0.0) or 0.0) + float(right.get("width_mm", 0.0) or 0.0)) / 2
    return path_distance(copper_path(left), copper_path(right)) <= reach + _JOIN_TOLERANCE_MM


def _via_radius(via: dict[str, Any]) -> float:
    return float(via.get("size_mm", 0.0) or 0.0) / 2.0


def _via_path(via: dict[str, Any]) -> tuple[tuple[float, float], tuple[float, float]]:
    position = xy(via["position"])
    return position, position


def _via_on_copper(via: dict[str, Any], item: dict[str, Any], copper: list[str]) -> bool:
    """A via joins a track or arc its barrel copper overlaps on a layer it spans."""
    if str(item.get("layer", "")) not in occupied_copper_layers(via, copper):
        return False
    reach = float(item.get("width_mm", 0.0) or 0.0) / 2.0 + _via_radius(via) + _JOIN_TOLERANCE_MM
    return path_distance(_via_path(via), copper_path(item)) <= reach


def _vias_touch(left: dict[str, Any], right: dict[str, Any], copper: list[str]) -> bool:
    (lx, ly), (rx, ry) = xy(left["position"]), xy(right["position"])
    return (math.hypot(rx - lx, ry - ly) <= _via_radius(left) + _via_radius(right) + _JOIN_TOLERANCE_MM
            and not occupied_copper_layers(left, copper).isdisjoint(
                occupied_copper_layers(right, copper)))


def _pad_touches_copper(pad: dict[str, Any], item: dict[str, Any], copper: list[str]) -> bool:
    """A track or arc joins a pad when its copper reaches the pad's copper outline."""
    if str(item.get("layer", "")) not in occupied_copper_layers(pad, copper):
        return False
    reach = float(item.get("width_mm", 0.0) or 0.0) / 2.0 + _JOIN_TOLERANCE_MM
    path = copper_path(item)
    return any(pad_outline_distance(outline, path) <= reach for outline in pad_copper_outlines(pad))


def _pad_touches_via(pad: dict[str, Any], via: dict[str, Any], copper: list[str]) -> bool:
    if occupied_copper_layers(pad, copper).isdisjoint(occupied_copper_layers(via, copper)):
        return False
    reach = _via_radius(via) + _JOIN_TOLERANCE_MM
    return any(pad_outline_distance(outline, _via_path(via)) <= reach
               for outline in pad_copper_outlines(pad))


def _reach_box(points: list[tuple[float, float]], reach_x: float, reach_y: float) -> Box:
    """The points' bounding box grown by each axis's copper reach and the candidate margin."""
    grow_x, grow_y = reach_x + _CANDIDATE_MARGIN_MM, reach_y + _CANDIDATE_MARGIN_MM
    xs, ys = [point[0] for point in points], [point[1] for point in points]
    return min(xs) - grow_x, min(ys) - grow_y, max(xs) + grow_x, max(ys) + grow_y


def _wire_box(wire: dict[str, Any]) -> Box:
    half_width = float(wire.get("width_mm", 0.0) or 0.0) / 2.0
    return _reach_box(path_points(copper_path(wire)), half_width, half_width)


def _via_box(via: dict[str, Any]) -> Box:
    return _reach_box([xy(via["position"])], _via_radius(via), _via_radius(via))


def _pad_box(pad: dict[str, Any]) -> Box:
    return _reach_box([xy(pad["position"])], *pad_world_half_extents(pad))


class _BoxGrid:
    """A sparse uniform grid over boxes, to find which ones overlap a query box.

    Two items can only touch when their reach boxes overlap, so a pair test runs on these
    candidates alone and joins exactly the pairs an all-pairs scan would.
    """

    def __init__(self, boxes: list[Box], cell: float) -> None:
        self._boxes, self._cell = boxes, cell
        self._cells: dict[tuple[int, int], list[int]] = {}
        for index, box in enumerate(boxes):
            for key in self._keys(box):
                self._cells.setdefault(key, []).append(index)

    def _keys(self, box: Box) -> list[tuple[int, int]]:
        x0, y0, x1, y1 = (math.floor(value / self._cell) for value in box)
        return [(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]

    def overlapping(self, box: Box) -> list[int]:
        found = {index for key in self._keys(box) for index in self._cells.get(key, ())}
        return [index for index in found if (other := self._boxes[index])[0] <= box[2]
                and box[0] <= other[2] and other[1] <= box[3] and box[1] <= other[3]]


def _grid_cell(boxes: list[Box]) -> float:
    """Cell size near the mean item extent, so a typical item spans a handful of cells."""
    if not boxes:
        return 1.0
    return sum(max(box[2] - box[0], box[3] - box[1]) for box in boxes) / len(boxes)


def net_open_connection_components(graph: dict[str, Any], net: int
                                    ) -> list[dict[str, Any]]:
    """Copper-connected pad components of one net.

    Pads bridge every copper layer they occupy, overlapping same-layer copper is joined by width,
    co-located pads are one node, and a filled same-net polygon joins every pad, via and track
    its copper touches.  An unfilled zone joins the pads whose centres lie inside its outline:
    the pour will be continuous copper once filled, so those pads need no track.  Each component carries its member pads and whether it already
    touches any copper.
    """
    copper = copper_layer_names(graph)
    objects = graph.get("objects", {})

    def on_net(kind: str) -> list[dict[str, Any]]:
        return [item for item in objects.get(kind, []) if int(item.get("net", 0) or 0) == net]

    # Tracks come first so a track's index in ``tracks`` is also its index in ``wires``.
    tracks = on_net("tracks")
    wires = [*tracks, *on_net("arcs")]
    vias, pads, zones = on_net("vias"), on_net("pads"), on_net("zones")
    groups: DisjointSet[tuple[str, int]] = DisjointSet()
    # Pair tests run only where reach boxes overlap; the components are those of all pairs.
    wire_boxes = [_wire_box(wire) for wire in wires]
    via_boxes = [_via_box(via) for via in vias]
    pad_boxes = [_pad_box(pad) for pad in pads]
    cell = _grid_cell([*wire_boxes, *via_boxes, *pad_boxes])
    wire_grid, via_grid = _BoxGrid(wire_boxes, cell), _BoxGrid(via_boxes, cell)
    for left, box in enumerate(wire_boxes):
        for right in wire_grid.overlapping(box):
            if right > left and _copper_touch(wires[left], wires[right]):
                groups.union(("wire", left), ("wire", right))
    for index, via in enumerate(vias):
        for wire_index in wire_grid.overlapping(via_boxes[index]):
            if _via_on_copper(via, wires[wire_index], copper):
                groups.union(("via", index), ("wire", wire_index))
        for other in via_grid.overlapping(via_boxes[index]):
            if other > index and _vias_touch(via, vias[other], copper):
                groups.union(("via", index), ("via", other))
    first_at: dict[tuple[float, float], int] = {}
    for index, pad in enumerate(pads):
        for wire_index in wire_grid.overlapping(pad_boxes[index]):
            if _pad_touches_copper(pad, wires[wire_index], copper):
                groups.union(("pad", index), ("wire", wire_index))
        for via_index in via_grid.overlapping(pad_boxes[index]):
            if _pad_touches_via(pad, vias[via_index], copper):
                groups.union(("pad", index), ("via", via_index))
        groups.union(("pad", first_at.setdefault(xy(pad["position"]), index)), ("pad", index))
    # Filled copper is continuous on its layer: every same-net pad, via or track whose copper
    # touches one filled polygon joins it, so vias into an inner-layer plane join everything
    # that plane serves, as KiCad's DRC sees the net.  An unfilled zone falls back to its
    # outline: pads whose centre lies inside it will be joined once the pour is filled.
    zone_copper: list[tuple[str, int]] = []
    for zone in zones:
        filled = [item for item in (zone.get("filled_polygons") or [])
                  if isinstance(item, dict) and len(item.get("outline") or []) >= 3]
        for polygon in filled:
            contacts = filled_polygon_contacts(
                FilledPolygonIndex(polygon_points(polygon["outline"])), str(polygon.get("layer", "")),
                pads, vias, tracks, copper)
            members = ([("pad", item) for item in contacts["pads"]]
                       + [("via", item) for item in contacts["vias"]]
                       + [("wire", item) for item in contacts["tracks"]])
            for member in members[1:]:
                groups.union(members[0], member)
            zone_copper.extend(members[:1])
        if filled:
            continue
        outline = polygon_points(zone.get("outline") or [])
        zone_layers = occupied_copper_layers(zone, copper)
        members = [index for index, pad in enumerate(pads)
                   if not zone_layers.isdisjoint(occupied_copper_layers(pad, copper))
                   and point_in_polygon(xy(pad["position"]), outline, include_boundary=True)]
        for member in members[1:]:
            groups.union(("pad", members[0]), ("pad", member))

    copper_roots = {groups.find(("wire", index)) for index in range(len(wires))}
    copper_roots |= {groups.find(("via", index)) for index in range(len(vias))}
    copper_roots |= {groups.find(member) for member in zone_copper}
    components: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for index, pad in enumerate(pads):
        components.setdefault(groups.find(("pad", index)), []).append(pad)
    return [{"pads": members, "has_copper": root in copper_roots}
            for root, members in components.items()]


def _closest_pad_pair(left: list[dict[str, Any]], right: list[dict[str, Any]]
                      ) -> tuple[dict[str, Any], dict[str, Any], float]:
    best = (left[0], right[0], math.inf)
    for left_pad in left:
        for right_pad in right:
            (lx, ly), (rx, ry) = xy(left_pad["position"]), xy(right_pad["position"])
            distance = math.hypot(rx - lx, ry - ly)
            if distance < best[2]:
                best = (left_pad, right_pad, distance)
    return best


def open_connection_report(graph: dict[str, Any], selected_codes: set[int] | None = None,
                            registry: dict[str, Any] | None = None
                            ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The minimal required pad-to-pad connections still open, plus a per-net summary.

    This is the authoritative "open" definition behind ``report_pcb_open_connections`` and the
    congestion-region tool: a net's required connections are the minimal spanning edges over its
    copper-connected pad components (``_net_open_connection_components``).  A connection that is
    electrically joined -- by a through-hole pad bridge, redundant copper, or a pour -- is
    therefore not open.

    Each edge carries the two terminal pad object ids (so the corridor analysis can be run), the
    compact human pad aliases, the world positions, and the owning footprint references.
    ``selected_codes`` narrows the nets considered; ``registry`` avoids a board re-read.
    """
    pads_by_net: dict[int, list[dict[str, Any]]] = {}
    for pad in graph.get("objects", {}).get("pads", []):
        net = int(pad.get("net", 0) or 0)
        if net > 0:
            pads_by_net.setdefault(net, []).append(pad)
    net_names = {int(item.get("code", 0) or 0): str(item.get("name", ""))
                 for item in graph.get("objects", {}).get("nets", [])}
    if registry is None:
        registry = build_pcb_object_alias_registry(graph)
    open_connections: list[dict[str, Any]] = []
    by_net: list[dict[str, Any]] = []
    for net in sorted(pads_by_net):
        if selected_codes is not None and net not in selected_codes:
            continue
        if len(pads_by_net[net]) < 2:
            continue
        components = net_open_connection_components(graph, net)
        if len(components) < 2:
            continue
        net_name = net_names.get(net, "")
        edges = _net_mst_edges(list(range(len(components))), lambda left, right: _closest_pad_pair(
            components[left]["pads"], components[right]["pads"])[2])
        reasons = {"no_copper": 0, "partial": 0}
        for left, right, _ in edges:
            left_pad, right_pad, dist = _closest_pad_pair(components[left]["pads"],
                                                          components[right]["pads"])
            reason = ("no_copper"
                      if not components[left]["has_copper"]
                      and not components[right]["has_copper"]
                      else "partial")
            reasons[reason] += 1
            from_alias = pcb_object_alias_for_object_id(registry, left_pad["object_id"]) or ""
            to_alias = pcb_object_alias_for_object_id(registry, right_pad["object_id"]) or ""
            open_connections.append({
                "connection_id": f"{net_name or net}:{from_alias}<->{to_alias}",
                "net": net, "net_name": net_name,
                "net_role": "plane_candidate" if is_rail_net_name(net_name) else "signal",
                "from_id": str(left_pad["object_id"]), "to_id": str(right_pad["object_id"]),
                "from_alias": from_alias, "to_alias": to_alias,
                "from_ref": str(left_pad.get("reference") or ""),
                "to_ref": str(right_pad.get("reference") or ""),
                "from_pos": [round(value, 6) for value in xy(left_pad["position"])],
                "to_pos": [round(value, 6) for value in xy(right_pad["position"])],
                "distance_mm": round(dist, 6),
                "reason": reason,
            })
        by_net.append({"net": net, "net_name": net_name, "open_count": len(edges),
                       "component_count": len(components), "pad_count": len(pads_by_net[net]),
                       "reasons": reasons})
    open_connections.sort(key=lambda item: (item["net_name"], item["from_alias"],
                                            item["to_alias"]))
    return open_connections, by_net


def open_connection_edges(graph: dict[str, Any], selected_codes: set[int] | None = None,
                           registry: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return open_connection_report(graph, selected_codes, registry)[0]


def connection_corridor_rect(conn: dict[str, Any], track_width_mm: float,
                              clearance_mm: float, margin_mm: float) -> dict[str, float]:
    """The corridor rectangle between an open connection's two pad centres.

    Uses the same inflation the ``explain_connection`` judge applies to its corridor analysis
    (``track_width/2 + clearance + margin``), so clustering and congestion-point geometry
    agree with the window analysis even when that call fails.
    """
    fx, fy = conn["from_pos"]
    tx, ty = conn["to_pos"]
    inflate = track_width_mm / 2.0 + clearance_mm + margin_mm
    return {
        "min_x": round(min(fx, tx) - inflate, 6),
        "min_y": round(min(fy, ty) - inflate, 6),
        "max_x": round(max(fx, tx) + inflate, 6),
        "max_y": round(max(fy, ty) + inflate, 6),
    }


def _rect_center(rect: dict[str, float]) -> list[float]:
    return [round((rect["min_x"] + rect["max_x"]) / 2.0, 6),
            round((rect["min_y"] + rect["max_y"]) / 2.0, 6)]


def _rects_overlap(left: dict[str, float], right: dict[str, float]) -> bool:
    return (left["min_x"] <= right["max_x"] and right["min_x"] <= left["max_x"]
            and left["min_y"] <= right["max_y"] and right["min_y"] <= left["max_y"])


def _rects_near(left: dict[str, float], right: dict[str, float], radius: float) -> bool:
    """True when the minimum distance between two rectangles is <= ``radius``."""
    dx = max(0.0, max(left["min_x"], right["min_x"]) - min(left["max_x"], right["max_x"]))
    dy = max(0.0, max(left["min_y"], right["min_y"]) - min(left["max_y"], right["max_y"]))
    return math.hypot(dx, dy) <= radius


def rect_in_region(rect: dict[str, float], region: dict[str, float]) -> bool:
    """True when a corridor rectangle intersects the caller's region.

    A circle region is matched by the distance from its centre to the rectangle
    (clamped to the rect); a rectangle region by rect-rect overlap.  A connection
    whose corridor passes through the region is in scope even when its mid-point
    sits just outside.
    """
    if "radius_mm" in region:
        cx, cy = float(region["cx"]), float(region["cy"])
        radius = float(region["radius_mm"])
        px = min(max(cx, rect["min_x"]), rect["max_x"])
        py = min(max(cy, rect["min_y"]), rect["max_y"])
        return math.hypot(cx - px, cy - py) <= radius
    return _rects_overlap(rect, {
        "min_x": float(region["min_x"]), "min_y": float(region["min_y"]),
        "max_x": float(region["max_x"]), "max_y": float(region["max_y"]),
    })


def _enrich_blocker(board: Path, registry: dict[str, Any], blocker: dict[str, Any],
                    intersect: dict[str, Any] | None, track_width_mm: float,
                    clearance_mm: float, net: int, copper: list[str]) -> dict[str, Any]:
    """One top blocker as the model reads it: alias + kind + layer + shape + clearance.

    The raw ``analysis.primary_blockers`` carries only identity; the corridor's
    ``intersecting_objects`` carry the layer/geometry/width, and ``explain_obstacle``
    (via :func:`_obstacle_shaped`) contributes the rules model's per-object shape and
    clearance.  The obstacle call is best-effort -- if it fails, the corridor-derived
    geometry still comes back.  Never returns a raw object id.
    """
    blocker_id = blocker.get("object_id")
    intersect = intersect or {}
    entry: dict[str, Any] = {
        "alias": pcb_object_alias_for_object_id(registry, blocker_id) or "",
        "kind": blocker.get("kind") or intersect.get("kind"),
        "net_name": blocker.get("net_name") or intersect.get("net_name") or "",
        "layer": intersect.get("layer"),
        "shape": (intersect.get("geometry") or {}).get("shape"),
        "blocked_rect_mm": (intersect.get("geometry") or {}).get("blocked_rect_mm"),
        "width_mm": intersect.get("width_mm"),
        "owner_footprint_reference": intersect.get("owner_footprint_reference") or "",
        "distance_from_centerline_mm": intersect.get("distance_from_centerline_mm"),
    }
    try:
        obstacle = obstacle_shaped(board, blocker_id, track_width_mm=track_width_mm,
                                    clearance_mm=clearance_mm, net=net, layers=copper)
        shapes = obstacle.get("shapes")
        if isinstance(shapes, list) and shapes and isinstance(shapes[0], dict):
            first = shapes[0]
            if first.get("layer"):
                entry["layer"] = first["layer"]
            if first.get("shape"):
                entry["shape"] = first["shape"]
            if first.get("blocked_rect_mm"):
                entry["blocked_rect_mm"] = first["blocked_rect_mm"]
            if first.get("owner_footprint_reference"):
                entry["owner_footprint_reference"] = first["owner_footprint_reference"]
        if obstacle.get("clearance_mm") is not None:
            entry["clearance_mm"] = obstacle["clearance_mm"]
    except Exception:
        # The corridor geometry is already in the entry; the rules model's per-object
        # shape/clearance is a diagnostic extra, never a reason to fail the region.
        pass
    return entry


def _shape_blockers(board: Path, registry: dict[str, Any], raw: dict[str, Any],
                    track_width_mm: float, clearance_mm: float, net: int, copper: list[str],
                    enrich: bool) -> list[dict[str, Any]]:
    """The top foreign blockers of one connection, alias-shaped and bounded to 3.

    ``enrich`` gates the per-object ``explain_obstacle`` call, which is the only
    way to get the per-object ``clearance_mm``; sealed/tight connections
    (the ones a next-move decision cares about) enrich, pass connections use the
    corridor geometry alone to stay cheap.
    """
    raw_blockers = (raw.get("analysis") or {}).get("primary_blockers") or []
    intersect_by_id = {str(item.get("object_id")): item
                       for item in (raw.get("intersecting_objects") or [])}
    blockers: list[dict[str, Any]] = []
    for blocker in raw_blockers[:3]:
        blocker_id = blocker.get("object_id")
        if not blocker_id:
            continue
        intersect = intersect_by_id.get(blocker_id)
        if enrich:
            entry = _enrich_blocker(board, registry, blocker, intersect,
                                    track_width_mm, clearance_mm, net, copper)
        else:
            entry = {
                "alias": pcb_object_alias_for_object_id(registry, blocker_id) or "",
                "kind": blocker.get("kind") or (intersect or {}).get("kind"),
                "net_name": blocker.get("net_name")
                            or (intersect or {}).get("net_name") or "",
                "layer": (intersect or {}).get("layer"),
                "shape": ((intersect or {}).get("geometry") or {}).get("shape"),
                "blocked_rect_mm": ((intersect or {}).get("geometry") or {}).get("blocked_rect_mm"),
                "width_mm": (intersect or {}).get("width_mm"),
                "owner_footprint_reference":
                    (intersect or {}).get("owner_footprint_reference") or "",
                "distance_from_centerline_mm":
                    (intersect or {}).get("distance_from_centerline_mm"),
            }
        if entry.get("alias"):
            blockers.append(entry)
    return blockers


def analyze_open_connection(board: Path, registry: dict[str, Any], conn: dict[str, Any],
                             track_width_mm: float, clearance_mm: float, margin_mm: float,
                             copper: list[str], per_net_widths: dict[str, float],
                             max_objects: int) -> dict[str, Any]:
    """Run the corridor/window analysis for one open connection and shape the result.

    Reuses :func:`_connection_spatial_context_shaped` (the same engine behind
    ``explain_pcb_connection_spatial_context``) with the per-net track width, and
    enriches the top blockers from :func:`_obstacle_shaped` for sealed/tight
    connections.  A per-connection engine failure degrades to the pad-geometry
    corridor with ``verdict: "unavailable"`` rather than failing the region.
    """
    net = conn["net"]
    net_width = float(per_net_widths.get(str(net), track_width_mm))
    base: dict[str, Any] = {
        "connection_id": conn["connection_id"],
        "net": net,
        "net_name": conn["net_name"],
        "net_role": conn["net_role"],
        "from": conn["from_alias"],
        "to": conn["to_alias"],
        "from_pos_mm": conn["from_pos"],
        "to_pos_mm": conn["to_pos"],
        "distance_mm": conn["distance_mm"],
        "reason": conn["reason"],
        "track_width_mm": net_width,
        "clearance_mm": clearance_mm,
        "required_width_mm": round(net_width + 2.0 * clearance_mm, 6),
        "corridor_rect_mm": conn["corridor_rect_mm"],
        "verdict": "unknown",
        "primary_blockers": [],
    }
    try:
        shaped, raw = connection_spatial_context_shaped(
            board, conn["from_id"], conn["to_id"], net_width, clearance_mm,
            margin_mm, max_objects)
        analysis = shaped.get("analysis") or {}
        context = shaped.get("context") or {}
        verdict = analysis.get("verdict", "unknown")
        base["available_window_mm"] = analysis.get("available_window_mm")
        base["verdict"] = verdict
        base["min_clearance_mm"] = analysis.get("min_clearance_mm")
        base["placement_variable_hint"] = bool(analysis.get("placement_variable_hint"))
        base["centerline_length_mm"] = context.get("centerline_length_mm")
        corridor = context.get("corridor_rect_mm")
        if isinstance(corridor, dict):
            base["corridor_rect_mm"] = corridor
        base["blocked_object_count"] = len(raw.get("intersecting_objects") or [])
        base["primary_blockers"] = _shape_blockers(
            board, registry, raw, net_width, clearance_mm, net, copper,
            enrich=verdict in ("sealed", "tight"))
    except Exception:
        base["verdict"] = "unavailable"
        base["reason_code"] = "provider_failed"
        base["blocked_object_count"] = 0
    return base


def cluster_congestion_regions(conns: list[dict[str, Any]],
                                cluster_radius_mm: float) -> list[dict[str, Any]]:
    """Group open connections whose corridor rectangles are near one another.

    Connections are unioned when their corridor rects are within
    ``cluster_radius_mm``; each connected component is one congested region.  The
    bbox is the union of the member corridor rects; the region verdict aggregates
    the per-connection window verdicts (sealed wins, then tight).  The output
    carries only human aliases and connection ids.
    """
    if not conns:
        return []
    joined = DisjointSet(range(len(conns)))

    for i in range(len(conns)):
        for j in range(i + 1, len(conns)):
            if _rects_near(conns[i]["corridor_rect_mm"], conns[j]["corridor_rect_mm"],
                           cluster_radius_mm):
                joined.union(i, j)


    clusters: list[dict[str, Any]] = []
    for members in joined.groups():
        rects = [conns[i]["corridor_rect_mm"] for i in members]
        bbox = {
            "min_x": round(min(rect["min_x"] for rect in rects), 6),
            "min_y": round(min(rect["min_y"] for rect in rects), 6),
            "max_x": round(max(rect["max_x"] for rect in rects), 6),
            "max_y": round(max(rect["max_y"] for rect in rects), 6),
        }
        nets = sorted({conns[i]["net_name"] for i in members if conns[i]["net_name"]})
        footprints = sorted({conns[i]["from_ref"] for i in members if conns[i]["from_ref"]}
                            | {conns[i]["to_ref"] for i in members if conns[i]["to_ref"]})
        verdicts = [conns[i].get("verdict") for i in members]
        sealed = sum(1 for value in verdicts if value == "sealed")
        tight = sum(1 for value in verdicts if value == "tight")
        passed = sum(1 for value in verdicts if value == "pass")
        cluster_verdict = "sealed" if sealed else "tight" if tight else "pass"
        clusters.append({
            "bbox_mm": bbox,
            "center_mm": _rect_center(bbox),
            "open_connection_count": len(members),
            "nets": nets,
            "footprints": footprints,
            "verdict": cluster_verdict,
            "sealed_count": sealed,
            "tight_count": tight,
            "pass_count": passed,
            "connections": [conns[i]["connection_id"] for i in members],
        })
    clusters.sort(key=lambda item: (-item["sealed_count"], -item["tight_count"],
                                    -item["open_connection_count"]))
    for index, cluster in enumerate(clusters):
        cluster["cluster_index"] = index
    return clusters


def congestion_points(conns: list[dict[str, Any]],
                       merge_radius_mm: float = 1.0) -> list[dict[str, Any]]:
    """Crossing/competition points where open connections' corridors overlap.

    Every pair of open connections whose corridor rectangles overlap contributes a
    point at the overlap-rect centre; the pair is a ``crossing`` when the two
    pad-to-pad centerlines actually intersect, otherwise ``competition`` (the
    inflated corridors compete for the same space without the copper crossing).
    Points whose centres sit within ``merge_radius_mm`` are merged so a cluster of
    corridors reports one point naming every connection involved.
    """
    pairs: list[dict[str, Any]] = []
    for i in range(len(conns)):
        for j in range(i + 1, len(conns)):
            left, right = conns[i], conns[j]
            if not _rects_overlap(left["corridor_rect_mm"], right["corridor_rect_mm"]):
                continue
            overlap = {
                "min_x": max(left["corridor_rect_mm"]["min_x"], right["corridor_rect_mm"]["min_x"]),
                "min_y": max(left["corridor_rect_mm"]["min_y"], right["corridor_rect_mm"]["min_y"]),
                "max_x": min(left["corridor_rect_mm"]["max_x"], right["corridor_rect_mm"]["max_x"]),
                "max_y": min(left["corridor_rect_mm"]["max_y"], right["corridor_rect_mm"]["max_y"]),
            }
            crossing = segments_intersect(
                tuple(left["from_pos"]), tuple(left["to_pos"]),
                tuple(right["from_pos"]), tuple(right["to_pos"]),
            )
            pairs.append({
                "center_mm": _rect_center(overlap),
                "connection_ids": [left["connection_id"], right["connection_id"]],
                "nets": sorted({left["net_name"], right["net_name"]}),
                "severity": "crossing" if crossing else "competition",
            })

    if not pairs:
        return []
    joined = DisjointSet(range(len(pairs)))

    for i in range(len(pairs)):
        for j in range(i + 1, len(pairs)):
            pi, pj = pairs[i], pairs[j]
            if math.hypot(pi["center_mm"][0] - pj["center_mm"][0],
                          pi["center_mm"][1] - pj["center_mm"][1]) <= merge_radius_mm:
                joined.union(i, j)


    points: list[dict[str, Any]] = []
    for members in joined.groups():
        member_pairs = [pairs[i] for i in members]
        cx = sum(item["center_mm"][0] for item in member_pairs) / len(member_pairs)
        cy = sum(item["center_mm"][1] for item in member_pairs) / len(member_pairs)
        nets: list[str] = []
        connection_ids: list[str] = []
        for item in member_pairs:
            for net in item["nets"]:
                if net and net not in nets:
                    nets.append(net)
            for connection_id in item["connection_ids"]:
                if connection_id not in connection_ids:
                    connection_ids.append(connection_id)
        severity = ("crossing"
                    if any(item["severity"] == "crossing" for item in member_pairs)
                    else "competition")
        points.append({
            "point_mm": [round(cx, 6), round(cy, 6)],
            "connection_ids": connection_ids,
            "nets": sorted(nets),
            "severity": severity,
            "overlap_count": len(member_pairs),
        })
    points.sort(key=lambda item: (-item["overlap_count"], item["severity"] != "crossing"))
    return points


def joined_by_fill(graph: dict[str, Any], pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """The pad ``pairs`` one component joins on a net with filled zone copper: a pour contact, or
    vias into an inner plane.  ``routing-review``'s connectivity reads tracks, arcs and vias only."""
    nets = {str(pad["object_id"]): int(pad.get("net") or 0) for pad in graph["objects"]["pads"]}
    filled = {int(zone.get("net") or 0) for zone in graph["objects"].get("zones") or []
              if zone.get("filled_polygons")}
    components: dict[int, dict[str, int]] = {}
    joined: set[tuple[str, str]] = set()
    for start, end in pairs:
        net = nets.get(start, 0)
        if net <= 0 or net != nets.get(end) or net not in filled:
            continue
        if net not in components:
            components[net] = {str(pad["object_id"]): index for index, component
                               in enumerate(net_open_connection_components(graph, net))
                               for pad in component["pads"]}
        members = components[net]
        if start in members and members[start] == members.get(end):
            joined.add((start, end))
    return joined
