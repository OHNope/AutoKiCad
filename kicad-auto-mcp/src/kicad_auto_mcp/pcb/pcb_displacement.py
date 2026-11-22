"""Pad-distance-first displacement: bridge-aware feedback and a legal shortening pass.

This module owns the placement stage that runs *between* an agent's own placement decisions and
routing.  It is deliberately independent of the routing-feedback repair planners in
:mod:`pcb_repair`: those consume ``pcb_layout_feedback.v1`` and need copper to already exist, while
this stage answers the earlier question "which two pads that must be connected are still absurdly
far apart, and can the board legally close that gap without an agent guessing coordinates".

Three facts drive the design.

``Same-net pads on one footprint are one terminal.``
    A USB-C receptacle exposes ``USB_5V`` on A4 and A9, ``usb_p`` on A6 and B6, and a push button
    exposes each side twice.  Those duplicates are joined by a short trace on the footprint's own
    copper layer, so showing every one of them to an agent inflates the netlist, invents connections
    that were never a routing problem, and buries the real long hops.  ``build_pad_bridge_groups``
    collapses them into one representative terminal and records the collapsed members so the later
    router still knows the bridge is owed.

``Distance is the priority signal.``
    ``build_pad_distance_report`` ranks every required pad-to-pad connection by length, longest
    first.  A connection that is far is either a genuine constraint or a placement mistake; either
    way it is the first thing worth an agent's attention, and a short one almost never is.

``The last millimetres are mechanical, not editorial.``
    ``plan_pad_distance_refinement`` takes the agent's accepted placement as the baseline and tries
    bounded, legal footprint moves that shorten the ranked connections.  Every candidate pose passes
    the same collision, keepout, board-containment and hard-relative-constraint checks used by
    initial placement, and no pad's escape may end worse than the agent left it.  A footprint whose
    every candidate is illegal or non-improving simply keeps the agent's pose; the pass never trades
    legality, a hard constraint or a pad's escape for a shorter net.
"""

from __future__ import annotations

import math
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterable

from .pcb_board import footprint_local_to_board, read_pcb_graph
from .pcb_escape_guard import escape_regressions
from .pcb_footprint_envelope import apply_silk_extent_policy
from .pcb_placement_geometry import _envelope_polygons
from .pcb_layout import _local_move_feasible, placement_constraint_score
from .pcb_placement_corridors import WARNING_CORRIDOR_COST_MM, corridor_warning_cost
from .pcb_placement_corridors import routing_corridors_for_board
from .pcb_repair import _placement_context
from ..core.geometry import grid_shell_offsets, point_in_polygon, polygons_bbox
from ..core.net_names import is_rail_net_name
from .response_profiles import compact_pad_distance_row


BRIDGE_SCHEMA = "pcb_pad_bridge_groups.v1"
DISTANCE_REPORT_SCHEMA = "pcb_pad_distance_report.v1"
REFINEMENT_SCHEMA = "pcb_pad_distance_refinement.v1"

ALL_COPPER = "*.Cu"


DEFAULT_GRID_MM = 0.5
DEFAULT_TRUST_REGION_MM = 3.0
DEFAULT_MAX_CANDIDATES = 96
DEFAULT_MAX_ROUNDS = 4
DEFAULT_MIN_IMPROVEMENT_MM = 0.05
ROTATION_CODES = (0.0, 90.0, 180.0, 270.0)

#: Congestion soft term.  The objective stays length-first; congestion only breaks ties among
#: candidates whose incident-net length falls in the same ``LENGTH_BUCKET_MM`` bucket, so it can
#: never select a candidate more than ~2 buckets longer than the shortest one.  Pure tie-break:
#: it never relaxes a hard constraint and never trades congestion improvement for a longer wire.
DEFAULT_CONGESTION_GRID_MM = 2.0
DEFAULT_CONGESTION_RADIUS_MM = 6.0
LENGTH_BUCKET_MM = 0.01


# --- pad bridging -----------------------------------------------------------


def _copper_layers(pad: dict[str, Any]) -> frozenset[str]:
    layers = {str(layer) for layer in pad.get("layers", [])}
    if ALL_COPPER in layers:
        return frozenset({ALL_COPPER})
    return frozenset(layer for layer in layers if layer.endswith(".Cu"))


def _layers_share_copper(left: frozenset[str], right: frozenset[str]) -> bool:
    if not left or not right:
        return False
    if ALL_COPPER in left or ALL_COPPER in right:
        return True
    return bool(left & right)


def _natural_key(number: str) -> tuple[Any, ...]:
    parts = re.split(r"(\d+)", str(number))
    return tuple(int(part) if part.isdigit() else part for part in parts)


def _pad_sort_key(pad: dict[str, Any]) -> tuple[Any, ...]:
    return (_natural_key(pad.get("number", "")), str(pad.get("object_id", "")))


def _bridge_clusters(pads: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group same-net pads of one footprint into copper-reachable clusters.

    Two pads only merge when they share a copper layer, so a front-side SMD pad and a back-side
    SMD pad on the same net stay separate terminals: joining those needs a via, which is a routing
    decision, not a free on-footprint bridge.
    """
    remaining = sorted(pads, key=_pad_sort_key)
    clusters: list[list[dict[str, Any]]] = []
    while remaining:
        seed = remaining.pop(0)
        cluster = [seed]
        layers = _copper_layers(seed)
        changed = True
        while changed:
            changed = False
            for pad in list(remaining):
                if _layers_share_copper(layers, _copper_layers(pad)):
                    cluster.append(pad)
                    remaining.remove(pad)
                    layers = layers | _copper_layers(pad)
                    changed = True
        clusters.append(sorted(cluster, key=_pad_sort_key))
    return clusters


def build_pad_bridge_groups(graph: dict[str, Any]) -> dict[str, Any]:
    """Collapse same-net, copper-reachable pads of one footprint into single terminals."""
    objects = graph.get("objects", {})
    footprints = {item["object_id"]: item for item in objects.get("footprints", [])}
    by_owner: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for pad in objects.get("pads", []):
        net = int(pad.get("net", -1) or -1)
        if net <= 0:
            continue
        by_owner.setdefault((str(pad["footprint_id"]), net), []).append(pad)

    groups: list[dict[str, Any]] = []
    for (footprint_id, net) in sorted(by_owner):
        for cluster in _bridge_clusters(by_owner[(footprint_id, net)]):
            representative = cluster[0]
            positions = [pad["position"] for pad in cluster]
            span = max(
                (math.dist((left["x_mm"], left["y_mm"]), (right["x_mm"], right["y_mm"]))
                 for left in positions for right in positions),
                default=0.0,
            )
            layers = sorted({layer for pad in cluster for layer in _copper_layers(pad)})
            groups.append({
                "group_id": f"bridge:{footprint_id}:{net}:{representative['object_id']}",
                "footprint_id": footprint_id,
                "reference": footprints.get(footprint_id, {}).get("reference", ""),
                "net": net,
                "net_name": representative.get("net_name", ""),
                "bridge_layers": layers,
                "representative_pad_id": representative["object_id"],
                "representative_pad_number": str(representative.get("number", "")),
                "member_pad_ids": [pad["object_id"] for pad in cluster],
                "member_pad_numbers": [str(pad.get("number", "")) for pad in cluster],
                "member_count": len(cluster),
                "bridged": len(cluster) > 1,
                "collapsed_pad_ids": [pad["object_id"] for pad in cluster[1:]],
                "max_intra_footprint_span_mm": round(span, 6),
            })

    bridged = [group for group in groups if group["bridged"]]
    return {
        "schema_version": BRIDGE_SCHEMA,
        "policy": {
            "rule": "same_footprint_same_net_shared_copper_layer",
            "rationale": "on_footprint_copper_bridge_is_free_and_owed_to_the_router",
            "representative_selection": "lowest_natural_pad_number_then_object_id",
            "distance_measured_from": "nearest_member_pad",
            "cross_layer_pads_not_bridged": True,
        },
        "groups": groups,
        "group_count": len(groups),
        "bridged_group_count": len(bridged),
        "collapsed_pad_count": sum(len(group["collapsed_pad_ids"]) for group in bridged),
        "collapsed_pad_ids": sorted(pad_id for group in bridged
                                    for pad_id in group["collapsed_pad_ids"]),
        "owed_bridge_connections": [
            {"group_id": group["group_id"], "reference": group["reference"],
             "net": group["net"], "net_name": group["net_name"],
             "pad_numbers": group["member_pad_numbers"],
             "bridge_layers": group["bridge_layers"],
             "max_intra_footprint_span_mm": group["max_intra_footprint_span_mm"]}
            for group in bridged
        ],
    }


def project_pad_bridge_groups(report: dict[str, Any], *, bridged_only: bool = True,
                              response_profile: str = "compact") -> dict[str, Any]:
    """Drop the single-member groups, which are the overwhelming majority and carry no information.

    A group of one is just "this pad is this pad": it is neither a merge the agent has to know
    about nor a bridge the router owes.  On a real board those are ~85% of the groups, so the
    default answer is the bridged subset and the counts needed to prove nothing was hidden.
    """
    if response_profile not in {"compact", "full"}:
        raise ValueError("response_profile must be compact or full")
    groups = [group for group in report["groups"]
              if group["bridged"] or not bridged_only]
    if response_profile == "full":
        projected: list[dict[str, Any]] = groups
    else:
        projected = [{"group_id": group["group_id"], "reference": group["reference"],
                      "net_name": group["net_name"], "net": group["net"],
                      "pads": group["member_pad_numbers"],
                      "bridge_layers": group["bridge_layers"],
                      "representative_pad": group["representative_pad_number"],
                      "max_intra_footprint_span_mm": group["max_intra_footprint_span_mm"],
                      "bridged": group["bridged"]}
                     for group in groups]
    return {**{key: value for key, value in report.items()
               if key not in {"groups", "owed_bridge_connections"}},
            "scope": {"bridged_only": bridged_only, "response_profile": response_profile},
            "groups": projected,
            "returned_group_count": len(projected),
            "omitted_unbridged_group_count":
                len(report["groups"]) - len(groups) if bridged_only else 0,
            **({"owed_bridge_connections": report["owed_bridge_connections"]}
               if response_profile == "full" else {})}


# --- distance report --------------------------------------------------------




def _plane_net_test(patterns: Iterable[str] | None) -> Callable[[str], bool]:
    """Which nets a finished board closes with a zone rather than ranked point-to-point copper.

    They are still reported, but they sort after signal nets and stay out of the shortening
    objective by default: a GND pad is "far" from another GND pad on every real board.  The
    default is the shared rail rule; ``patterns`` replaces it with caller regexes.
    """
    if patterns is None:
        return is_rail_net_name
    matchers = [re.compile(pattern, re.IGNORECASE) for pattern in patterns]
    return lambda name: any(matcher.search(name or "") for matcher in matchers)


def _group_positions(group: dict[str, Any], pads: dict[str, dict[str, Any]],
                     poses: dict[str, dict[str, float]] | None,
                     locals_by_pad: dict[str, dict[str, float]] | None) -> list[dict[str, float]]:
    if poses is None:
        return [pads[pad_id]["position"] for pad_id in group["member_pad_ids"]]
    pose = poses[group["footprint_id"]]
    origin = {"x_mm": pose["x_mm"], "y_mm": pose["y_mm"]}
    return [footprint_local_to_board(locals_by_pad[pad_id], origin, pose["rotation_deg"])
            for pad_id in group["member_pad_ids"]]


def _closest_pair(left: list[dict[str, float]], right: list[dict[str, float]]
                  ) -> tuple[float, dict[str, float], dict[str, float]]:
    best = (math.inf, left[0], right[0])
    for source in left:
        for target in right:
            distance = math.dist((source["x_mm"], source["y_mm"]),
                                 (target["x_mm"], target["y_mm"]))
            if distance < best[0]:
                best = (distance, source, target)
    return best


def _net_mst_edges(nodes: list[int], distance: Any) -> list[tuple[int, int, float]]:
    """Return a deterministic minimum spanning tree over node indices."""
    if len(nodes) < 2:
        return []
    inside = {nodes[0]}
    outside = set(nodes[1:])
    edges: list[tuple[int, int, float]] = []
    while outside:
        best: tuple[float, int, int] | None = None
        for source in sorted(inside):
            for target in sorted(outside):
                length = distance(source, target)
                if best is None or (length, source, target) < best:
                    best = (length, source, target)
        assert best is not None
        length, source, target = best
        edges.append((source, target, length))
        inside.add(target)
        outside.remove(target)
    return edges


def _net_groups(bridge: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    by_net: dict[int, list[dict[str, Any]]] = {}
    for group in bridge["groups"]:
        by_net.setdefault(int(group["net"]), []).append(group)
    return by_net


def build_pad_distance_report(
    graph: dict[str, Any], *,
    plane_net_patterns: Iterable[str] | None = None,
    include_plane_nets: bool = True,
    long_connection_threshold_mm: float = 25.0,
    max_connections: int | None = None,
) -> dict[str, Any]:
    """Rank every required pad-to-pad connection by length, longest first.

    Ordering is the point: an agent that reads this top-down looks at the connections most likely
    to be a placement mistake before it spends attention on the ones that are already fine.  Plane
    candidates (``GND``, rail names) sort after signal nets because their length is expected to be
    large and is normally closed by a zone, not by ranked copper.
    """
    bridge = build_pad_bridge_groups(graph)
    objects = graph.get("objects", {})
    pads = {item["object_id"]: item for item in objects.get("pads", [])}
    footprints = {item["object_id"]: item for item in objects.get("footprints", [])}
    is_plane = _plane_net_test(plane_net_patterns)

    connections: list[dict[str, Any]] = []
    for net, groups in sorted(_net_groups(bridge).items()):
        if len(groups) < 2:
            continue
        net_name = groups[0]["net_name"]
        plane = is_plane(net_name)
        if plane and not include_plane_nets:
            continue
        positions = [_group_positions(group, pads, None, None) for group in groups]

        def distance(source: int, target: int) -> float:
            return _closest_pair(positions[source], positions[target])[0]

        for source, target, length in _net_mst_edges(list(range(len(groups))), distance):
            _, from_point, to_point = _closest_pair(positions[source], positions[target])
            left, right = groups[source], groups[target]
            connections.append({
                "connection_id": f"pad2pad:{net}:{left['group_id']}->{right['group_id']}",
                # One shape in every profile: ``net`` is the name, ``net_code`` the board code.
                "net": net_name,
                "net_code": net,
                "net_role": "plane_candidate" if plane else "signal",
                "distance_mm": round(length, 6),
                "manhattan_mm": round(abs(from_point["x_mm"] - to_point["x_mm"]) +
                                      abs(from_point["y_mm"] - to_point["y_mm"]), 6),
                "from": {
                    "group_id": left["group_id"], "reference": left["reference"],
                    "footprint_id": left["footprint_id"],
                    "pad": left["representative_pad_number"],
                    "pad_id": left["representative_pad_id"],
                    "bridged_pads": left["member_pad_numbers"] if left["bridged"] else [],
                    "position_mm": [round(from_point["x_mm"], 6), round(from_point["y_mm"], 6)],
                    "locked": bool(footprints.get(left["footprint_id"], {}).get("locked")),
                },
                "to": {
                    "group_id": right["group_id"], "reference": right["reference"],
                    "footprint_id": right["footprint_id"],
                    "pad": right["representative_pad_number"],
                    "pad_id": right["representative_pad_id"],
                    "bridged_pads": right["member_pad_numbers"] if right["bridged"] else [],
                    "position_mm": [round(to_point["x_mm"], 6), round(to_point["y_mm"], 6)],
                    "locked": bool(footprints.get(right["footprint_id"], {}).get("locked")),
                },
            })

    connections.sort(key=lambda item: (item["net_role"] != "signal", -item["distance_mm"],
                                       item["connection_id"]))
    for rank, connection in enumerate(connections, start=1):
        connection["rank"] = rank
        connection["long"] = (connection["net_role"] == "signal" and
                              connection["distance_mm"] >= long_connection_threshold_mm)

    signal = [item for item in connections if item["net_role"] == "signal"]
    truncated = max_connections is not None and len(connections) > max_connections

    # Deciding where to spend attention is a per-net question -- "which net is worst overall" is
    # not answerable from a ranked edge list without summing it by hand, and the grouping already
    # exists above.  Rolled up over every connection, not just the ones that survive
    # ``max_connections``, so a truncated response still reports honest net totals.
    by_net: dict[int, dict[str, Any]] = {}
    for connection in connections:
        entry = by_net.setdefault(connection["net_code"], {
            "net": connection["net"], "net_code": connection["net_code"],
            "role": connection["net_role"], "edge_count": 0,
            "total_mm": 0.0, "max_mm": 0.0, "longest_connection_rank": connection["rank"],
        })
        entry["edge_count"] += 1
        entry["total_mm"] += connection["distance_mm"]
        if connection["distance_mm"] > entry["max_mm"]:
            entry["max_mm"] = connection["distance_mm"]
            entry["longest_connection_rank"] = connection["rank"]
    for entry in by_net.values():
        entry["total_mm"] = round(entry["total_mm"], 6)
        entry["max_mm"] = round(entry["max_mm"], 6)
    ranked_nets = sorted(by_net.values(),
                         key=lambda item: (item["role"] != "signal", -item["total_mm"],
                                           item["net"]))
    return {
        "schema_version": DISTANCE_REPORT_SCHEMA,
        "board_hash": graph.get("source", {}).get("sha256"),
        "ordering": "signal_nets_by_descending_pad_to_pad_distance_then_plane_candidates",
        "topology": "per_net_euclidean_minimum_spanning_tree_over_bridge_groups",
        "pad_bridging": {
            "policy": bridge["policy"],
            "bridged_group_count": bridge["bridged_group_count"],
            "collapsed_pad_count": bridge["collapsed_pad_count"],
            "owed_bridge_connections": bridge["owed_bridge_connections"],
        },
        "summary": {
            "connection_count": len(connections),
            "signal_connection_count": len(signal),
            "plane_connection_count": len(connections) - len(signal),
            "total_signal_distance_mm": round(sum(item["distance_mm"] for item in signal), 6),
            "max_signal_distance_mm": round(max((item["distance_mm"] for item in signal),
                                                default=0.0), 6),
            "long_connection_count": sum(1 for item in connections if item["long"]),
            "long_connection_threshold_mm": long_connection_threshold_mm,
            # Stated rather than assumed: the shortening pass defaults this to False while the
            # report defaults it to True, on purpose -- planes belong in a picture of the board but
            # not in a shortening objective a zone is going to close anyway.
            "include_plane_nets": include_plane_nets,
        },
        "by_net": ranked_nets,
        "by_net_ordering": "signal_nets_by_descending_total_mm_then_plane_candidates",
        "connections": connections[:max_connections] if max_connections is not None
        else connections,
        "truncated": truncated,
    }


def project_pad_distance_report(report: dict[str, Any], *, response_profile: str = "compact"
                                ) -> dict[str, Any]:
    """Collapse the ranked report to what an agent reads when it reads it top-down.

    The full record is structurally redundant: ``connection_id`` concatenates two ``group_id``
    values that each embed the footprint and pad UUIDs already spelled out in ``from``/``to``, and
    ``pad_bridging.owed_bridge_connections`` repeats verbatim on every call while
    ``report_pcb_pad_bridge_groups`` already owns it.  ``rank`` identifies a row within one
    ``board_hash``; re-read the report after any move rather than carrying ranks across a change.

    ``positions`` exists because deciding a move needs the terminal coordinates and the merged pad
    numbers, and nothing else that ``full`` carries.  Reaching for ``full`` to obtain two numbers
    per row also drags in the two UUID-concatenated identifiers, which are several times the size
    of the coordinates and are never referenced.
    """
    if response_profile not in {"compact", "positions", "full"}:
        raise ValueError("response_profile must be compact, positions or full")
    if response_profile == "full":
        return report
    positions = response_profile == "positions"
    bridging = report["pad_bridging"]
    fields = ["rank", "net", "from", "to", "mm", "role", "long"]
    if positions:
        fields += ["from_xy", "to_xy", "from_bridged", "to_bridged"]
    return {
        "schema_version": report["schema_version"],
        "board_ref": report["board_hash"],
        "response_profile": response_profile,
        "ordering": report["ordering"],
        "topology": report["topology"],
        "summary": report["summary"],
        "by_net_ordering": report["by_net_ordering"],
        "by_net": report["by_net"],
        "pad_bridging": {
            "policy_rule": bridging["policy"]["rule"],
            "bridged_group_count": bridging["bridged_group_count"],
            "collapsed_pad_count": bridging["collapsed_pad_count"],
            "owed_bridge_connections_available_via": "report_pcb_pad_bridge_groups",
        },
        "connection_fields": fields,
        "connections": [compact_pad_distance_row(item, positions=positions)
                        for item in report["connections"]],
        "truncated": report["truncated"],
    }


# --- legal shortening pass --------------------------------------------------


def _movable_footprints(graph: dict[str, Any], explicit: list[str] | None
                        ) -> tuple[list[str], list[dict[str, Any]]]:
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    unknown = sorted(set(explicit or []) - set(footprints))
    if unknown:
        raise ValueError(f"pad-distance refinement footprint targets are missing: {unknown}")
    copper_nets = {int(item.get("net", 0) or 0)
                   for kind in ("tracks", "arcs", "vias")
                   for item in graph["objects"].get(kind, [])}
    pads_by_footprint: dict[str, set[int]] = {}
    for pad in graph["objects"]["pads"]:
        pads_by_footprint.setdefault(str(pad["footprint_id"]), set()).add(int(pad.get("net", -1) or -1))

    movable: list[str] = []
    frozen: list[dict[str, Any]] = []
    for object_id in sorted(explicit or footprints):
        footprint = footprints[object_id]
        reason = None
        if footprint.get("locked"):
            reason = "locked"
        elif footprint.get("layout_anchor"):
            reason = "layout_anchor"
        elif not footprint.get("kicad_uuid"):
            reason = "missing_exact_uuid"
        elif copper_nets & {net for net in pads_by_footprint.get(object_id, set()) if net > 0}:
            # This stage runs before routing on purpose.  Silently ripping up copper here would
            # make a "placement tidy-up" call quietly destroy routed nets.
            reason = "incident_copper_present"
        if reason:
            frozen.append({"footprint_id": object_id,
                           "reference": footprint.get("reference", ""), "reason": reason})
        else:
            movable.append(object_id)
    return movable, frozen


def _objective_state(graph: dict[str, Any], *, include_plane_nets: bool,
                     plane_net_patterns: Iterable[str] | None) -> dict[str, Any]:
    """Precompute the per-net bridge-group structure the objective is evaluated over."""
    bridge = build_pad_bridge_groups(graph)
    is_plane = _plane_net_test(plane_net_patterns)
    locals_by_pad = {pad["object_id"]: pad["local_position"]
                     for pad in graph.get("objects", {}).get("pads", [])}
    nets: dict[int, dict[str, Any]] = {}
    for net, groups in _net_groups(bridge).items():
        if len(groups) < 2:
            continue
        if not include_plane_nets and is_plane(groups[0]["net_name"]):
            continue
        nets[net] = {"groups": groups,
                     "footprint_ids": {group["footprint_id"] for group in groups}}
    footprint_nets: dict[str, set[int]] = {}
    for net, entry in nets.items():
        for footprint_id in entry["footprint_ids"]:
            footprint_nets.setdefault(footprint_id, set()).add(net)
    return {"bridge": bridge, "nets": nets, "footprint_nets": footprint_nets,
            "locals_by_pad": locals_by_pad}


def _net_length(state: dict[str, Any], net: int, poses: dict[str, dict[str, float]]) -> float:
    groups = state["nets"][net]["groups"]
    positions = [_group_positions(group, {}, poses, state["locals_by_pad"]) for group in groups]

    def distance(source: int, target: int) -> float:
        return _closest_pair(positions[source], positions[target])[0]

    return sum(length for _, _, length in _net_mst_edges(list(range(len(groups))), distance))


def _total_length(state: dict[str, Any], poses: dict[str, dict[str, float]]) -> float:
    return sum(_net_length(state, net, poses) for net in state["nets"])


# --- congestion soft term ----------------------------------------------------


def _envelope_cells(footprint: dict[str, Any], pose: dict[str, float], cell_mm: float,
                    ) -> set[tuple[int, int]]:
    """Rasterize ``footprint``'s envelope at ``pose`` onto absolute cell keys.

    ``ix = floor(x / cell_mm)`` makes keys coordinate-independent, so the grid works without a
    board outline.  The polygon bounding box is only the broad-phase iteration bound; the exact
    membership test is ``point_in_polygon(include_boundary=True)``, which is correct for non-convex / T-shaped
    courtyards without any hull approximation.
    """
    polygons = _envelope_polygons(pose, footprint)
    min_x, min_y, max_x, max_y = polygons_bbox(polygons, 0.0)
    cells: set[tuple[int, int]] = set()
    for ix in range(math.floor(min_x / cell_mm), math.floor(max_x / cell_mm) + 1):
        for iy in range(math.floor(min_y / cell_mm), math.floor(max_y / cell_mm) + 1):
            cx, cy = (ix + 0.5) * cell_mm, (iy + 0.5) * cell_mm
            if any(point_in_polygon((cx, cy), polygon, include_boundary=True) for polygon in polygons):
                cells.add((ix, iy))
    return cells


def _build_occupancy_grid(footprints: dict[str, dict[str, Any]],
                          poses: dict[str, dict[str, float]], cell_mm: float,
                          ) -> dict[tuple[int, int], int]:
    """Sparse per-cell counts of footprint envelopes, one snapshot for a round.

    Built once per round from the poses current at that round's start; a footprint moved earlier in
    the round is still counted at its old cells, which is deterministic and only ever a soft signal.
    """
    counts: dict[tuple[int, int], int] = {}
    for object_id, footprint in footprints.items():
        if object_id not in poses:
            continue
        for cell in _envelope_cells(footprint, poses[object_id], cell_mm):
            counts[cell] = counts.get(cell, 0) + 1
    return counts


def _region_cells(bbox: tuple[float, float, float, float], cell_mm: float, radius_mm: float,
                  ) -> set[tuple[int, int]]:
    min_x, min_y, max_x, max_y = bbox
    return {
        (ix, iy)
        for ix in range(math.floor((min_x - radius_mm) / cell_mm),
                        math.floor((max_x + radius_mm) / cell_mm) + 1)
        for iy in range(math.floor((min_y - radius_mm) / cell_mm),
                        math.floor((max_y + radius_mm) / cell_mm) + 1)
    }


def _foreign_region_sum(counts: dict[tuple[int, int], int], own_cells: set[tuple[int, int]],
                        bbox: tuple[float, float, float, float], cell_mm: float, radius_mm: float,
                        ) -> int:
    """Total envelope occupancy in the neighborhood of ``bbox``, excluding the mover's own cells.

    ``own_cells`` must be the mover's cells at its round-start pose so both the old and the new
    region are measured against the same grid snapshot.  The legality gate forbids envelope overlap
    at 2*clearance, so counts are 0/1 and the subtraction is exact.
    """
    cells = _region_cells(bbox, cell_mm, radius_mm)
    return sum(counts.get(cell, 0) for cell in cells) - len(cells & own_cells)


def _congestion_delta(counts: dict[tuple[int, int], int], own_cells: set[tuple[int, int]],
                      old_bbox: tuple[float, float, float, float],
                      new_bbox: tuple[float, float, float, float],
                      cell_mm: float, radius_mm: float) -> int:
    """Neighborhood occupancy change a move causes; negative means toward emptier region."""
    return (_foreign_region_sum(counts, own_cells, new_bbox, cell_mm, radius_mm)
            - _foreign_region_sum(counts, own_cells, old_bbox, cell_mm, radius_mm))


def plan_pad_distance_refinement(
    board: Path, *, clearance_mm: float,
    grid_mm: float = DEFAULT_GRID_MM,
    trust_region_mm: float = DEFAULT_TRUST_REGION_MM,
    max_candidates_per_footprint: int = DEFAULT_MAX_CANDIDATES,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    min_improvement_mm: float = DEFAULT_MIN_IMPROVEMENT_MM,
    footprint_ids: list[str] | None = None,
    placement_constraints: list[dict[str, Any]] | None = None,
    allow_rotation: bool = False,
    include_plane_nets: bool = False,
    plane_net_patterns: Iterable[str] | None = None,
    congestion_grid_mm: float = DEFAULT_CONGESTION_GRID_MM,
    congestion_radius_mm: float = DEFAULT_CONGESTION_RADIUS_MM,
    include_silk_extent: bool = True,
) -> dict[str, Any]:
    """Shorten ranked pad-to-pad connections with legal moves, keeping the input pose otherwise.

    The input placement is the baseline and the fallback.  A footprint moves only when a candidate
    pose is legal under the same checks initial placement enforces *and* reduces the total ranked
    pad-to-pad length by at least ``min_improvement_mm``.  Everything else is reported as preserved,
    which is the intended outcome for a placement an agent already got right.  No pad's escape may
    end worse than at the agent's placement, by the gate's fan-out check or the coarse planner's
    escape deficit (:mod:`pcb_escape_guard`); a moved footprint near a pad that got worse is
    searched again held at its input pose and listed as ``pad_escape_regression`` in
    ``frozen_footprints``.  A move that takes the
    body into a warning routing corridor (fine-pitch escape fan, power trunk) must shorten the wires
    by ``WARNING_CORRIDOR_COST_MM`` more per corridor entered: a soft cost, not a reject.

    Length is the primary objective.  A bounded congestion term (envelope occupancy on a coarse
    grid) breaks ties only among candidates whose incident-net length falls in the same
    ``LENGTH_BUCKET_MM`` bucket, preferring the move toward the emptier neighborhood.  It is a pure
    tie-break: it never relaxes a hard constraint and can never select a candidate more than ~2
    buckets longer than the shortest one.
    """
    if grid_mm <= 0 or trust_region_mm <= 0 or max_candidates_per_footprint <= 0 or max_rounds <= 0:
        raise ValueError("grid, trust region, candidate budget and round budget must be positive")
    if min_improvement_mm < 0:
        raise ValueError("min_improvement_mm must not be negative")
    if congestion_grid_mm <= 0 or congestion_radius_mm < 0:
        raise ValueError("congestion_grid_mm must be positive and congestion_radius_mm non-negative")

    graph = read_pcb_graph(board)
    # Same envelope policy as the placement gate, so a planned move never fails it on silk.
    apply_silk_extent_policy(graph, include_silk_extent)
    # Nor on a blocking routing corridor; entering a warning corridor costs length instead.
    corridors, _ = routing_corridors_for_board(board, graph, clearance_mm)
    placement_graph = {**graph, "routing_corridors": corridors}
    footprints, poses, relationships, board_outline, _ = _placement_context(
        graph, placement_constraints, clearance_mm,
    )
    baseline_poses = deepcopy(poses)
    state = _objective_state(graph, include_plane_nets=include_plane_nets,
                             plane_net_patterns=plane_net_patterns)
    movable, frozen = _movable_footprints(graph, footprint_ids)
    movable = [object_id for object_id in movable if object_id in state["footprint_nets"]]

    baseline_total = _total_length(state, poses)
    baseline_constraint_score = placement_constraint_score(
        graph, poses, clearance_mm, relationships, board_outline,
    )
    if not movable:
        return _refinement_result(
            board, graph, state, baseline_poses, poses, footprints, frozen,
            baseline_total, baseline_total, 0, "no_movable_footprint",
            clearance_mm, grid_mm, trust_region_mm, allow_rotation, include_plane_nets, [],
            congestion_grid_mm=congestion_grid_mm, congestion_radius_mm=congestion_radius_mm,
            include_silk_extent=include_silk_extent,
        )

    offsets = grid_shell_offsets(trust_region_mm, grid_mm, max_candidates_per_footprint)
    rotations = list(ROTATION_CODES) if allow_rotation else []

    def shorten(movable: list[str]) -> dict[str, Any]:
        poses = deepcopy(baseline_poses)
        attempts: list[dict[str, Any]] = []
        rounds_run = 0
        stop_reason = "round_budget_exhausted"
        moved_congestion: dict[str, float] = {}
        congestion_tie_break_count = 0

        for _ in range(max_rounds):
            rounds_run += 1
            improved_this_round = False
            # Occupancy is one snapshot per round, so the congestion term stays a soft,
            # deterministic signal instead of chasing the moves this round itself makes.
            counts = _build_occupancy_grid(footprints, poses, congestion_grid_mm)
            # Work the worst offenders first so a limited budget is spent where distance hurts.
            order = sorted(movable, key=lambda object_id: (
                -max((_net_length(state, net, poses) for net in state["footprint_nets"][object_id]),
                     default=0.0), object_id))
            for object_id in order:
                incident = sorted(state["footprint_nets"][object_id])
                original = dict(poses[object_id])
                local_before = sum(_net_length(state, net, poses) for net in incident)
                cost_before = corridor_warning_cost(
                    corridors, footprints, poses, object_id,
                    _envelope_polygons(original, footprints[object_id]), clearance_mm)
                own_cells = _envelope_cells(footprints[object_id], original, congestion_grid_mm)
                old_bbox = polygons_bbox(_envelope_polygons(original, footprints[object_id]), 0.0)
                best: tuple[int, float, float, float, dict[str, float]] | None = None
                min_len = math.inf
                for rotation in [original["rotation_deg"], *rotations]:
                    for dx, dy in [(0.0, 0.0), *offsets]:
                        if dx == 0.0 and dy == 0.0 and rotation == original["rotation_deg"]:
                            continue
                        candidate = {"x_mm": round(original["x_mm"] + dx, 6),
                                     "y_mm": round(original["y_mm"] + dy, 6),
                                     "rotation_deg": float(rotation) % 360.0}
                        poses[object_id] = candidate
                        local_after = sum(_net_length(state, net, poses) for net in incident)
                        if local_before - local_after < min_improvement_mm:
                            continue
                        if not _local_move_feasible(placement_graph, poses, object_id, clearance_mm,
                                                    board_outline, relationships):
                            continue
                        if placement_constraint_score(graph, poses, clearance_mm, relationships,
                                                      board_outline) > baseline_constraint_score:
                            continue
                        # A body newly entering a warning corridor pays for it in length.
                        corridor_cost = max(0.0, corridor_warning_cost(
                            corridors, footprints, poses, object_id,
                            _envelope_polygons(candidate, footprints[object_id]),
                            clearance_mm) - cost_before)
                        if local_before - local_after - corridor_cost < min_improvement_mm:
                            continue
                        new_bbox = polygons_bbox(
                            _envelope_polygons(candidate, footprints[object_id]), 0.0)
                        congestion_delta = _congestion_delta(
                            counts, own_cells, old_bbox, new_bbox,
                            congestion_grid_mm, congestion_radius_mm)
                        min_len = min(min_len, local_after + corridor_cost)
                        # Length (with the corridor cost) is the lexicographic primary key;
                        # congestion only discriminates within a LENGTH_BUCKET_MM bucket, so it can
                        # never override a shorter wire.
                        key = (math.floor((local_after + corridor_cost) / LENGTH_BUCKET_MM),
                               congestion_delta)
                        if best is None or key < best[:2]:
                            best = (key[0], key[1], local_after, corridor_cost, candidate)
                poses[object_id] = original
                if best is None:
                    continue
                _, congestion_delta, local_after, corridor_cost, candidate = best
                if local_after + corridor_cost > min_len:
                    # Within-bucket but strictly longer than the shortest gate-passing candidate:
                    # the congestion term flipped the choice.
                    congestion_tie_break_count += 1
                moved_congestion[object_id] = (moved_congestion.get(object_id, 0.0)
                                               + congestion_delta)
                poses[object_id] = candidate
                improved_this_round = True
                attempts.append({
                    "round": rounds_run, "footprint_id": object_id,
                    "reference": footprints[object_id].get("reference", ""),
                    "from": [original["x_mm"], original["y_mm"], original["rotation_deg"]],
                    "to": [candidate["x_mm"], candidate["y_mm"], candidate["rotation_deg"]],
                    "incident_nets": incident,
                    "incident_length_before_mm": round(local_before, 6),
                    "incident_length_after_mm": round(local_after, 6),
                    "congestion_delta": round(congestion_delta, 6),
                    "warning_corridor_cost_mm": round(corridor_cost, 6),
                })
            if not improved_this_round:
                stop_reason = "no_improving_legal_move"
                break
        return {"poses": poses, "attempts": attempts, "rounds_run": rounds_run,
                "stop_reason": stop_reason, "moved_congestion": moved_congestion,
                "congestion_tie_break_count": congestion_tie_break_count}

    # Escape capacity is legality too.  The search judges each pose locally; the planned poses
    # together are then held to the agent's escape evidence, and every moved footprint near a pad
    # that got worse keeps the agent's pose for the next search, until no pad is worse.
    held: list[dict[str, Any]] = []
    baseline_fanout = None
    while True:
        search = shorten([object_id for object_id in movable
                          if object_id not in {item["footprint_id"] for item in held}])
        regressions, baseline_fanout = escape_regressions(
            board, graph, clearance_mm, footprints, baseline_poses, search["poses"],
            baseline_fanout)
        if not regressions:
            break
        for object_id in sorted({item for row in regressions for item in row["footprint_ids"]}):
            held.append({
                "footprint_id": object_id, "reference": footprints[object_id].get("reference", ""),
                "reason": "pad_escape_regression",
                "regressions": [{key: row[key] for key in ("evaluator", "pad", "before", "after")}
                                for row in regressions if object_id in row["footprint_ids"]],
            })

    poses = search["poses"]
    # Report the objective recomputed from the final poses rather than the running delta, so the
    # published improvement is measured on the placement that is actually about to be applied.
    return _refinement_result(
        board, graph, state, baseline_poses, poses, footprints, [*frozen, *held],
        baseline_total, _total_length(state, poses), search["rounds_run"], search["stop_reason"],
        clearance_mm, grid_mm, trust_region_mm, allow_rotation, include_plane_nets,
        search["attempts"],
        congestion_grid_mm=congestion_grid_mm, congestion_radius_mm=congestion_radius_mm,
        moved_congestion=search["moved_congestion"],
        congestion_tie_break_count=search["congestion_tie_break_count"],
        include_silk_extent=include_silk_extent,
    )


def _refinement_result(
    board: Path, graph: dict[str, Any], state: dict[str, Any],
    baseline_poses: dict[str, dict[str, float]], final_poses: dict[str, dict[str, float]],
    footprints: dict[str, dict[str, Any]], frozen: list[dict[str, Any]],
    baseline_total: float, final_total: float, rounds_run: int, stop_reason: str,
    clearance_mm: float, grid_mm: float, trust_region_mm: float, allow_rotation: bool,
    include_plane_nets: bool, attempts: list[dict[str, Any]],
    *, congestion_grid_mm: float, congestion_radius_mm: float,
    moved_congestion: dict[str, float] | None = None,
    congestion_tie_break_count: int = 0,
    include_silk_extent: bool = True,
) -> dict[str, Any]:
    moved_congestion = moved_congestion or {}
    operations: list[dict[str, Any]] = []
    moved: list[dict[str, Any]] = []
    for object_id in sorted(final_poses):
        before, after = baseline_poses[object_id], final_poses[object_id]
        target = {"object_id": object_id, "kicad_uuid": footprints[object_id].get("kicad_uuid")}
        translated = (round(before["x_mm"], 6), round(before["y_mm"], 6)) != \
            (round(after["x_mm"], 6), round(after["y_mm"], 6))
        rotated = round(before["rotation_deg"], 6) != round(after["rotation_deg"], 6)
        if translated:
            operations.append({"op": "move_footprint", "target": target,
                               "arguments": {"position": [after["x_mm"], after["y_mm"]]}})
        if rotated:
            operations.append({"op": "rotate_footprint", "target": target,
                               "arguments": {"rotation": after["rotation_deg"]}})
        if translated or rotated:
            moved.append({
                "footprint_id": object_id, "reference": footprints[object_id].get("reference", ""),
                "from": [before["x_mm"], before["y_mm"], before["rotation_deg"]],
                "to": [after["x_mm"], after["y_mm"], after["rotation_deg"]],
                "displacement_mm": round(math.dist((before["x_mm"], before["y_mm"]),
                                                   (after["x_mm"], after["y_mm"])), 6),
                "congestion_delta": round(moved_congestion.get(object_id, 0.0), 6),
            })

    moved_ids = {item["footprint_id"] for item in moved}
    preserved = sorted(set(final_poses) - moved_ids - {item["footprint_id"] for item in frozen})
    improvement = baseline_total - final_total
    return {
        "success": True,
        "schema_version": REFINEMENT_SCHEMA,
        "status": "planned" if operations else "no_change",
        "planner": "pad_distance_legal_shortening.v1",
        "board_hash": graph["source"]["sha256"],
        "baseline": "agent_placement_is_preserved_unless_a_legal_move_shortens_it",
        "objective": {
            "metric": "sum_of_ranked_pad_to_pad_mst_length_mm",
            "include_plane_nets": include_plane_nets,
            "baseline_total_mm": round(baseline_total, 6),
            "final_total_mm": round(final_total, 6),
            "improvement_mm": round(improvement, 6),
            "improvement_ratio": round(improvement / baseline_total, 6) if baseline_total else 0.0,
        },
        "constraints": {
            "clearance_mm": clearance_mm, "grid_mm": grid_mm,
            "trust_region_mm": trust_region_mm, "allow_rotation": allow_rotation,
            "hard_locked_and_anchored_frozen": True,
            "envelope": "courtyard_plus_protruding_pads_and_silk" if include_silk_extent
                        else "courtyard_plus_protruding_pads",
            "include_silk_extent": include_silk_extent,
            "checked_per_candidate": ["envelope_collision", "footprint_keepout",
                                      "blocking_routing_corridor",
                                      "warning_routing_corridor_cost",
                                      "board_containment_when_outline_exists",
                                      "hard_relative_constraints",
                                      "placement_constraint_score_not_worsened"],
            # The planned poses together, against the agent's placement, pad by pad.
            "checked_per_plan": ["gate_fanout_feasibility_not_worsened",
                                 "coarse_pad_escape_deficit_not_worsened"],
            "copper_ripup": False,
            "congestion_grid_mm": congestion_grid_mm,
            "congestion_radius_mm": congestion_radius_mm,
            "congestion_length_bucket_mm": LENGTH_BUCKET_MM,
            "warning_corridor_cost_mm": WARNING_CORRIDOR_COST_MM,
        },
        "congestion": {
            "role": "pure_tie_break_soft_term",
            "grid_mm": congestion_grid_mm,
            "radius_mm": congestion_radius_mm,
            "length_bucket_mm": LENGTH_BUCKET_MM,
            "rasterization": "envelope_polygons_point_in_polygon_cell_center",
            "delta_total": round(sum(moved_congestion.values()), 6),
            "tie_break_count": congestion_tie_break_count,
        },
        "pad_bridging": {
            "bridged_group_count": state["bridge"]["bridged_group_count"],
            "collapsed_pad_count": state["bridge"]["collapsed_pad_count"],
        },
        "rounds_run": rounds_run,
        "stop_reason": stop_reason,
        "operations": operations,
        "moved_footprints": moved,
        "preserved_footprint_ids": preserved,
        "frozen_footprints": frozen,
        "attempts": attempts,
    }


__all__ = [
    "BRIDGE_SCHEMA", "DISTANCE_REPORT_SCHEMA", "REFINEMENT_SCHEMA",
    "build_pad_bridge_groups", "build_pad_distance_report",
    "plan_pad_distance_refinement",
]
