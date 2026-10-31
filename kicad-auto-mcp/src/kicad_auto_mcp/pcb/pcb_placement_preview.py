"""Answer "is this pose legal, and what does it buy me" *before* anything is written.

The displacement skill's central claim is that the agent decides every pose and the program does
the measuring.  That claim had a hole in it: every measurement tool -- the placement gate, the
ranked pad-distance report, the pad coordinates -- read a board from disk, so the only way to
measure a pose was to first commit it.  An agent that wanted three moves to be legal together had
to apply, measure, and repair, spending three patches on one decision, or else hand-compute
clearances, which the skill explicitly forbids.

This module closes it by projecting the operations onto an in-memory board and running the exact
same checks against the projection.  The board is not written (``declared_pairs``, when given,
are recorded with the workspace as by the gate), no workspace freshness is consumed, and
the verdict is labelled with the board it was actually evaluated on.  The pad coordinates come out
of the projection too, so the rotation-sign convention -- counter-clockwise degrees with y pointing
down, which the documentation warns is easy to get plausibly and silently backwards -- finally has
an observation an agent can check itself against instead of a warning it has to believe.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .pcb_board import projected_pcb_board, read_pcb_graph
from .pcb_displacement import build_pad_distance_report
from .pcb_placement_validation import validate_placement


PREVIEW_SCHEMA = "pcb_placement_preview.v1"
#: Deliberately the same allowlist as ``apply_pcb_placement_patch``: a preview whose accepted
#: operations differ from the applier's is a preview of something the agent cannot then apply.
PREVIEW_OPERATIONS = frozenset({"place_footprint", "move_footprint", "rotate_footprint"})


def _pose(footprint: dict[str, Any]) -> dict[str, Any]:
    position = footprint.get("position") or {}
    return {
        "position_mm": [round(float(position.get("x_mm", 0.0)), 6),
                        round(float(position.get("y_mm", 0.0)), 6)],
        "rotation_deg": round(float(footprint.get("rotation_deg", 0.0)), 6),
    }


def _pads_by_footprint(graph: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    pads: dict[str, list[dict[str, Any]]] = {}
    for pad in graph.get("objects", {}).get("pads", []):
        pads.setdefault(str(pad.get("footprint_id")), []).append(pad)
    for group in pads.values():
        group.sort(key=lambda pad: str(pad.get("number", "")))
    return pads


def _pad_row(pad: dict[str, Any]) -> dict[str, Any]:
    position, local = pad.get("position") or {}, pad.get("local") or {}
    return {
        "pad": str(pad.get("number", "")),
        "net_name": pad.get("net_name") or "",
        "position_mm": [round(float(position.get("x_mm", 0.0)), 6),
                        round(float(position.get("y_mm", 0.0)), 6)],
        "local_offset_mm": [round(float(local.get("x_mm", 0.0)), 6),
                            round(float(local.get("y_mm", 0.0)), 6)],
    }


def _targets(operations: list[dict[str, Any]]) -> list[str]:
    seen: list[str] = []
    for operation in operations:
        target = operation.get("target") or {}
        uuid = str(target.get("kicad_uuid") or "")
        if uuid and uuid not in seen:
            seen.append(uuid)
    return seen


def preview_placement(
    board: Path, operations: list[dict[str, Any]], *, clearance_mm: float,
    placement_constraints: list[dict[str, Any]] | None = None,
    scope: str = "auto",
    track_width_mm: float | None = None,
    net_track_widths_mm: dict[str, float] | None = None,
    include_plane_nets: bool = True,
    max_connections: int | None = 40,
    long_connection_threshold_mm: float = 25.0,
    include_silk_extent: bool = True,
    declared_pairs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project ``operations`` onto ``board`` and measure the result without mutating the board."""
    foreign = sorted({str(item.get("op")) for item in operations
                      if item.get("op") not in PREVIEW_OPERATIONS})
    if foreign:
        raise ValueError(
            f"preview_pcb_placement accepts only {', '.join(sorted(PREVIEW_OPERATIONS))}; "
            f"got {', '.join(foreign)}")

    before_graph = read_pcb_graph(board)
    before_footprints = {str(item.get("kicad_uuid")): item
                         for item in before_graph.get("objects", {}).get("footprints", [])}
    targets = _targets(operations)
    unknown = [uuid for uuid in targets if uuid not in before_footprints]
    if unknown:
        raise ValueError(f"preview targets are not footprints on this board: {unknown}")
    before_pads = _pads_by_footprint(before_graph)
    before_report = build_pad_distance_report(
        before_graph, include_plane_nets=include_plane_nets,
        long_connection_threshold_mm=long_connection_threshold_mm, max_connections=0,
    )

    with projected_pcb_board(board, operations) as (projected, applied):
        graph = read_pcb_graph(projected)
        validation = validate_placement(
            projected, clearance_mm=clearance_mm,
            placement_constraints=placement_constraints, scope=scope,
            track_width_mm=track_width_mm,
            net_track_widths_mm=net_track_widths_mm,
            project_board=board, include_silk_extent=include_silk_extent,
            declared_pairs=declared_pairs,
        )
        report = build_pad_distance_report(
            graph, include_plane_nets=include_plane_nets,
            long_connection_threshold_mm=long_connection_threshold_mm,
            max_connections=max_connections,
        )

    after_footprints = {str(item.get("kicad_uuid")): item
                        for item in graph.get("objects", {}).get("footprints", [])}
    after_pads = _pads_by_footprint(graph)

    moved = []
    for uuid in targets:
        before, after = before_footprints[uuid], after_footprints[uuid]
        moved.append({
            "kicad_uuid": uuid,
            "footprint_id": after.get("object_id"),
            "reference": after.get("reference", ""),
            "before": _pose(before),
            "after": _pose(after),
            # The pad coordinates are the self-check.  A rotation applied with the wrong sign
            # produces a pose that reads perfectly plausible in degrees and puts every pad on the
            # wrong side; comparing these two lists is the only cheap way to catch that.
            "pads_before": [_pad_row(pad) for pad in before_pads.get(str(before["object_id"]), [])],
            "pads_after": [_pad_row(pad) for pad in after_pads.get(str(after["object_id"]), [])],
        })

    before_total = before_report["summary"]["total_signal_distance_mm"]
    after_total = report["summary"]["total_signal_distance_mm"]
    validation_gate = validation["gate"]
    return {
        "success": True,
        "schema_version": PREVIEW_SCHEMA,
        "evaluated_on": "projected_post_operations",
        "mutated": False,
        "operations": applied,
        "verdict": {
            "placement_gate_passed": validation_gate["passed"],
            "blocking_finding_count": validation_gate["blocking_finding_count"],
            "signal_distance_before_mm": before_total,
            "signal_distance_after_mm": after_total,
            "signal_distance_delta_mm": round(after_total - before_total, 6),
        },
        "placement_validation": validation,
        "distance_summary": {
            "summary": report["summary"],
            "by_net_ordering": report["by_net_ordering"],
            "by_net": report["by_net"],
            "connections": report["connections"],
            "truncated": report["truncated"],
        },
        "moved_footprints": moved,
    }


__all__ = ["PREVIEW_SCHEMA", "PREVIEW_OPERATIONS", "preview_placement"]
