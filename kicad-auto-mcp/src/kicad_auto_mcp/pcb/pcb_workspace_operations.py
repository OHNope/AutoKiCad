"""Workspace outline and zone operations, and the negotiated-route replay, for PCB candidates."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from .pcb_board import _polygon_points, read_pcb_graph
from .pcb_board_outline_intent import (BoardOutlineIntentError, load_intent,
                                       mounting_hole_positions, outline_verdict)
from .pcb_board_constraints import (
    resolve_workspace_board_routing_constraints,
    verify_plan_board_routing_constraints,
)
from ..core.outcome import PlanEnvelope
from .pcb_plan_apply import attach_connectivity, connectivity_judge, not_applicable, plan_staged
from .pcb_workspace_tx import StagedApply
from .pcb_plan_lengths import project_connection_lengths
from .pcb_route_plans import (COPPER_ADDITION_OPS, plan_pad_groups, plan_routed_pairs,
                              plan_solved_partial_ok, plan_unrouted_connections)
from .pcb_zones import pour_zones, resolve_auto_pad_connection, zones_overlap
from .response_profiles import _ROUTE_PLAN_MAX_ITEMS, failure_detail_compact
from ..core.errors import KicadAutoError
from .pcb_routing_errors import fail_closed_incomplete_route


def _rounded_rectangle_operations(outline: list[list[float]], radius: float,
                                  width_mm: float) -> list[dict[str, Any]]:
    """Edge.Cuts operations for an axis-aligned rectangle with tangent corner arcs.

    The octagon whose chamfers join the arc end points is drawn first, so the outline is closed
    at every step; the four chamfer edges are then replaced by arcs through their corners.
    """
    xs = sorted({round(float(point[0]), 6) for point in outline})
    ys = sorted({round(float(point[1]), 6) for point in outline})
    if len(outline) != 4 or len(xs) != 2 or len(ys) != 2:
        raise ValueError("corner_radius_mm needs an axis-aligned rectangle of four points")
    (x0, x1), (y0, y1) = xs, ys
    if radius * 2 > min(x1 - x0, y1 - y0):
        raise ValueError("corner_radius_mm is larger than half the rectangle's short side")
    corners = [  # (corner, centre direction), clockwise from the top-left in KiCad's y-down frame
        ((x0, y0), (1, 1)), ((x1, y0), (-1, 1)), ((x1, y1), (-1, -1)), ((x0, y1), (1, -1))]
    octagon: list[list[float]] = []
    arcs: list[dict[str, Any]] = []
    for (cx, cy), (dx, dy) in corners:
        on_y, on_x = [cx, cy + dy * radius], [cx + dx * radius, cy]
        first, second = (on_y, on_x) if dx == dy else (on_x, on_y)
        octagon.extend([first, second])
        mid_offset = radius * (1 - 2 ** -0.5)
        arcs.append({"start": first, "mid": [cx + dx * mid_offset, cy + dy * mid_offset],
                     "end": second})
    uuids = [str(uuid.uuid4()) for _ in octagon]
    operations: list[dict[str, Any]] = [{"op": "add_board_outline", "arguments": {
        "outline": octagon, "width_mm": width_mm, "uuids": uuids}}]
    for index, arc in enumerate(arcs):
        chamfer = uuids[2 * index]
        operations.append({"op": "remove_board_edge", "target": {
            "object_id": f"board_edge:{chamfer}", "kicad_uuid": chamfer}})
        operations.append({"op": "add_board_outline_arc",
                           "arguments": {**arc, "width_mm": width_mm}})
    return operations


def prepare_board_outline(outline: list[list[float]], width_mm: float = 0.05,
                          replace_existing: bool = False, corner_radius_mm: float = 0.0):
    """One closed Edge.Cuts outline for a workspace candidate.

    ``corner_radius_mm`` rounds the corners of an axis-aligned rectangle with tangent arcs.
    An outline that breaks the user's recorded board-outline decision is refused before
    anything is staged; with no decision recorded the publication gate catches it later.
    The decision's mounting holes are placed against this outline and locked in the same
    transaction.
    """
    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        return StagedApply(operations=_outline_operations(
            manifest, candidate, outline, width_mm, replace_existing, corner_radius_mm))
    return prepare


def _outline_operations(manifest: dict[str, Any], candidate: Path, outline: list[list[float]],
                        width_mm: float, replace_existing: bool,
                        corner_radius_mm: float) -> list[dict[str, Any]]:
    intent = load_intent(Path(manifest["active_board"]["path"]))
    bbox = (_outline_bbox(outline) if outline and all(
        isinstance(point, (list, tuple)) and len(point) == 2 for point in outline) else None)
    if intent is not None and bbox is not None:
        verdict = outline_verdict(intent, bbox)
        if not verdict["passed"]:
            raise BoardOutlineIntentError(verdict)
    graph = read_pcb_graph(candidate)
    existing = graph["objects"]["board_edges"]
    if existing and not replace_existing:
        raise ValueError("candidate already has an Edge.Cuts outline; set replace_existing=true to replace it")
    operations = []
    if replace_existing:
        operations.extend({"op": "remove_board_edge", "target": {
            "object_id": edge["object_id"], "kicad_uuid": edge["kicad_uuid"],
        }} for edge in existing)
    if corner_radius_mm < 0:
        raise ValueError("corner_radius_mm must not be negative")
    if corner_radius_mm:
        operations.extend(_rounded_rectangle_operations(outline, corner_radius_mm, width_mm))
    else:
        operations.append({"op": "add_board_outline", "arguments": {
            "outline": outline, "width_mm": width_mm,
        }})
    if intent is not None and bbox is not None:
        operations.extend(_mounting_hole_operations(intent, bbox, graph))
    return operations


def _mounting_hole_operations(intent: dict[str, Any], bbox: dict[str, float],
                              graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Place each recorded mounting hole at its compiled position and lock it."""
    operations: list[dict[str, Any]] = []
    for hole in mounting_hole_positions(intent, bbox):
        matches = [item for item in graph["objects"]["footprints"]
                   if item["reference"] == hole["reference"]]
        if len(matches) != 1:
            raise ValueError(f"mounting hole {hole['reference']} matches {len(matches)} "
                             "footprints on the candidate")
        target = {"object_id": matches[0]["object_id"], "kicad_uuid": matches[0]["kicad_uuid"]}
        if matches[0]["locked"]:
            operations.append({"op": "set_footprint_locked", "target": target,
                               "arguments": {"locked": False}})
        operations.append({"op": "place_footprint", "target": target,
                           "arguments": {"position": hole["expected_mm"]}})
        operations.append({"op": "set_footprint_locked", "target": target,
                           "arguments": {"locked": True}})
    return operations


_ZONE_PAD_CONNECTIONS = frozenset({"thermal", "solid", "none", "thru_hole_only", "auto"})

#: Every key a ``zones[]`` entry may carry.  Anything else is rejected rather than
#: ignored, so the tool's schema can be learned from one failed call.
_ZONE_SPEC_KEYS = frozenset({
    "net_name", "layer", "outline", "pad_connection", "clearance_mm",
    "min_thickness_mm", "thermal_gap_mm", "thermal_bridge_width_mm",
})


def _net_name_suggestion(nets: list[dict[str, Any]], requested: str) -> str:
    """Name the nets the caller probably meant, instead of only how many matched.

    A bare "matched 0 nets" costs a whole round trip to find out that the board calls
    the net ``/GND`` and not ``GND``; the candidates are already in hand here.
    """
    names = sorted({str(net["name"]) for net in nets if net.get("name")})
    folded = requested.casefold()
    near = [name for name in names
            if folded in name.casefold() or name.casefold() in folded][:8]
    if near:
        return f"Nets with a similar name: {near}."
    return (f"Candidate net names ({len(names)} total): {names[:12]}"
            f"{' ...' if len(names) > 12 else ''}.")


def _outline_bbox(outline: list[list[float]]) -> dict[str, float]:
    x_values = [point[0] for point in outline]
    y_values = [point[1] for point in outline]
    return {"min_x_mm": min(x_values), "min_y_mm": min(y_values),
            "max_x_mm": max(x_values), "max_y_mm": max(y_values)}


def _default_outline_from_board(graph: dict[str, Any]) -> list[list[float]]:
    bbox = graph["board"].get("outline_bbox")
    if not bbox:
        raise ValueError("a zone outline was omitted and the board has no line-defined Edge.Cuts bounds")
    return [
        [bbox["min_x_mm"], bbox["min_y_mm"]], [bbox["max_x_mm"], bbox["min_y_mm"]],
        [bbox["max_x_mm"], bbox["max_y_mm"]], [bbox["min_x_mm"], bbox["max_y_mm"]],
    ]


def prepare_zones(zones: list[dict[str, Any]], fill: bool = True):
    """Several net zones as one staged patch (``_zone_plan`` validates and resolves them)."""
    def prepare(_root: Path, _manifest: dict[str, Any], candidate: Path) -> StagedApply:
        operations, receipts, auto_evidence = _zone_plan(candidate, zones, fill)
        return StagedApply(operations=operations, detail=lambda _staged, _graph: {
            "zones": receipts, **({"auto_evidence": auto_evidence} if auto_evidence else {})})
    return prepare


def _zone_plan(candidate: Path, zones: list[dict[str, Any]], fill: bool
               ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Create several net zones in one workspace mutation, one zone per entry.

    Each ``zones`` entry carries ``net_name`` (required) plus optional ``layer`` (default
    ``"B.Cu"``), ``outline`` (default: the board-bounds rectangle), ``pad_connection``
    (``"thermal" | "solid" | "none" | "thru_hole_only" | "auto"``) and the per-zone
    ``clearance_mm`` / ``min_thickness_mm`` / ``thermal_gap_mm`` / ``thermal_bridge_width_mm``
    overrides.  ``auto`` is resolved to a concrete mode by the pad classifier before any zone op
    is built; a KiCad zone always carries exactly one net and one mode.

    Validation fails closed before any op is emitted: every net name resolves uniquely (casefold),
    and two zones on the same layer -- requested together, or a request against an existing
    same-net zone -- may not have overlapping outlines (shared edges are allowed; positive-area
    overlap would double-fill the same net or short two nets).  Several non-overlapping zones of
    one net on one layer are legal: that is how a per-region connection-mode split is expressed.

    Returns the operations, the per-zone receipts (``{net_name, layer, kicad_uuid,
    pad_connection, outline_bbox}``) and, for zones that requested ``auto``, the per-zone resolved
    mode and per-pad classification.
    """
    graph = read_pcb_graph(candidate)
    nets = graph["objects"]["nets"]
    existing_zones = pour_zones(graph)
    copper_layers = graph["board"].get("copper_layers") or []
    if not zones:
        raise ValueError("zones must not be empty")

    resolved: list[dict[str, Any]] = []
    for index, spec in enumerate(zones):
        if not isinstance(spec, dict):
            raise KicadAutoError("invalid_batch_item", f"zones[{index}] must be an object",
                                 item_index=index, field_path=f"zones[{index}]")
        # A key this function does not read is a caller who believes it does: silently
        # dropping `pad_connections` or `net` leaves a zone that ignores the spec it was
        # given, which is worse than a rejection that names the accepted keys.
        unknown = sorted(set(spec) - _ZONE_SPEC_KEYS)
        if unknown:
            raise ValueError(
                f"zones[{index}] has unknown key(s) {unknown}; "
                f"accepted keys are {sorted(_ZONE_SPEC_KEYS)}")
        net_name = spec.get("net_name")
        if not isinstance(net_name, str) or not net_name:
            raise ValueError(
                f"zones[{index}].net_name is required (a net name on the candidate board)")
        matches = [net for net in nets if net["name"].casefold() == net_name.casefold()]
        if len(matches) != 1:
            raise ValueError(
                f"zones[{index}].net_name {net_name!r} must resolve uniquely on the candidate; "
                f"matched {len(matches)} nets. {_net_name_suggestion(nets, net_name)}")
        net = matches[0]
        layer = str(spec.get("layer", "B.Cu"))
        if layer not in copper_layers:
            raise ValueError(
                f"zones[{index}].layer {layer!r} is not a copper layer on the candidate; "
                f"board copper layers are {list(copper_layers)}")
        outline = spec.get("outline")
        if outline is None:
            outline = _default_outline_from_board(graph)
        outline = _polygon_points({"outline": outline}, "outline")
        # Same net on the same layer is a legitimate per-region split as long as the outlines
        # do not overlap; an overlapping one (including the identical outline) is a duplicate.
        for zone in existing_zones:
            if zone["net"] != net["code"] or layer not in (zone.get("layers") or [zone.get("layer")]):
                continue
            existing_outline = [[float(point["x_mm"]), float(point["y_mm"])]
                                for point in zone.get("outline") or []]
            if len(existing_outline) < 3 or zones_overlap(outline, existing_outline):
                raise ValueError(
                    f"zones[{index}]: candidate already has a zone for net {net['name']!r} on "
                    f"{layer} whose outline overlaps this one; same-net zones on one layer "
                    "must not overlap (use update_pcb_workspace_zone to change the existing one)")

        pad_connection = str(spec.get("pad_connection", "thermal"))
        if pad_connection not in _ZONE_PAD_CONNECTIONS:
            raise ValueError(
                f"zones[{index}].pad_connection must be one of "
                f"{sorted(_ZONE_PAD_CONNECTIONS)}; got {pad_connection!r}")
        requested = pad_connection
        auto_evidence: list[dict[str, Any]] | None = None
        if requested == "auto":
            pad_connection, auto_evidence = resolve_auto_pad_connection(
                graph, net["code"], layer, outline)

        resolved.append({
            "net": net["code"], "net_name": net["name"], "layer": layer, "outline": outline,
            "pad_connection": pad_connection, "requested_pad_connection": requested,
            "auto_evidence": auto_evidence,
            "clearance_mm": spec.get("clearance_mm", 0.25),
            "min_thickness_mm": spec.get("min_thickness_mm", 0.25),
            "thermal_gap_mm": spec.get("thermal_gap_mm", 0.3),
            "thermal_bridge_width_mm": spec.get("thermal_bridge_width_mm", 0.3),
        })

    for first in range(len(resolved)):
        for second in range(first + 1, len(resolved)):
            zone_a, zone_b = resolved[first], resolved[second]
            if zone_a["layer"] != zone_b["layer"]:
                continue
            if zones_overlap(zone_a["outline"], zone_b["outline"]):
                if zone_a["net"] == zone_b["net"]:
                    raise ValueError(
                        f"duplicate zone (net {zone_a['net_name']!r}, layer {zone_a['layer']}): "
                        f"zones {first} and {second} overlap; same-net zones on one layer must "
                        "not overlap (shared edges are fine)")
                raise ValueError(
                    f"zones {first} (net {zone_a['net_name']!r}) and {second} "
                    f"(net {zone_b['net_name']!r}) overlap on layer {zone_a['layer']}; "
                    "same-layer zones must not overlap (double fill or short)")

    for zone in resolved:
        zone["kicad_uuid"] = str(uuid.uuid4())
    operations = [{"op": "add_zone", "arguments": {
        "uuid": zone["kicad_uuid"],
        "net": zone["net"], "net_name": zone["net_name"], "layer": zone["layer"],
        "outline": zone["outline"], "clearance_mm": zone["clearance_mm"],
        "min_thickness_mm": zone["min_thickness_mm"],
        "thermal_gap_mm": zone["thermal_gap_mm"],
        "thermal_bridge_width_mm": zone["thermal_bridge_width_mm"],
        "pad_connection": zone["pad_connection"],
    }} for zone in resolved]
    if fill:
        operations.append({"op": "fill_zones"})

    receipts = [{"net_name": zone["net_name"], "layer": zone["layer"],
                 "kicad_uuid": zone["kicad_uuid"], "pad_connection": zone["pad_connection"],
                 "outline_bbox": _outline_bbox(zone["outline"]),
                 "requested_pad_connection": zone["requested_pad_connection"]}
                for zone in resolved]
    auto_evidence = [{"net_name": zone["net_name"], "layer": zone["layer"],
                      "resolved_pad_connection": zone["pad_connection"],
                      "pads": zone["auto_evidence"] or []}
                     for zone in resolved if zone["requested_pad_connection"] == "auto"]
    return operations, receipts, auto_evidence


def gnd_zone_spec(layer: str = "B.Cu", outline: list[list[float]] | None = None,
                  clearance_mm: float = 0.25, min_thickness_mm: float = 0.25,
                  thermal_gap_mm: float = 0.3, thermal_bridge_width_mm: float = 0.3,
                  pad_connection: str = "thermal") -> dict[str, Any]:
    """The ``zones[]`` entry of one GND zone, defaulting to the rectangular board bounds."""
    spec: dict[str, Any] = {
        "net_name": "GND", "layer": layer, "pad_connection": pad_connection,
        "clearance_mm": clearance_mm, "min_thickness_mm": min_thickness_mm,
        "thermal_gap_mm": thermal_gap_mm, "thermal_bridge_width_mm": thermal_bridge_width_mm,
    }
    if outline is not None:
        spec["outline"] = outline
    return spec


def _repair_blockers(connection: dict[str, Any]) -> list[dict[str, Any]]:
    """The objects on the straight line between an open connection's pads
    (``failure_evidence.blockers``), as identity, kind and the violated rule."""
    evidence = connection.get("failure_evidence")
    blockers = evidence.get("blockers") if isinstance(evidence, dict) else None
    return [{"object_id": against.get("object_id"), "kind": against.get("kind"),
             "violation": blocker.get("kind")}
            for blocker in (blockers or [])[:8]
            if isinstance(blocker, dict) and isinstance(against := blocker.get("against"), dict)]


def _compact_unrouted(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The model-facing line per open connection (pad ids are aliased by the response pass)."""
    compact = []
    for entry in entries:
        item = {key: entry[key] for key in ("net_name", "start_pad_id", "end_pad_id",
                                            "status", "failure_kind")
                if entry.get(key) is not None}
        if "net_name" not in item and entry.get("net") is not None:
            item["net"] = entry["net"]
        item.update(failure_detail_compact(entry))
        compact.append(item)
    return compact


def prepare_negotiated(root: Path, manifest: dict[str, Any], candidate: Path,
                       envelope: PlanEnvelope) -> StagedApply:
    """A stored ``plan_pcb_negotiated_routes`` plan as one staged patch.

    The plan names its own nets, so the connectivity judge reads them back off the plan.  An
    incomplete plan stages only when it was solved with ``partial_ok`` and routes something: the
    routed connections must all join, and the open ones are the declared remainder.
    """
    graph = read_pcb_graph(candidate)
    constraints, resolved_edge_clearance = resolve_workspace_board_routing_constraints(
        root, manifest, graph)
    plan = envelope.body
    verify_plan_board_routing_constraints(plan, constraints, resolved_edge_clearance,
                                          board=candidate)
    net_pad_groups = plan_pad_groups(plan)
    # The plan records the partial_ok it was solved under; that decides whether its partial
    # copper may be committed.
    plan_partial_ok = plan_solved_partial_ok(plan)
    plan = fail_closed_incomplete_route(plan, plan_partial_ok)
    plan_routes = plan.get("routes")
    connection_lengths = (project_connection_lengths(plan, board_path=candidate)
                          if isinstance(plan_routes, list) and plan_routes else [])
    pad_nets = {str(pad.get("object_id")): pad.get("net_name")
                for pad in (graph.get("objects") or {}).get("pads") or []
                if isinstance(pad, dict)}
    unrouted = plan_unrouted_connections(plan, pad_nets)
    metrics = plan.get("metrics") if isinstance(plan.get("metrics"), dict) else {}
    incomplete = bool(unrouted) or int(metrics.get("unrouted_connection_count") or 0) > 0
    if incomplete:
        additions = [operation for operation in plan.get("operations") or []
                     if isinstance(operation, dict)
                     and operation.get("op") in COPPER_ADDITION_OPS]
        if not plan_partial_ok:
            return not_applicable(envelope, reason="partial_ok_required",
                                  message=(
                f"the plan leaves {len(unrouted) or metrics.get('unrouted_connection_count')} "
                "connection(s) unrouted and was solved without partial_ok; nothing was "
                "written. Re-plan with partial_ok=true to commit the routed subset, or "
                "resolve the unrouted connections first."))
        if not additions or metrics.get("routed_connection_count") == 0:
            return not_applicable(envelope, reason="nothing_routed",
                                  message=("the partial plan routes no connection (applying "
                                           "it would only rip up copper); nothing was "
                                           "written."))
    elif not plan.get("success"):
        return not_applicable(envelope)
    group_pairs = [(group[0], pad_id) for group in net_pad_groups for pad_id in group[1:]]
    routed_pairs = plan_routed_pairs(plan) if incomplete else []
    remaining = _compact_unrouted(unrouted)

    def accept(checks: list[dict[str, Any]]) -> bool:
        # A committed partial is judged on what it claims: every connection the plan routed
        # joins on the board.  The open ones are the declared remainder.
        relevant = checks[len(group_pairs):] if incomplete else checks[:len(group_pairs)]
        return all(item["connected"] for item in relevant)

    record = {"negotiated_routing": {
        "planner": plan["planner"], "plan_id": envelope.plan_id,
        "detailed_iterations": plan["metrics"]["detailed_iterations"],
        "ripup_object_count": plan["metrics"]["ripup_object_count"],
        "partial": incomplete, "partial_ok": plan_partial_ok, "complete": not incomplete,
        "failure_kind": plan.get("failure_kind", "none"),
        # What is still open is part of the record, so a later session does not re-derive it
        # from the copper that happens to be present.
        "unrouted_connections": [
            {"net": connection.get("net"), "net_name": connection.get("net_name"),
             "start_pad_id": connection.get("start_pad_id"),
             "end_pad_id": connection.get("end_pad_id"),
             "status": connection.get("status") or "unknown",
             "failure_kind": connection.get("failure_kind") or "unknown",
             "blockers": _repair_blockers(connection)}
            for connection in unrouted],
        "connection_lengths": connection_lengths}}
    return plan_staged(
        envelope,
        judges={"connectivity": connectivity_judge(
            "pcb.connectivity.negotiated_nets", lambda: group_pairs + routed_pairs,
            accept=accept)},
        attach=attach_connectivity("negotiated-connectivity", **record),
        remaining=remaining, complete=not incomplete,
        # The workspace record keeps every length; the outcome inlines a bounded slice.
        detail=lambda _staged, _graph: {
            "connection_lengths": connection_lengths[:_ROUTE_PLAN_MAX_ITEMS],
            "connection_length_count": len(connection_lengths),
            **({"completion_gate": plan.get("completion_gate")} if incomplete else {})})

