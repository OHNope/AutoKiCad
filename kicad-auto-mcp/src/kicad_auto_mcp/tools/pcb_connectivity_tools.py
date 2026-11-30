"""PCB MCP tools for the connectivity tools workflow slice."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from ..core.drc_normalization import normalize_unconnected_items
from ..app.policies import ADJUDICATION, TARGET_CONNECTIVITY
from ..core.hash_utils import file_sha256
from ..core.outcome import CheckEvidence
from ..runtime.projection import validation_summary
from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_artifacts import read_artifact
from ..pcb.pcb_connectivity_analysis import (analyze_open_connection, cluster_congestion_regions,
                                             congestion_points, connection_corridor_rect,
                                             copper_layer_names, net_open_connection_components,
                                             open_connection_edges, open_connection_report,
                                             rect_in_region)
from ..pcb.pcb_layer_roles import classify_pcb_net_rows
from ..pcb.pcb_net_selection import resolve_net_codes
from ..pcb.pcb_object_refs import resolve_pad_id
from ..pcb.pcb_pad_aliases import build_pcb_object_alias_registry
from ..pcb.pcb_route_responses import shape_route_response_object_ids
from ..pcb.pcb_routing_review import check_pad_connectivity
from ..pcb.pcb_routing_gates import (
    adjudicate_connectivity as adjudicate_connectivity_report, drc_cross_check, latest_drc_evidence,
)
from ..pcb.pcb_routing_policy import validate_region
from ..pcb.pcb_routing_rules import routing_design_rules, with_net_track_widths
from ..pcb.response_profiles import persist_json_artifact, slim_artifact_ref
from ..runtime.server_core import error_response, resolve_board_path


def _pads_joined_by_filled_copper(board: Path, start_pad_id: str, end_pad_id: str) -> bool:
    """True when the zone-aware component traversal puts both pads in one component."""
    graph = read_pcb_graph(board)
    pads = {item["object_id"]: item for item in graph.get("objects", {}).get("pads", [])}
    start, end = pads.get(start_pad_id), pads.get(end_pad_id)
    if start is None or end is None:
        return False
    net = int(start.get("net", 0) or 0)
    if net <= 0 or net != int(end.get("net", 0) or 0):
        return False
    if not any(int(zone.get("net", 0) or 0) == net and zone.get("filled_polygons")
               for zone in graph.get("objects", {}).get("zones", [])):
        return False
    for component in net_open_connection_components(graph, net):
        members = {pad["object_id"] for pad in component["pads"]}
        if start_pad_id in members:
            return end_pad_id in members
    return False


@mcp.tool()
def check_pcb_target_pad_connectivity(board_path: str, start_pad_id: str, end_pad_id: str,
                                      layer: str | None = None) -> dict[str, Any]:
    """Verify same-net target pads are joined by tracks, arcs, vias and pad layer bridges.

    This is the same sidecar check every workspace transaction gate runs, so the tool and the
    gates never disagree about one board.
    """
    try:
        board = resolve_board_path(board_path)
        start_pad_id = resolve_pad_id(board, start_pad_id)
        end_pad_id = resolve_pad_id(board, end_pad_id)
        result = check_pad_connectivity(board, start_pad_id, end_pad_id, layer)
        if (not result.get("connected") and layer is None
                and _pads_joined_by_filled_copper(board, start_pad_id, end_pad_id)):
            # The sidecar does not read filled copper; a net closed through a pour or an
            # inner-layer plane (pad -> stub -> via -> In2.Cu fill -> via -> pad) is connected.
            result = {**result, "connected": True, "corrected": True,
                      "corrected_note": ("filled same-net zone copper joins the two pads "
                                         "(pour contact or vias into an inner-layer plane)")}
        board_hash = file_sha256(board)
        evidence = CheckEvidence(
            check="connectivity", status="verified" if result["connected"] else "rejected",
            subject={"board": board_hash}, provider="routing-review",
            scope={"pads": [start_pad_id, end_pad_id]})
        result["validation"] = validation_summary(
            TARGET_CONNECTIVITY.report({"connectivity": evidence}, {"board": board_hash}, None))
        return shape_route_response_object_ids(board, result)
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def report_pcb_open_connections(board_path: str,
                                nets: list[str] | None = None,
                                artifact_backed: bool = True) -> dict[str, Any]:
    """List the required pad-to-pad connections that are still open, per net.

    A net's netlist requirement is that every pad on it be joined to the net.  This
    reports, per net, the minimal set of pad-to-pad connections that would complete
    it (one spanning edge per unjoined copper component), each with its human pad
    aliases (``reference.number``), the net name, and a classified reason:
    ``no_copper`` when neither terminal touches any same-net copper at all,
    ``partial`` when some copper exists but the two terminals are not yet joined.

    The copper components are computed with the pad-aware corrected traversal (pads
    bridge layers, overlapping same-layer tracks are joined by width, and every filled
    polygon of the same net joins the pads, vias and tracks whose copper touches it, on
    any layer a via spans), so a net closed by a pour or by vias into an inner plane
    reports zero opens instead of spurious pad pairs.  ``drc_cross_check`` is scoped to
    the ``nets`` filter when one is given.  ``nets``
    filters by net name / ``net:<code>`` / bare code; omitted means every net with at
    least one open connection.  Model-facing output uses human aliases only -- never
    a raw ``segment:<uuid>`` or ``kicad_uuid``.

    ``artifact_backed`` persists the complete report to
    ``<board>/.kicad-auto/response-artifacts/`` and returns its hash-bound ``artifact`` ref.
    """
    try:
        board = resolve_board_path(board_path)
        graph = read_pcb_graph(board)
        selected = set(resolve_net_codes(board, nets)) if nets else None
        edges, by_net = open_connection_report(graph, selected)
        open_connections = [{
            "net": edge["net"], "net_name": edge["net_name"],
            "from": edge["from_alias"], "to": edge["to_alias"], "reason": edge["reason"],
            "distance_mm": edge["distance_mm"], "net_role": edge["net_role"],
        } for edge in edges]
        open_connections.sort(key=lambda item: (item["net_name"], item["from"], item["to"]))
        result = {
            "success": True,
            "schema_version": "pcb_open_connections.v1",
            "board": str(board),
            "open_connection_count": len(open_connections),
            "by_net": by_net,
            "open_connections": open_connections,
            "response_profile": "compact",
        }
        # This traversal and KiCad's DRC disagree in known ways; say so here rather
        # than leaving the model to remember that DRC is the authority.
        # A ``nets`` filter scopes the cross-check too: DRC opens on nets outside the filter
        # are not this report's misses.
        cross_check = drc_cross_check(
            board.parent, str(graph.get("source", {}).get("sha256", "")),
            sorted({str(entry["net_name"]) for entry in by_net if entry.get("net_name")}),
            scope_nets=(sorted({str(item.get("name") or "")
                                for item in graph.get("objects", {}).get("nets", [])
                                if int(item.get("code", 0) or 0) in selected} - {""})
                        if selected is not None else None),
        )
        result["drc_cross_check"] = cross_check
        if cross_check.get("warning"):
            result["warning"] = cross_check["warning"]
        if artifact_backed:
            result["artifact"] = slim_artifact_ref(persist_json_artifact(board.parent, "pcb-open-connections", result))
        return result
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def adjudicate_pcb_connectivity(
    board_path: str, scope: Literal["signal", "power", "all"] = "signal",
    nets: list[str] | None = None, drc_artifact_id: str | None = None,
    apply_receipt_artifact_id: str | None = None,
    plane_nets: list[str] | None = None,
    workspace_path: str | None = None, artifact_backed: bool = True,
) -> dict[str, Any]:
    """Adjudicate connectivity for one requested scope with explicit DRC semantics.

    ``signal`` scope does not fail because a deferred plane net is open.  A checker-only
    open is reported as ``checker_false_positive`` when the supplied DRC artifact (or the
    board's fresh DRC ledger) does not confirm it; a confirmed selected-scope open is the
    only blocking result.  Pass the DRC artifact from an apply receipt to avoid a second
    DRC call in the same routing run.
    """
    try:
        board = resolve_board_path(board_path)
        graph = read_pcb_graph(board)
        report = report_pcb_open_connections(str(board), nets=None, artifact_backed=False)
        opens = report.get("open_connections") if isinstance(report, dict) else []
        drc_nets: list[str] = []
        drc_available = False
        drc_source: dict[str, Any] = {}
        receipt_source = None
        if apply_receipt_artifact_id and not drc_artifact_id:
            root = Path(workspace_path).expanduser().resolve() if workspace_path else board.parent
            receipt = read_artifact(root, apply_receipt_artifact_id, "/", response_profile="full")
            value = receipt.get("value") if isinstance(receipt, dict) else None
            candidate = value.get("result") if isinstance(value, dict) else None
            if not isinstance(candidate, dict) and isinstance(value, dict):
                candidate = value
            drc_ref = candidate.get("drc_artifact") if isinstance(candidate, dict) else None
            if isinstance(drc_ref, dict) and isinstance(drc_ref.get("artifact_id"), str):
                drc_artifact_id = drc_ref["artifact_id"]
                receipt_source = apply_receipt_artifact_id
        if drc_artifact_id:
            root = Path(workspace_path).expanduser().resolve() if workspace_path else board.parent
            loaded = read_artifact(root, drc_artifact_id, "/", response_profile="full")
            value = loaded.get("value") if isinstance(loaded, dict) else None
            if isinstance(value, dict):
                items = value.get("unconnected_items")
                if not isinstance(items, list) and isinstance(value.get("report"), dict):
                    items = value["report"].get("unconnected_items")
                items = normalize_unconnected_items(items)
                drc_nets = sorted({str(item.get("netname") or "").lstrip("/")
                                    for item in (items or []) if isinstance(item, dict)
                                    and item.get("netname")})
                artifact_hash = str(value.get("board_hash") or value.get("source_board_sha256") or "")
                current_hash = str(graph.get("source", {}).get("sha256") or "")
                drc_available = (not artifact_hash or artifact_hash == current_hash) \
                    and all(item.get("netname") for item in items)
                drc_source = {"kind": "artifact", "artifact_id": drc_artifact_id,
                              "board_hash": artifact_hash, "stale": not drc_available,
                              **({"apply_receipt_artifact_id": receipt_source}
                                 if receipt_source else {})}
        if not drc_available:
            evidence = latest_drc_evidence(board.parent)
            current_hash = str(graph.get("source", {}).get("sha256", ""))
            if (evidence and str(evidence.get("board_sha256") or "") == current_hash
                    and not evidence.get("unresolved_net_count")):
                drc_nets = [str(item).lstrip("/") for item in evidence.get("unconnected_nets") or []]
                drc_available = True
                drc_source = {"kind": "ledger", "artifact_id": evidence.get("drc_artifact_id"),
                              "board_hash": evidence.get("board_sha256")}
        result = adjudicate_connectivity_report(
            opens if isinstance(opens, list) else [], scope=scope, nets=nets,
            drc_unconnected_nets=drc_nets, drc_available=drc_available,
            plane_nets=plane_nets,
        )
        board_hash = str(graph.get("source", {}).get("sha256"))
        evidence = {name: item.model_copy(update={"subject": {"board": board_hash}})
                    for name, item in result.pop("evidence").items()}
        report = ADJUDICATION.report(evidence, {"board": board_hash}, None)
        result.update({"success": True, "validation": validation_summary(report),
                       "board": str(board), "board_hash": board_hash,
                       "drc_source": drc_source,
                       "open_connection_count": len(opens) if isinstance(opens, list) else 0})
        if artifact_backed:
            artifact = persist_json_artifact(board.parent, "pcb-connectivity-adjudication", result)
            result["artifact"] = {key: artifact[key] for key in (
                "artifact_id", "schema_version", "workspace_relative_path", "sha256",
                "canonical_sha256", "file_sha256") if key in artifact}
        return result
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def classify_pcb_nets(board_path: str, nets: list[str] | None = None,
                      artifact_backed: bool = True) -> dict[str, Any]:
    """Classify every net (or the named subset) into plane / differential-pair / signal.

    ``plane`` — GND/rail patterns (GND, AGND, DGND, PGND, VCC*, VDD*, +5V, VIN...) that a zone
    pour normally carries.  ``differential_pair`` — a name-convention pair (``*_P``/``*_N``,
    ``*+``/``*-``, up to two trailing digits) that is not a supply rail, excluding nets already on
    a filled zone.  ``signal`` — everything else.

    On plane-class rows, ``fanout_layers`` names actual same-net pours the fan-out planner accepts,
    including on signal-typed stacks. ``plane_mode`` retains the routing layer policy.

    The pair rule mirrors ``evaluate_pcb_differential_pairs`` (uppercase P/N, +/- suffix,
    power-like bases excluded), so the classification never disagrees with the review tool.  This
    is the lightweight netlist classifier for routing-stage carrier decisions -- it reads the
    board graph, not a full semantic-analysis handoff.  ``artifact_backed`` persists the report to
    ``<board>/.kicad-auto/response-artifacts/``.
    """
    try:
        board = resolve_board_path(board_path)
        graph = read_pcb_graph(board)
        selected: set[int] | None = None
        if nets:
            selected = set(resolve_net_codes(board, nets))
        rows, by_class = classify_pcb_net_rows(graph, selected)
        result = {
            "success": True,
            "schema_version": "pcb_net_classification.v1",
            "board": str(board),
            "net_count": len(rows),
            "by_class": by_class,
            "nets": rows,
        }
        if artifact_backed:
            result["artifact"] = slim_artifact_ref(persist_json_artifact(board.parent, "pcb-net-classification", result))
        return result
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def report_pcb_congestion_region(
    board_path: str,
    nets: list[str] | None = None,
    region: dict[str, float] | None = None,
    max_objects: int = 40,
    max_open_connections: int = 30,
    track_width_mm: float | None = None,
    clearance_mm: float | None = None,
    margin_mm: float = 0.5,
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Return the region-level geometry bundle for a congested area of the board.

    When a negotiated route fails and the grid-refinement ladder is exhausted, the
    agent needs the *geometry* of the congested area to decide the next move --
    move a footprint via displacement, rip + re-route via a layer hand-off, or
    declare a genuine seal.  The failure response names blocker identities with no
    geometry and full geometry is per-connection, so this tool bundles the region:
    it clusters the still-open required connections by proximity (each cluster with
    a bbox and the nets/footprints/verdicts involved), runs the corridor/window
    analysis on each open connection in scope (reusing
    ``explain_pcb_connection_spatial_context``), enriches the top blockers with the
    router's shape/clearance (reusing ``explain_pcb_obstacle``), and reports the
    corridor-overlap crossing/competition points.

    ``nets`` filters by net name / ``net:<code>`` / bare code (omitted = every net
    with an open connection).  ``region`` is a circle ``{cx, cy, radius_mm}`` or a
    rectangle ``{min_x, min_y, max_x, max_y}``; only connections whose corridor
    rectangle intersects it are in scope.  ``track_width_mm``/``clearance_mm``
    resolve from the project's ``.kicad_pro`` Default netclass when omitted (with
    per-net netclass widths applied per connection); ``margin_mm`` inflates the
    corridor rect exactly as ``explain_pcb_connection_spatial_context`` does.

    ``max_open_connections`` bounds how many connections get the full corridor
    analysis (sealed/tight first); ``max_objects`` bounds the intersecting-object
    list per connection.  The response is compact: every object is named by its
    human alias (``reference.number`` pads, ``reference`` footprints, compact
    ``track:/via:`` ids) -- never a raw ``segment:<uuid>``/``kicad_uuid``.
    """
    try:
        board = resolve_board_path(board_path)
        validate_region(region)
        graph = read_pcb_graph(board)
        registry = build_pcb_object_alias_registry(graph)

        selected: set[int] | None = None
        if nets:
            selected = set(resolve_net_codes(board, nets))

        rules = routing_design_rules(board, track_width_mm=track_width_mm,
                                     clearance_mm=clearance_mm)
        tw = rules["values"]["track_width_mm"]
        cl = rules["values"]["clearance_mm"]
        per_net = with_net_track_widths(rules, board, None) or {}
        copper = copper_layer_names(graph)

        opens = open_connection_edges(graph, selected, registry)
        in_scope: list[dict[str, Any]] = []
        for conn in opens:
            conn = dict(conn)
            conn["corridor_rect_mm"] = connection_corridor_rect(conn, tw, cl, margin_mm)
            if region is not None and not rect_in_region(conn["corridor_rect_mm"], region):
                continue
            in_scope.append(conn)

        # Analyze the most-decision-relevant connections first: non-plane nets and
        # the shortest (most likely to be a fine-pitch seal), then bound.
        in_scope.sort(key=lambda item: (item["net_role"] != "signal",
                                       item["distance_mm"], item["connection_id"]))
        analyzed = in_scope[:max_open_connections]
        truncated_connections = len(in_scope) > max_open_connections

        detailed: list[dict[str, Any]] = []
        for conn in analyzed:
            entry = analyze_open_connection(board, registry, conn, tw, cl, margin_mm,
                                             copper, per_net, max_objects)
            detailed.append(entry)

        verdict_by_id = {entry["connection_id"]: entry["verdict"] for entry in detailed}
        for conn in in_scope:
            conn["verdict"] = verdict_by_id.get(conn["connection_id"], "unknown")

        clusters = cluster_congestion_regions(in_scope, cluster_radius_mm=1.0)
        points = congestion_points(in_scope, merge_radius_mm=1.0)
        points_shown = points[:max_objects]
        truncated_points = len(points) > max_objects

        blockers_enriched = sum(
            1 for entry in detailed
            for blocker in entry.get("primary_blockers") or []
            if blocker.get("clearance_mm") is not None)

        result = {
            "success": True,
            "schema_version": "pcb_congestion_region.v1",
            "board": str(board),
            "scope": {
                "nets": list(nets) if nets else None,
                "resolved_net_codes": sorted(selected) if selected else None,
                "region": region,
                "track_width_mm": tw,
                "clearance_mm": cl,
                "margin_mm": margin_mm,
                "net_width_source": rules["sources"]["track_width_mm"],
                "net_clearance_source": rules["sources"]["clearance_mm"],
                "per_net_track_widths": dict(sorted(per_net.items()))
                if per_net else None,
                "open_connection_count_total": len(opens),
                "open_connection_count_in_scope": len(in_scope),
                "analyzed_connection_count": len(detailed),
            },
            "congested_regions": clusters,
            "open_connections": detailed,
            "congestion_points": points_shown,
            "counts": {
                "open_connections": len(detailed),
                "clusters": len(clusters),
                "congestion_points": len(points_shown),
                "blockers_enriched": blockers_enriched,
                "truncated_connections": truncated_connections,
                "truncated_points": truncated_points,
            },
            "truncated": truncated_connections or truncated_points,
        }
        if artifact_backed:
            result["artifact"] = slim_artifact_ref(persist_json_artifact(board.parent, "pcb-congestion-region", result))
        return result
    except Exception as exc:
        return error_response(exc)

__all__ = [
    "adjudicate_pcb_connectivity",
    "check_pcb_target_pad_connectivity",
    "classify_pcb_nets",
    "report_pcb_congestion_region",
    "report_pcb_open_connections",
]
