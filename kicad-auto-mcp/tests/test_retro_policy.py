"""Point-to-point cover for the sc035hgs retro routing-policy changes (algo-decisions A2-A5, P1-7/8).

Plane-connected vs power-track classification, the fan-out refusal, the power-rail topology
default, the scoped courtyard clearance rule, net-scoped copper removal, DRC after a refill on a copy and
the parameter-keyed pilot surviving a pose nudge.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_auto_mcp.core import cli
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_patch_macros import PatchMacroError
from board_fixtures import apply_patch
from kicad_auto_mcp.pcb.pcb_layer_roles import classify_pcb_net_rows
from kicad_auto_mcp.pcb.pcb_routing_policy import _resolve_topology_strategy

from board_fixtures import (courtyard_connector_workspace, edge_cuts_rectangle, fixture_uuid,
                            pad_footprint, record_board_outline, routing_rules,
                            workspace_candidate, write_board)
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_routing_engine import check_copper, routing_timeout_s
from kicad_auto_mcp.tools.pcb_read_tools import read_pcb_design_rules, read_pcb_drc_report
from kicad_auto_mcp.tools.pcb_route_execution_tools import plan_pcb_multi_pad_route
from kicad_auto_mcp.pcb.pcb_routing_gates import pilot_records
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes





def _four_layer_board(tmp_path: Path) -> Path:
    """GND poured on the In2 plane; +3V3 an LDO-fed track rail with a power_out source."""
    body = "\n  ".join([
        pad_footprint("g1", "C1", 5, 5, 1, "GND"), pad_footprint("g2", "C2", 10, 5, 1, "GND"),
        pad_footprint("p1", "U1", 5, 12, 2, "+3V3", pintype="power_out"), pad_footprint("p2", "C3", 12, 12, 2, "+3V3"),
        pad_footprint("p3", "C4", 20, 12, 2, "+3V3"),
    ])
    text = f'''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal)
    (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "GND") (net 2 "+3V3")
  {body}
  (zone (net 1) (net_name "GND") (layer "In2.Cu") (uuid "zg") (hatch edge 0.5)
    (connect_pads (clearance 0.2)) (min_thickness 0.25)
    (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20))))\n{edge_cuts_rectangle(30, 20)})'''
    board = tmp_path / "four.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    return board


def test_classification_splits_plane_connected_from_power_track(tmp_path: Path) -> None:
    rows = {row["net_name"]: row for row in
            classify_pcb_net_rows(read_pcb_graph(_four_layer_board(tmp_path)))[0]}
    assert rows["GND"]["classification"] == "plane"
    assert rows["GND"]["plane_mode"] == "plane_connected"
    assert rows["GND"]["plane_layers"] == ["In2.Cu"]
    assert rows["+3V3"]["classification"] == "plane"
    assert rows["+3V3"]["plane_mode"] == "power_track"


def test_plane_connected_net_is_refused_by_pad_to_pad_routers(tmp_path: Path) -> None:
    board = _four_layer_board(tmp_path)
    negotiated = plan_pcb_negotiated_routes(str(board), nets=["GND"])
    assert negotiated["success"] is False
    assert negotiated["error_code"] == "plane_net_use_fanout"
    assert "fanout_pcb_workspace_plane_vias" in negotiated["message"]
    multi = plan_pcb_multi_pad_route(str(board), ["C1.1", "C2.1"])
    assert multi["error_code"] == "plane_net_use_fanout"


def test_sourced_power_rail_defaults_to_source_rooted_tree(tmp_path: Path) -> None:
    graph = read_pcb_graph(_four_layer_board(tmp_path))
    rail = ["pad:p1", "pad:p2", "pad:p3"]
    strategy, sources, resolution = _resolve_topology_strategy(graph, [rail], None, None)
    assert strategy == "source_rooted_tree" and sources == ["pad:p1"]
    assert resolution["roots"] == {"+3V3": "U1.1"}
    # An explicit strategy always wins; a rail without a single source keeps the MST.
    assert _resolve_topology_strategy(graph, [rail], "euclidean_mst", None)[0] == "euclidean_mst"
    assert _resolve_topology_strategy(graph, [rail[1:]], None, None)[0] == "euclidean_mst"




def _mixed_batch_board(tmp_path: Path) -> Path:
    """The four-layer rail board plus a two-pad signal net routed in the same batch."""
    board = _four_layer_board(tmp_path)
    text = board.read_text(encoding="utf-8")
    text = text.replace('(net 2 "+3V3")', '(net 2 "+3V3") (net 3 "SIG")', 1)
    signal = "\n  ".join([pad_footprint("s1", "J5", 5, 17, 3, "SIG"),
                          pad_footprint("s2", "J6", 25, 17, 3, "SIG")])
    board.write_text(text.replace("  (zone", f"  {signal}\n  (zone", 1), encoding="utf-8")
    return board


def test_source_pads_apply_only_to_their_own_net_in_a_mixed_batch(tmp_path: Path) -> None:
    graph = read_pcb_graph(_mixed_batch_board(tmp_path))
    rail, signal = ["pad:p1", "pad:p2", "pad:p3"], ["pad:s1", "pad:s2"]
    strategy, sources, resolution = _resolve_topology_strategy(
        graph, [rail, signal], "source_rooted_tree", ["pad:p2"])
    assert (strategy, sources) == ("source_rooted_tree", ["pad:p2"])
    assert resolution["roots"] == {"+3V3": "C3.1"}
    assert resolution["euclidean_mst_nets"] == ["SIG"]
    # A connector-fed rail (no power_out pad) is rooted at its power-tree source.
    _, sources, resolution = _resolve_topology_strategy(
        graph, [rail[1:], signal], None, None, {"+3V3": "pad:p3"})
    assert sources == ["pad:p3"] and resolution["root_sources"] == {"+3V3": "power_tree"}
    with pytest.raises(ValueError, match="U1.1 is not a pad of any selected net"):
        _resolve_topology_strategy(graph, [rail[1:], signal], "source_rooted_tree", ["pad:p1"])
    with pytest.raises(ValueError, match="net \\+3V3 names"):
        _resolve_topology_strategy(graph, [rail, signal], None, ["pad:p2", "pad:p3"])
    with pytest.raises(ValueError, match="has a known source pad"):
        _resolve_topology_strategy(graph, [signal], "source_rooted_tree", None)


def test_mixed_rail_and_signal_batch_routes_each_net_with_its_own_topology(
        tmp_path: Path) -> None:
    board = _mixed_batch_board(tmp_path)
    plan = plan_pcb_negotiated_routes(str(board), nets=["+3V3", "SIG"],
                                      topology_strategy="source_rooted_tree",
                                      source_pad_ids=["C3.1"], selected_layers=["F.Cu", "B.Cu"])
    assert plan["success"] is True, plan
    assert plan["topology_resolution"]["ran_by_net"] == {
        "+3V3": "source_rooted_tree", "SIG": "euclidean_mst"}


def _fine_pitch_connector_workspace(tmp_path: Path) -> Path:
    """J2 (courtyard x 13..17, y 9..11) with GND pin 17 and SIG pin 16, and a GND pour inside the
    courtyard to their right; Default clearance 0.2 mm, the DP class 0.25 mm on DP_P, fab floor
    0.1 mm."""
    active_dir = tmp_path / "active"
    active_dir.mkdir()
    active = active_dir / "board.kicad_pcb"
    active.write_text(f'''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (46 "F.CrtYd" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "GND") (net 2 "SIG") (net 3 "DP_P")
  (footprint "T:Conn" (layer "F.Cu") (uuid "{fixture_uuid('fp-j2')}") (at 15 10)
    (property "Reference" "J2")
    (fp_rect (start -2 -1) (end 2 1) (stroke (width 0.05) (type default)) (fill none)
      (layer "F.CrtYd") (uuid "cy"))
    (pad "17" smd rect (at -1.5 0) (size 0.3 1) (layers "F.Cu") (net 1 "GND") (uuid "j2-17"))
    (pad "16" smd rect (at -0.5 0) (size 0.3 1) (layers "F.Cu") (net 2 "SIG") (uuid "j2-16")))
  (zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "{fixture_uuid('zone-gnd')}") (hatch edge 0.5)
    (connect_pads (clearance 0.1)) (min_thickness 0.25)
    (polygon (pts (xy 15.6 9.2) (xy 16.8 9.2) (xy 16.8 10.8) (xy 15.6 10.8))))
{edge_cuts_rectangle(30, 20)})''', encoding="utf-8")
    active.with_suffix(".kicad_pro").write_text(json.dumps({
        "board": {"design_settings": {"rules": {"min_clearance": 0.1}}},
        "net_settings": {"classes": [{"name": "Default", "clearance": 0.2},
                                     {"name": "DP", "clearance": 0.25}],
                         "netclass_assignments": {"DP_P": "DP"}},
        "meta": {"filename": "board.kicad_pro", "version": 1}}), encoding="utf-8")
    record_board_outline(active)
    return Path(create_workspace(active, tmp_path / "runs", "retro-policy")["workspace"])


@pytest.mark.kicad
def test_a_zone_scoped_courtyard_rule_relaxes_the_pour_and_leaves_the_dp_class(
        tmp_path: Path) -> None:
    """The C-109J J2 rerun: a courtyard rule written for the GND pour must not lower the DP
    class (or raise Default) for the other item pairs in the courtyard, in DRC or the engine."""
    workspace = _fine_pitch_connector_workspace(tmp_path)
    candidate = workspace_candidate(workspace)
    zone = {"net": "GND", "items": "zone"}

    def rule(clearance_mm: float) -> list[dict]:
        return [{"op": "add_local_clearance_rule", "arguments": {
            "footprint": "J2", "clearance_mm": clearance_mm, "scope": zone}}]

    with pytest.raises(PatchMacroError) as raised:
        apply_patch(workspace, rule(0.05), dry_run=False, run_drc=False)
    assert raised.value.code == "local_clearance_below_fab_floor"
    assert not candidate.with_suffix(".kicad_dru").exists()

    apply_patch(workspace, rule(0.15), dry_run=False, run_drc=False)
    # The written rule reads back as covering the GND fill only.
    assert read_pcb_design_rules(str(candidate))["local_clearance_rules"] == [
        {"rule": "kicad_auto_local_clearance:J2", "footprint": "J2", "layers": None,
         "clearance_mm": 0.15, "scope": zone}]

    graph = read_pcb_graph(candidate)
    codes = {net["name"]: net["code"] for net in graph["objects"]["nets"]}

    def track_op(net: str, x: float, y0: float, y1: float) -> dict:
        return {"op": "add_track", "arguments": {"net": codes[net], "layer": "F.Cu",
                                                 "start": [x, y0], "end": [x, y1],
                                                 "width_mm": 0.1}}

    verdict = check_copper(candidate, graph, [
        track_op("SIG", 15.38, 9.3, 10.7),   # 0.17 mm from the GND pour: the rule's 0.15 applies
        track_op("DP_P", 14.10, 9.6, 10.4),  # 0.2 mm from SIG pin 16: the DP class 0.25 holds
    ], rules=routing_rules(candidate, 0.1, 0.2, zones_block=True),
        timeout_s=routing_timeout_s())
    [finding] = verdict["findings"]
    assert (finding["operation_index"], finding["against"]["net_name"]) == (1, "SIG")
    assert finding["required_mm"] == pytest.approx(0.25)

    # A courtyard rule in the earlier unscoped shape is refused, never read as covering all.
    candidate.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "kicad_auto_local_clearance:J2"\n'
        "  (constraint clearance (min 0.15mm))\n"
        "  (condition \"A.intersectsCourtyard('J2') && B.intersectsCourtyard('J2')\"))\n",
        encoding="utf-8")
    assert read_pcb_design_rules(str(candidate))["error_code"] == "local_clearance_rule_unscoped"


def test_remove_net_copper_removes_only_that_net_and_keeps_locked(tmp_path: Path) -> None:
    copper = '''(segment (start 3 5) (end 14 5) (width 0.2) (layer "F.Cu") (net 1) (uuid "4dcc2813-a1a3-5f11-978d-c28212cccb10"))
  (segment (start 14 5) (end 25 5) (width 0.2) (layer "F.Cu") (locked yes) (net 1) (uuid "0e2df840-1695-51d5-ac0c-19c77b16b0fb"))
  (via (at 14 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "a361c151-75b0-5a98-bf8b-3a6d25ac9931"))
  (segment (start 5 16) (end 9 16) (width 0.2) (layer "F.Cu") (net 1) (uuid "fcac3fb2-3c3b-5362-bebf-d29c94fabd30"))
  (segment (start 13 14) (end 17 14) (width 0.2) (layer "F.Cu") (net 2) (uuid "8108b7a1-a766-5355-b982-449c02a968c4"))'''
    workspace = courtyard_connector_workspace(tmp_path, copper)
    candidate = workspace_candidate(workspace)

    island = apply_patch(workspace, [{"op": "remove_net_copper", "arguments": {
        "net": "SIG", "dangling_only": True}}], dry_run=False, run_drc=False)
    # The island and the via (both its tracks are on F.Cu: KiCad via_dangling).
    assert island.detail["macro_receipts"][0]["removed"] == {"tracks": 1, "arcs": 0, "vias": 1}
    tracks = {item["kicad_uuid"] for item in read_pcb_graph(candidate)["objects"]["tracks"]}
    assert tracks == {"4dcc2813-a1a3-5f11-978d-c28212cccb10", "0e2df840-1695-51d5-ac0c-19c77b16b0fb", "8108b7a1-a766-5355-b982-449c02a968c4"}

    result = apply_patch(workspace, [{"op": "remove_net_copper", "arguments": {
        "net": "SIG"}}], dry_run=False, run_drc=False)
    receipt = result.detail["macro_receipts"][0]
    assert receipt["removed"] == {"tracks": 1, "arcs": 0, "vias": 0}
    assert receipt["kept_locked"] == 1
    graph = read_pcb_graph(candidate)
    assert {item["kicad_uuid"] for item in graph["objects"]["tracks"]} == {"0e2df840-1695-51d5-ac0c-19c77b16b0fb", "8108b7a1-a766-5355-b982-449c02a968c4"}
    assert graph["objects"]["vias"] == []


def test_drc_refill_runs_on_a_copy_and_skips_the_board_cache(tmp_path: Path, monkeypatch) -> None:
    board = tmp_path / "candidate.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_run(stage, args, **kwargs):
        seen.append(list(args))
        Path(args[args.index("-o") + 1]).write_text(
            json.dumps({"violations": [], "unconnected_items": []}), encoding="utf-8")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(cli, "run_kicad_cli", fake_run)
    cli.run_pcb_drc(board, refill_zones=True)
    assert "--refill-zones" in seen[0] and Path(seen[0][-1]) != board
    assert board.read_text(encoding="utf-8") == "(kicad_pcb)"

    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc",
                        lambda _board, **kwargs: {"success": True, "clean": True, "report": {}})
    report = read_pcb_drc_report(str(board), refill_zones=True)
    assert report["zones_refilled"] is True


def test_pilot_survives_a_pose_nudge_through_the_tool_path(tmp_path: Path) -> None:
    body = "\n".join([
        pad_footprint(f"p{index}", f"J{index}", 5 + index, 5, 1 + index // 2, f"N{index // 2}")
        for index in range(8)
    ])
    nets = {1 + index: f"N{index}" for index in range(4)}
    board = write_board(tmp_path, nets, body, width=40, height=40)
    before = file_sha256(board)
    pilot = plan_pcb_negotiated_routes(str(board), nets=["N0"], time_budget_ms=15000)
    assert pilot.get("error") != "pilot_pass_required"
    assert pilot["pilot"]["required"] is False
    # The pilot records itself from its own outcome; no extra argument is needed.
    assert pilot_records(board.parent, str(read_pcb_graph(board)["source"]["sha256"]))
    board.write_text(board.read_text(encoding="utf-8").replace("(at 12 5)", "(at 12.05 5)"),
                     encoding="utf-8")
    assert file_sha256(board) != before
    full = plan_pcb_negotiated_routes(str(board), nets=list(nets.values()))
    assert full.get("error") != "pilot_pass_required"
    assert full["pilot"]["satisfied"] is True
    assert full["pilot"]["keyed_on"] == "parameters_and_net_set"
    assert full["route_order_resolution"]["source"] == "computed_default"
