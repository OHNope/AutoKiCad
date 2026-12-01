"""A poured rail on an imported signal-typed stack and a selected ordinary net both close."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from board_fixtures import gnd_plane_four_layer_board, pad_grid_footprint
from kicad_auto_mcp.core.cli import run_kicad_cli
from kicad_auto_mcp.core.kicad_install import kicad_available
from kicad_auto_mcp.core.zone_fill import zone_fill_receipt
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.runtime.pcb_copper_command import route_copper
from kicad_auto_mcp.server import main


@pytest.mark.slow
@pytest.mark.skipif(not kicad_available(), reason="needs KiCad DRC and zone fill")
def test_route_copper_closes_deferred_pour_and_only_the_requested_signals(
        tmp_path: Path, monkeypatch, capsys) -> None:
    pads = [("1", -1.5, 0, 1, "GND"), ("2", 0, 0, 2, "SIG1"), ("3", 1.5, 0, 3, "SIG2")]
    board = gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("J1", 5, 7, pads),
                                       pad_grid_footprint("J2", 15, 13, pads))
    board.write_text(board.read_text().replace('"In1.Cu" power', '"In1.Cu" signal')
                     .replace('"In2.Cu" power', '"In2.Cu" signal'))
    workspace = Path(create_workspace(board, tmp_path / "runs", "mixed")["workspace"])
    request = tmp_path / "ordinary.json"
    request.write_text(json.dumps({"nets": ["SIG1"], "selected_layers": ["F.Cu", "B.Cu"]}))

    # CI has KiCad's headless zone filler. Use it for the IPC fill in the staged transaction.
    def fill(board_path: Path) -> dict:
        run_kicad_cli("test_fill", ["pcb", "drc", "--refill-zones", "--save-board",
                                      "-o", str(tmp_path / "fill.rpt"), str(board_path)])
        return {"success": True, "provider": "kicad-cli", **zone_fill_receipt(board_path)}

    monkeypatch.setattr("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", fill)
    with pytest.raises(SystemExit) as exit_status:
        main(["route-copper", str(workspace), "--signals", str(request)])
    result = json.loads(capsys.readouterr().out)
    assert exit_status.value.code == 0, result
    assert result["before"]["by_net"] == {"GND": 1, "SIG1": 1, "SIG2": 1}
    assert result["after"]["by_net"] == {"SIG2": 1} and not result["board_connected"]
    copper = read_pcb_graph(workspace / "candidate.kicad_pcb")["objects"]
    assert any(via["net_name"] == "GND" for via in copper["vias"])


def test_clean_board_accepts_the_public_drc_report_with_empty_lists_omitted(tmp_path: Path) -> None:
    candidate = gnd_plane_four_layer_board(tmp_path)
    (tmp_path / "workspace.json").write_text(json.dumps({"candidate_board": {"path": candidate.name}}))
    reports = {"inspect_pcb_generation_workspace": {"resumable": True},
               "apply_pcb_workspace_patch": {"applied": True, "receipt": "filled"},
               "read_pcb_drc_report": {"unconnected_count": 0, "zone_fragment_unconnected_count": 0}}
    result = route_copper(str(tmp_path), None, {}, lambda tool, arguments: reports[tool])
    assert result["success"] and result["board_connected"]


def test_partial_retry_keeps_first_pass_copper_and_the_original_pad_scope(tmp_path: Path) -> None:
    pads = [("1", -1, 0, 2, "SIG1"), ("2", 1, 0, 3, "SIG2")]
    board = gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("J1", 5, 7, pads),
                                       pad_grid_footprint("J2", 15, 13, pads))
    board.write_text(board.read_text().replace("SIG2", "CLK{slash}EXT"))
    (tmp_path / "workspace.json").write_text(json.dumps({"candidate_board": {"path": board.name}}))
    graph = read_pcb_graph(board)
    net_of = {p["object_id"]: p["net_name"] for p in graph["objects"]["pads"]}
    opens = {"SIG1", "CLK{slash}EXT", "unselected"}
    plans = {}

    def tools(name, args):
        if name == "inspect_pcb_generation_workspace":
            return {"resumable": True}
        if name == "read_pcb_drc_report":
            return {"unconnected_count": len(opens), "unconnected_items": [{"netname": n.replace("{slash}", "/")} for n in opens],
                    "zone_fragment_unconnected_count": 0}
        if name == "plan_pcb_negotiated_routes":
            names = args.get("nets") or [net_of[group[0]] for group in args["net_pad_groups"]]
            # A bounded solver can finish only one net in this fixture.
            target = next(n for n in names if n in opens)
            plans[target] = args.get("ripup_nets", [])
            return {"plan": {"status": "partial", "plan_id": target, "applicable_when_planned": True}}
        if name == "route_pcb_workspace_negotiated":
            target = args["plan_id"]
            opens.update(plans[target])
            opens.remove(target)
        return {"applied": True, "receipt": "committed"}

    report = route_copper(str(tmp_path), {"nets": ["SIG1", "CLK{slash}EXT"], "partial_ok": True,
                          "ripup_nets": ["SIG1"]}, {}, tools, signal_passes=3)
    assert report["success"] and report["after"]["by_net"] == {"unselected": 1}
