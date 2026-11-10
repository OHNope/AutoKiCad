"""Signal-path-aware routing: a declared path's trunk routes first, its branches tee onto it.

rec10 (Stamp-P4, 2026-11-10): the SD pull-ups attached pad to pad, D3's branch 22 mm round
under U1, and a 7-net SD batch dropped SD_D3 on one right angle a shortcut left where no chamfer
fits.  The two fixtures are the engine requests of those calls cut to the SD region
(``plan_pcb_negotiated_routes`` env #189 and #209 of the run).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb import pcb_routing_engine, pcb_routing_roles

FIXTURES = Path(__file__).parent / "fixtures" / "rec10_sd"


def _pad(ref: str, number: str, net: int) -> dict:
    return {"object_id": f"pad:{ref}.{number}", "reference": ref, "number": number, "net": net}


def test_trunk_pads_are_driver_receivers_and_series_pins_and_only_mixed_groups_send_them(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guidance = {"signal_paths": [
        {"path_id": "sd_d3", "class": "high_speed", "host": "U1.23", "receivers": ["J2.2"],
         "series_elements": [], "branches": [{"ref": "R6", "role": "pull_up"}]},
        {"path_id": "sd_clk", "class": "clock", "driver": "U1.25", "receivers": ["J2.5"],
         "series_elements": [{"ref": "R1", "driver_side_pin": "2", "role": "source_termination",
                              "placement": "near_driver"}], "branches": []}]}
    monkeypatch.setattr(pcb_routing_roles, "board_semantic_documents",
                        lambda board: {"pcb_guidance": guidance})
    monkeypatch.setattr(pcb_routing_engine, "require_engine_capability", lambda name: None)
    graph = {"objects": {"pads": [
        _pad("U1", "23", 21), _pad("J2", "2", 21), _pad("R6", "2", 21), _pad("R6", "1", 3),
        _pad("U1", "25", 10), _pad("R1", "2", 10), _pad("R1", "1", 11), _pad("J2", "5", 11)]}}
    board = tmp_path / "b.kicad_pcb"

    assert pcb_routing_roles.signal_path_trunks(board, graph) == {
        21: {"pad:U1.23", "pad:J2.2"}, 10: {"pad:U1.25", "pad:R1.2"}, 11: {"pad:R1.1", "pad:J2.5"}}
    nets = pcb_routing_engine.engine_nets(board, graph, [
        ["pad:U1.23", "pad:J2.2", "pad:R6.2"], ["pad:U1.25", "pad:R1.2"], ["pad:R6.2", "pad:U1.23"]])
    assert nets == [
        {"pad_ids": ["pad:U1.23", "pad:J2.2", "pad:R6.2"], "trunk_pad_ids": ["pad:U1.23", "pad:J2.2"]},
        {"pad_ids": ["pad:U1.25", "pad:R1.2"]},
        {"pad_ids": ["pad:R6.2", "pad:U1.23"]}]


def _route(name: str) -> dict:
    request = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return pcb_routing_engine.call("route", request, timeout_s=120)


@pytest.mark.real_board
def test_rec10_sd_batch_keeps_sd_d3_when_a_shortcut_would_leave_an_uncut_right_angle() -> None:
    result = _route("sd_bus_batch.route.json")
    assert result["success"] is True, result.get("failure_reason")
    assert result["metrics"]["routed_connection_count"] == 7
    assert result["metrics"]["right_angles"] == 0


@pytest.mark.real_board
def test_rec10_sd_pullups_tee_onto_their_trunks() -> None:
    result = _route("sd_pullup_branches.route.json")
    assert result["success"] is True, result.get("failure_reason")
    for net in result["nets"]:
        assert net["topology_kind"] == "signal_path_trunk"
        # Each trunk found its way round the pull-up pads instead of falling back across them.
        assert net["trunk_through_branch_pads"] == []
        (branch,) = net["connections"]
        assert branch["target"]["kind"] == "track", net["net_name"]
    lengths = {net["net_name"]: net["connections"][0]["length_mm"] for net in result["nets"]}
    # rec10 env #211: D2 23.9 mm and D3 22.3 mm, both to the U1/J2 pad.
    assert lengths["/SD_D2"] < 13.0 and lengths["/SD_D3"] < 8.0, lengths
