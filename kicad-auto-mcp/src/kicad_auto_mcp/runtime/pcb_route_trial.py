"""Evaluate an agent's local routing decision on a fresh board-only candidate."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from ..core.fileio import read_json_object
from ..core.hash_utils import file_sha256
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_design_rules import design_rules_fingerprint
from ..pcb.pcb_routing_policy import group_net_codes, resolve_groups
from ..pcb.pcb_workspace_helpers import workspace_candidate_board
from .pcb_copper_command import ToolCall, apply_signal_pass, copper_drc, fill_workspace


def _increases(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {name: count - before.get(name, 0) for name, count in after.items()
            if count > before.get(name, 0)}


def route_trial(source: Path, directory: Path, pads: list[str], reason: str,
                proposals: list[dict[str, Any]], call: ToolCall, *,
                channel_index: int | None = None) -> dict[str, Any]:
    if channel_index is not None:
        if len(proposals) != 1 or channel_index < 0:
            raise ValueError("channel selection requires one proposal and a nonnegative candidate index")
        proposal = proposals[0]
        if (proposal.get("layer", "auto") != "auto" or not proposal.get("allow_vias", True)
                or proposal.get("via_type", "through") != "through" or proposal.get("differential_pairs")
                or (proposal.get("search") or {}).get("guides")):
            raise ValueError("channel selection takes an ordinary auto-layer through-via proposal without guides")
    source = source.resolve()
    source_hash = file_sha256(source)
    rules_hash = design_rules_fingerprint(source)
    entry = call("create_pcb_generation_workspace", {
        "active_board_path": str(source), "workspace_root": str(directory.resolve())})
    workspace = entry["workspace"]
    board = workspace_candidate_board(workspace)
    stages: list[dict[str, Any]] = []
    result: dict[str, Any] = {"accepted": False, "next_board": str(source), "workspace": workspace,
                              "source_sha256": source_hash, "rules_sha256": rules_hash,
                              "pads": pads, "reason": reason, "stages": stages}

    def connected() -> bool:
        check = call("check_pcb_target_pad_connectivity", {
            "board_path": str(board), "start_pad_id": pads[0], "end_pad_id": pads[1]})
        return check["connected"]

    try:
        if file_sha256(board) != source_hash or design_rules_fingerprint(board) != rules_hash:
            raise ValueError("trial entry differs from the supplied board or rules")
        has_zones = bool(read_pcb_graph(board)["objects"]["zones"])
        if has_zones:
            fill_workspace(call, workspace)
        before = copper_drc(call, board)
        result.update(before=before, target_connected_before=connected())
        if result["target_connected_before"]:
            result["stop"] = "target_already_connected"
            return result

        after = before
        for proposal in proposals:
            stage: dict[str, Any] = {"proposal": proposal}
            stages.append(stage)
            request = {**proposal, "board_path": str(board), "response_profile": "compact"}
            if channel_index is not None:
                started = time.monotonic()
                budget_ms = proposal.get("time_budget_ms", 100_000)
                removed = list(proposal.get("ripup_nets") or [])
                if proposal.get("copper_mode") == "replace":
                    groups = resolve_groups(board, [pads], None)
                    removed.extend(f"net:{n}" for n in group_net_codes(read_pcb_graph(board), groups))
                pool = call("explore_pcb_local_channels", {
                    "time_budget_ms": budget_ms, "ripup_nets": removed,
                    "board_path": str(board), "start_pad_id": pads[0], "end_pad_id": pads[1],
                    **{key: proposal[key] for key in ("rules", "selected_layers", "high_speed_keepout", "ripup_object_ids")
                       if key in proposal}})
                stage.update(channel_pool=pool, channel_index=channel_index,
                             exploration_s=time.monotonic() - started)
                remaining = budget_ms - int(1000 * stage["exploration_s"])
                stage["detailed_budget_ms"] = max(0, remaining)
                if remaining <= 0:
                    result["stop"] = "search_budget_exhausted"
                    break
                request["time_budget_ms"] = remaining
                if channel_index >= len(pool["candidates"]):
                    result["stop"] = "channel_unavailable"
                    break
                request["search"] = {**(proposal.get("search") or {}),
                                     "guides": pool["candidates"][channel_index]["guides"]}
            measured = apply_signal_pass(call, workspace, board, request, has_zones, stage)
            if "refusal" in stage:
                result["stop"] = "plan_refused"
                break
            if measured is not None:
                after = measured
                stage["unconnected_after"] = after["unconnected"]
        target_closed = connected()
        worse_nets = _increases(before["by_net"], after["by_net"])
        worse_findings = _increases(before["violations_by_type"], after["violations_by_type"])
        result.update(after=after, target_connected_after=target_closed,
                      net_reduction=before["unconnected"] - after["unconnected"],
                      increased_opens=worse_nets, increased_findings=worse_findings,
                      candidate_sha256=file_sha256(board))
        if (file_sha256(source) != source_hash or design_rules_fingerprint(source) != rules_hash
                or design_rules_fingerprint(board) != rules_hash):
            raise ValueError("source board or trial rules changed during the comparison")
        if ("stop" not in result and target_closed and result["net_reduction"] > 0
                and not (worse_nets or worse_findings or before["unknown_net_count"]
                         or after["unknown_net_count"] or after["blocking_violations"])):
            result.update(accepted=True, next_board=str(board))
    except (ValueError, KeyError, OSError) as exc:
        result.update(stop="trial_error", error=str(exc))
    return result


def trial_main(argv: list[str], call: ToolCall) -> int:
    parser = argparse.ArgumentParser(prog="kicad-auto-mcp route-trial",
        description="Try an agent-selected repair in a new workspace and return the board to continue from.")
    parser.add_argument("board", type=Path)
    parser.add_argument("directory", type=Path, help="parent for fresh trial workspaces")
    parser.add_argument("--pads", nargs=2, required=True, metavar=("START", "END"))
    parser.add_argument("--reason", required=True, help="the observed obstruction and proposed repair")
    parser.add_argument("--signals", type=Path, required=True, action="append",
                        help="negotiated planner arguments; repeat for a subsequent neighbor repair")
    parser.add_argument("--channel-index", type=int, help="explore the local pad pair and use this zero-based guide")
    args = parser.parse_args(argv)
    try:
        result = route_trial(args.board, args.directory, args.pads, args.reason,
                             [read_json_object(path) for path in args.signals], call,
                             channel_index=args.channel_index)
    except (ValueError, KeyError, OSError) as exc:
        result = {"accepted": False, "next_board": str(args.board.resolve()), "stop": "trial_error",
                  "error": str(exc)}
    json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
    print()
    if result.get("stop") == "trial_error":
        return 2
    return 0 if result["accepted"] else 1
