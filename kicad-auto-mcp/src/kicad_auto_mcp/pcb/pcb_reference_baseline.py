"""Reference-board baseline candidates for constrained PCB routing.

Reference copper is useful as a feasibility floor only when it is bound to the
same placement and pad topology as the board being routed.  This module reads
only the selected nets from a hash-bound reference board, projects them as
ordinary add operations, and asks the sidecar to validate connectivity and
style before the caller can use the candidate.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..core.geometry import position_xy as _xy
from .pcb_board import read_pcb_graph
from .pcb_routing_review import evaluate_candidate
from ..core.hash_utils import file_sha256, require_digest


_POSITION_TOLERANCE_MM = 1e-6


def _float(value: Any) -> float:
    return float(value)


def _same_number(left: Any, right: Any) -> bool:
    return math.isclose(_float(left), _float(right), abs_tol=_POSITION_TOLERANCE_MM)


def _same_tuple(left: tuple[Any, ...], right: tuple[Any, ...]) -> bool:
    return len(left) == len(right) and all(_same_number(a, b) for a, b in zip(left, right))


def _placement_signature(graph: dict[str, Any]) -> dict[str, Any]:
    """Return the placement/pad facts that a reference route is allowed to share."""
    footprints = {}
    for item in graph.get("objects", {}).get("footprints", []) or []:
        reference = str(item.get("reference") or "")
        footprints[reference] = {
            "value": str(item.get("value") or ""),
            "library_id": str(item.get("library_id") or ""),
            "layer": str(item.get("layer") or ""),
            "position": tuple(_xy(item)),
            "rotation_deg": _float(item.get("rotation_deg", 0.0)),
        }
    pads = {}
    for item in graph.get("objects", {}).get("pads", []) or []:
        key = (str(item.get("reference") or ""), str(item.get("number") or ""))
        size = item.get("size") or {}
        pads[key] = {
            "net_name": str(item.get("net_name") or ""),
            "position": tuple(_xy(item)),
            "size": (_float(size.get("x_mm", 0.0)), _float(size.get("y_mm", 0.0))),
            "layers": tuple(str(layer) for layer in item.get("layers") or []),
            "pad_type": str(item.get("pad_type") or ""),
            "shape": str(item.get("shape") or ""),
            "drill": item.get("drill"),
        }
    edges = []
    for item in graph.get("objects", {}).get("board_edges", []) or []:
        points = tuple((
            _float(point.get("x_mm", 0.0)), _float(point.get("y_mm", 0.0))
        ) for point in item.get("points") or [])
        edges.append((str(item.get("geometry_kind") or ""), points))
    return {"footprints": footprints, "pads": pads, "board_edges": sorted(edges)}


def _assert_compatible(source: dict[str, Any], reference: dict[str, Any]) -> None:
    left, right = _placement_signature(source), _placement_signature(reference)
    if set(left["footprints"]) != set(right["footprints"]):
        raise ValueError("reference board footprint references do not match the routed board")
    for key in left["footprints"]:
        source_item, reference_item = left["footprints"][key], right["footprints"][key]
        if source_item["value"] != reference_item["value"] \
                or source_item["library_id"] != reference_item["library_id"] \
                or source_item["layer"] != reference_item["layer"] \
                or not _same_tuple(source_item["position"], reference_item["position"]) \
                or not _same_number(source_item["rotation_deg"], reference_item["rotation_deg"]):
            raise ValueError(f"reference board footprint placement differs for {key}")
    if set(left["pads"]) != set(right["pads"]):
        raise ValueError("reference board pad references do not match the routed board")
    for key in left["pads"]:
        source_item, reference_item = left["pads"][key], right["pads"][key]
        if source_item["net_name"] != reference_item["net_name"] \
                or not _same_tuple(source_item["position"], reference_item["position"]) \
                or not _same_tuple(source_item["size"], reference_item["size"]) \
                or source_item["layers"] != reference_item["layers"] \
                or source_item["pad_type"] != reference_item["pad_type"] \
                or source_item["shape"] != reference_item["shape"] \
                or source_item["drill"] != reference_item["drill"]:
            raise ValueError(f"reference board pad geometry or net differs for {key}")
    # Cold-start routing fixtures may deliberately omit Edge.Cuts while the
    # completed reference board contains the production outline.  If the
    # routed board already has an outline it must match; an absent source
    # outline is not a placement conflict.
    if left["board_edges"] and left["board_edges"] != right["board_edges"]:
        raise ValueError("reference board outline differs from the routed board")


def _source_pad_map(graph: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("object_id")): item
        for item in graph.get("objects", {}).get("pads", []) or []
    }


def _target_net_names(graph: dict[str, Any], groups: list[list[str]]) -> list[str]:
    pads = _source_pad_map(graph)
    names: list[str] = []
    for group in groups:
        group_names = {str((pads.get(str(pad_id)) or {}).get("net_name") or "") for pad_id in group}
        group_names.discard("")
        if len(group_names) != 1:
            raise ValueError("reference baseline groups must each identify exactly one named net")
        names.append(next(iter(group_names)))
    if len(set(names)) != len(names):
        raise ValueError("reference baseline groups must identify distinct nets")
    return names


def _graph_without_target_nets(graph: dict[str, Any], net_names: set[str]) -> dict[str, Any]:
    projected = dict(graph)
    objects = dict(graph.get("objects", {}))
    for collection in ("tracks", "arcs", "vias", "zones"):
        objects[collection] = [
            item for item in graph.get("objects", {}).get(collection, []) or []
            if str(item.get("net_name") or "") not in net_names
        ]
    projected["objects"] = objects
    return projected


def _reference_copper_connectivity(
    graph: dict[str, Any], net_pad_groups: list[list[str]],
    operations: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Connectivity and the review vector of the replayed routes, from the sidecar's one check.

    The sidecar joins copper by physical overlap, which accepts the short as-shipped reference
    segments KiCad accepts.  Zone copper is outside that check, so a GND group is closed by a GND
    pour that is replayed or already on the board.  Returns ``(connectivity, evaluation)``.
    """
    pads = _source_pad_map(graph)
    code_to_name = {int(item.get("net") or 0): str(item.get("net_name") or "")
                    for item in pads.values() if int(item.get("net") or 0) > 0}
    zone_nets = {code_to_name.get(int((operation.get("arguments") or {}).get("net") or 0), "")
                 for operation in operations if operation.get("op") == "add_zone"}
    zone_nets |= {str(zone.get("net_name") or "")
                  for zone in graph.get("objects", {}).get("zones", []) or []}

    def group_net(group: list[str]) -> str | None:
        names = {str((pads.get(str(pad_id)) or {}).get("net_name") or "") for pad_id in group}
        return next(iter(names)) if len(names) == 1 and "" not in names else None

    zone_closed = [group for group in net_pad_groups
                   if group_net(group) == "GND" and "GND" in zone_nets]
    routed = [group for group in net_pad_groups if group not in zone_closed]
    evaluation = evaluate_candidate(
        graph, [operation for operation in operations if operation.get("op") in {"add_track", "add_via"}],
        routed, verify_connectivity=True,
    )
    failed_pads = {pad_id for check in evaluation.get("pad_checks") or [] if not check.get("connected")
                   for pad_id in (check.get("start_pad_id"), check.get("end_pad_id"))}
    reports = [{"connected": not failed_pads.intersection(group), "pad_ids": list(group),
                "net_name": group_net(group), "validation": "sidecar_copper_overlap"}
               for group in routed]
    reports += [{"connected": True, "pad_ids": list(group), "net_name": "GND",
                 "validation": "reference_zone_replay"} for group in zone_closed]
    connectivity = {"connected": bool(evaluation.get("connected")) and not failed_pads,
                    "pad_checks": reports}
    return connectivity, evaluation


def _track_operation(track: dict[str, Any], net: int) -> dict[str, Any]:
    return {"op": "add_track", "arguments": {
        "start": [track["start"]["x_mm"], track["start"]["y_mm"]],
        "end": [track["end"]["x_mm"], track["end"]["y_mm"]],
        "layer": track["layer"], "width_mm": track["width_mm"], "net": net,
    }}


def _via_operation(via: dict[str, Any], net: int) -> dict[str, Any]:
    return {"op": "add_via", "arguments": {
        "at": [via["position"]["x_mm"], via["position"]["y_mm"]],
        "size_mm": via["size_mm"], "drill_mm": via["drill_mm"],
        "layers": via["layers"], "via_type": via.get("via_type", "through"), "net": net,
    }}


def _zone_operation(zone: dict[str, Any], net: int) -> dict[str, Any]:
    return {"op": "add_zone", "arguments": {
        "net": net, "net_name": zone.get("net_name", ""), "layer": zone["layer"],
        "outline": [[point["x_mm"], point["y_mm"]] for point in zone.get("outline", [])],
        "clearance_mm": zone.get("clearance_mm", 0.25),
        "min_thickness_mm": zone.get("min_thickness_mm", 0.25),
        "thermal_gap_mm": 0.3, "thermal_bridge_width_mm": 0.3,
        "pad_connection": "thermal",
    }}


def _short_unanchored_fragment(track: dict[str, Any], peers: list[dict[str, Any]],
                                vias: list[dict[str, Any]], pads: list[dict[str, Any]]) -> bool:
    """Drop only a tiny reference sliver with an actually free endpoint.

    The manual board contains one 8 µm D- remnant beside an otherwise valid
    bridge.  Replaying that remnant creates a new KiCad ``track_dangling`` DRC
    violation on the cold-start board.  Short segments that terminate on a
    track, via, or pad remain part of the baseline.
    """
    start = (track["start"]["x_mm"], track["start"]["y_mm"])
    end = (track["end"]["x_mm"], track["end"]["y_mm"])
    if math.hypot(end[0] - start[0], end[1] - start[1]) >= 0.05:
        return False

    def supported(point: tuple[float, float]) -> bool:
        for peer in peers:
            if peer is track or peer.get("layer") != track.get("layer"):
                continue
            peer_start = (peer["start"]["x_mm"], peer["start"]["y_mm"])
            peer_end = (peer["end"]["x_mm"], peer["end"]["y_mm"])
            if min(math.hypot(point[0] - peer_start[0], point[1] - peer_start[1]),
                   math.hypot(point[0] - peer_end[0], point[1] - peer_end[1])) <= 1e-6:
                return True
        for via in vias:
            if via.get("net_name") != track.get("net_name") \
                    or track.get("layer") not in (via.get("layers") or []):
                continue
            via_point = (via["position"]["x_mm"], via["position"]["y_mm"])
            if math.hypot(point[0] - via_point[0], point[1] - via_point[1]) <= 1e-6:
                return True
        for pad in pads:
            if pad.get("net_name") != track.get("net_name") \
                    or track.get("layer") not in (pad.get("layers") or []):
                continue
            pad_point = _xy(pad)
            if math.hypot(point[0] - pad_point[0], point[1] - pad_point[1]) <= 1e-6:
                return True
        return False

    return not supported(start) or not supported(end)


def build_reference_baseline_route(
    board: Path, reference_config: dict[str, Any], net_pad_groups: list[list[str]],
    source_graph: dict[str, Any] | None = None, route_kind: str | None = None,
) -> dict[str, Any]:
    """Build and validate the selected-net candidate from a reference board."""
    if not isinstance(reference_config, dict):
        raise ValueError("reference_board must be an object")
    raw_path = reference_config.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("reference_board.path is required")
    expected_sha256 = require_digest(reference_config.get("sha256"), field="reference_board.sha256")
    reference_path = Path(raw_path).expanduser()
    if not reference_path.is_absolute():
        reference_path = board.parent / reference_path
    reference_path = reference_path.resolve()
    actual_sha256 = file_sha256(reference_path)
    if actual_sha256 != expected_sha256:
        raise ValueError("reference board SHA-256 does not match reference_board.sha256")

    source = source_graph or read_pcb_graph(board)
    reference = read_pcb_graph(reference_path)
    _assert_compatible(source, reference)
    target_names = _target_net_names(source, net_pad_groups)
    source_pads = _source_pad_map(source)
    source_codes = {
        name: int(next(pad for pad in source_pads.values() if pad.get("net_name") == name).get("net", 0) or 0)
        for name in target_names
    }
    if any(code <= 0 for code in source_codes.values()):
        raise ValueError("reference baseline target nets must have positive source net codes")

    reference_tracks = reference.get("objects", {}).get("tracks", []) or []
    reference_arcs = reference.get("objects", {}).get("arcs", []) or []
    reference_vias = reference.get("objects", {}).get("vias", []) or []
    operations: list[dict[str, Any]] = []
    routes: list[dict[str, Any]] = []
    dropped_fragments = 0
    reference_pads = reference.get("objects", {}).get("pads", []) or []
    include_gnd_plane = bool(reference_config.get("include_gnd_plane"))
    plane_zone_count = 0
    for group, net_name in zip(net_pad_groups, target_names):
        net = source_codes[net_name]
        tracks = [item for item in reference_tracks if str(item.get("net_name") or "") == net_name]
        arcs = [item for item in reference_arcs if str(item.get("net_name") or "") == net_name]
        vias = [item for item in reference_vias if str(item.get("net_name") or "") == net_name]
        if arcs:
            raise ValueError(f"reference baseline does not support arc tracks on {net_name}")
        if net_name == "GND" and include_gnd_plane:
            zones = [item for item in reference.get("objects", {}).get("zones", []) or []
                     if str(item.get("net_name") or "") == net_name and
                     item.get("layer") in {"F.Cu", "B.Cu"}]
            if not zones:
                raise ValueError("reference baseline GND plane has no copper zones")
            operations.extend(_via_operation(via, net) for via in vias)
            operations.extend(_zone_operation(zone, net) for zone in zones)
            plane_zone_count += len(zones)
            routes.append({"net": net, "net_name": net_name, "paths": [],
                           "metrics": {"length_mm": 0.0, "via_count": len(vias),
                                       "pad_ids": list(group)}})
            continue
        if not tracks:
            raise ValueError(f"reference baseline has no track geometry for {net_name}")
        kept_tracks = []
        for track in tracks:
            if _short_unanchored_fragment(track, tracks, vias, reference_pads):
                dropped_fragments += 1
            else:
                kept_tracks.append(track)
        tracks = kept_tracks
        if not tracks:
            raise ValueError(f"reference baseline has no usable track geometry for {net_name}")
        operations.extend(_track_operation(track, net) for track in tracks)
        operations.extend(_via_operation(via, net) for via in vias)
        paths = [{"layer": track["layer"], "points": [
            [track["start"]["x_mm"], track["start"]["y_mm"]],
            [track["end"]["x_mm"], track["end"]["y_mm"]],
        ]} for track in tracks]
        length = sum(math.hypot(
            track["end"]["x_mm"] - track["start"]["x_mm"],
            track["end"]["y_mm"] - track["start"]["y_mm"],
        ) for track in tracks)
        routes.append({"net": net, "net_name": net_name, "paths": paths,
                       "metrics": {"length_mm": round(length, 6), "via_count": len(vias),
                                   "pad_ids": list(group)}})

    if plane_zone_count:
        operations.append({"op": "fill_zones"})

    evaluation_graph = _graph_without_target_nets(source, set(target_names))
    connectivity, quality_result = _reference_copper_connectivity(
        evaluation_graph, net_pad_groups, operations,
    )
    style_gate = (quality_result.get("quality") or {}).get("routing_style_gate") or {}
    if not connectivity.get("connected"):
        failed = [item.get("net_name") for item in connectivity.get("pad_checks", [])
                  if not item.get("connected")]
        raise ValueError("reference baseline target pads are not connected: " + ", ".join(
            str(name) for name in failed))
    if style_gate.get("status") != "pass" or int(style_gate.get("right_angle_count", -1)) != 0 \
            or int(style_gate.get("non_octilinear_segment_count", -1)) != 0:
        raise ValueError("reference baseline fails the octilinear routing-style gate")
    lengths = [float(route["metrics"]["length_mm"]) for route in routes]
    baseline_kind = ("differential_pair_reference"
                     if route_kind == "differential_pair" or
                     (route_kind is None and len(routes) == 2)
                     else "reference_board_baseline")
    return {
        "success": True, "status": "found", "kind": baseline_kind,
        "operations": operations, "routes": routes,
        "metrics": {"lengths_mm": lengths,
                     "skew_mm": round(max(lengths, default=0.0) - min(lengths, default=0.0), 6),
                     "via_counts": [int(route["metrics"]["via_count"]) for route in routes]},
        "spacing": {"minimum_mm": None, "maximum_mm": None,
                    "measurement_scope": "reference_board_same_layer_pair",
                    "maximum_enforced": False},
        "reference_baseline": {"path": str(reference_path), "sha256": actual_sha256,
                               "selected_nets": target_names,
                               "dropped_unanchored_fragments": dropped_fragments,
                               "include_gnd_plane": include_gnd_plane,
                               "plane_zone_count": plane_zone_count,
                               "connectivity": connectivity,
                               "quality_gate": style_gate},
        "context": {"board_hash": source.get("source", {}).get("sha256", ""),
                    "reference_baseline": True, "routing_style_gate": "pass"},
    }
