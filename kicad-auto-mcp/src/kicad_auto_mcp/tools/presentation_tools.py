from __future__ import annotations

import math
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal, get_args

from ..sch.blocks import (
    align_operations, constrained_block_plan, distribute_operations, layout_operations,
    route_operations, scoped_block_operations, unused_pin_plan, validate_block_regions,
    wired_block_region_layout_plan,
)
from ..sch.shared_rail_split import shared_rail_split_operations
from ..sch.block_geometry import resolve_rigid_block_scope
from ..sch.schematic_placement import FRAME_MARGIN, FRAME_TITLE_BAND, MIN_FRAME_GAP
from ..core.cli import generate_netlist as cli_netlist
from ..sch.edits import PAPER_SIZES_MM, apply_operations
from ..app.sch_workflow import (
    WorkflowGateError, authorize as authorize_phase,
    record_topology_write_presentation_reflow,
)
from ..core.hash_utils import file_sha256
from ..app.sch_workflow import authorize_if_governed
from ..app.context import new_context
from ..core.read_artifacts import validate_large_response_options
from ..pcb.response_profiles import persist_json_artifact, slim_artifact_ref
from ..runtime.mcp_runtime import mcp
from ..core.errors import KicadAutoError
from ..runtime.projection import ApplyResponseProfile
from ..core.models import MaxFailureItems, RequiredPinRef
from ..core.outcome import ApplyOutcome
from ..sch.presentation import lint_schematic_presentation
from ..sch.review import static_schematic_checks
from ..sch.schematic import load, read_sheet_graph
from ..core.sexpr_lite import child as _first
from ..sch.semantic_presentation import (compile_semantic_presentation_contract,
                                         resolve_semantic_rigid_scope, rigid_scope_member_uuids,
                                         semantic_groups as _semantic_groups, semantic_manifest,
                                         stage4_block_partition,
                                         validate_semantic_presentation_coverage as validate_semantic_coverage)
from ..app.sch_workflow import persist_generation_artifact
from ..app.sch_edits import outcome_snapshot, write_schematic
from ..runtime.projection import write_response
from ..runtime.server_core import (bounded_failure_preview, error_response,
                                   existing_artifact_fields, resolve_schematic_path)
from ..app.sch_edits import (load_write_plan, persist_write_plan, plan_write_options, with_plan,
                                   record_dry_run_plan, replay_write_plan)
from ..sch.symbol_geometry import (placed_symbol_geometry, sheet_text_boxes, text_extent,
                                   union as geometry_union)
from ..sch.presentation_contracts import (
    PresentationOperation, ReflowBlock, dump_presentation_operations, transaction_graphic_uuid,
)
from ..sch.semantic_block_layout import semantic_block_layout_plan
from ..sch.object_aliases import (
    presentation_operations_need_alias_resolution, resolve_presentation_operations,
)


BlockStyle = Literal["title_only", "frame", "group_only"]
BlockAnchorKind = Literal["ic", "mcu", "soc", "module", "power_converter", "ldo",
                          "external_interface_connector", "discrete_transistor", "user_confirmed"]


_PRESENTATION_GRID = 1.27


def _frame_title(block: dict[str, Any]) -> str:
    presentation = block.get("presentation")
    if isinstance(presentation, dict):
        title = presentation.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()
    return str(block["block_id"]).replace("_", " ").replace(".", " / ").upper()


_TITLE_SIZE = 1.27
#: Frame edges are float sums of 1.27 mm steps, so a gap placed exactly at the minimum reads
#: 5.0799...; without the tolerance the move loop re-flags that pair with a zero step forever.
_GAP_TOLERANCE = 1e-6
#: Schematic grid that a suggested block move keeps to.
_BLOCK_MOVE_GRID = 1.27


def _frame_gap(first: tuple[float, float, float, float], second: tuple[float, float, float, float]
               ) -> float:
    return max(second[0] - first[2], first[0] - second[2], second[1] - first[3], first[1] - second[3])


def _frame_conflicts(frames: list[tuple[str, tuple[float, float, float, float]]]
                     ) -> list[dict[str, Any]]:
    return [{"block_ids": [first_id, second_id], "gap_mm": round(gap, 4)}
            for index, (first_id, first) in enumerate(frames)
            for second_id, second in frames[index + 1:]
            if (gap := _frame_gap(first, second)) < MIN_FRAME_GAP - _GAP_TOLERANCE]


def _frame_conflict_moves(frames: list[tuple[str, tuple[float, float, float, float]]]
                          ) -> dict[str, Any]:
    """Grid-aligned ``move_schematic_block`` deltas that clear every frame conflict.

    The smaller block of a conflicting pair steps away from the larger along the axis that needs
    the shorter step, and the frames are checked again after each step, so one compile tells the
    agent every move instead of one conflict per compile (rec10 needed three).  ``cleared`` says
    whether the moves clear them all within the step budget.  Advisory: the agent may place the
    blocks differently; the moves ignore the sheet bounds and parts outside the blocks.
    """
    boxes = dict(frames)
    moved: dict[str, list[float]] = {}
    for _ in range(4 * len(frames)):
        conflict = next((pair for pair in _frame_conflicts(list(boxes.items()))), None)
        if conflict is None:
            break
        first, second = conflict["block_ids"]
        area = {key: (boxes[key][2] - boxes[key][0]) * (boxes[key][3] - boxes[key][1])
                for key in (first, second)}
        mover, anchor = (first, second) if area[first] < area[second] else (second, first)
        a, b = boxes[anchor], boxes[mover]
        steps = [(b[2] - a[0] + MIN_FRAME_GAP, -1.0, 0.0), (a[2] - b[0] + MIN_FRAME_GAP, 1.0, 0.0),
                 (b[3] - a[1] + MIN_FRAME_GAP, 0.0, -1.0), (a[3] - b[1] + MIN_FRAME_GAP, 0.0, 1.0)]
        distance, sx, sy = min(steps)
        distance = math.ceil(distance / _BLOCK_MOVE_GRID - 1e-9) * _BLOCK_MOVE_GRID
        dx, dy = sx * distance, sy * distance
        boxes[mover] = (b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy)
        total = moved.setdefault(mover, [0.0, 0.0])
        total[0] += dx
        total[1] += dy
    return {"cleared": not _frame_conflicts(list(boxes.items())),
            "moves": [{"block_id": key, "delta": [round(dx, 4), round(dy, 4)]}
                      for key, (dx, dy) in sorted(moved.items())]}


def _presentation_geometry(path: Path) -> dict[str, Any]:
    """Real drawing extents keyed by UUID: symbol graphics/fields and sheet text/label boxes."""
    root = load(path)
    return {
        "symbols": {item["uuid"]: item for item in placed_symbol_geometry(root) if item["uuid"]},
        "texts": {item["uuid"]: item["box"] for item in sheet_text_boxes(root) if item["uuid"]},
    }


def _content_box(graph: dict[str, Any], owned: set[str], geometry: dict[str, Any],
                 exclude: set[str]) -> tuple[float, float, float, float] | None:
    boxes: list[tuple[float, float, float, float]] = []
    for uuid_value in owned - exclude:
        symbol = geometry["symbols"].get(uuid_value)
        if symbol is not None:
            boxes.append(symbol["extent"])
            boxes.extend(item["box"] for item in [*symbol["fields"], *symbol["pin_names"]])
    for kind in ("wires", "labels", "junctions", "no_connects", "texts"):
        for item in graph[kind]:
            uuid_value = str(item.get("uuid"))
            if uuid_value not in owned or uuid_value in exclude:
                continue
            if kind == "wires":
                start, end = item["start"], item["end"]
                boxes.append((min(start[0], end[0]), min(start[1], end[1]),
                              max(start[0], end[0]), max(start[1], end[1])))
                continue
            if uuid_value in geometry["texts"]:
                boxes.append(geometry["texts"][uuid_value])
            position = item.get("position")
            if isinstance(position, list) and len(position) >= 2:
                half = _PRESENTATION_GRID / 2 if kind in {"junctions", "no_connects"} else 0.0
                boxes.append((position[0] - half, position[1] - half,
                              position[0] + half, position[1] + half))
    return geometry_union(boxes)


def _frame_for_contract(
    graph: dict[str, Any], block: dict[str, Any], title: str, geometry: dict[str, Any],
    title_uuid: str | None,
) -> dict[str, Any]:
    """Fit a visible frame to the real extents of the *frozen* semantic scope.

    Symbol bodies and visible fields come from the library graphics, not the pin span, so a body
    taller than its pins (a card socket) stays inside.  The title sits in its own band above the
    content and the frame is at least as wide as the title.
    """
    content = _content_box(graph, set(block["members"]), geometry,
                           {title_uuid} if title_uuid else set())
    if content is None:
        raise ValueError(f"{block['block_id']}: semantic frame scope has no drawable objects")
    lower = lambda value: round(math.floor(float(value) / _PRESENTATION_GRID) * _PRESENTATION_GRID, 4)
    upper = lambda value: round(math.ceil(float(value) / _PRESENTATION_GRID) * _PRESENTATION_GRID, 4)
    start = [lower(content[0] - FRAME_MARGIN), lower(content[1] - FRAME_TITLE_BAND)]
    title_end = start[0] + 2 * _PRESENTATION_GRID + text_extent(title, _TITLE_SIZE, _TITLE_SIZE)[0]
    end = [upper(max(content[2] + FRAME_MARGIN, title_end)), upper(content[3] + FRAME_MARGIN)]
    return {"start": start, "end": end, "content": content,
            "title_position": [round(start[0] + _PRESENTATION_GRID, 4),
                               round(start[1] + 2 * _PRESENTATION_GRID, 4)]}


def _box_contains(outer: tuple[float, ...], inner: tuple[float, ...]) -> bool:
    return (outer[0] <= inner[0] and outer[1] <= inner[1]
            and inner[2] <= outer[2] and inner[3] <= outer[3])


def _box_overlaps(first: tuple[float, ...], second: tuple[float, ...]) -> bool:
    return (min(first[2], second[2]) > max(first[0], second[0])
            and min(first[3], second[3]) > max(first[1], second[1]))


def _frame_needs_refit(frame: dict[str, Any], fitted: dict[str, Any],
                       title_box: tuple[float, ...] | None) -> bool:
    """An existing frame is kept unless it clips its content or its title sits on the content."""
    box = (min(frame["start"][0], frame["end"][0]), min(frame["start"][1], frame["end"][1]),
           max(frame["start"][0], frame["end"][0]), max(frame["start"][1], frame["end"][1]))
    if not _box_contains(box, fitted["content"]):
        return True
    return title_box is not None and (_box_overlaps(title_box, fitted["content"])
                                      or not _box_contains(box, title_box))


_PAPER_MARGIN_MM = 12.0


def _paper_operation_for_extent(
    path: Path, graph: dict[str, Any], operations: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Grow the page when the drawing or a planned frame reaches past it.

    Stage 4 lays out on the sheet it chooses, but the page size of the file is what KiCad prints
    and frames: a drawing laid out on A2 bounds inside an A4 page leaves most frames off-page.
    """
    points: list[tuple[float, float]] = []
    for symbol in graph.get("symbols", []):
        if isinstance(symbol.get("position"), list):
            points.append((float(symbol["position"][0]), float(symbol["position"][1])))
    for wire in graph.get("wires", []):
        points.extend(((float(wire["start"][0]), float(wire["start"][1])),
                       (float(wire["end"][0]), float(wire["end"][1]))))
    for kind in ("labels", "texts"):
        for item in graph.get(kind, []):
            if isinstance(item.get("position"), list):
                points.append((float(item["position"][0]), float(item["position"][1])))
    for rectangle in [*graph.get("rectangles", []),
                      *[op["arguments"] for op in operations if op.get("op") == "add_rectangle"
                        or (op.get("op") == "set_graphic_geometry" and "start" in op["arguments"])]]:
        points.extend(((float(rectangle["start"][0]), float(rectangle["start"][1])),
                       (float(rectangle["end"][0]), float(rectangle["end"][1]))))
    if not points:
        return None
    extent = (max(x for x, _ in points) + _PAPER_MARGIN_MM, max(y for _, y in points) + _PAPER_MARGIN_MM)
    paper = _first(load(path), "paper")
    current = str(paper[1]) if paper is not None and len(paper) > 1 else "A4"
    sizes = list(PAPER_SIZES_MM.items())
    fits = [name for name, (width, height) in sizes if extent[0] <= width and extent[1] <= height]
    if not fits:
        raise ValueError(f"drawing extent {extent} exceeds the largest supported page (A0)")
    needed = fits[0]
    order = [name for name, _ in sizes]
    if current in order and order.index(current) >= order.index(needed):
        return None
    return {"op": "set_paper", "arguments": {"size": needed}}


_PRESENTATION_PLAN_KIND = "apply_presentation_transaction"
_PRESENTATION_WRITE_OPTIONS = {"preserve_topology": True, "validation_level": "milestone",
                               "accept_new_findings": False}


def _compile_semantic_presentation_transaction(
    path: Path, semantic_handoff_path: Path,
) -> dict[str, Any]:
    manifest, _, _ = semantic_manifest(semantic_handoff_path)
    contract = compile_semantic_presentation_contract(manifest)
    if not contract["valid"]:
        raise ValueError("semantic presentation contract invalid: " + "; ".join(
            contract["errors"]
        ))
    groups_by_name: dict[str, list[dict[str, Any]]] = {}
    for group in _semantic_groups(path):
        groups_by_name.setdefault(group["name"], []).append(group)
    graph = read_sheet_graph(path)
    presentation_graphics = {
        str(item["uuid"]) for item in [*graph["texts"], *graph["rectangles"]]
        if item.get("uuid")
    }
    expected_snapshot = file_sha256(path)
    extents = _presentation_geometry(path)
    frame_refits: list[str] = []
    final_frames: list[tuple[str, tuple[float, float, float, float]]] = []
    operations: list[dict[str, Any]] = []
    coverage_preview: list[dict[str, Any]] = []
    top_level_groups: list[dict[str, Any]] = []
    closure_owner: dict[str, str] = {}
    for group_contract in contract["top_level_groups"]:
        block_id = group_contract["block_id"]
        matches = groups_by_name.get(block_id, [])
        if len(matches) > 1:
            raise ValueError(f"multiple native KiCad groups named {block_id}")
        runtime_scope = resolve_semantic_rigid_scope(path, group_contract, graph)
        expected = rigid_scope_member_uuids(runtime_scope)
        collisions = sorted(
            uuid_value for uuid_value in expected
            if uuid_value in closure_owner and closure_owner[uuid_value] != block_id
        )
        if collisions:
            raise ValueError(
                f"{block_id}: resolved rigid scope overlaps {closure_owner[collisions[0]]}: {collisions}"
            )
        closure_owner.update({uuid_value: block_id for uuid_value in expected})
        existing = matches[0]["members"] if matches else set()
        retained_graphics = existing.intersection(presentation_graphics)
        title = _frame_title(group_contract)
        existing_titles = [item for item in graph["texts"] if str(item.get("uuid")) in existing]
        matching_titles = [item for item in graph["texts"] if item.get("text") == title]
        title_item = existing_titles[0] if len(existing_titles) == 1 else (
            matching_titles[0] if len(matching_titles) == 1 else None
        )
        title_uuid_existing = str(title_item["uuid"]) if title_item is not None else None
        resolved_contract = {**group_contract, "members": sorted(expected)}
        geometry = _frame_for_contract(graph, resolved_contract, title, extents, title_uuid_existing)
        frame_items = [item for item in graph["rectangles"] if str(item.get("uuid")) in existing]
        title_box = extents["texts"].get(title_uuid_existing) if title_uuid_existing else None
        graphic_operations: list[dict[str, Any]] = []
        # Graphics created here are cited by their transaction-local handle, not their UUID:
        # the compact MCP projection drops UUIDs absent from the current snapshot, which would
        # silently leave the new frame/title outside the native group.
        new_graphic_handles: dict[str, str] = {}
        place_title = True
        if frame_items:
            frame_uuid = str(frame_items[0]["uuid"])
            place_title = _frame_needs_refit(frame_items[0], geometry, title_box)
            if place_title:
                graphic_operations.append({"op": "set_graphic_geometry", "target": {"uuid": frame_uuid},
                                           "arguments": {"start": geometry["start"],
                                                         "end": geometry["end"]}})
                frame_refits.append(block_id)
        else:
            frame_handle = f"frame:{block_id}"
            frame_uuid = transaction_graphic_uuid(expected_snapshot, frame_handle)
            new_graphic_handles[frame_uuid] = frame_handle
            graphic_operations.append({"op": "add_rectangle", "arguments": {
                "start": geometry["start"], "end": geometry["end"], "uuid": frame_uuid,
                "alias": frame_handle,
            }})
        if title_item is not None:
            title_uuid = str(title_item["uuid"])
            if place_title and list(title_item.get("position") or []) != geometry["title_position"]:
                graphic_operations.append({"op": "set_graphic_geometry", "target": {"uuid": title_uuid},
                                           "arguments": {"position": geometry["title_position"]}})
        else:
            title_handle = f"title:{block_id}"
            title_uuid = transaction_graphic_uuid(expected_snapshot, title_handle)
            new_graphic_handles[title_uuid] = title_handle
            graphic_operations.append({"op": "add_text", "arguments": {
                "text": title,
                "position": geometry["title_position"],
                "size": _TITLE_SIZE,
                "uuid": title_uuid,
                "alias": title_handle,
            }})
        final_members = sorted(expected.union(retained_graphics, {frame_uuid, title_uuid}))
        transaction_members = [new_graphic_handles.get(item, item) for item in final_members]
        missing = sorted(expected - existing)
        unowned = sorted((existing - expected) - presentation_graphics)
        operation = (
            {
                "op": "replace_group_members",
                "target": {"uuid": matches[0]["uuid"]},
                "arguments": {
                    "expected_members": sorted(existing),
                    "members": transaction_members,
                },
            }
            if matches else
            {"op": "add_group", "arguments": {"name": block_id, "members": transaction_members}}
        )
        final_frame = (geometry if not frame_items or place_title else frame_items[0])
        final_frames.append((block_id, (
            min(final_frame["start"][0], final_frame["end"][0]), min(final_frame["start"][1], final_frame["end"][1]),
            max(final_frame["start"][0], final_frame["end"][0]), max(final_frame["start"][1], final_frame["end"][1]))))
        operations.extend(graphic_operations)
        if not matches or existing != set(final_members):
            operations.append(operation)
        top_level_groups.append({
            "block_id": block_id,
            "anchor_object_ref": group_contract["anchor_object_ref"],
            "title": title,
            "frame_policy": "required_frame",
            "members": final_members,
            "runtime_scope_counts": runtime_scope["counts"],
        })
        coverage_preview.append({
            "block_id": block_id,
            "status": "covered" if matches and not missing and not unowned else "planned",
            "missing_members": missing,
            "unowned_members": unowned,
            "members": final_members,
        })
    frame_conflicts = _frame_conflicts(final_frames)
    paper_operation = _paper_operation_for_extent(path, graph, operations)
    if paper_operation is not None:
        operations.insert(0, paper_operation)
    return {
        "schema_version": "compiled_semantic_presentation_transaction.v1",
        "schematic_path": str(path.resolve()),
        "semantic_handoff_sha256": "sha256:" + hashlib.sha256(
            semantic_handoff_path.read_bytes()
        ).hexdigest(),
        "expected_snapshot_ref": expected_snapshot,
        # The apply call references the compiled operations by plan_id instead of resending them;
        # an empty transaction has nothing to apply and no plan.
        "plan_id": persist_write_plan(
            path, _PRESENTATION_PLAN_KIND, operations, expected_snapshot,
            metadata={"write_options": _PRESENTATION_WRITE_OPTIONS},
        )["plan_id"] if operations else None,
        "top_level_groups": top_level_groups,
        "subfunctions": contract["subfunctions"],
        "transaction": {"operations": operations},
        "coverage_preview": coverage_preview,
        "frame_refits": frame_refits,
        # Advisory: fitted frames closer than the block gap need a whole-block reflow first.
        "frame_conflicts": frame_conflicts,
        "frame_conflict_moves": (_frame_conflict_moves(final_frames) if frame_conflicts
                                 else {"cleared": True, "moves": []}),
    }

def _require_presentation_phase(path: Path, phase_token: str | None, operation: str) -> dict[str, Any]:
    state = authorize_phase(new_context(), path, phase_token or "", operation, {"presentation"})
    phases = {item.get("phase"): item for item in state.get("receipts", [])}
    if "semantic_analysis" not in phases:
        raise WorkflowGateError("presentation requires a completed semantic_analysis receipt")
    connectivity = phases.get("connectivity_contract", {})
    artifacts = connectivity.get("output_snapshot", {}).get("artifacts", [])
    matches = [item for item in artifacts if item.get("kind") == "connectivity_contract_receipt"]
    if len(matches) != 1:
        raise WorkflowGateError("presentation requires exactly one connectivity contract receipt")
    artifact_path = Path(matches[0]["path"])
    if (not artifact_path.is_file() or
            file_sha256(artifact_path) != matches[0].get("sha256")):
        raise WorkflowGateError("connectivity contract receipt is missing or stale")
    receipt = json.loads(artifact_path.read_text(encoding="utf-8"))
    current_topology = cli_netlist(path).get("topology_fingerprint")
    if (receipt.get("status") != "passed"
            or receipt.get("topology_fingerprint") != current_topology):
        raise WorkflowGateError("current topology is not bound to the passed connectivity contract")
    return state


def _require_reflow_phase(path: Path, phase_token: str | None) -> dict[str, Any]:
    """Allow one pre-topology-write sheet reflow without admitting presentation writes."""
    state = authorize_phase(new_context(),
        path, phase_token or "", "reflow_schematic_blocks", {"topology_write", "presentation"},
    )
    if state["phase"] == "presentation":
        return _require_presentation_phase(path, phase_token, "reflow_schematic_blocks")
    if state.get("topology_write_presentation_reflow"):
        raise WorkflowGateError(
            "topology_write permits only one presentation reflow; continue topology authoring"
        )
    return state


def _workflow_semantic_handoff(state: dict[str, Any]) -> Path:
    receipts = [item for item in state.get("receipts", []) if item.get("phase") == "semantic_analysis"]
    if len(receipts) != 1:
        raise WorkflowGateError("semantic presentation coverage requires one semantic_analysis receipt")
    artifacts = receipts[0].get("output_snapshot", {}).get("artifacts", [])
    matches = [item for item in artifacts if item.get("kind") == "semantic_analysis_handoff"]
    if len(matches) != 1:
        raise WorkflowGateError("semantic presentation coverage requires one semantic_analysis_handoff artifact")
    handoff = Path(str(matches[0].get("path", ""))).expanduser().resolve()
    expected = str(matches[0].get("sha256", ""))
    actual = file_sha256(handoff) if handoff.is_file() else ""
    if not handoff.is_file() or actual != expected:
        raise WorkflowGateError("semantic_analysis_handoff artifact is missing or stale")
    return handoff


@mcp.tool()
def validate_semantic_presentation_coverage(
    schematic_path: str, phase_token: str,
    response_profile: Literal["compact", "summary", "full"] = "compact",
    artifact_backed: bool = True, max_failure_items: MaxFailureItems = 5,
) -> dict[str, Any]:
    """Emit an artifact-backed presentation receipt with UUID-free compact diffs."""
    try:
        validate_large_response_options(response_profile, artifact_backed, max_failure_items)
        path = resolve_schematic_path(schematic_path)
        state = _require_presentation_phase(path, phase_token, "semantic_presentation_coverage")
        # Coverage and lint are projections of the same parser snapshot.  Keep the two checks
        # independent in the receipt, but do not make the presentation phase reread the file.
        graph = read_sheet_graph(path)
        handoff = _workflow_semantic_handoff(state)
        coverage = validate_semantic_coverage(path, handoff, graph=graph)
        presentation_lint = lint_schematic_presentation(path, graph=graph)
        coverage["presentation_lint"] = presentation_lint
        lint_blocking = [
            item for item in presentation_lint.get("findings", []) if item.get("blocking")
        ]
        coverage["presentation_ok"] = bool(coverage.get("presentation_ok")) and not lint_blocking
        coverage["success"] = bool(coverage.get("success")) and bool(presentation_lint.get("success"))
        topology_fingerprint = cli_netlist(path).get("topology_fingerprint")
        coverage["topology_fingerprint"] = topology_fingerprint
        receipt = persist_generation_artifact(path, "presentation_receipt", coverage)
        failures = list(coverage.get("findings", []))
        preview, truncated = bounded_failure_preview(failures, max_failure_items)
        result = {
            "success": bool(coverage.get("success")),
            "gate_passed": bool(coverage.get("presentation_ok")),
            "response_profile": response_profile,
            "counts": coverage.get("counts", {}),
            "receipt": receipt,
            "snapshot_ref": coverage.get("schematic_sha256"),
            "topology_fingerprint": topology_fingerprint,
            **existing_artifact_fields(receipt, artifact_backed),
        }
        if not result["gate_passed"]:
            result["failures"] = preview
            result["failures_truncated"] = truncated
        if response_profile == "summary":
            result["block_coverage"] = [
                {
                    "block_id": item.get("block_id"),
                    "status": item.get("status"),
                    "mode": item.get("mode"),
                    "missing_count": len(item.get("coverage_mismatch", {}).get("missing", [])),
                    "unowned_count": len(item.get("coverage_mismatch", {}).get("unowned", [])),
                }
                for item in coverage.get("block_coverage", [])
            ]
        elif response_profile == "full":
            result.update(coverage)
        return result
    except Exception as exc:
        return error_response(exc)


def _block_presentation_preflight(path: Path, operations: list[dict[str, Any]],
                                  style: str) -> dict[str, Any]:
    """Return only blocking static findings introduced by the proposed presentation objects."""
    before = static_schematic_checks(path)
    fd, candidate_name = tempfile.mkstemp(prefix=f".{path.stem}.block-preflight-",
                                          suffix=".kicad_sch", dir=path.parent)
    os.close(fd)
    candidate = Path(candidate_name)
    try:
        shutil.copy2(path, candidate)
        apply_operations(candidate, operations, dry_run=False)
        after = static_schematic_checks(candidate)
    finally:
        candidate.unlink(missing_ok=True)

    def signature(item: dict[str, Any]) -> str:
        refs = [{key: ref.get(key) for key in ("kind", "uuid", "locator")}
                if isinstance(ref, dict) else ref for ref in item.get("object_refs", [])]
        return hashlib.sha256(json.dumps({
            "code": item.get("code"), "object_refs": refs,
            "text": item.get("text"), "reference": item.get("reference"),
            "position": item.get("position"), "positions": item.get("positions"),
        }, ensure_ascii=True, sort_keys=True, default=str).encode()).hexdigest()

    baseline = {signature(item) for item in before.get("findings", []) if item.get("blocking")}
    introduced = [item for item in after.get("findings", [])
                  if item.get("blocking") and signature(item) not in baseline]
    return {"schema_version": "schematic_presentation_preflight.v1", "style": style,
            "passed": not introduced, "introduced_blockers": introduced,
            "introduced_blocker_count": len(introduced),
            "baseline_blocker_count": len(baseline)}


def _coerce_layout_receipt(value: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("schematic_layout_receipt.v1 is required")
    receipt = value.get("layout_receipt", value)
    if not isinstance(receipt, dict) or receipt.get("schema_version") != "schematic_layout_receipt.v1":
        raise ValueError("layout_receipt must use schematic_layout_receipt.v1")
    return receipt


def _make_layout_receipt(path: Path, blocks: list[dict[str, Any]], result: ApplyOutcome) -> dict[str, Any]:
    static = static_schematic_checks(path)
    presentation = lint_schematic_presentation(path)
    blocking_static = [item for item in static.get("findings", []) if item.get("blocking")]
    blocking_presentation = [item for item in presentation.get("findings", [])
                             if item.get("blocking")]
    current_hash = file_sha256(path)
    return {
        "schema_version": "schematic_layout_receipt.v1",
        "schematic_path": str(path.resolve()),
        "schematic_sha256": current_hash,
        "member_layout_stable": (result.rejection is None) and outcome_snapshot(result) == current_hash,
        "fields_stable": (result.rejection is None) and outcome_snapshot(result) == current_hash,
        "local_wiring_complete": not blocking_static,
        "presentation_lint_passed": not blocking_presentation,
        "block_members": [{"block_id": str(block.get("block_id", "")),
                           "members": list(block.get("members", []))} for block in blocks],
        "static_blocker_count": len(blocking_static),
        "presentation_blocker_count": len(blocking_presentation),
    }


@mcp.tool()
def resolve_schematic_block_scope(schematic_path: str, block_id: str, members: list[str],
                                  padding: float = 2.54) -> dict[str, Any]:
    """Read the complete UUID-bound rigid closure and explicit interface boundary of one block.

    This is deliberately read-only.  Use the returned frozen selectors with the scoped
    presentation tools; do not reconstruct group membership from symbols or label names.
    """
    try:
        path = resolve_schematic_path(schematic_path)
        scope = resolve_rigid_block_scope(path, members, block_id=block_id,
                                          padding=padding)
        return {"success": True, "scope": scope,
                "move_safe": not bool(scope["conflicts"]),
                "requires_boundary_materialization": bool(scope["conflicts"])}
    except Exception as exc:
        return error_response(exc)


def _plan_requested(plan_id: str | None, **payload: Any) -> bool:
    """Whether this call applies a stored plan; a plan and a fresh payload are exclusive."""
    supplied = sorted(name for name, value in payload.items() if value is not None)
    if plan_id and supplied:
        raise ValueError(f"supply either {', '.join(supplied)} or plan_id, not both")
    if not plan_id and len(supplied) < len(payload):
        missing = sorted(set(payload) - set(supplied))
        raise ValueError(f"{', '.join(missing)} required, or supply plan_id")
    return bool(plan_id)


@mcp.tool()
def create_schematic_block(schematic_path: str, block_id: str | None = None,
                           title: str | None = None, members: list[str] | None = None,
                           padding: float = 10.16, minimum_gap: float = 5.08,
                           layout_receipt: dict[str, Any] | None = None,
                           phase_token: str | None = None,
                           dry_run: bool = True,
                           style: BlockStyle = "frame", anchor_reference: str | None = None,
                           anchor_kind: BlockAnchorKind | None = None, parent_block_id: str | None = None,
                           block_level: Literal["top_level", "subfunction"] = "top_level",
                           plan_id: str | None = None) -> dict[str, Any]:
    """Group a top-level anchor scope; subfunctions belong to their parent group, never a peer frame.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``.
    """
    path = resolve_schematic_path(schematic_path)
    _require_presentation_phase(path, phase_token, "create_schematic_block")
    if _plan_requested(plan_id, block_id=block_id, title=title, members=members):
        result, plan = replay_write_plan(path, plan_id, "create_schematic_block", dry_run,
                                         write_schematic)
        if plan is not None:
            result.detail["checks"].update(plan["metadata"]["block_checks"])
        return write_response(result, resolve_schematic_path(schematic_path), "create_schematic_block")
    if block_level not in {"top_level", "subfunction"}:
        raise ValueError("block_level must be top_level or subfunction")
    if block_level == "top_level" and (not anchor_reference or not anchor_kind):
        raise ValueError("top-level block requires anchor_reference and anchor_kind")
    if anchor_reference is not None and anchor_reference not in members:
        raise ValueError("anchor_reference must be a member")
    if anchor_kind is not None and anchor_kind not in get_args(BlockAnchorKind):
        raise ValueError("unsupported anchor_kind")
    if block_level == "subfunction":
        if not parent_block_id:
            raise ValueError("subfunction requires parent_block_id")
        raise ValueError("subfunction must be materialized through its parent top-level anchor group")
    if parent_block_id is not None:
        raise ValueError("top_level block must not have parent_block_id")
    receipt = _coerce_layout_receipt(layout_receipt)
    required = {"member_layout_stable", "fields_stable", "local_wiring_complete",
                "presentation_lint_passed"}
    if any(receipt.get(key) is not True for key in required):
        raise ValueError("fresh layout_receipt with all presentation prerequisites is required")
    current_hash = file_sha256(path)
    if receipt.get("schematic_sha256") != current_hash:
        raise ValueError("layout_receipt is stale for the current schematic snapshot")
    compiled = scoped_block_operations(path, block_id, title, members, padding,
                                       minimum_gap, style)
    preflight = _block_presentation_preflight(path, compiled["operations"], style)
    if not preflight["passed"]:
        raise ValueError(f"preflight_presentation rejected proposed {style}: "
                         f"{preflight['introduced_blockers']}")
    checks = {"preflight_presentation": preflight, "rigid_block_scope": compiled["scope"],
              "block_style": style}
    result = write_schematic(path, compiled["operations"], dry_run=dry_run, preserve_topology=True)
    result.detail["checks"].update(checks)
    return write_response(record_dry_run_plan(result, path, "create_schematic_block", compiled["operations"],
                               preserve_topology=True, metadata={"block_checks": checks}), resolve_schematic_path(schematic_path), "create_schematic_block")


@mcp.tool()
def create_schematic_block_from_scope(
    schematic_path: str, block_id: str | None = None, title: str | None = None,
    members: list[str] | None = None,
    padding: float = 10.16, minimum_gap: float = 5.08,
    layout_receipt: dict[str, Any] | None = None,
    phase_token: str | None = None, dry_run: bool = True, style: BlockStyle = "frame",
    anchor_reference: str | None = None, anchor_kind: BlockAnchorKind | None = None,
    parent_block_id: str | None = None, block_level: Literal["top_level", "subfunction"] = "top_level",
    plan_id: str | None = None,
) -> dict[str, Any]:
    """Create a rigid block group containing symbols, wires, labels, junctions, NCs and text."""
    return create_schematic_block(
        schematic_path, block_id, title, members, padding, minimum_gap,
        layout_receipt, phase_token, dry_run, style, anchor_reference, anchor_kind,
        parent_block_id, block_level, plan_id,
    )


@mcp.tool()
def preflight_presentation(
    schematic_path: str, block_id: str, title: str, members: list[str],
    padding: float = 10.16, minimum_gap: float = 5.08, style: BlockStyle = "frame",
    phase_token: str | None = None,
) -> dict[str, Any]:
    """Check a proposed block style for newly introduced static blockers without writing."""
    try:
        path = resolve_schematic_path(schematic_path)
        _require_presentation_phase(path, phase_token, "preflight_presentation")
        compiled = scoped_block_operations(path, block_id, title, members, padding,
                                           minimum_gap, style)
        return {"success": True, **_block_presentation_preflight(
            path, compiled["operations"], style,
        ), "rigid_block_scope": compiled["scope"]}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def validate_schematic_block_layout(schematic_path: str, blocks: list[dict[str, Any]],
                                    phase_token: str | None = None) -> dict[str, Any]:
    """Check AI-defined top-level blocks against the current layout; moves and writes nothing.

    Every member must exist and belong to one block. Returns block frames and the
    ``schematic_layout_receipt.v1`` that create_schematic_block requires.
    """
    path = resolve_schematic_path(schematic_path)
    _require_presentation_phase(path, phase_token, "validate_schematic_block_layout")
    placements = validate_block_regions(path, blocks)
    result = write_schematic(path, [], dry_run=True, preserve_topology=True)
    result.detail["checks"]["block_regions"] = {"placements": placements}
    if (result.rejection is None):
        result.detail["layout_receipt"] = _make_layout_receipt(path, blocks, result)
    return write_response(result, resolve_schematic_path(schematic_path), "validate_schematic_block_layout")


@mcp.tool()
def move_schematic_block(schematic_path: str, block_id: str | None = None,
                         members: list[str] | None = None, delta: list[float] | None = None,
                         phase_token: str | None = None,
                         plan_id: str | None = None,
                         dry_run: bool = True) -> dict[str, Any]:
    """Rigidly move a wired block on the 1.27 mm grid; reject direct outside-pin wires.

    A rail wire shared with other blocks under one power symbol is split first: each member pin
    on it keeps a stub with its own copy of the power symbol, so the netlist is unchanged (checked
    against the KiCad netlist).  A successful dry run returns ``plan_id``; apply with ``plan_id``
    and ``dry_run=false``.
    """
    path = resolve_schematic_path(schematic_path)
    _require_presentation_phase(path, phase_token, "move_schematic_block")
    if not plan_id and block_id and members is None:
        # A Stage 4 block moves with every symbol its placement_intent put in it.
        members = stage4_block_partition(path)["blocks"].get(block_id)
        if not members:
            raise ValueError(f"no placed symbol belongs to Stage 4 block {block_id}; pass members")
    if _plan_requested(plan_id, block_id=block_id, members=members, delta=delta):
        result, plan = replay_write_plan(path, plan_id, "move_schematic_block", dry_run,
                                         write_schematic)
        if plan is not None:
            result.detail["checks"]["rigid_block_scope"] = plan["metadata"]["rigid_block_scope"]
        return write_response(result, resolve_schematic_path(schematic_path), "move_schematic_block")
    scope = resolve_rigid_block_scope(path, members, block_id=block_id)
    if scope["conflicts"]:
        raise ValueError("rigid block has direct connections to outside pins; materialize boundary labels before moving")
    split = shared_rail_split_operations(path, [scope])
    selectors = dict(scope["selectors"])
    extra = split["added"].get(block_id)
    if extra:
        selectors["symbols"] = [*selectors["symbols"], *extra["symbols"]]
        selectors["wires"] = [*selectors["wires"], *extra["wires"]]
    operations = [*split["operations"], {"op": "translate_schematic_objects", "arguments": {
        "selectors": selectors, "delta": delta, "block_id": block_id,
    }}]
    rigid_scope = {**{key: scope[key] for key in
                      ("block_id", "members", "movable_references", "envelope", "counts")},
                   "shared_rail_splits": split["splits"]}
    # The fast structural fingerprint counts power-symbol pins, so a split rail reads as a new
    # net there; only the KiCad netlist judges it.  As in reflow, milestone findings are keyed by
    # position, so every finding on a translated object would read as new: they are reported, and
    # the netlist topology alone gates the move.
    options = ({"validation_level": "milestone", "accept_new_findings": True} if split["splits"]
               else {"validation_level": "fast", "accept_new_findings": False})
    result = write_schematic(path, operations, dry_run=dry_run, preserve_topology=True, **options)
    result.detail["checks"]["rigid_block_scope"] = rigid_scope
    return write_response(record_dry_run_plan(result, path, "move_schematic_block", operations,
                               preserve_topology=True, **options,
                               metadata={"rigid_block_scope": rigid_scope}), resolve_schematic_path(schematic_path), "move_schematic_block")


_REFLOW_PLAN_KIND = "reflow_schematic_blocks"


@mcp.tool()
def reflow_schematic_blocks(schematic_path: str, blocks: list[ReflowBlock] | None = None,
                            origin: list[float] | None = None,
                            horizontal_gap: float = 12.7,
                            vertical_gap: float = 12.7,
                            sheet_bounds: list[float] | None = None,
                            phase_token: str | None = None,
                            plan_id: str | None = None,
                            dry_run: bool = True,
                            response_profile: Literal["compact", "summary", "full"] = "compact",
                            ) -> dict[str, Any]:
    """Rigidly reflow explicit blocks; topology_write permits one audited pre-authoring pass.

    Rows come from each block's ``row``/``order``.  With no ``row`` on any block, blocks wrap into
    rows that fit ``sheet_bounds`` ``[left, top, right, bottom]`` (else the page width).  A
    successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false`` instead
    of resending ``blocks``.  ``compact`` returns the milestone delta counts and new findings;
    ``full`` adds the plan, changed refs and per-block placements.
    """
    if response_profile not in {"compact", "summary", "full"}:
        raise ValueError("response_profile must be compact, summary or full")
    path = resolve_schematic_path(schematic_path)
    state = _require_reflow_phase(path, phase_token)
    if plan_id:
        if blocks:
            raise ValueError("supply either blocks or plan_id, not both")
        plan = load_write_plan(path, plan_id, _REFLOW_PLAN_KIND, file_sha256(path))
        operations, reflow = plan["operations"], plan["metadata"]["wired_block_reflow"]
    else:
        if not blocks:
            raise ValueError("blocks must contain at least one block, or supply plan_id")
        blocks = [item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item
                  for item in blocks]
        compiled = wired_block_region_layout_plan(path, blocks, origin,
                                                  horizontal_gap, vertical_gap, sheet_bounds)
        operations = compiled["operations"]
        reflow = {key: compiled[key] for key in
                  ("placements", "obstacle_count", "sheet_bounds", "row_mode", "shared_rail_splits")}
    if plan_id:
        result = with_plan(
            write_schematic(path, operations, dry_run=dry_run, **plan_write_options(plan)), plan,
        )
    else:
        result = record_dry_run_plan(
            write_schematic(path, operations, dry_run=dry_run, preserve_topology=True, validation_level="milestone", accept_new_findings=True),
            path, _REFLOW_PLAN_KIND, operations, preserve_topology=True,
            validation_level="milestone", accept_new_findings=True,
            metadata={"wired_block_reflow": reflow},
        )
    result.detail["checks"]["wired_block_reflow"] = reflow
    if result.status == "committed" and state["phase"] == "topology_write":
        record_topology_write_presentation_reflow(path, phase_token or "", {
            "before_snapshot_ref": result.subject.state["schematic"],
            "after_snapshot_ref": outcome_snapshot(result),
            "before_topology_fingerprint": result.detail["topology"]["before"],
            "after_topology_fingerprint": result.detail["topology"]["after"],
            "block_ids": [item["block_id"] for item in reflow["placements"]],
            "operation_count": len(operations),
        })
    return write_response(result, path, "wired-block-reflow", response_profile)


def _presentation_operations(path: Path, operations: list[Any]) -> list[dict[str, Any]]:
    """Resolve conversational aliases and admit only field/group/graphic operations."""
    operations = dump_presentation_operations(operations)
    # The public conversation form may use R1/C1/U1 and block.usb aliases.  Resolve those
    # aliases only after the current snapshot and workflow gate have been checked; the native
    # writer continues to receive exact UUIDs.
    if presentation_operations_need_alias_resolution(operations):
        operations = resolve_presentation_operations(operations, path)
    allowed = {"set_field_position", "set_field_visibility", "autoplace_fields", "add_text",
               "add_rectangle", "set_graphic_geometry", "set_paper",
               "add_group", "replace_group_members", "remove_group"}
    rejected = sorted({str(item.get("op")) for item in operations
                       if item.get("op") not in allowed})
    if rejected:
        raise ValueError(f"presentation transaction contains unsupported operations: {rejected}")
    return operations


@mcp.tool()
def apply_presentation_transaction(
    schematic_path: str, operations: list[PresentationOperation] | None = None,
    expected_snapshot_ref: str | None = None, phase_token: str | None = None,
    plan_id: str | None = None, dry_run: bool = True,
    response_profile: Literal["compact", "summary", "full"] = "compact",
) -> dict[str, Any]:
    """Atomically apply a field/group/graphic transaction under milestone validation.

    Pass the ``plan_id`` that ``compile_semantic_presentation_transaction`` or a successful dry
    run returned (no ``operations``) to preview or apply exactly those operations against the
    snapshot they were planned on.  Supplying ``operations`` directly needs
    ``expected_snapshot_ref``; its successful dry run returns a ``plan_id`` for the apply.
    ``compact`` returns the milestone delta counts and new findings; ``full`` adds the plan and
    changed refs.
    """
    if response_profile not in {"compact", "summary", "full"}:
        raise ValueError("response_profile must be compact, summary or full")
    path = resolve_schematic_path(schematic_path)
    _require_presentation_phase(path, phase_token, "apply_presentation_transaction")
    if plan_id:
        if operations:
            raise ValueError("supply either operations or plan_id, not both")
        plan = load_write_plan(path, plan_id, _PRESENTATION_PLAN_KIND, file_sha256(path))
    else:
        if not operations:
            raise ValueError("operations must contain at least one edit, or supply plan_id")
        if not expected_snapshot_ref:
            raise ValueError("operations require expected_snapshot_ref")
        operations = _presentation_operations(path, operations)
    if plan_id:
        result = with_plan(
            write_schematic(path, plan["operations"], dry_run=dry_run, **plan_write_options(plan)),
            plan,
        )
    else:
        result = record_dry_run_plan(
            write_schematic(path, operations, dry_run=dry_run, preserve_topology=True, validation_level="milestone", expected_snapshot_ref=expected_snapshot_ref),
            path, _PRESENTATION_PLAN_KIND, operations, **_PRESENTATION_WRITE_OPTIONS,
        )
    return write_response(result, path, "presentation-transaction", response_profile)


@mcp.tool()
def compile_semantic_presentation_transaction(
    schematic_path: str, phase_token: str, response_profile: ApplyResponseProfile = "compact",
) -> dict[str, Any]:
    """Compile semantic groups and return operation and coverage counts. Apply by plan_id.
    Read full for exact members, operations and frame-conflict moves.
    """
    try:
        path = resolve_schematic_path(schematic_path)
        state = _require_presentation_phase(path, phase_token, "compile_semantic_presentation_transaction")
        result = _compile_semantic_presentation_transaction(path, _workflow_semantic_handoff(state))
        if response_profile == "full":
            return {"success": True, "response_profile": "full", **result}
        artifact = persist_json_artifact(path.parent, "presentation-transaction", result)
        return {"success": True, "schema_version": "compiled_semantic_presentation_summary.v1",
                "artifact": slim_artifact_ref(artifact),
                "plan_id": result["plan_id"], "operation_count": len(result["transaction"]["operations"]),
                **{f"{key}_count": len(result[key]) for key in (
                    "top_level_groups", "subfunctions", "coverage_preview", "frame_refits", "frame_conflicts")}}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def apply_topology_preserving_local_routing_transaction(
    schematic_path: str,
    phase_token: str,
    expected_snapshot_ref: str | None = None,
    block_ids: list[str] | None = None,
    lane_spacing: float = 7.62,
    plan_id: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Atomically reconstruct only wholly local wires/labels while keeping symbols fixed.

    The transaction derives exact terminals from the workflow-bound semantic handoff and frozen
    netlist.  Power, boundary, cross-block, unresolved, and already-wired nets are excluded.  It
    cannot place/rotate symbols or create power symbols/boundary labels, and the complete batch is
    rejected if the authoritative topology fingerprint changes.  A successful dry run returns
    ``plan_id``; apply with ``plan_id`` and ``dry_run=false`` (no snapshot or scope).
    """
    path = resolve_schematic_path(schematic_path)
    state = _require_presentation_phase(
        path, phase_token, "apply_topology_preserving_local_routing_transaction",
    )
    if _plan_requested(plan_id, expected_snapshot_ref=expected_snapshot_ref):
        if block_ids is not None:
            raise ValueError("supply either block_ids or plan_id, not both")
        result, plan = replay_write_plan(
            path, plan_id, "apply_topology_preserving_local_routing_transaction", dry_run,
            write_schematic,
        )
        result.detail["checks"]["topology_preserving_local_routing"] = (
            plan["metadata"]["topology_preserving_local_routing"])
        return write_response(result, resolve_schematic_path(schematic_path), "apply_topology_preserving_local_routing_transaction")
    compiled = semantic_block_layout_plan(
        path,
        _workflow_semantic_handoff(state),
        block_ids=block_ids,
        lane_spacing=lane_spacing,
        allow_rotation=False,
        reconstruct_only=True,
    )
    forbidden = {"transform_symbol", "add_symbol", "delete_symbol"}
    rejected = sorted({
        str(item.get("op")) for item in compiled["operations"]
        if item.get("op") in forbidden
    })
    if rejected:
        raise ValueError(
            "local routing transaction compiled forbidden topology/presentation operations: "
            f"{rejected}"
        )
    result = write_schematic(path, compiled["operations"], dry_run=dry_run, preserve_topology=True, validation_level="milestone", expected_snapshot_ref=expected_snapshot_ref)
    routing = {key: compiled[key] for key in (
        "schema_version", "blocks", "preserved_nets", "artifacts", "policy",
    )}
    result.detail["checks"]["topology_preserving_local_routing"] = routing
    return write_response(record_dry_run_plan(
        result, path, "apply_topology_preserving_local_routing_transaction",
        compiled["operations"], preserve_topology=True, validation_level="milestone",
        metadata={"topology_preserving_local_routing": routing},
    ), resolve_schematic_path(schematic_path), "apply_topology_preserving_local_routing_transaction")


@mcp.tool()
def layout_schematic_block(schematic_path: str, members: list[str], flow: Literal["left_to_right", "right_to_left", "top_to_bottom", "bottom_to_top"] = "left_to_right",
                           origin: list[float] | None = None, spacing: float = 20.32,
                           dry_run: bool = True) -> dict[str, Any]:
    """Place an ordered member list on the standard grid using a deterministic flow."""
    operations = layout_operations(resolve_schematic_path(schematic_path), members, flow, origin, spacing)
    return write_response(write_schematic(resolve_schematic_path(schematic_path), operations, dry_run=dry_run, preserve_topology=True), resolve_schematic_path(schematic_path), "layout_schematic_block")


@mcp.tool()
def align_schematic_items(schematic_path: str, members: list[str], axis: Literal["x", "y"],
                          coordinate: float | None = None, dry_run: bool = True) -> dict[str, Any]:
    """Align exact symbol references on one X or Y coordinate without changing connectivity."""
    operations = align_operations(resolve_schematic_path(schematic_path), members, axis, coordinate)
    return write_response(write_schematic(resolve_schematic_path(schematic_path), operations, dry_run=dry_run, preserve_topology=True), resolve_schematic_path(schematic_path), "align_schematic_items")


@mcp.tool()
def distribute_schematic_items(schematic_path: str, members: list[str], axis: Literal["x", "y"],
                               spacing: float | None = None, dry_run: bool = True) -> dict[str, Any]:
    """Distribute exact symbol references deterministically along X or Y."""
    operations = distribute_operations(resolve_schematic_path(schematic_path), members, axis, spacing)
    return write_response(write_schematic(resolve_schematic_path(schematic_path), operations, dry_run=dry_run, preserve_topology=True), resolve_schematic_path(schematic_path), "distribute_schematic_items")


@mcp.tool()
def fit_block_frame(schematic_path: str, block_id: str | None = None, title: str | None = None,
    members: list[str] | None = None,
                    padding: float = 10.16, minimum_gap: float = 5.08,
                    layout_receipt: dict[str, Any] | None = None,
                    phase_token: str | None = None,
                    dry_run: bool = True,
                    style: BlockStyle = "frame", anchor_reference: str | None = None,
                    anchor_kind: BlockAnchorKind | None = None, parent_block_id: str | None = None,
                    block_level: Literal["top_level", "subfunction"] = "top_level",
                    plan_id: str | None = None) -> dict[str, Any]:
    """Fit and add a frame/title around current member positions; returns exact graphic refs."""
    return create_schematic_block(
        schematic_path, block_id, title, members, padding, minimum_gap,
        layout_receipt, phase_token, dry_run, style, anchor_reference, anchor_kind,
        parent_block_id, block_level, plan_id,
    )


@mcp.tool()
def route_block_internal_nets(schematic_path: str, wires: list[dict[str, Any]],
                              phase_token: str | None = None,
                              dry_run: bool = True) -> dict[str, Any]:
    """Add only caller-specified orthogonal block-internal wire segments; never infer topology."""
    path = resolve_schematic_path(schematic_path)
    _require_presentation_phase(path, phase_token, "route_block_internal_nets")
    operations = route_operations(wires)
    return write_response(write_schematic(path, operations, dry_run=dry_run, preserve_topology=False), resolve_schematic_path(schematic_path), "route_block_internal_nets")


@mcp.tool()
def layout_and_route_functional_block(schematic_path: str, anchor: dict[str, str],
                                      placement_intents: list[dict[str, Any]],
                                      local_nets: list[dict[str, Any]],
                                      distance: float = 15.24, lane_spacing: float = 7.62,
                                      replace_local_labels: bool = True,
                                      topology_mode: Literal["preserve", "establish_explicit"] = "preserve",
                                      phase_token: str | None = None,
                                      dry_run: bool = True) -> dict[str, Any]:
    """Place pin-related dependents and route explicit multi-terminal local nets deterministically."""
    path = resolve_schematic_path(schematic_path)
    _require_presentation_phase(path, phase_token, "layout_and_route_functional_block")
    if topology_mode != "preserve":
        raise WorkflowGateError(
            "presentation phase forbids establish_explicit; return to topology_write and re-run connectivity"
        )
    compiled = constrained_block_plan(path, anchor, placement_intents,
                                      local_nets, distance, lane_spacing, replace_local_labels)
    if topology_mode not in {"preserve", "establish_explicit"}:
        raise KicadAutoError("invalid_topology_mode", "topology_mode must be preserve or establish_explicit")
    result = write_schematic(path, compiled["operations"], dry_run=dry_run, preserve_topology=topology_mode == "preserve")
    result.detail["checks"]["functional_block_plan"] = {key: compiled[key] for key in ("placements", "routes", "anchor")}
    return write_response(result, resolve_schematic_path(schematic_path), "layout_and_route_functional_block")


@mcp.tool()
def layout_and_route_semantic_blocks(
    schematic_path: str,
    phase_token: str,
    block_ids: list[str] | None = None,
    distance: float = 15.24,
    lane_spacing: float = 7.62,
    symbol_clearance: float = 2.54,
    allow_rotation: bool = True,
    max_placement_rings: int = 8,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Lay out repeated-label local nets from the frozen semantic handoff.

    The deterministic compiler resolves top-level rigid block membership and exact terminals
    from the workflow-bound semantic artifacts plus the authoritative netlist.  It may move and
    rotate ordinary symbols inside a block, but it never rewrites power, boundary, cross-block,
    unresolved, or already-wired nets.  Text overlap is intentionally ignored.
    """
    path = resolve_schematic_path(schematic_path)
    state = _require_presentation_phase(
        path, phase_token, "layout_and_route_semantic_blocks",
    )
    handoff = _workflow_semantic_handoff(state)
    compiled = semantic_block_layout_plan(
        path,
        handoff,
        block_ids=block_ids,
        distance=distance,
        lane_spacing=lane_spacing,
        symbol_clearance=symbol_clearance,
        allow_rotation=allow_rotation,
        max_placement_rings=max_placement_rings,
    )
    result = write_schematic(path, compiled["operations"], dry_run=dry_run, preserve_topology=False, validation_level="milestone", accept_new_findings=True)
    result.detail["checks"]["semantic_block_layout"] = {
        key: compiled[key] for key in ("schema_version", "blocks", "preserved_nets",
                                      "artifacts", "policy")
    }
    if (result.rejection is None) and not dry_run:
        receipt_blocks = [
            {"block_id": item["block_id"], "members": item["members"]}
            for item in compiled["blocks"]
        ]
        result.detail["layout_receipt"] = _make_layout_receipt(path, receipt_blocks, result)
    return write_response(result, resolve_schematic_path(schematic_path), "layout_and_route_semantic_blocks")


_NO_CONNECT_WRITE_PLAN_KIND = "add_no_connects_to_unused_pins"


@mcp.tool()
def add_no_connects_to_unused_pins(schematic_path: str,
                                   required_pins: list[RequiredPinRef] = [],
                                   references: list[str] | None = None,
                                   phase_token: str | None = None,
                                   plan_id: str | None = None,
                                   response_profile: Literal["compact", "summary", "full"] = "compact",
                                   dry_run: bool = True,
                                   expected_nc_pins: list[RequiredPinRef] = []) -> dict[str, Any]:
    """Add NCs only to unused ordinary pins.

    required_pins are positive obligations, not a list of pins to ignore: each is protected from
    NC insertion and must have wire/label evidence. Hidden and power pins that are not declared
    required are skipped. Co-located stacked pins share wire/label evidence; an NC never counts as
    connection evidence.

    expected_nc_pins are the pins the connectivity contract declares ``expected_nc``; each gets an
    NC even when it is a ``power_out`` pin (an unused module supply output) or sits on a
    connector/passive.  A declared pin that is ``power_in``, hidden or connected fails the plan.

    A successful dry run returns ``plan_id``; apply it instead of resending ``required_pins``.
    ``response_profile`` defaults to ``compact``: counts and gate outcomes, with the complete NC
    plan kept as ``artifact_id``.
    """
    path = resolve_schematic_path(schematic_path)
    required_pins, expected_nc_pins = ([
        item.model_dump() if hasattr(item, "model_dump") else item
        for item in pins
    ] for pins in (required_pins, expected_nc_pins))
    authorize_if_governed(new_context(),
        path, phase_token, "add_no_connects_to_unused_pins",
        {"topology_write", "erc_static_roundtrip"},
    )
    if plan_id:
        if required_pins or references or expected_nc_pins:
            raise ValueError("supply either required_pins/references/expected_nc_pins or "
                             "plan_id, not both")
        return _apply_no_connect_plan(path, plan_id, response_profile, dry_run)
    plan = unused_pin_plan(path, required_pins, references, expected_nc_pins)
    evidence = {key: plan[key] for key in (
        "skipped", "required", "required_pins_connection_proof", "component_class_exclusions",
        "nc_objects_planned", "required_pin_nc_collision", "expected_nc_pins",
    )}
    record = persist_write_plan(path, _NO_CONNECT_WRITE_PLAN_KIND, plan["operations"],
                                file_sha256(path), metadata={"unused_pin_plan": evidence})
    result = write_schematic(path, plan["operations"], dry_run=dry_run, preserve_topology=False, consumes={"plan_id": record["plan_id"], "kind": _NO_CONNECT_WRITE_PLAN_KIND})
    result.detail["checks"]["unused_pin_plan"] = evidence
    return write_response(result, path, "unused-pin-no-connects", response_profile,
                           plan_id=record["plan_id"])


def _apply_no_connect_plan(path: Path, plan_id: str, response_profile: str,
                           dry_run: bool) -> dict[str, Any]:
    """Write a previously validated NC plan without re-deriving or retransmitting it."""
    plan = load_write_plan(path, plan_id, _NO_CONNECT_WRITE_PLAN_KIND, file_sha256(path))
    result = write_schematic(path, plan["operations"], dry_run=dry_run, preserve_topology=False, expected_snapshot_ref=plan["base_snapshot_ref"], consumes={"plan_id": plan_id, "kind": _NO_CONNECT_WRITE_PLAN_KIND})
    result.detail["checks"]["unused_pin_plan"] = plan.get("metadata", {}).get("unused_pin_plan", {})
    result.detail["checks"]["write_plan"] = {"plan_id": plan_id, "kind": _NO_CONNECT_WRITE_PLAN_KIND,
                                   "revalidated": True}
    return write_response(result, path, "unused-pin-no-connects", response_profile, plan_id=plan_id)



__all__ = [name for name in globals() if not name.startswith("__")]
