"""PCB MCP tools for the read tools workflow slice."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from ..core.git import git_show
from ..core.errors import KicadAutoError, ProviderUnavailable
from ..core.cli import run_pcb_drc
from ..core.drc_normalization import (ZONE_FRAGMENT, normalize_unconnected_items,
                                      zone_fragment_count)
from ..core.read_artifacts import validate_large_response_options
from ..runtime.mcp_runtime import mcp
from ..core.models import SliceMaxItems
from ..core.operation_control import get_operation_status
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_artifacts import list_artifacts, read_artifact, read_artifact_slices
from ..pcb.pcb_pad_aliases import (
    build_pcb_object_alias_registry, pcb_object_alias_for_object_id, resolve_pad_ref_results,
)
from ..pcb.pcb_drc_phase import drc_severity_summary
from ..pcb.pcb_postfill import locate_zone_fragments
from ..pcb.pcb_power_implementation import plan_power_implementation
from ..pcb.pcb_projection import diff_pcb_projections, pcb_projection
from ..pcb.pcb_review_helpers import (
    DRC_COMPACT_LIMIT, DRC_SUMMARY_LIMIT, SEVERITY_RANK, build_uuid_alias_map,
    drc_unconnected_digest, drc_violation_digest,
)
from ..pcb.pcb_design_rules import (board_design_rules, default_netclass_of,
                                    local_clearance_regions, project_sibling, read_netclasses)
from ..pcb.pcb_routing_gates import recommend_pilot_budget, record_drc_evidence
from ..pcb.pcb_routing_rules import routing_design_rules
from ..pcb.pcb_tool_contracts import ArtifactReadProjection, GraphSliceProjection
from ..pcb.pcb_workspace_helpers import envelope_offset, placement_envelope_compact
from ..core.project_records import inspect_project_records
from ..pcb.response_profiles import (
    LargeResponseProfile, persist_json_artifact, slim_artifact_ref,
)
from ..app.policies import PCB_DRC, found
from ..runtime.projection import validation_summary
from ..runtime.server_core import error_response, resolve_board_path
from ..core.snapshot_refs import snapshot_matches
from ..pcb.pcb_plan_region import boxes_intersect, object_bbox
from ..pcb.pcb_track_overlap import collinear_overlap_report




@mcp.tool()
def plan_pcb_power_implementation(
    power_tree: dict[str, Any], board_path: str | None = None,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Compile ``power_tree.v1`` into per-rail track/zone/mixed implementation intent.

    This is a planning tool, not a hidden board mutation.  It resolves source, sink and
    decoupling ownership against ``board_path`` when supplied, emits the physical carrier,
    path, zone and validation requirements for each rail, and fails closed on missing geometry
    or forbidden-domain ambiguity.  Apply the resulting ordinary track/zone operations through
    the existing workspace mutation tools, then use ``adjudicate_pcb_connectivity`` for the
    requested signal/power scope.
    """
    try:
        validate_large_response_options(response_profile, artifact_backed)
        board = resolve_board_path(board_path) if board_path else None
        graph = read_pcb_graph(board) if board is not None else None
        plan = plan_power_implementation(
            power_tree, graph,
            board_hash=(str(graph.get("source", {}).get("sha256", "")) if graph else None),
        )
        root = board.parent if board is not None else None
        artifact = (persist_json_artifact(root, "pcb-power-implementation-plan", plan)
                    if artifact_backed and root is not None else None)
        if response_profile == "full" or not artifact:
            result = dict(plan)
        else:
            result = {
                "success": plan.get("success"), "schema_version": plan.get("schema_version"),
                "status": plan.get("status"), "board_hash": plan.get("board_hash"),
                "ground_net": plan.get("ground_net"), "rail_count": len(plan.get("rails") or []),
                "rails": [{
                    "rail_id": item.get("rail_id"), "net": item.get("net"),
                    "mode": item.get("mode"), "status": item.get("status"),
                    "path_count": len(item.get("paths") or []),
                    "zone": ({key: item["zone"].get(key) for key in ("net", "layer", "status")
                              if key in item["zone"]} if isinstance(item.get("zone"), dict) else None),
                    "blocker_count": len(item.get("blockers") or []),
                } for item in plan.get("rails") or []],
                "blockers": plan.get("blockers") or [],
                "validation_requirements": plan.get("validation_requirements") or [],
                "response_profile": response_profile,
                "artifact_backed": True,
            }
        if artifact:
            result["plan_artifact"] = {
                key: artifact[key] for key in ("artifact_id", "schema_version",
                                                "workspace_relative_path", "sha256",
                                                "canonical_sha256", "file_sha256")
                if key in artifact
            }
        return result
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def recommend_pcb_pilot_budget(board_path: str, net_count: int | None = None) -> dict[str, Any]:
    """Recommend a bounded pilot budget from the current board's scale and obstacle density."""
    try:
        board = resolve_board_path(board_path)
        graph = read_pcb_graph(board)
        result = recommend_pilot_budget(graph, net_count)
        result.update({"board": str(board), "board_hash": graph.get("source", {}).get("sha256")})
        return result
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def read_pcb_generation_artifact_slices(
    workspace_path: str, queries: list[dict[str, Any]],
    response_profile: LargeResponseProfile = "compact",
    artifact_id: str | None = None,
) -> dict[str, Any]:
    """Read multiple bounded JSON artifact slices in one call.

    Each query names an ``artifact_id`` and optional JSON pointer, field projection and item
    budget; a top-level ``artifact_id`` is the default for queries that name none.  Invalid
    selectors are returned as slice-local errors, so successful reads do not need to be repeated
    after one typo.
    """
    try:
        validate_large_response_options(response_profile, True)
        if artifact_id is not None:
            queries = [{**query, "artifact_id": artifact_id} if isinstance(query, dict)
                       and not query.get("artifact_id") else query for query in queries]
        return read_artifact_slices(Path(workspace_path), queries,
                                    response_profile=response_profile)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def read_pcb_generation_graph(
    board_path: str, response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Read a compact PCB graph index by default; request full only for local consumers."""
    try:
        validate_large_response_options(response_profile, artifact_backed)
        path = resolve_board_path(board_path)
        graph = read_pcb_graph(path)
        artifact = persist_json_artifact(path.parent, "pcb-graph", graph) if artifact_backed else None
        if response_profile == "full":
            result = {"success": True, "response_profile": response_profile,
                      "artifact_backed": artifact_backed, "graph": graph}
        else:
            result = {
                "success": True, "response_profile": response_profile,
                "artifact_backed": artifact_backed,
                "snapshot": graph["source"], "counts": graph["board"]["counts"],
                "copper_layers": graph["board"]["copper_layers"],
                "limitations": graph.get("limitations", []),
                # The board outline is the anchor every other board-level number is
                # read against, so even the compact profile carries the bounding box.
                "outline_bbox": graph["board"].get("outline_bbox"),
            }
            if response_profile == "summary":
                result["outline_geometry"] = graph["board"].get("outline_geometry")
                result["object_kinds"] = sorted(graph["objects"])
        if artifact:
            result["graph_artifact"] = slim_artifact_ref(artifact)
        return result
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def read_pcb_generation_graph_slice(
    board_path: str, references: list[str] | None = None,
    net_names: list[str] | None = None, object_ids: list[str] | None = None,
    kinds: list[str] | None = None, max_items: SliceMaxItems = 100,
    expected_board_sha256: str | None = None, snapshot_ref: str | None = None,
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
        if expected_board_sha256 and snapshot_ref:
            raise ValueError("supply either expected_board_sha256 or snapshot_ref, not both")
        expected = expected_board_sha256 or snapshot_ref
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
                             "filled_polygon_count": item.get("filled_polygon_count")}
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
        return {
            "success": True, "schema_version": "pcb_graph_slice.v1",
            "snapshot": graph["source"],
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
        }
    except Exception as exc:
        return error_response(exc)

def _item_layers(kind: str, item: dict[str, Any]) -> set[str]:
    if kind == "footprints":
        return {str(item.get("layer") or "")}
    values = item.get("layers")
    return {str(value) for value in values} if isinstance(values, list) else {str(item.get("layer") or "")}


@mcp.tool()
def read_pcb_region_slice(
    board_path: str, region_mm: list[float], layers: list[str] | None = None,
    kinds: list[str] | None = None, include_connected_hop: bool = True,
    include_geometry: bool = False, max_items: SliceMaxItems = 100,
    expected_board_sha256: str | None = None, snapshot_ref: str | None = None,
) -> dict[str, Any]:
    """Read compact structured data for one rendered board-space rectangle.

    Call after ``render_pcb_region``. It emits objects intersecting ``region_mm`` and,
    when requested, the local copper that crosses the region boundary. It does not expand
    every remote pad on a shared net, preserving the local token budget.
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
        if expected_board_sha256 and snapshot_ref:
            raise ValueError("supply either expected_board_sha256 or snapshot_ref, not both")
        graph = read_pcb_graph(resolve_board_path(board_path))
        actual_sha256 = str(graph["source"]["sha256"])
        expected = expected_board_sha256 or snapshot_ref
        if expected and not snapshot_matches(actual_sha256, expected):
            raise KicadAutoError("stale_snapshot", "the board changed since the expected snapshot",
                                 expected=expected, current=actual_sha256)
        aliases = {"footprint": "footprints", "pad": "pads", "track": "tracks", "arc": "arcs",
                   "via": "vias", "zone": "zones", "keepout": "keepouts", "board_edge": "board_edges"}
        selected_kinds = {aliases.get(str(kind), str(kind)) for kind in (kinds or graph["objects"].keys())}
        unknown = sorted(selected_kinds - set(graph["objects"]))
        if unknown:
            raise ValueError(f"unknown graph object kind(s): {', '.join(unknown)}")
        wanted_layers = {str(layer) for layer in layers or []}
        registry = build_pcb_object_alias_registry(graph)
        objects: dict[str, list[dict[str, Any]]] = {}
        boundary_copper: list[dict[str, Any]] = []
        local_nets: set[str] = set()
        total_matched = 0
        remaining = max_items
        for kind, items in graph["objects"].items():
            if kind not in selected_kinds:
                continue
            matches = []
            for item in items:
                if wanted_layers and not (_item_layers(kind, item) & wanted_layers):
                    continue
                bbox = object_bbox(kind, item)
                if not boxes_intersect(bbox, region):
                    continue
                matches.append(item)
                net = str(item.get("net_name") or "")
                if net:
                    local_nets.add(net)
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
                if include_geometry and (bbox := object_bbox(kind, item)):
                    row["bbox_mm"] = {"min_x": bbox[0], "min_y": bbox[1], "max_x": bbox[2], "max_y": bbox[3]}
                selected.append(row)
            objects[kind] = selected
            remaining -= len(selected)
        return {"success": True, "schema_version": "pcb_region_slice.v1", "snapshot": graph["source"],
                "scope": {"region_mm": list(region), "layers": sorted(wanted_layers), "kinds": sorted(selected_kinds),
                          "include_connected_hop": include_connected_hop, "include_geometry": include_geometry},
                "objects": objects, "local_net_names": sorted(local_nets),
                # Boundary copper is deliberately a continuation, not a claim that every
                # distant pad on the same net is connected through a zone or island.
                "continuations": boundary_copper[:max_items], "returned_count": sum(map(len, objects.values())),
                "matched_count": total_matched, "truncated": total_matched > sum(map(len, objects.values())),
                "max_items": max_items}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def resolve_pcb_pad_refs(board_path: str, refs: list[str]) -> dict[str, Any]:
    """Resolve ``reference.number`` pad aliases (``U1.3``) against one board.

    Routing tools speak ``pad:<uuid>`` object ids, which are not a conversation
    identifier.  This is the backend lookup that turns a human alias into the pad
    the router will accept -- call it to confirm which pad a name means, or to
    resolve every pad of a reference (a bare ``U1`` lists all of its pads).

    Every input gets a row; nothing fails the whole call.  Rows carry ``status``:
    ``ok`` with the resolved ``object_id`` (plus ``reference``/``number``/
    ``net_name``/``position``), or ``error`` with a typed ``error_code``:
    ``no_footprint_on_board`` (e.g. ``C1.1`` when C1 has no footprint placed),
    ``no_such_pad``, ``ambiguous_pad`` (the reference's pad number repeats, such
    as U1's 13 GND pads all numbered 41) or ``unknown_pad_reference``.
    """
    try:
        graph = read_pcb_graph(resolve_board_path(board_path))
        return {
            "success": True,
            "schema_version": "pcb_pad_resolution.v1",
            "board": resolve_board_path(board_path),
            "snapshot": graph.get("source"),
            "refs": resolve_pad_ref_results(graph, list(refs)),
        }
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def list_pcb_generation_artifacts(workspace_path: str,
                                  include_json_pointers: bool = True) -> dict[str, Any]:
    """List hash-bound JSON artifacts with workspace-relative paths and JSON Pointer indexes.

    Set ``include_json_pointers=False`` when the call only needs to discover artifact ids and
    hashes: the pointer index is by far the largest part of the response and is worth its size
    only when the artifact's shape is still unknown.
    """
    try:
        return list_artifacts(workspace_path, include_json_pointers)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def read_pcb_generation_artifact(
    workspace_path: str, artifact_id: str, json_pointer: str, max_items: Annotated[int, Field(ge=1, le=5000)] = 100,
    response_profile: LargeResponseProfile = "compact",
    fields: list[str] | None = None, drop_fields: list[str] | None = None,
    projection: ArtifactReadProjection = "value",
) -> dict[str, Any]:
    """Read one bounded JSON Pointer slice from a workspace artifact.

    ``max_items`` bounds list length, not item size, so a single large object (one
    ``component_blocks`` entry, one review finding) can still exceed the response budget on its own.
    Use ``fields`` to keep only named top-level keys of the pointed-at object or of each array
    element, or ``drop_fields`` to remove the bulky ones.  When the field names are not known yet,
    ``projection="field_names"`` returns the names and per-field byte cost with no leaf content --
    and because it carries no leaf content it is the one projection allowed to read the root
    pointer ``"/"`` under a compact profile.  A root *value* read still requires ``full``.

    ``artifact.available_json_pointers`` is echoed only for a root read, since a call that already
    names a pointer would otherwise re-read the identical index on every slice of the same file;
    ``list_pcb_generation_artifacts`` remains the place to obtain it.
    """
    try:
        return read_artifact(workspace_path, artifact_id, json_pointer, max_items, response_profile,
                             fields, drop_fields, projection)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def read_pcb_drc_report(board_path: str,
                        response_profile: LargeResponseProfile = "compact",
                        artifact_backed: bool = True,
                        refill_zones: bool = False) -> dict[str, Any]:
    """Read the KiCad DRC report for one board without shelling out to kicad-cli or parsing .rpt files.

    A routing run keeps needing three answers -- which connections a blocked net left unconnected,
    whether a thermal is starved, and whether a patch introduced new violations -- and none of
    them requires opening a raw report.  This runs the same ``kicad-cli pcb drc`` the rest of the
    server uses and returns the verdict, per-type counts and bounded per-violation digests inline,
    with the complete report kept addressable through ``drc_artifact`` so a diagnosis never has to
    parse the board or a ``.rpt`` file by hand.

    The underlying DRC is memoized on the board's contents and its design-rule sidecars, so reading
    the report again for one unchanged board -- or reading it right after a mutation that already
    ran DRC on the same candidate -- costs nothing.  That makes a repeat read cheap, not free of
    judgement: the per-type breakdown of a patch's own damage is already on its ``drc_delta``.

    ``response_profile`` controls how much is inlined: ``compact`` returns the counts, per-type
    rollup, the first few violations (errors first) and the first few unconnected items;
    ``summary`` a larger bounded slice; ``full`` the complete report.  ``artifact_backed``
    defaults to true and persists the complete report for every profile; set it to false to keep
    the full report inline as the only copy.

    ``refill_zones=True`` refills zones on a temporary copy first (the board is never written),
    so stale-fill violations disappear; its result is not recorded as the board's DRC evidence.

    A zone cited against itself is one pour split into islands: counted as an open, tagged
    ``kind: "zone_fragment"``, and (without ``refill_zones``) located in ``zone_fragments``.

    ``custom_rules`` shows KiCad loaded the ``.kicad_dru``.  A file KiCad rejects (kicad-cli would
    silently drop every custom rule) returns ``error_code: drc_custom_rules_not_loaded`` with
    ``drc_custom_rules.parse_error`` instead of a report.
    """
    try:
        validate_large_response_options(response_profile, artifact_backed)
        board = resolve_board_path(board_path)
        drc = run_pcb_drc(board, refill_zones=True) if refill_zones else run_pcb_drc(board)
        if drc.get("success") is not True:
            raise ProviderUnavailable("kicad-cli", "kicad-cli DRC did not report success",
                                      board=str(board))
        report = drc["report"]
        violations = report.get("violations") if isinstance(report.get("violations"), list) else []
        unconnected = normalize_unconnected_items(report.get("unconnected_items"))
        by_type: dict[str, int] = {}
        for item in violations:
            if isinstance(item, dict):
                name = str(item.get("type") or "unknown")
                by_type[name] = by_type.get(name, 0) + 1
        ordered = sorted((item for item in violations if isinstance(item, dict)),
                         key=lambda item: SEVERITY_RANK.get(str(item.get("severity") or ""), 3))
        unconnected_ordered = [item for item in unconnected if isinstance(item, dict)]
        # DRC evidence names cited objects by their compact alias (reference.number etc.).
        graph = read_pcb_graph(board)
        uuid_alias = build_uuid_alias_map(graph, build_pcb_object_alias_registry(graph))
        severity = drc_severity_summary(drc)
        subject = {"board": str(graph.get("source", {}).get("sha256", ""))}
        validation = validation_summary(PCB_DRC.report({"drc": found(
            "drc", severity["blocking"], subject, errors=severity["error_count"],
            footprint_intrinsic=severity["footprint_intrinsic_count"],
            unconnected=severity["unconnected_count"])}, subject, None))
        complete = {
            "success": True, "validation": validation,
            "schema_version": "pcb_drc_report.v1", "board": str(board),
            "clean": bool(drc.get("clean")), "violation_count": len(violations),
            "unconnected_count": len(unconnected),
            "zone_fragment_unconnected_count": zone_fragment_count(unconnected),
            "total_count": len(violations) + len(unconnected),
            "by_type": dict(sorted(by_type.items())),
            "custom_rules": drc.get("custom_rules"),
            "violations": [drc_violation_digest(item, uuid_alias, drc.get("footprint_owners") or {})
                           for item in ordered],
            "unconnected_items": [drc_unconnected_digest(item, uuid_alias)
                                  for item in unconnected_ordered],
            "report": report,
        }
        if complete["zone_fragment_unconnected_count"] and not refill_zones:
            # KiCad cites the zone twice at its anchor; name the islands from the board's fill.
            # A refilled copy is discarded, so its islands cannot be read back here.
            zones = sorted({str(cited.get("uuid")) for item in unconnected
                            if item.get("kind") == ZONE_FRAGMENT
                            for cited in (item.get("items") or [])[:1] if isinstance(cited, dict)})
            complete["zone_fragments"] = [locate_zone_fragments(graph, zone) for zone in zones]
        artifact = (persist_json_artifact(board.parent, "pcb-drc", complete)
                    if artifact_backed else None)
        # Record the unconnected nets so the connectivity tools can announce a
        # divergence from DRC instead of leaving the model to notice one.  A refilled
        # report describes a board state the file does not hold, so it is not evidence.
        if not refill_zones:
            record_drc_evidence(
                board.parent, str(graph.get("source", {}).get("sha256", "")),
                complete["unconnected_items"],
                artifact_id=(artifact or {}).get("artifact_id"),
                clean=bool(drc.get("clean")),
            )
        if response_profile == "full" or not artifact_backed:
            result = dict(complete)
        else:
            limit = DRC_SUMMARY_LIMIT if response_profile == "summary" else DRC_COMPACT_LIMIT
            digests = complete["violations"]
            unconnected_digests = complete["unconnected_items"]
            result = {key: complete[key] for key in
                      ("success", "validation", "schema_version", "board", "clean",
                       "violation_count",
                       "unconnected_count", "zone_fragment_unconnected_count",
                       "total_count", "by_type", "custom_rules") if key in complete}
            if complete.get("zone_fragments"):
                result["zone_fragments"] = complete["zone_fragments"]
            result["violations"] = digests[:limit]
            result["violations_truncated"] = len(digests) > limit
            result["unconnected_items"] = unconnected_digests[:limit]
            result["unconnected_truncated"] = len(unconnected_digests) > limit
        result["response_profile"] = response_profile
        result["artifact_backed"] = artifact_backed
        result["zones_refilled"] = bool(refill_zones)
        if artifact:
            result["drc_artifact"] = slim_artifact_ref(artifact)
        return result
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def read_pcb_design_rules(board_path: str) -> dict[str, Any]:
    """Read the project's netclasses and board design rules from the sibling ``.kicad_pro``.

    A routing agent that wants to confirm a netclass width used to grep/sed/``json.load``
    the project file by hand.  This is the same file the router resolves dimensions
    from, so the answer cannot drift from what a route actually used: every netclass
    class (verbatim, including ``track_width``/``clearance``/``via_diameter``/
    ``via_drill`` where stated), the ``netclass_assignments`` and
    ``netclass_patterns``, the ``Default`` class the router inherits from, and the
    non-netclass board design rules (``min_hole_to_hole`` etc.).  ``resolved_routing_defaults``
    is the four routing dimensions resolved the way a routing call resolves them (explicit ->
    project netclass -> builtin), so "which width would a route actually use" is answered
    without a second call.

    Absent or unreadable project files degrade to ``netclass_status: "absent"/"unreadable"``
    with empty netclasses, never an error.  ``local_clearance_rules`` lists the courtyard-scoped
    ``.kicad_dru`` rules written by the ``add_local_clearance_rule`` patch op.
    """
    try:
        board = resolve_board_path(board_path)
        project = project_sibling(board, ".kicad_pro")
        netclasses = read_netclasses(project)
        entry = default_netclass_of(netclasses)
        resolved = routing_design_rules(board)
        return {
            "success": True,
            "schema_version": "pcb_design_rules.v1",
            "board": str(board),
            "project_path": netclasses.get("path"),
            "netclass_status": netclasses.get("status"),
            "default_netclass": entry,
            "netclasses": {
                "classes": netclasses.get("classes"),
                "assignments": netclasses.get("assignments"),
                "patterns": netclasses.get("patterns"),
            },
            "design_rules": board_design_rules(project),
            "local_clearance_rules": [
                {key: region[key] for key in ("rule", "footprint", "layers", "clearance_mm",
                                              "applies_when")}
                for region in local_clearance_regions(board)],
            "resolved_routing_defaults": {
                "values": resolved["values"], "sources": resolved["sources"],
                "netclass_name": resolved["netclass_name"],
            },
        }
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def get_pcb_generation_operation_status(operation_id: str,
                                       workspace_path: str | None = None) -> dict[str, Any]:
    """Return durable progress/status for one PCB generation operation."""
    try:
        return {"success": True, **get_operation_status(
            operation_id, Path(workspace_path) if workspace_path else None,
        )}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def inspect_kicad_auto_records(project_root: str) -> dict[str, Any]:
    """Inventory removable run records and protected design-semantic state."""
    try:
        return inspect_project_records(Path(project_root))
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def evaluate_pcb_track_overlaps(board_path: str, max_groups: int = 50) -> dict[str, Any]:
    """Report same-net, same-layer collinear straight segments whose spans overlap.

    Such copper is counted twice by every length sum (net length, pair skew, tuning) while
    KiCad DRC stays silent.  ``nets[]`` gives per-net ``summed_length_mm`` vs
    ``union_length_mm``; ``groups[]`` lists each overlapping collinear set and the ``covered``
    members wholly inside another.  Read-only; repair with
    ``cleanup_pcb_workspace_track_overlaps``.
    """
    try:
        graph = read_pcb_graph(resolve_board_path(board_path))
        report = collinear_overlap_report((graph.get("objects") or {}).get("tracks") or [])
        groups = report["groups"]
        limit = max(0, int(max_groups))
        return {"success": True, "board": resolve_board_path(board_path), "snapshot": graph.get("source"),
                **report, "groups": groups[:limit],
                "groups_truncated": max(0, len(groups) - limit)}
    except Exception as exc:
        return error_response(exc)


def _board_at_git_ref(board: Path, ref: str, directory: Path) -> Path:
    """``board`` and its .kicad_pro/.kicad_dru as committed at ``ref``, written to ``directory``."""
    if not ref.strip() or ref.startswith("-"):
        raise ValueError("before_git_ref must name a commit, branch or tag")
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        name = board.with_suffix(suffix).name
        shown = git_show(board.parent, ref, name)
        if shown is not None:
            (directory / name).write_bytes(shown)
        elif suffix == ".kicad_pcb":
            raise ValueError(f"cannot read {name} at {ref}")
    return directory / board.name


@mcp.tool()
def diff_pcb_boards(board_path: str, before_board_path: str | None = None,
                    before_git_ref: str | None = None, limit: SliceMaxItems = 20) -> dict[str, Any]:
    """Semantic diff of a board against an earlier one, in board terms rather than pixels.

    The earlier board is ``before_board_path``, or ``board_path`` as committed at
    ``before_git_ref`` (with its .kicad_pro/.kicad_dru). Footprints match by schematic symbol
    path, so re-annotation reads as a reference change. Layers: parts and netlist (together
    ``electrical_equivalent``), placement, footprints (library geometry), routing (which pads
    copper joins, as report_pcb_open_connections; ``routing_equivalent``), copper (per net;
    re-segmenting a straight run is not a change; ``region`` bbox suits render_pcb_region),
    zones, zone_fill (derived), board, rules, presentation. A KiCad re-save or file-format
    upgrade alone diffs empty. Lists are capped at ``limit``.
    """
    try:
        board = resolve_board_path(board_path)
        if (before_board_path is None) == (before_git_ref is None):
            raise ValueError("give exactly one of before_board_path or before_git_ref")
        if not 1 <= int(limit) <= 500:
            raise ValueError("limit must be between 1 and 500")
        with tempfile.TemporaryDirectory(prefix="kicad-auto-diff-") as scratch:
            if before_git_ref is not None:
                before = _board_at_git_ref(board, before_git_ref, Path(scratch))
                before_label = f"{before_git_ref}:{board.name}"
            else:
                before = resolve_board_path(before_board_path or "")
                before_label = str(before)
            diff = diff_pcb_projections(pcb_projection(before), pcb_projection(board), int(limit))
        return {"success": True, "schema_version": "pcb_semantic_diff.v1",
                "before": before_label, "after": str(board), **diff,
                "response_profile": "compact"}
    except Exception as exc:
        return error_response(exc)


__all__ = [
    "diff_pcb_boards",
    "evaluate_pcb_track_overlaps",
    "get_pcb_generation_operation_status",
    "inspect_kicad_auto_records",
    "list_pcb_generation_artifacts",
    "plan_pcb_power_implementation",
    "read_pcb_design_rules",
    "read_pcb_drc_report",
    "read_pcb_generation_artifact",
    "read_pcb_generation_artifact_slices",
    "read_pcb_generation_graph",
    "read_pcb_generation_graph_slice",
    "read_pcb_region_slice",
    "recommend_pcb_pilot_budget",
    "resolve_pcb_pad_refs",
]
