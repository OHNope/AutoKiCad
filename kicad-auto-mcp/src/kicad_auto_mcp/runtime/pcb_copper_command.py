"""CLI orchestration of the PCB skill's plane and ordinary routing stages."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.drc_normalization import is_blocking_violation
from ..core.fileio import read_json_object
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_layer_roles import classify_pcb_net_rows
from ..pcb.pcb_routing_policy import group_net_codes, refuse_plane_connected_nets, resolve_groups
from ..pcb.pcb_workspace_helpers import workspace_candidate_board


ToolCall = Callable[[str, dict[str, Any]], dict[str, Any]]


def _drc(call: ToolCall, board: Path, *, refill: bool = False) -> dict[str, Any]:
    report = call("read_pcb_drc_report", {"board_path": str(board), "refill_zones": refill,
                  "response_profile": "full", "artifact_backed": False})
    by_net = Counter(row.get("netname") for row in report.get("unconnected_items", []))
    violations = report.get("violations", [])
    unidentified = by_net.pop(None, 0)
    return {"unconnected": report["unconnected_count"], "by_net": dict(sorted(by_net.items())),
            "unknown_net_count": unidentified,
            "zone_fragments": report["zone_fragment_unconnected_count"],
            "errors": sum(row["severity"] == "error" for row in violations),
            "blocking_violations": sum(is_blocking_violation(row) for row in violations),
            "violations_by_type": report.get("by_type", {})}


def _apply(call: ToolCall, workspace: str, tool: str, plan: dict[str, Any]) -> dict[str, Any]:
    receipt = call(tool, {"workspace_path": workspace, "plan_id": plan["plan_id"], "dry_run": False})
    if not receipt.get("applied"):
        raise ValueError(f"{tool}: {receipt}")
    return {"plan_id": plan["plan_id"], "receipt": receipt["receipt"]}


def _fill(call: ToolCall, workspace: str) -> dict[str, Any] | None:
    fill = call("apply_pcb_workspace_patch", {"workspace_path": workspace,
                "operations": [{"op": "fill_zones"}], "dry_run": False, "run_drc": True})
    if not fill.get("applied") and fill.get("status") != "no_change":
        raise ValueError(f"fill_zones: {fill}")
    return fill.get("receipt")


def _fanout(call: ToolCall, workspace: str, board: Path, options: dict[str, Any],
            pending: list[dict[str, Any]], report: dict[str, Any]) -> dict[str, Any]:
    while pending:
        changed = []
        for stage in pending:
            name = stage["net_name"]
            planned = call("plan_pcb_plane_fanout", {**options, "board_path": str(board),
                                                     "net_name": name})
            attempt = dict(planned["plane_fanout"])
            stage["rounds"].append(attempt)
            if planned["counts"]["operations"]:
                attempt.update(_apply(call, workspace, "fanout_pcb_workspace_plane_vias", planned["plan"]))
                changed.append(stage)
        if not changed:
            break
        previous = report
        # A fan-out transaction saves its zone fill. Read connectivity on those committed bytes.
        report = _drc(call, board)
        pending = [stage for stage in changed
                   if 0 < report["by_net"].get(stage["net_name"], 0)
                   < previous["by_net"].get(stage["net_name"], 0)]
    return report


def route_copper(workspace: str, signals: dict[str, Any] | None, fanout: dict[str, Any],
                 call: ToolCall) -> dict[str, Any]:
    """Operate on the workspace candidate, committing each stage through its own public tool."""
    entry = call("inspect_pcb_generation_workspace", {"workspace_path": workspace})
    if not entry["resumable"]:
        raise ValueError(f"workspace is not routable: {entry['state']} ({entry['freshness']})")
    board = workspace_candidate_board(workspace)
    graph = read_pcb_graph(board)
    rows, _ = classify_pcb_net_rows(graph)
    selected: set[int] = set()
    if signals is not None:
        groups = resolve_groups(board, signals.get("net_pad_groups"), signals.get("nets"))
        refuse_plane_connected_nets(graph, groups)
        selected.update(group_net_codes(graph, groups))
    options = dict(fanout)
    request = {**signals, "board_path": str(board), "response_profile": "compact"} if signals is not None else None
    if request is not None:
        if "high_speed_keepout" in options:
            request.setdefault("high_speed_keepout", options["high_speed_keepout"])
        if request.get("high_speed_keepout") is not None:
            options.setdefault("high_speed_keepout", request["high_speed_keepout"])
        request.setdefault("adaptive_pilot_retry", True)

    has_zones = bool(graph["objects"]["zones"])
    result: dict[str, Any] = {"workspace": workspace}
    if has_zones:
        # Special routing or an interrupted previous run can leave obsolete fill on disk.
        result["entry_fill"] = _fill(call, workspace)
    report = _drc(call, board)
    planes = [{"net_name": row["net_name"], "layers": row["fanout_layers"], "rounds": [],
               "unconnected_before": report["by_net"].get(row["net_name"], 0)}
              for row in rows if row["code"] not in selected and row.get("fanout_layers")]
    result.update(before=report, planes=planes)
    try:
        pending = [stage for stage in planes if stage["unconnected_before"] or report["unknown_net_count"]]
        report = _fanout(call, workspace, board, options, pending, report)
        if request is not None:
            planned = call("plan_pcb_negotiated_routes", request)
            plan = planned["plan"]
            result["signals"] = {"plan": plan}
            if plan["status"] != "no_change":
                if plan["applicable_when_planned"]:
                    result["signals"].update(_apply(call, workspace, "route_pcb_workspace_negotiated", plan))
                    if has_zones:
                        result["fill"] = _fill(call, workspace)
                    report = _drc(call, board)
                    # New signal copper can split a previously connected surface pour.
                    reopened = [stage for stage in planes
                                if report["by_net"].get(stage["net_name"], 0) or report["unknown_net_count"]]
                    report = _fanout(call, workspace, board, options, reopened, report)
                else:
                    result["refusal"] = planned
    except (KeyError, ValueError) as exc:
        result["refusal"] = str(exc)
        # A preceding transaction may have committed copper before a later stage was refused.
        try:
            report = _drc(call, board, refill=True)
        except (KeyError, ValueError) as error:
            return {**result, "success": False, "verification_error": str(error)}
    after = report
    for stage in planes:
        stage["unconnected_after"] = after["by_net"].get(stage["net_name"], 0)
    result.update(after=after, net_reduction=result["before"]["unconnected"] - after["unconnected"],
                  board_connected=after["unconnected"] == 0,
                  success="refusal" not in result and after["blocking_violations"] == 0)
    return result


def copper_main(argv: list[str], call: ToolCall) -> int:
    parser = argparse.ArgumentParser(prog="kicad-auto-mcp route-copper",
        description="Fan out deferred poured rails, then solve the requested ordinary batch and verify in KiCad.")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--signals", type=Path, help="ordinary plan_pcb_negotiated_routes arguments (JSON)")
    parser.add_argument("--fanout", type=Path, help="shared plan_pcb_plane_fanout tuning arguments (JSON)")
    args = parser.parse_args(argv)
    try:
        signals = read_json_object(args.signals) if args.signals else None
        fanout = read_json_object(args.fanout) if args.fanout else {}
        result = route_copper(str(args.workspace.resolve()), signals, fanout, call)
    except (OSError, ValueError, KeyError) as exc:
        result = {"success": False, "error": str(exc)}
    json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0 if result["success"] else 1
