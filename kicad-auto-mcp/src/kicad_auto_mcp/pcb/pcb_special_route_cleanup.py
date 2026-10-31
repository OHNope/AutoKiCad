"""Idempotency helpers for partial special-route retries."""

from __future__ import annotations

from typing import Any


def _coordinate_key(point: Any) -> tuple[float, float] | None:
    try:
        if isinstance(point, dict):
            return (round(float(point["x_mm"]), 9), round(float(point["y_mm"]), 9))
        if isinstance(point, list) and len(point) == 2:
            return (round(float(point[0]), 9), round(float(point[1]), 9))
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return None


def track_geometry_key(item: dict[str, Any]) -> tuple[Any, ...] | None:
    start = _coordinate_key(item.get("start"))
    end = _coordinate_key(item.get("end"))
    if start is None or end is None:
        return None
    endpoints = tuple(sorted((start, end)))
    try:
        width = round(float(item.get("width_mm", 0.0)), 9)
        net = int(item.get("net") or 0)
    except (TypeError, ValueError):
        return None
    return (net, str(item.get("layer") or ""), width, *endpoints)


def via_geometry_key(item: dict[str, Any]) -> tuple[Any, ...] | None:
    position = _coordinate_key(item.get("position"))
    if position is None:
        return None
    try:
        net = int(item.get("net") or 0)
        size = round(float(item.get("size_mm", 0.0)), 9)
        drill = round(float(item.get("drill_mm", 0.0)), 9)
    except (TypeError, ValueError):
        return None
    layers = tuple(sorted(str(layer) for layer in item.get("layers") or []))
    return (net, position, size, drill, layers)


def special_route_net_scope(
    graph: dict[str, Any], net_pad_groups: list[list[str]],
) -> tuple[set[int], set[int]]:
    selected_pad_ids = {str(pad_id) for group in net_pad_groups for pad_id in group}
    pads_by_net: dict[int, set[str]] = {}
    selected_codes: set[int] = set()
    for pad in graph.get("objects", {}).get("pads", []) or []:
        net = int(pad.get("net") or 0)
        pad_id = str(pad.get("object_id") or "")
        if net > 0:
            pads_by_net.setdefault(net, set()).add(pad_id)
        if pad_id in selected_pad_ids and net > 0:
            selected_codes.add(net)
    replaceable_codes = {
        net for net in selected_codes
        if pads_by_net.get(net, set()) <= selected_pad_ids
    }
    return selected_codes, replaceable_codes


def duplicate_special_route_ripup_operations(
    graph: dict[str, Any], selected_codes: set[int], replaceable_codes: set[int],
) -> list[dict[str, Any]]:
    """Remove only duplicate partial-net copper; complete nets are handled elsewhere."""
    seen_tracks: set[tuple[Any, ...]] = set()
    seen_vias: set[tuple[Any, ...]] = set()
    duplicate_items: list[tuple[str, dict[str, Any]]] = []
    for collection, key_fn, operation, seen in (
        ("tracks", track_geometry_key, "remove_track", seen_tracks),
        ("vias", via_geometry_key, "remove_via", seen_vias),
    ):
        for item in graph.get("objects", {}).get(collection, []) or []:
            try:
                net = int(item.get("net") or 0)
            except (TypeError, ValueError):
                continue
            if net not in selected_codes or net in replaceable_codes:
                continue
            key = key_fn(item)
            if key is None or key not in seen:
                if key is not None:
                    seen.add(key)
                continue
            duplicate_items.append((operation, item))
    duplicate_items.sort(key=lambda pair: (
        pair[0], str(pair[1].get("object_id") or ""),
    ))
    operations: list[dict[str, Any]] = []
    for operation, item in duplicate_items:
        object_id = item.get("object_id")
        uuid = item.get("kicad_uuid")
        if isinstance(object_id, str) and isinstance(uuid, str):
            operations.append({"op": operation, "target": {
                "object_id": object_id, "kicad_uuid": uuid,
            }})
    return operations


def filter_existing_special_route_additions(
    graph: dict[str, Any], operations: list[dict[str, Any]],
    selected_codes: set[int], replaceable_codes: set[int],
) -> list[dict[str, Any]]:
    """Make a partial-leg plan safe to replay against already accepted copper."""
    existing_tracks = {
        track_geometry_key(item)
        for item in graph.get("objects", {}).get("tracks", []) or []
    }
    existing_vias = {
        via_geometry_key(item)
        for item in graph.get("objects", {}).get("vias", []) or []
    }
    filtered: list[dict[str, Any]] = []
    for operation in operations:
        op = operation.get("op")
        arguments = operation.get("arguments") or {}
        if op == "add_track":
            try:
                net = int(arguments.get("net") or 0)
            except (TypeError, ValueError):
                net = 0
            item = {"net": net, "layer": arguments.get("layer"),
                    "width_mm": arguments.get("width_mm"),
                    "start": arguments.get("start"), "end": arguments.get("end")}
            key = track_geometry_key(item)
            if net in selected_codes and net not in replaceable_codes and key in existing_tracks:
                continue
        elif op == "add_via":
            try:
                net = int(arguments.get("net") or 0)
            except (TypeError, ValueError):
                net = 0
            item = {"net": net, "position": arguments.get("at"),
                    "size_mm": arguments.get("size_mm"),
                    "drill_mm": arguments.get("drill_mm"),
                    "layers": arguments.get("layers")}
            key = via_geometry_key(item)
            if net in selected_codes and net not in replaceable_codes and key in existing_vias:
                continue
        filtered.append(operation)
    return filtered
