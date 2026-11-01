"""Replace a block's repeated same-net local labels with drawn wires.

``join_block_local_labels`` addresses the advisory ``label_only_local_net`` finding: a block
whose same-net pins are joined only through repeated local labels.  It is the connection
decision: a request it cannot route keeps its labels, which is an accepted result.  For each request the
caller names the block members and the net; the tool finds the label-attached physical islands
of that net that touch a member pin, removes every redundant label (and the stub wire it leaves
dangling), routes collision-aware orthogonal wires that join the islands on the 1.27 mm grid,
adds junctions at T joints, and keeps exactly one label so the net still reaches other blocks.
Pure duplicates on one already-connected wire collapse to one label without new wires.

Net membership is the invariant: the candidate is rejected unless both the structural pin
partition and the KiCad netlist topology are identical, and each request ends as one physical
island carrying exactly one label of its net.

Native groups stay current in the same batch: deleted labels and stubs leave their group, and the
new wires and junctions join the group that holds the request's block members.  The join can
therefore run after the semantic presentation transaction without recompiling it.
"""

from __future__ import annotations

import os
import uuid as uuid_module
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.cli import generate_netlist as cli_netlist
from ..sch.connectivity import net_partition, schematic_wire_groups
from ..sch.edits import apply_operations
from ..app.sch_workflow import WorkflowGateError, inspect_workflow
from ..core.hash_utils import file_sha256
from ..sch.pins import list_pin_locations
from ..sch.schematic import load, point_key, read_graph
from ..sch.schematic_scene import (CROSSING_COST, GRID_MM, Removal, Scene, cell as _cell,
                                   compress as _compress, geometry_readback, mm as _mm,
                                   segment_cells as _segment_cells)
from ..sch.symbol_geometry import placed_symbol_geometry
from .schematic_write_verification import _verified_write
from ..app.sch_workflow import authorize_if_governed
from ..app.context import new_context
from ..core.errors import error_code_of
from ..runtime.server_core import WriteResult, mcp, resolve_schematic_path, write_plan_error
from ..runtime.write_plans import (WritePlanError, consume_write_plan, load_write_plan,
                                   persist_write_plan)
from .presentation_tools import _require_presentation_phase


SCHEMA_VERSION = "block_local_label_join.v1"
_PLAN_KIND = "join_block_local_labels"
_TOOL = "join_block_local_labels"
_BOUNDS_MARGIN = 8          # grid units around the block when searching for a joining route
_JOIN_UUID_NAMESPACE = uuid_module.UUID("8d0f3a52-6c1e-4f7b-9a43-2e5b7c91d064")

Cell = tuple[int, int]
Point = tuple[float, float]


class LabelJoinError(KicadAutoError, ValueError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.details = details or {}
        super().__init__(code, message, **self.details)


def _net(text: Any) -> str:
    return str(text or "").strip().lstrip("/")


def _wire_key(wire: dict[str, Any]) -> tuple[Point, Point]:
    return point_key(wire["start"]), point_key(wire["end"])


def _degree(point: Point, wires: list[tuple[Point, Point]], pin_points: dict[Point, int]) -> int:
    """KiCad connection count at a point: pins, wire ends (1) and wire interiors (2)."""
    count = pin_points.get(point, 0)
    cell = _cell(point)
    for start, end in wires:
        if point in (start, end):
            count += 1
        elif cell in _segment_cells(_cell(start), _cell(end)):
            count += 2
    return count


def _prune(wires: dict[str, dict[str, Any]], scope: set[str], anchors: dict[Point, int],
           protected: set[Point]) -> set[str]:
    """Iteratively drop scoped wires with a dead end (no pin, label, or other wire there)."""
    removed: set[str] = set()
    changed = True
    while changed:
        changed = False
        live = [(uuid, _wire_key(wire)) for uuid, wire in wires.items() if uuid not in removed]
        for uuid, (start, end) in live:
            if uuid not in scope:
                continue
            seg = set(_segment_cells(_cell(start), _cell(end)))
            if any(_cell(point) in seg - {_cell(start), _cell(end)} for point in anchors):
                continue                  # something is attached to the interior
            others = [key for other, key in live if other != uuid and other not in removed]
            for point in (start, end):
                if point in protected or anchors.get(point):
                    continue
                if _degree(point, others, {}) == 0:
                    removed.add(uuid)
                    changed = True
                    break
    return removed


def _island_cells(island: dict[str, Any], wires: dict[str, dict[str, Any]], removed: set[str]) -> set[Cell]:
    cells = {_cell(pin["position"]) for pin in island["pins"]}
    for uuid in island["wires"]:
        if uuid not in removed:
            start, end = _wire_key(wires[uuid])
            cells.update(_segment_cells(_cell(start), _cell(end)))
    return cells


def _resolve(root: list[Any], graph: dict[str, Any], pins: list[dict[str, Any]],
             requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(requests, list) or not requests:
        raise LabelJoinError("requests_required", "requests must be a non-empty list")
    extent_by_ref = {item["reference"]: item["extent"] for item in placed_symbol_geometry(root)}
    symbols = {str(item["reference"]): item for item in graph["symbols"]}
    groups = schematic_wire_groups(graph, pins)
    resolved: list[dict[str, Any]] = []
    claimed: dict[str, set[str]] = {}
    for index, request in enumerate(requests):
        if not isinstance(request, dict):
            raise LabelJoinError("invalid_request", f"requests[{index}] must be an object")
        members = [str(item).strip() for item in request.get("block_members") or []]
        net = _net(request.get("net"))
        if not net or not members or len(set(members)) != len(members):
            raise LabelJoinError("invalid_request",
                                 f"requests[{index}] needs a net and unique block_members")
        missing = [ref for ref in members if ref not in symbols or symbols[ref].get("is_power_symbol")]
        if missing:
            raise LabelJoinError("member_not_found", f"requests[{index}] members not found: {missing}")
        if claimed.get(net, set()) & set(members):
            raise LabelJoinError("overlapping_requests",
                                 f"requests[{index}] overlaps an earlier request on net {net}")
        claimed.setdefault(net, set()).update(members)
        member_set = set(members)
        member_roots = {groups.find(point_key(pin["position"])) for pin in pins
                        if str(pin["reference"]) in member_set}
        net_labels = [label for label in graph["labels"] if label.get("position")
                      and label.get("label_type", "label") == "label" and _net(label["text"]) == net]
        islands: dict[Point, dict[str, Any]] = {}
        for label in net_labels:
            root = groups.find(point_key(label["position"]))
            if root in member_roots:
                islands.setdefault(root, {"root": root, "labels": []})["labels"].append(label)
        # Floating same-net labels (no pin at all) inside the block outline are dead copies.
        extents = [extent_by_ref[ref] for ref in members]
        corners = {_cell((min(e[0] for e in extents), min(e[1] for e in extents))),
                   _cell((max(e[2] for e in extents), max(e[3] for e in extents)))}
        box = (min(c[0] for c in corners) - 2, min(c[1] for c in corners) - 2,
               max(c[0] for c in corners) + 2, max(c[1] for c in corners) + 2)
        pinned_roots = {groups.find(point_key(pin["position"])) for pin in pins}
        floating = [label for label in net_labels
                    if groups.find(point_key(label["position"])) not in pinned_roots
                    and box[0] <= _cell(label["position"])[0] <= box[2]
                    and box[1] <= _cell(label["position"])[1] <= box[3]]
        for root, island in islands.items():
            island["pins"] = [pin for pin in pins if groups.find(point_key(pin["position"])) == root]
            island["member_pins"] = [f"{pin['reference']}:{pin['number']}" for pin in island["pins"]
                                     if str(pin["reference"]) in member_set]
            island["wires"] = {str(wire["uuid"]) for wire in graph["wires"]
                               if groups.find(point_key(wire["start"])) == root}
        floating_wires = {str(wire["uuid"]) for wire in graph["wires"]
                          if any(groups.find(point_key(wire["start"])) == groups.find(point_key(label["position"]))
                                 for label in floating)}
        resolved.append({"index": index, "net": net, "members": members, "anchor": members[0],
                         "islands": list(islands.values()), "floating": floating,
                         "floating_wires": floating_wires, "member_corners": corners})
    return resolved


def _keep_rank(label: dict[str, Any], pin_points: dict[Point, int],
               wires: list[tuple[Point, Point]]) -> tuple[int, float, float]:
    point = point_key(label["position"])
    ends = sum(1 for start, end in wires if point in (start, end))
    rank = 3 if ends == 1 and not pin_points.get(point) else 2 if pin_points.get(point) else 1 if ends else 0
    return (rank, -point[0], -point[1])


def _object_uuid(snapshot: str, kind: str, *coordinates: Any) -> str:
    """Reproducible UUID for an object a plan creates, so the plan can cite it as a group member."""
    return str(uuid_module.uuid5(_JOIN_UUID_NAMESPACE, f"{snapshot}:{kind}:{coordinates!r}"))


def _request_groups(graph: dict[str, Any], resolved: list[dict[str, Any]]) -> dict[int, str]:
    """The native group holding most of each request's block-member symbols, if any."""
    symbol_uuids = {str(item.get("reference")): str(item.get("uuid")) for item in graph["symbols"]}
    owners: dict[int, str] = {}
    for item in resolved:
        wanted = {symbol_uuids[reference] for reference in item["members"] if reference in symbol_uuids}
        ranked = sorted(((len(wanted & {str(value) for value in group.get("members", [])}),
                          str(group.get("uuid"))) for group in graph.get("groups", []) if group.get("uuid")),
                        reverse=True)
        if ranked and ranked[0][0] and (len(ranked) == 1 or ranked[1][0] < ranked[0][0]):
            owners[item["index"]] = ranked[0][1]
    return owners


def compile_block_label_join_plan(path: Path, requests: list[dict[str, Any]],
                                  max_route_mm: float = 76.2) -> dict[str, Any]:
    graph, pins, root = read_graph(path), list_pin_locations(path), load(path)
    resolved = _resolve(root, graph, pins, requests)
    wires = {str(wire["uuid"]): wire for wire in graph["wires"]}
    all_wire_keys = [_wire_key(wire) for wire in graph["wires"]]
    pin_points: dict[Point, int] = {}
    for pin in pins:
        pin_points[point_key(pin["position"])] = pin_points.get(point_key(pin["position"]), 0) + 1

    # 1. Decide every label deletion first so pruning sees the final label set.
    deleted_labels: list[dict[str, Any]] = []
    kept: dict[int, dict[str, Any] | None] = {}
    hubs: dict[int, dict[str, Any] | None] = {}
    for item in resolved:
        islands = item["islands"]
        if not islands:
            kept[item["index"]] = hubs[item["index"]] = None
            deleted_labels.extend(item["floating"])
            continue
        anchor_prefix = f"{item['anchor']}:"
        hub = max(islands, key=lambda island: (
            len(island["member_pins"]),
            any(ref.startswith(anchor_prefix) for ref in island["member_pins"]),
            max(_keep_rank(label, pin_points, all_wire_keys) for label in island["labels"]),
        ))
        keep = max(hub["labels"], key=lambda label: _keep_rank(label, pin_points, all_wire_keys))
        hubs[item["index"]], kept[item["index"]] = hub, keep
        for island in islands:
            deleted_labels.extend(label for label in island["labels"] if label is not keep)
        deleted_labels.extend(item["floating"])
    deleted_uuids = {str(label["uuid"]) for label in deleted_labels}
    anchors = dict(pin_points)
    for label in graph["labels"]:
        if str(label["uuid"]) not in deleted_uuids and label.get("position"):
            anchors[point_key(label["position"])] = anchors.get(point_key(label["position"]), 0) + 1
    for marker in graph.get("no_connects", []):
        if marker.get("position"):
            anchors[point_key(marker["position"])] = anchors.get(point_key(marker["position"]), 0) + 1
    scope: set[str] = set()
    for item in resolved:
        scope |= item["floating_wires"]
        for island in item["islands"]:
            scope |= island["wires"]
    removed_wires = _prune(wires, scope, anchors, set())

    # 2. Obstacle scene without the objects this plan deletes.
    scene = Scene.from_schematic(root, graph, Removal(
        wires=removed_wires, labels={str(label["uuid"]) for label in deleted_labels}))
    max_cells = max(2, int(round(float(max_route_mm) / GRID_MM)))
    final_wires = [_wire_key(wire) for uuid, wire in wires.items() if uuid not in removed_wires]
    added: list[tuple[Cell, Cell]] = []
    added_requests: list[int] = []
    decisions: list[dict[str, Any]] = []
    requirements: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for item in resolved:
        index, hub, keep = item["index"], hubs[item["index"]], kept[item["index"]]
        decision: dict[str, Any] = {
            "request_index": index, "net": item["net"], "block_members": item["members"],
            "islands": [{"member_pins": sorted(island["member_pins"]),
                         "labels": [_mm(_cell(label["position"])) for label in island["labels"]]}
                        for island in item["islands"]],
            "floating_labels_removed": [list(label["position"]) for label in item["floating"]],
        }
        if hub is None:
            decision.update({"status": "no_label_islands" if not item["floating"] else "floating_only",
                             "kept_label": None})
            decisions.append(decision)
            continue
        removed_labels = [list(label["position"]) for island in item["islands"]
                          for label in island["labels"] if label is not keep]
        decision.update({"kept_label": list(keep["position"]), "removed_labels": removed_labels,
                         "removed_stub_wires": sorted(
                             [list(wires[uuid]["start"]), list(wires[uuid]["end"])]
                             for island in item["islands"] for uuid in island["wires"]
                             if uuid in removed_wires)})
        remaining = [island for island in item["islands"] if island is not hub]
        tree = _island_cells(hub, wires, removed_wires)
        routes: list[dict[str, Any]] = []
        xs = [cell[0] for cell in item["member_corners"] | tree] + [cell[0] for island in remaining
                                                            for cell in _island_cells(island, wires, removed_wires)]
        ys = [cell[1] for cell in item["member_corners"] | tree] + [cell[1] for island in remaining
                                                            for cell in _island_cells(island, wires, removed_wires)]
        bounds = (min(xs) - _BOUNDS_MARGIN, min(ys) - _BOUNDS_MARGIN,
                  max(xs) + _BOUNDS_MARGIN, max(ys) + _BOUNDS_MARGIN)
        failure = None
        while remaining:
            targets: dict[Cell, int] = {}
            for position, island in enumerate(remaining):
                for cell in _island_cells(island, wires, removed_wires):
                    targets.setdefault(cell, position)
            routed = scene.route({value: None for value in tree}, targets, bounds=bounds,
                                 max_cost=max_cells * (1 + CROSSING_COST))
            if routed is None:
                failure = {"code": "no_collision_free_route",
                           "message": f"no collision-free orthogonal route within {max_route_mm} mm joins "
                                      f"{[sorted(island['member_pins']) for island in remaining]} to "
                                      f"{sorted(hub['member_pins'])}"}
                break
            path_cells, _, position = routed
            if len(path_cells) - 1 > max_cells:
                failure = {"code": "route_exceeds_max_length",
                           "message": f"joining {sorted(remaining[position]['member_pins'])} needs "
                                      f"{round((len(path_cells) - 1) * GRID_MM, 2)} mm > {max_route_mm} mm"}
                break
            island = remaining.pop(position)
            segments = _compress(path_cells)
            added.extend(segments)
            added_requests.extend(index for _ in segments)
            final_wires.extend((tuple(_mm(start)), tuple(_mm(end))) for start, end in segments)
            tree |= set(path_cells) | _island_cells(island, wires, removed_wires)
            # Later routes (this or other requests) may cross the new wire only perpendicularly.
            for start, end in segments:
                scene.add_wire(start, end)
            routes.append({"joined_member_pins": sorted(island["member_pins"]),
                           "wire_segments": [[_mm(start), _mm(end)] for start, end in segments],
                           "wire_length_mm": round((len(path_cells) - 1) * GRID_MM, 4)})
        decision["routes"] = routes
        if failure:
            decision.update({"status": "failed", **failure})
            failures.append(decision)
        else:
            decision["status"] = ("joined" if routes else
                                  "deduplicated" if removed_labels or item["floating"] else "already_single")
            requirements.append({"request_index": index, "net": item["net"],
                                 "pins": sorted({pin for island in item["islands"]
                                                 for pin in island["member_pins"]}),
                                 "kept_label": list(keep["position"])})
        decisions.append(decision)

    # 3. Junctions at every point that ends with three or more connections.
    existing_junctions = {point_key(item["position"]) for item in graph.get("junctions", [])
                          if item.get("position")}
    final_float = [(tuple(float(v) for v in start), tuple(float(v) for v in end)) for start, end in final_wires]
    check_points: set[Point] = set()
    for start, end in added:
        check_points |= {tuple(_mm(start)), tuple(_mm(end))}
    for uuid in removed_wires:
        check_points |= set(_wire_key(wires[uuid]))
    add_junctions = sorted(point for point in check_points
                           if point not in existing_junctions
                           and _degree(point, final_float, pin_points) >= 3)
    drop_junctions = sorted(point for point in check_points & existing_junctions
                            if _degree(point, final_float, pin_points) < 3)

    # Keep native groups consistent in the same batch: deleted labels/stubs leave their group and
    # each new wire/junction joins the group that owns the request's block members, so a semantic
    # presentation group does not go stale (semantic_block_group_incomplete) after the join.
    snapshot = file_sha256(path)
    new_wires = [(start, end, _object_uuid(snapshot, "wire", _mm(start), _mm(end)))
                 for start, end in added]
    new_junctions = [(point, _object_uuid(snapshot, "junction", list(point))) for point in add_junctions]
    owner_by_request = _request_groups(graph, resolved)
    group_additions: dict[str, list[str]] = {}
    for (start, end, wire_uuid), request_index in zip(new_wires, added_requests):
        owner = owner_by_request.get(request_index)
        if owner:
            group_additions.setdefault(owner, []).append(wire_uuid)
    for point, junction_uuid in new_junctions:
        owners = {owner_by_request.get(request_index)
                  for (start, end), request_index in zip(added, added_requests)
                  if point in {tuple(_mm(start)), tuple(_mm(end))}}
        owners.discard(None)
        if len(owners) == 1:
            group_additions.setdefault(owners.pop(), []).append(junction_uuid)
    gone = deleted_uuids | removed_wires
    group_operations: list[dict[str, Any]] = []
    for group in graph.get("groups", []):
        members = [str(value) for value in group.get("members", [])]
        additions = group_additions.get(str(group.get("uuid")), [])
        if (gone & set(members) or additions) and group.get("uuid"):
            group_operations.append({"op": "replace_group_members", "target": {"uuid": group["uuid"]},
                                     "arguments": {"expected_members": members,
                                                   "members": [value for value in members
                                                               if value not in gone] + additions}})

    operations: list[dict[str, Any]] = []
    seen_labels: set[tuple[str, Point]] = set()
    for label in deleted_labels:
        key = (str(label["text"]), point_key(label["position"]))
        if key in seen_labels:
            continue
        seen_labels.add(key)
        operations.append({"op": "delete_label", "target": {"locator": {
            "text": label["text"], "position": label["position"], "label_type": "label"}}})
    for uuid in sorted(removed_wires):
        operations.append({"op": "delete_wire", "target": {"locator": {
            "start": wires[uuid]["start"], "end": wires[uuid]["end"]}}})
    for point in drop_junctions:
        operations.append({"op": "delete_junction", "target": {"locator": {"position": list(point)}}})
    for start, end, wire_uuid in new_wires:
        operations.append({"op": "add_wire", "arguments": {"start": _mm(start), "end": _mm(end),
                                                           "uuid": wire_uuid}})
    for point, junction_uuid in new_junctions:
        operations.append({"op": "add_junction", "arguments": {"position": list(point),
                                                               "uuid": junction_uuid}})
    operations.extend(group_operations)
    return {
        "schema_version": SCHEMA_VERSION,
        "operations": [] if failures else operations,
        "decisions": decisions,
        "failures": [{"request_index": item["request_index"], "net": item["net"],
                      "code": item["code"], "message": item["message"]} for item in failures],
        "join_requirements": requirements,
        "expected_geometry": {"wires": [[_mm(start), _mm(end)] for start, end in added]},
        "policy": {
            "grid_mm": GRID_MM, "max_route_mm": max_route_mm,
            "label_policy": "exactly_one_local_label_per_joined_block_net",
            "stub_policy": "remove_wires_left_dangling_by_deleted_labels",
            "wire_crossings": "perpendicular_over_bare_wire_interior_only",
            "net_membership": "unchanged_or_rejected (structural partition and KiCad netlist)",
        },
    }


def _verify_candidate(path: Path, operations: list[dict[str, Any]],
                      requirements: list[dict[str, Any]], expected: dict[str, Any]) -> dict[str, Any]:
    """Apply on scratch copies; require identical membership, one label per joined island and
    every new wire read back where it was planned."""
    before = net_partition(read_graph(path), list_pin_locations(path))
    names: dict[str, Path] = {}
    try:
        for role in ("before", "after"):
            fd, name = tempfile.mkstemp(prefix=f".{path.stem}.label-join-{role}-", suffix=".kicad_sch",
                                        dir=path.parent)
            os.close(fd)
            names[role] = Path(name)
            shutil.copy2(path, names[role])
        if operations:
            apply_operations(names["after"], operations, dry_run=False)
        graph, pins = read_graph(names["after"]), list_pin_locations(names["after"])
        mismatches = geometry_readback(load(names["after"]), expected)
        try:
            netlist_equal = (cli_netlist(names["before"])["topology_fingerprint"]
                             == cli_netlist(names["after"])["topology_fingerprint"])
            netlist_error = None
        except Exception as exc:   # fail closed: no KiCad netlist, no write
            netlist_equal, netlist_error = False, f"{type(exc).__name__}: {exc}"
    finally:
        for candidate in names.values():
            candidate.unlink(missing_ok=True)
    after = net_partition(graph, pins)
    groups = schematic_wire_groups(graph, pins)
    by_key = {f"{pin['reference']}:{pin['number']}": pin for pin in pins}
    join_failures = []
    for requirement in requirements:
        roots = {groups.find(point_key(by_key[key]["position"])) for key in requirement["pins"] if key in by_key}
        labels = [label for label in graph["labels"] if label.get("position")
                  and label.get("label_type", "label") == "label"
                  and _net(label["text"]) == requirement["net"]
                  and groups.find(point_key(label["position"])) in roots]
        if len(roots) != 1 or len(labels) != 1:
            join_failures.append({"request_index": requirement["request_index"],
                                  "islands": len(roots), "labels": len(labels)})
    membership_equal = before["signature"] == after["signature"]
    return {"membership_unchanged": membership_equal, "kicad_netlist_unchanged": netlist_equal,
            "kicad_netlist_error": netlist_error, "join_failures": join_failures,
            "geometry_readback_mismatches": mismatches,
            "passed": membership_equal and netlist_equal and not join_failures and not mismatches}


def _authorize(path: Path, phase_token: str | None) -> None:
    """topology_write or presentation; presentation also needs its bound connectivity contract."""
    authorize_if_governed(new_context(), path, phase_token, _TOOL, {"topology_write", "presentation"})
    try:
        phase = inspect_workflow(path).get("phase")
    except WorkflowGateError:
        return                            # unmanaged schematic
    if phase == "presentation":
        _require_presentation_phase(path, phase_token, _TOOL)


@mcp.tool()
def join_block_local_labels(
    schematic_path: str,
    requests: list[dict[str, Any]] | None = None,
    phase_token: str | None = None,
    expected_snapshot_sha256: str | None = None,
    plan_id: str | None = None,
    max_route_mm: float = 76.2,
    dry_run: bool = True,
) -> WriteResult:
    """Replace a block's repeated same-net local labels with drawn wires; nets must not change.

    ``requests``: ``[{block_members: ["U4", "C11", "R1", "R2"], net: "1V8_DOVDD"}]``.  Joins the
    member-pin islands of ``net`` that are connected only through repeated local labels with
    collision-aware orthogonal wires on the 1.27 mm grid (junctions added), deletes redundant
    labels, their dangling stubs and pure duplicates, and keeps exactly one label so the net still
    reaches other blocks.  No caller coordinates.  A dry run returns ``plan_id``; apply with
    ``plan_id`` (no payload).  Fails closed if net membership or the KiCad netlist would change.
    The native group owning ``block_members`` gains the new wires/junctions in the same batch.
    """
    try:
        path = resolve_schematic_path(schematic_path)
        _authorize(path, phase_token)
        if plan_id:
            if requests:
                raise ValueError("supply either requests or plan_id, not both")
            plan = load_write_plan(path, plan_id, _PLAN_KIND, file_sha256(path))
            operations = plan["operations"]
            metadata = plan.get("metadata", {})
            expected = plan["base_snapshot_sha256"]
        else:
            if not dry_run and not expected_snapshot_sha256:
                raise ValueError("apply requires plan_id or expected_snapshot_sha256")
            compiled = compile_block_label_join_plan(path, requests or [], max_route_mm)
            metadata = {key: compiled[key] for key in
                        ("schema_version", "decisions", "failures", "join_requirements",
                         "expected_geometry", "policy")}
            if compiled["failures"]:
                return WriteResult(success=False, dry_run=dry_run,
                                   error_code="unroutable_request",
                                   message="; ".join(item["message"] for item in compiled["failures"]),
                                   checks={"block_local_label_join": metadata})
            operations = compiled["operations"]
            expected = expected_snapshot_sha256
            plan = persist_write_plan(path, _PLAN_KIND, operations, file_sha256(path), metadata=metadata)
        verification = _verify_candidate(path, operations, metadata["join_requirements"],
                                         metadata["expected_geometry"])
    except WritePlanError as exc:
        return write_plan_error(exc, dry_run)
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run,
                           error_code=error_code_of(exc), message=str(exc),
                           checks={"details": getattr(exc, "details", {})})
    report = {key: value for key, value in metadata.items() if key != "expected_geometry"}
    checks = {"block_local_label_join": {**report, "membership_verification": verification}}
    if not verification["passed"]:
        return WriteResult(success=False, dry_run=dry_run,
                           error_code="topology_changed", rolled_back=not dry_run, checks=checks,
                           message="candidate changes net membership or leaves a block net split")
    if not operations:
        return WriteResult(success=True, dry_run=dry_run, changed=False, checks=checks,
                           message="every requested block net already carries a single label")
    result = _verified_write(path, operations, dry_run, True, validation_level="fast",
                             expected_snapshot_sha256=expected)
    result.checks.update(checks)
    result.plan_id = plan["plan_id"]
    if result.success and not dry_run:
        consume_write_plan(path, plan["plan_id"], {
            "applied_by": "plan_id" if plan_id else "requests",
            "after_snapshot_sha256": result.after_snapshot_sha256})
    if dry_run and result.success:
        result.message = "preview only; apply with plan_id and dry_run=false"
    return result


__all__ = ["compile_block_label_join_plan", "join_block_local_labels"]
