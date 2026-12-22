"""Spatial and object projections of the PCB graph."""

from __future__ import annotations

import math
from typing import Any

from ..core.errors import KicadAutoError
from ..core.geometry import copper_path, path_points, polygons_bbox, xy
from ..core.models import SliceMaxItems
from ..core.snapshot_refs import snapshot_matches
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_layer_roles import occupied_copper_layers
from ..pcb.pcb_pad_aliases import build_pcb_object_alias_registry, pcb_object_alias_for_object_id
from ..pcb.pcb_object_boxes import Box, boxes_intersect, object_bbox
from ..pcb.pcb_tool_contracts import GraphSliceProjection
from ..pcb.pcb_workspace_helpers import envelope_offset, placement_envelope_compact
from ..runtime.mcp_responses import fits_compact
from ..runtime.mcp_runtime import mcp
from ..runtime.response_contracts import CONTRACTS
from ..runtime.server_core import error_response, resolve_board_path


def _bounded_slice(result: dict[str, Any], *, debug_full: bool = False) -> dict[str, Any]:
    """Keep a prefix in graph order. Charge continuations and net names to their returned rows."""
    schema = CONTRACTS["read_pcb_region_slice"].profiles["default"] if "continuations" in result else None
    if result["truncated"]:
        result["truncated_by"] = "max_items"
    if debug_full or fits_compact(result, schema=schema):
        return result

    candidates = result["objects"]
    continuations = result.get("continuations", [])
    result.update(truncated=True, truncated_by="byte_budget")

    def prefix(count: int) -> None:
        objects = {}
        for kind, rows in candidates.items():
            objects[kind] = rows[:count]
            count -= len(objects[kind])
        result["objects"] = objects
        counts = {kind: len(rows) for kind, rows in objects.items()}
        result["returned_count"] = sum(counts.values())
        if "returned_count_by_kind" in result:
            result["returned_count_by_kind"] = counts
        if "continuations" in result:
            aliases = {row.get("alias") for rows in objects.values() for row in rows}
            result["continuations"] = [row for row in continuations if row["alias"] in aliases]
            result["local_net_names"] = sorted({row["net_name"] for rows in objects.values()
                                                for row in rows if row.get("net_name")}
                                               | {row["name"] for row in objects.get("nets", [])})

    low, high = 0, result["returned_count"]
    while low < high:
        middle = (low + high + 1) // 2
        prefix(middle)
        if fits_compact(result, schema=schema):
            low = middle
        else:
            high = middle - 1
    prefix(low)
    if not fits_compact(result, schema=schema):
        raise KicadAutoError("invalid_filter", "slice selectors exceed the response budget")
    return result


@mcp.tool()
def read_pcb_generation_graph_slice(
    board_path: str, references: list[str] | None = None,
    net_names: list[str] | None = None, object_ids: list[str] | None = None,
    kinds: list[str] | None = None, max_items: SliceMaxItems = 100,
    expected_board_ref: str | None = None,
    projection: GraphSliceProjection = "object_ref", include_pads: bool = False,
    include_envelopes: bool = False, include_geometry: bool = False,
    max_items_by_kind: dict[str, SliceMaxItems] | None = None,
    exact_refs_only: bool = False,
    debug_full_projection: bool = False,
) -> dict[str, Any]:
    """Read a bounded top-level graph slice with explicit projection and per-kind limits.

    Use ``placement_envelope_compact`` for exact occupancy geometry: it returns the placed
    envelope polygons (courtyard plus any pad/silk that protrudes from it, each named in
    ``polygon_roles``) and footprint keepout outlines without the land pattern's per-pad polygons,
    which is the cheap answer to "what does this part actually occupy".

    Use ``pad_pose_compact`` to answer "which pads sit where, on which net" in one call: for
    ``pads`` it returns ``number``, ``alias`` (``reference.number``), ``reference``, ``net_name``,
    ``position`` (``x_mm``/``y_mm``), ``drill`` and ``layers``, and falls through to the
    ``object_ref`` projection for every other kind.  Objects are named by their human aliases --
    pads as ``reference.number``, footprints as ``reference``, and tracks/vias/zones/keepouts by
    compact ids -- never by a raw ``object_id``/UUID.  ``projection="full"`` is a debugging /
    reconstruction escape hatch and additionally requires ``debug_full_projection=true``.

    Use ``zone_ref_compact`` to read a zone's fill status cheaply: for ``zones`` it returns
    ``alias`` (``zone:<net>:<layer>:<i>``), ``net_name``, ``layer``, ``layers``, ``filled`` and
    ``filled_polygon_count`` without the ``filled_polygons`` geometry, and falls through to the
    ``object_ref`` projection for every other kind.  That ``alias`` is a legal
    ``update_pcb_workspace_zone`` target, so reading a zone's fill status never forces
    ``projection="full"`` just to obtain an ``object_id``.
    """
    try:
        if not any((references, net_names, object_ids, kinds)):
            raise ValueError("at least one reference, net_name, object_id or kind is required")
        if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= 500:
            raise ValueError("max_items must be an integer between 1 and 500")
        if projection not in {"full", "object_ref", "pad_pose_compact",
                              "footprint_pose_compact", "placement_envelope_compact",
                              "zone_ref_compact"}:
            raise ValueError("projection must be full, object_ref, pad_pose_compact, "
                             "footprint_pose_compact, placement_envelope_compact or "
                             "zone_ref_compact")
        if not isinstance(debug_full_projection, bool):
            raise ValueError("debug_full_projection must be a boolean")
        if projection == "full" and not debug_full_projection:
            raise ValueError(
                "projection=full is restricted to explicit debugging or artifact reconstruction; "
                "set debug_full_projection=true, or use a compact projection"
            )
        if not isinstance(exact_refs_only, bool):
            raise ValueError("exact_refs_only must be a boolean")
        for flag_name, flag in (("include_pads", include_pads),
                                ("include_envelopes", include_envelopes),
                                ("include_geometry", include_geometry)):
            if not isinstance(flag, bool):
                raise ValueError(f"{flag_name} must be a boolean")
        raw_per_kind = max_items_by_kind or {}
        if not isinstance(raw_per_kind, dict) or any(
                not isinstance(kind, str) or not isinstance(limit, int) or isinstance(limit, bool) or
                not 1 <= limit <= 500 for kind, limit in raw_per_kind.items()):
            raise ValueError("max_items_by_kind values must be integers between 1 and 500")
        per_kind_aliases = {"footprint": "footprints", "pad": "pads", "net": "nets",
                            "track": "tracks", "arc": "arcs", "via": "vias",
                            "zone": "zones", "keepout": "keepouts", "board_edge": "board_edges"}
        per_kind = {per_kind_aliases.get(kind, kind): limit
                    for kind, limit in raw_per_kind.items()}
        graph = read_pcb_graph(resolve_board_path(board_path))
        actual_sha256 = str(graph["source"]["sha256"])
        # Every compact projection names objects by their human alias; only "full"
        # keeps the authoritative UUIDs (which the artifact also carries).
        object_alias_registry = (build_pcb_object_alias_registry(graph)
                                 if projection != "full" else None)
        expected = expected_board_ref
        if expected and not snapshot_matches(actual_sha256, expected):
            raise KicadAutoError("stale_snapshot", "the board changed since the expected snapshot",
                                 expected=expected, current=actual_sha256)
        wanted_refs = {str(item) for item in references or []}
        wanted_nets = {str(item) for item in net_names or []}
        wanted_ids = {str(item) for item in object_ids or []}
        requested_kinds = {str(item) for item in kinds or []}
        kind_aliases = {"footprint": "footprints", "pad": "pads", "net": "nets",
                        "track": "tracks", "arc": "arcs", "via": "vias",
                        "zone": "zones", "keepout": "keepouts", "board_edge": "board_edges"}
        wanted_kinds = {kind_aliases.get(item, item) for item in requested_kinds}
        unknown_kinds = sorted(wanted_kinds - set(graph["objects"]))
        if unknown_kinds:
            raise ValueError(f"unknown graph object kind(s): {', '.join(unknown_kinds)}")
        selected: dict[str, list[dict[str, Any]]] = {}
        remaining = max_items
        total_matched = 0
        matched_by_kind: dict[str, int] = {}
        returned_by_kind: dict[str, int] = {}

        def project(kind: str, item: dict[str, Any]) -> dict[str, Any]:
            if projection == "pad_pose_compact" and kind == "pads":
                # The escape-and-diagnose view: which pads sit where, on which net, so a
                # routing agent can answer "which J1 pads are on net GND and where are they"
                # in one call instead of parsing pcb_graph.json by hand.  The ``reference.number``
                # alias IS the identifier here -- a pad found in this view is handed straight
                # back to a routing tool as ``J1.1``, never as a ``pad:<uuid>``.
                position = item.get("position") if isinstance(item.get("position"), dict) else {}
                projected = {"number": item.get("number"), "reference": item.get("reference"),
                             "net_name": item.get("net_name"), "position": position,
                             "drill": item.get("drill"), "layers": item.get("layers")}
                alias = pcb_object_alias_for_object_id(object_alias_registry, item.get("object_id"))
                if alias:
                    projected["alias"] = alias
                return projected
            if projection == "zone_ref_compact" and kind == "zones":
                # The cheap "is this zone filled / how many polygons" view: net, layer(s) and
                # fill status, with the compact ``zone:<net>:<layer>:<i>`` id as the identifier.
                alias = pcb_object_alias_for_object_id(object_alias_registry, item.get("object_id"))
                projected = {"net_name": item.get("net_name"), "layer": item.get("layer"),
                             "layers": item.get("layers"), "filled": item.get("filled"),
                             "filled_polygon_count": item.get("filled_polygon_count"),
                             **({"teardrop_type": item["teardrop_type"]} if item.get("teardrop_type") else {})}
                if alias:
                    projected["alias"] = alias
                return projected
            if projection in ("object_ref", "pad_pose_compact", "zone_ref_compact"):
                projected = {"kind": kind}
                projected.update({key: item[key] for key in
                                  ("reference", "name", "net_name", "code")
                                  if key in item})
                alias = pcb_object_alias_for_object_id(object_alias_registry, item.get("object_id"))
                if alias:
                    projected["alias"] = alias
                return projected
            if projection == "footprint_pose_compact" and kind == "footprints":
                position = item.get("position") if isinstance(item.get("position"), dict) else {}
                envelope = item.get("placement_envelope") or {}
                extended = bool(envelope.get("envelope_source")) and \
                    envelope["envelope_source"] != envelope.get("source")
                return {"reference": item.get("reference"),
                        "x": position.get("x_mm"), "y": position.get("y_mm"),
                        "rotation": item.get("rotation_deg"), "locked": item.get("locked"),
                        "bbox": item.get("bbox"),
                        "envelope_offset_mm": envelope_offset(item),
                        # Only when the library courtyard does not cover its own pads/silk.
                        **({"envelope_source": envelope["envelope_source"]} if extended else {})}
            if projection == "placement_envelope_compact" and kind == "footprints":
                return placement_envelope_compact(item, object_alias_registry)
            projected = dict(item)
            if not include_pads:
                projected.pop("pads", None)
            if not include_envelopes:
                projected.pop("envelopes", None)
                projected.pop("placement_envelope", None)
            if not include_geometry:
                for key in ("geometry", "outline", "polygon", "polygons"):
                    projected.pop(key, None)
            return projected

        for kind, items in graph["objects"].items():
            if wanted_kinds and kind not in wanted_kinds:
                continue
            matches = []
            for item in items:
                ref_match = str(item.get("reference", "")) in wanted_refs
                net_match = str(item.get("net_name", item.get("name", ""))) in wanted_nets
                object_match = str(item.get("object_id", "")) in wanted_ids
                if exact_refs_only and wanted_refs:
                    selector_match = ref_match
                else:
                    selector_match = ref_match or net_match or object_match
                # A kind selector is a filter, not an additional union branch: when callers
                # provide both kinds and refs/nets/object IDs, the result must stay inside the
                # requested kinds and match at least one of the other selectors.
                has_non_kind_selector = bool(wanted_refs or wanted_nets or wanted_ids)
                matched = (kind in wanted_kinds if not has_non_kind_selector else selector_match)
                if matched:
                    matches.append(item)
            total_matched += len(matches)
            matched_by_kind[kind] = len(matches)
            limit = min(max(remaining, 0), per_kind.get(kind, max_items))
            selected[kind] = [project(kind, item) for item in matches[:limit]]
            returned_by_kind[kind] = len(selected[kind])
            remaining -= len(selected[kind])
        return _bounded_slice({
            "success": True, "schema_version": "pcb_graph_slice.v2",
            "snapshot": graph["source"], "snapshot_ref": graph["source"]["sha256"],
            "scope": {"references": sorted(wanted_refs), "net_names": sorted(wanted_nets),
                      "object_ids": sorted(wanted_ids), "kinds": sorted(requested_kinds),
                      "projection": projection, "include_pads": include_pads,
                      "include_envelopes": include_envelopes, "include_geometry": include_geometry,
                      "exact_refs_only": exact_refs_only},
            "objects": selected, "returned_count": sum(map(len, selected.values())),
            "matched_count": total_matched, "matched_count_by_kind": matched_by_kind,
            "returned_count_by_kind": returned_by_kind,
            "truncated": total_matched > sum(map(len, selected.values())),
            "max_items": max_items, "max_items_by_kind": per_kind,
        }, debug_full=projection == "full")
    except Exception as exc:
        return error_response(exc)


def _matches_layer(kind: str, item: dict[str, Any], wanted: set[str], copper: list[str]) -> bool:
    if kind == "board_edges":
        return "Edge.Cuts" in wanted
    if kind == "vias":
        return bool(wanted & occupied_copper_layers(item, copper))
    declared = item.get("layers") or [item.get("layer", "")]
    return any(layer == pattern or (pattern.startswith("*.") and layer.endswith(pattern[1:]))
               or (pattern == "F&B.Cu" and layer in {"F.Cu", "B.Cu"})
               for layer in wanted for pattern in declared
               if not layer.endswith(".Cu") or layer in copper)


def _region_bbox(kind: str, item: dict[str, Any]) -> Box | None:
    if kind != "board_edges":
        return object_bbox(kind, item)
    if item["geometry_kind"] == "gr_circle":
        x, y = xy(item["center"])
        radius = math.dist((x, y), xy(item["end"]))
        return x - radius, y - radius, x + radius, y + radius
    points = (path_points(copper_path(item)) if item["geometry_kind"] == "gr_arc"
              else [xy(point) for point in item["points"]])
    return polygons_bbox([points])


@mcp.tool()
def read_pcb_region_slice(
    board_path: str, region_mm: list[float], layers: list[str] | None = None,
    kinds: list[str] | None = None, include_connected_hop: bool = True,
    include_geometry: bool = False, max_items: SliceMaxItems = 100,
    expected_board_ref: str | None = None, nets: list[str] | None = None,
) -> dict[str, Any]:
    """Read objects in a board rectangle by layer and net. With nets, include footprints
    with a matching pad and omit netless edges and keepouts. Vias match their layer span.
    """
    try:
        if not isinstance(region_mm, list) or len(region_mm) != 4 or any(
                isinstance(value, bool) or not isinstance(value, (int, float)) for value in region_mm):
            raise ValueError("region_mm must be [min_x, min_y, max_x, max_y]")
        region = tuple(float(value) for value in region_mm)
        if region[0] >= region[2] or region[1] >= region[3]:
            raise ValueError("region_mm must have min values strictly below max values")
        if not isinstance(include_connected_hop, bool) or not isinstance(include_geometry, bool):
            raise ValueError("include_connected_hop and include_geometry must be booleans")
        if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= 500:
            raise ValueError("max_items must be an integer between 1 and 500")
        graph = read_pcb_graph(resolve_board_path(board_path))
        actual_sha256 = str(graph["source"]["sha256"])
        expected = expected_board_ref
        if expected and not snapshot_matches(actual_sha256, expected):
            raise KicadAutoError("stale_snapshot", "the board changed since the expected snapshot",
                                 expected=expected, current=actual_sha256)
        aliases = {"footprint": "footprints", "pad": "pads", "track": "tracks", "arc": "arcs",
                   "via": "vias", "zone": "zones", "keepout": "keepouts", "board_edge": "board_edges"}
        selected_kinds = {aliases.get(str(kind), str(kind)) for kind in (kinds or graph["objects"].keys())}
        unknown = sorted(selected_kinds - set(graph["objects"]))
        if unknown:
            raise ValueError(f"unknown graph object kind(s): {', '.join(unknown)}")
        wanted_layers = set(layers or [])
        wanted_nets = set(nets or [])
        matching_refs = set()
        if wanted_nets:
            known = {item["name"] for item in graph["objects"]["nets"] if item["name"]}
            if wanted_nets - known:
                raise KicadAutoError("invalid_filter", "net filter contains unknown names",
                                     known_net_count=len(known))
            matching_refs = {pad["reference"] for pad in graph["objects"]["pads"]
                             if pad["net_name"] in wanted_nets}
        registry = build_pcb_object_alias_registry(graph)
        objects: dict[str, list[dict[str, Any]]] = {}
        boundary_copper: list[dict[str, Any]] = []
        local_nets: set[str] = set()
        total_matched = 0
        remaining = max_items
        local_net_rows = wanted_nets and "nets" in selected_kinds
        for kind, items in graph["objects"].items():
            if kind == "nets" or (kind not in selected_kinds and not local_net_rows):
                continue
            matches = []
            for item in items:
                if wanted_nets and item.get("net_name") not in wanted_nets and not (
                        kind == "footprints" and item["reference"] in matching_refs):
                    continue
                if wanted_layers and not _matches_layer(kind, item, wanted_layers,
                                                       graph["board"]["copper_layers"]):
                    continue
                bbox = _region_bbox(kind, item)
                if not boxes_intersect(bbox, region):
                    continue
                net = str(item.get("net_name") or "")
                if net:
                    local_nets.add(net)
                if kind not in selected_kinds:
                    continue
                matches.append(item)
                if include_connected_hop and kind in {"tracks", "arcs"} and bbox:
                    endpoints = [item.get(key) for key in ("start", "end") if isinstance(item.get(key), dict)]
                    if any(not (region[0] <= point["x_mm"] <= region[2] and region[1] <= point["y_mm"] <= region[3])
                           for point in endpoints):
                        boundary_copper.append({"kind": kind, "net_name": net,
                                                "alias": pcb_object_alias_for_object_id(registry, item.get("object_id"))})
            total_matched += len(matches)
            selected = []
            for item in matches[:max(remaining, 0)]:
                row = {"kind": kind}
                row.update({key: item[key] for key in ("reference", "number", "net_name", "layer", "layers",
                                                       "position", "start", "end", "width_mm", "size_mm", "drill_mm")
                            if key in item})
                alias = pcb_object_alias_for_object_id(registry, item.get("object_id"))
                if alias:
                    row["alias"] = alias
                if include_geometry and (bbox := _region_bbox(kind, item)):
                    row["bbox_mm"] = {"min_x": bbox[0], "min_y": bbox[1], "max_x": bbox[2], "max_y": bbox[3]}
                selected.append(row)
            objects[kind] = selected
            remaining -= len(selected)
        if local_net_rows:
            names = [row for row in graph["objects"]["nets"] if row["name"] in local_nets]
            objects["nets"] = [{"kind": "nets", "name": row["name"], "code": row["code"]}
                               for row in names[:remaining]]
            total_matched += len(names)
        return _bounded_slice({"success": True, "schema_version": "pcb_region_slice.v2", "snapshot": graph["source"],
                "snapshot_ref": graph["source"]["sha256"],
                "scope": {"region_mm": list(region), "layers": sorted(wanted_layers),
                          "nets": sorted(wanted_nets), "kinds": sorted(selected_kinds),
                          "include_connected_hop": include_connected_hop, "include_geometry": include_geometry},
                "objects": objects, "local_net_names": sorted(local_nets),
                # Boundary copper is deliberately a continuation, not a claim that every
                # distant pad on the same net is connected through a zone or island.
                "continuations": boundary_copper[:max_items], "returned_count": sum(map(len, objects.values())),
                "matched_count": total_matched, "truncated": total_matched > sum(map(len, objects.values())),
                "max_items": max_items})
    except Exception as exc:
        return error_response(exc)
