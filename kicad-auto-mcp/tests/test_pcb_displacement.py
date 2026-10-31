from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

import pytest

from kicad_auto_mcp.server import mcp

from board_fixtures import PLACEMENT_BOARD
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_displacement import (_build_occupancy_grid, _congestion_delta,
                                             _envelope_cells, _foreign_region_sum,
                                             build_pad_bridge_groups, build_pad_distance_report,
                                             plan_pad_distance_refinement,
                                             project_pad_bridge_groups,
                                             project_pad_distance_report)
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.response_profiles import _pose_change_count
from kicad_auto_mcp.tools.pcb_displacement_tools import apply_pcb_placement_patch


def _board(tmp_path: Path, name: str = "active.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(PLACEMENT_BOARD, encoding="utf-8")
    return path


def _net_board(tmp_path: Path, obstacles: list[tuple[str, str, float, float]] = (),
               *, t_at: tuple[float, float] = (30.0, 20.0),
               m_at: tuple[float, float] = (40.0, 20.0), outline: bool = True) -> Path:
    """T and M on one net; obstacles are net-0 footprints that stay put.

    M starts in empty space while T is a footprint in the occupancy grid, so any move that gets M
    closer to T raises the neighborhood congestion delta — the setup the length-primary test needs.
    """
    obstacle_fps = "".join(
        f'''(footprint "Test:O" (layer "F.Cu") (uuid "{uid}") (at {x} {y})
    (property "Reference" "{ref}") (property "Value" "O")
    (fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 0 "") (uuid "pad-{uid}")))'''
        for ref, uid, x, y in obstacles)
    edges = ("  (gr_line (start 0 0) (end 80 0) (stroke (width 0.05) (type default)) "
             "(layer \"Edge.Cuts\") (uuid \"e1\"))\n"
             "  (gr_line (start 80 0) (end 80 60) (stroke (width 0.05) (type default)) "
             "(layer \"Edge.Cuts\") (uuid \"e2\"))\n"
             "  (gr_line (start 80 60) (end 0 60) (stroke (width 0.05) (type default)) "
             "(layer \"Edge.Cuts\") (uuid \"e3\"))\n"
             "  (gr_line (start 0 60) (end 0 0) (stroke (width 0.05) (type default)) "
             "(layer \"Edge.Cuts\") (uuid \"e4\"))" if outline else "")
    board = (
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        "  (general (thickness 1.6))\n"
        "  (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal) (44 \"Edge.Cuts\" user))\n"
        "  (setup (pad_to_mask_clearance 0))\n"
        "  (net 0 \"\") (net 1 \"N\")\n"
        f"  (footprint \"Test:T\" (layer \"F.Cu\") (uuid \"fp-t\") (at {t_at[0]} {t_at[1]})\n"
        "    (property \"Reference\" \"T1\") (property \"Value\" \"T\")\n"
        "    (fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type default)) (fill none) "
        "(layer \"F.CrtYd\"))\n"
        "    (pad \"1\" smd rect (at 0 0) (size 0.6 0.6) (layers \"F.Cu\" \"F.Mask\") "
        "(net 1 \"N\") (uuid \"pad-t1\")))\n"
        f"  (footprint \"Test:M\" (layer \"F.Cu\") (uuid \"fp-m\") (at {m_at[0]} {m_at[1]})\n"
        "    (property \"Reference\" \"M1\") (property \"Value\" \"M\")\n"
        "    (fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type default)) (fill none) "
        "(layer \"F.CrtYd\"))\n"
        "    (pad \"1\" smd rect (at 0 0) (size 0.6 0.6) (layers \"F.Cu\" \"F.Mask\") "
        "(net 1 \"N\") (uuid \"pad-m1\")))\n"
        f"{obstacle_fps}{edges})"
    )
    path = tmp_path / ("net.kicad_pcb" if outline else "net-preboard.kicad_pcb")
    path.write_text(board, encoding="utf-8")
    return path


def _env_fp() -> dict:
    return {"placement_envelope": {"geometry": {"polygons": [
        [{"x_mm": -1.0, "y_mm": -1.0}, {"x_mm": 1.0, "y_mm": -1.0},
         {"x_mm": 1.0, "y_mm": 1.0}, {"x_mm": -1.0, "y_mm": 1.0}]]}}}


def _pose(x: float, y: float) -> dict:
    return {"x_mm": x, "y_mm": y, "rotation_deg": 0.0}


def test_same_net_pads_on_one_footprint_collapse_into_one_terminal(tmp_path: Path) -> None:
    bridge = build_pad_bridge_groups(read_pcb_graph(_board(tmp_path)))

    j1_groups = {group["representative_pad_number"]: group
                 for group in bridge["groups"] if group["reference"] == "J1"}
    assert set(j1_groups) == {"A4", "A6"}
    assert j1_groups["A4"]["member_pad_numbers"] == ["A4", "A9"]
    assert j1_groups["A6"]["member_pad_numbers"] == ["A6", "B6"]
    assert bridge["bridged_group_count"] == 2
    assert bridge["collapsed_pad_count"] == 2
    assert {item["pad_numbers"][0] for item in bridge["owed_bridge_connections"]} == {"A4", "A6"}


def test_pads_on_disjoint_copper_layers_are_not_bridged(tmp_path: Path) -> None:
    board = _board(tmp_path).read_text(encoding="utf-8").replace(
        '(pad "A9" smd rect (at 0 3) (size 0.6 0.6) (layers "F.Cu" "F.Mask")',
        '(pad "A9" smd rect (at 0 3) (size 0.6 0.6) (layers "B.Cu" "B.Mask")')
    path = tmp_path / "split.kicad_pcb"
    path.write_text(board, encoding="utf-8")

    bridge = build_pad_bridge_groups(read_pcb_graph(path))

    vbus = [group for group in bridge["groups"] if group["net_name"] == "VBUS_5V"]
    assert len(vbus) == 2
    assert all(not group["bridged"] for group in vbus)


def test_distance_report_ranks_signal_connections_longest_first(tmp_path: Path) -> None:
    report = build_pad_distance_report(read_pcb_graph(_board(tmp_path)))

    signal = [item for item in report["connections"] if item["net_role"] == "signal"]
    assert [item["distance_mm"] for item in signal] == \
        sorted((item["distance_mm"] for item in signal), reverse=True)
    assert [item["rank"] for item in report["connections"]] == \
        list(range(1, len(report["connections"]) + 1))

    # J1's SIG terminal is one node, not two, and distance is measured from its nearest pad.
    sig = next(item for item in signal if item["net_name"] == "SIG")
    assert {sig["from"]["reference"], sig["to"]["reference"]} == {"J1", "U1"}
    assert sig["from"]["bridged_pads"] or sig["to"]["bridged_pads"]
    assert sig["distance_mm"] > 60.0

    # VBUS_5V is fully satisfied by the on-footprint bridge, so it is not a ranked connection.
    assert all(item["net_name"] != "VBUS_5V" for item in report["connections"])
    assert report["summary"]["signal_connection_count"] == len(signal)


def test_plane_candidates_sort_after_signal_nets(tmp_path: Path) -> None:
    board = _board(tmp_path).read_text(encoding="utf-8").replace('(net 3 "AUX")', '(net 3 "GND")') \
        .replace('"AUX")', '"GND")')
    path = tmp_path / "plane.kicad_pcb"
    path.write_text(board, encoding="utf-8")

    report = build_pad_distance_report(read_pcb_graph(path))
    roles = [item["net_role"] for item in report["connections"]]

    assert roles == sorted(roles, key=lambda role: role != "signal")
    assert "plane_candidate" in roles


def test_refinement_shortens_a_ranked_connection_with_a_legal_move(tmp_path: Path) -> None:
    board = _board(tmp_path)
    before = build_pad_distance_report(read_pcb_graph(board))

    plan = plan_pad_distance_refinement(board, clearance_mm=0.25, trust_region_mm=6.0,
                                        max_rounds=3)

    assert plan["success"] and plan["status"] == "planned"
    assert plan["objective"]["improvement_mm"] > 0
    assert plan["objective"]["final_total_mm"] < plan["objective"]["baseline_total_mm"]
    # R1 is the only footprint free to help the AUX connection; J1/U1 may or may not move.
    assert "R1" in {item["reference"] for item in plan["moved_footprints"]}
    assert all(operation["op"] in {"move_footprint", "rotate_footprint"}
               for operation in plan["operations"])
    assert before["summary"]["total_signal_distance_mm"] >= plan["objective"]["baseline_total_mm"]


def test_refinement_keeps_the_input_placement_when_nothing_may_move(tmp_path: Path) -> None:
    board = _board(tmp_path).read_text(encoding="utf-8").replace(
        '(footprint "Test:R" (layer "F.Cu")', '(footprint "Test:R" locked (layer "F.Cu")')
    path = tmp_path / "locked.kicad_pcb"
    path.write_text(board, encoding="utf-8")

    plan = plan_pad_distance_refinement(path, clearance_mm=0.25, trust_region_mm=1.0,
                                        footprint_ids=["footprint:fp-r"])

    assert plan["success"] and plan["status"] == "no_change"
    assert plan["operations"] == []
    assert plan["stop_reason"] == "no_movable_footprint"
    assert [item["reason"] for item in plan["frozen_footprints"]] == ["locked"]


def test_refinement_refuses_to_move_a_footprint_that_already_has_copper(tmp_path: Path) -> None:
    board = _board(tmp_path).read_text(encoding="utf-8").replace(
        "  (gr_line (start 0 0)",
        '  (segment (start 39.5 40) (end 60 40) (width 0.25) (layer "F.Cu") (net 3) (uuid "t1"))\n'
        "  (gr_line (start 0 0)")
    path = tmp_path / "routed.kicad_pcb"
    path.write_text(board, encoding="utf-8")

    plan = plan_pad_distance_refinement(path, clearance_mm=0.25, trust_region_mm=6.0)

    frozen = {item["footprint_id"]: item["reason"] for item in plan["frozen_footprints"]}
    assert frozen.get("footprint:fp-r") == "incident_copper_present"
    assert "R1" not in {item["reference"] for item in plan["moved_footprints"]}


def _pocket_board(tmp_path: Path) -> Path:
    """N1's pad sits in a pocket of locked walls (W1-W4) that is open only toward T1 below it.

    M1 (net B) is shortest one slot from T1 (net B), between N1 and T1: an envelope-legal pose
    that closes the last open side of N1's pad.
    """
    def footprint(ref: str, x: float, y: float, net: int, half: tuple[float, float] = (0.35, 0.35),
                  locked: bool = True) -> str:
        return (f'  (footprint "Test:{ref[0]}"{" locked" if locked else ""} (layer "F.Cu") '
                f'(uuid "fp-{ref}") (at {x} {y})\n'
                f'    (property "Reference" "{ref}") (property "Value" "{ref[0]}")\n'
                f'    (fp_rect (start -{half[0]} -{half[1]}) (end {half[0]} {half[1]}) '
                '(stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))\n'
                f'    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") '
                f'(net {net} "{["", "A", "B"][net]}") (uuid "pad-{ref}")))\n')

    parts = [footprint("N1", 20, 20, 1), footprint("P1", 10, 20, 1),
             footprint("T1", 20, 22.6, 2), footprint("M1", 23, 21.3, 2, locked=False),
             footprint("W1", 18.65, 21.3, 0, (0.5, 2.5)), footprint("W2", 21.35, 21.3, 0, (0.5, 2.5)),
             footprint("W3", 20, 18.65, 0, (0.3, 0.5)), footprint("W4", 20, 23.95, 0, (0.3, 0.5))]
    edges = "".join(f'  (gr_line (start {a}) (end {b}) (stroke (width 0.05) (type default)) '
                    f'(layer "Edge.Cuts") (uuid "e{index}"))\n'
                    for index, (a, b) in enumerate([("0 0", "40 0"), ("40 0", "40 40"),
                                                    ("40 40", "0 40"), ("0 40", "0 0")]))
    path = tmp_path / "pocket.kicad_pcb"
    path.write_text('(kicad_pcb (version 20240108) (generator pcbnew)\n  (general (thickness 1.6))\n'
                    '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                    '  (setup (pad_to_mask_clearance 0))\n  (net 0 "") (net 1 "A") (net 2 "B")\n'
                    + "".join(parts) + edges + ")\n", encoding="utf-8")
    return path


def test_refinement_never_closes_another_pads_escape_to_shorten_a_wire(tmp_path: Path) -> None:
    # Stamp-P4 demo: the pass packed the SD pull-ups against U1 and sealed their pads.
    plan = plan_pad_distance_refinement(_pocket_board(tmp_path), clearance_mm=0.25,
                                        trust_region_mm=3.5, max_candidates_per_footprint=200)

    assert plan["status"] == "no_change" and plan["moved_footprints"] == []
    held = {item["reference"]: item for item in plan["frozen_footprints"]}["M1"]
    assert held["reason"] == "pad_escape_regression"
    assert {"evaluator": "fanout_feasibility", "pad": "N1.1", "before": 0,
            "after": 1} in held["regressions"]


def test_generation_input_packet_exposes_one_terminal_per_bridge_group(tmp_path: Path) -> None:
    active = _board(tmp_path)
    created = create_workspace(active, tmp_path / "runs", "packet")
    workspace = Path(created["workspace"])
    packet = json.loads(
        (workspace / created["manifest"]["generation_input"]["path"]).read_text(encoding="utf-8"))

    sig = next(item for item in packet["netlist"] if item["name"] == "SIG")
    assert sorted(node["pad"] for node in sig["nodes"]) == ["1", "A6"]
    assert [node["pad"] for node in sig["bridged_nodes"]] == ["B6"]
    assert sig["bridged_nodes"][0]["represented_by_pad"] == "A6"

    vbus = next(item for item in packet["netlist"] if item["name"] == "VBUS_5V")
    assert len(vbus["nodes"]) == 1 and len(vbus["bridged_nodes"]) == 1

    j1 = next(item for item in packet["component_blocks"] if item["reference"] == "J1")
    roles = {pad["number"]: pad["bridge_role"] for pad in j1["pads"]}
    assert roles == {"A4": "representative", "A9": "bridged_duplicate",
                     "A6": "representative", "B6": "bridged_duplicate"}

    assert packet["pad_bridging"]["collapsed_pad_count"] == 2
    priority = packet["pad_distance_priority"]["connections"]
    assert priority and priority[0]["rank"] == 1
    assert [item["distance_mm"] for item in priority if item["net_role"] == "signal"] == \
        sorted((item["distance_mm"] for item in priority if item["net_role"] == "signal"),
               reverse=True)


def test_bridge_group_report_defaults_to_the_groups_that_actually_merge(tmp_path: Path) -> None:
    full = build_pad_bridge_groups(read_pcb_graph(_board(tmp_path)))

    compact = project_pad_bridge_groups(full)

    assert full["group_count"] == 5
    assert [group["reference"] for group in compact["groups"]] == ["J1", "J1"]
    assert compact["omitted_unbridged_group_count"] == 3
    assert compact["bridged_group_count"] == 2
    # The counts stay in the envelope, so nothing is hidden without being declared.
    assert compact["group_count"] == 5
    assert "member_pad_ids" not in compact["groups"][0]

    everything = project_pad_bridge_groups(full, bridged_only=False, response_profile="full")
    assert everything["groups"] == full["groups"]
    assert everything["omitted_unbridged_group_count"] == 0
    assert "owed_bridge_connections" in everything


def test_compact_distance_report_drops_the_repeated_identity_payload(tmp_path: Path) -> None:
    full = build_pad_distance_report(read_pcb_graph(_board(tmp_path)))

    compact = project_pad_distance_report(full)

    assert compact["summary"] == full["summary"]
    assert compact["board_hash"] == full["board_hash"]
    first = compact["connections"][0]
    assert "." in first["from"] and "." in first["to"]
    assert "owed_bridge_connections" not in compact["pad_bridging"]

    assert project_pad_distance_report(full, response_profile="full") is full


def test_positions_profile_adds_coordinates_without_the_identifier_payload(tmp_path: Path) -> None:
    full = build_pad_distance_report(read_pcb_graph(_board(tmp_path)))

    positioned = project_pad_distance_report(full, response_profile="positions")
    compact = project_pad_distance_report(full)

    assert positioned["response_profile"] == "positions"
    first, plain, whole = (positioned["connections"][0], compact["connections"][0],
                           full["connections"][0])
    assert first["from_xy"] == whole["from"]["position_mm"]
    assert first["to_xy"] == whole["to"]["position_mm"]
    assert set(plain) < set(first)
    # position_mm and bridged_pads are the only reasons to leave compact; nothing else follows them.
    assert "connection_id" not in json.dumps(positioned)
    assert "group_id" not in json.dumps(positioned)

    # A merged terminal still says which pads it stands for; an unmerged one stays a single line.
    bridged = next(item for item in positioned["connections"] if "from_bridged" in item
                   or "to_bridged" in item)
    side = "from" if "from_bridged" in bridged else "to"
    assert len(bridged[f"{side}_bridged"]) > 1

    with pytest.raises(ValueError, match="compact, positions or full"):
        project_pad_distance_report(full, response_profile="verbose")


def test_placement_patch_schema_excludes_the_operations_it_cannot_accept() -> None:
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    placement = json.dumps(tools["apply_pcb_placement_patch"].inputSchema)
    full = json.dumps(tools["apply_pcb_workspace_patch"].inputSchema)

    # Track, via, zone and outline argument models are the bulk of the full schema and a placement
    # caller can never legally use one.  This schema is re-sent on every MCP reconnect.
    for absent in ("AddTrack", "AddVia", "AddZone", "BoardOutline", "FillZones"):
        assert absent not in placement
        assert absent in full


def test_placement_patch_applies_a_move_and_can_run_the_gate_inline(tmp_path: Path) -> None:
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "placement-patch")["workspace"])
    move = [{"op": "move_footprint", "target": {"kicad_uuid": "fp-r"},
             "arguments": {"position": [30.0, 25.0]}}]

    applied = apply_pcb_placement_patch(
        str(workspace), move, dry_run=False, run_drc=False,
        validate_placement_clearance_mm=0.25,
    )

    assert applied["success"] and applied["changed"]
    assert applied["placement_validation"]["gate"]["passed"] is True
    candidate = read_pcb_graph(workspace / "candidate.kicad_pcb")
    r1 = next(item for item in candidate["objects"]["footprints"] if item["reference"] == "R1")
    assert (r1["position"]["x_mm"], r1["position"]["y_mm"]) == (30.0, 25.0)

    # A well-formed move onto another courtyard succeeds as an edit; only the gate fails it.
    onto_j1 = apply_pcb_placement_patch(
        str(workspace), [{"op": "move_footprint", "target": {"kicad_uuid": "fp-r"},
                          "arguments": {"position": [6.0, 20.0]}}],
        dry_run=False, run_drc=False, validate_placement_clearance_mm=0.25,
    )
    assert onto_j1["success"] is True
    gate = onto_j1["placement_validation"]["gate"]
    assert gate["passed"] is False and gate["envelope_collision_count"] == 1
    pair = onto_j1["placement_validation"]["envelope_collisions"][0]
    assert {pair["first"]["reference"], pair["second"]["reference"]} == {"J1", "R1"}


def test_place_footprint_carries_a_whole_pose_in_one_operation(tmp_path: Path) -> None:
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "place-pose")["workspace"])
    pair = [{"op": "move_footprint", "target": {"kicad_uuid": "fp-r"},
             "arguments": {"position": [30.0, 25.0]}},
            {"op": "rotate_footprint", "target": {"kicad_uuid": "fp-r"},
             "arguments": {"rotation_deg": 90.0}}]
    merged = [{"op": "place_footprint", "target": {"kicad_uuid": "fp-r"},
               "arguments": {"position": [30.0, 25.0], "rotation_deg": 90.0}}]

    applied = apply_pcb_placement_patch(str(workspace), merged, dry_run=False,
                                               run_drc=False)

    assert applied["success"] and applied["changed"]
    # A plan receipt counts what changed, not how the caller spelled it.
    assert _pose_change_count(merged, "position") == 1
    assert _pose_change_count(merged, "rotation_deg") == 1
    assert _pose_change_count(pair, "position") == _pose_change_count(merged, "position")
    candidate = read_pcb_graph(workspace / "candidate.kicad_pcb")
    r1 = next(item for item in candidate["objects"]["footprints"] if item["reference"] == "R1")
    assert (r1["position"]["x_mm"], r1["position"]["y_mm"]) == (30.0, 25.0)
    assert r1["rotation_deg"] == 90.0


def test_place_footprint_keeps_the_half_of_the_pose_it_omits(tmp_path: Path) -> None:
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "place-partial")["workspace"])

    rotate_only = [{"op": "place_footprint", "target": {"kicad_uuid": "fp-r"},
                    "arguments": {"rotation_deg": 180.0}}]
    applied = apply_pcb_placement_patch(str(workspace), rotate_only, dry_run=False,
                                               run_drc=False)
    assert applied["success"]
    assert _pose_change_count(rotate_only, "rotation_deg") == 1
    assert _pose_change_count(rotate_only, "position") == 0

    before = next(item for item in read_pcb_graph(active)["objects"]["footprints"]
                  if item["reference"] == "R1")
    after = next(item for item in read_pcb_graph(workspace / "candidate.kicad_pcb")
                 ["objects"]["footprints"] if item["reference"] == "R1")
    assert after["position"] == before["position"]
    assert after["rotation_deg"] == 180.0

    empty = apply_pcb_placement_patch(
        str(workspace), [{"op": "place_footprint", "target": {"kicad_uuid": "fp-r"},
                          "arguments": {}}], dry_run=True, run_drc=False)
    assert empty["success"] is False
    assert "position, rotation_deg, or both" in json.dumps(empty)


def test_placement_patch_rejects_a_routing_operation(tmp_path: Path) -> None:
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "placement-reject")["workspace"])

    # The narrowed schema stops a well-behaved client; the server re-checks so this entry point
    # cannot become a second route to the full allowlist.
    result = apply_pcb_placement_patch(
        str(workspace),
        [{"op": "add_track", "arguments": {"start": [0, 0], "end": [1, 1],
                                           "width_mm": 0.2, "layer": "F.Cu"}}],
    )

    assert result["success"] is False
    assert "add_track" in result["message"]
    assert "apply_pcb_workspace_patch" in result["message"]


def _pad_world_extent(pad: dict) -> tuple[float, float]:
    """AABB of a pad's ``size`` rectangle turned by its stored world angle.

    Mirrors ``pad_world_size`` in routing-review/src/geometry.rs, which is what actually
    consumes these numbers, so a wrong stored angle shows up here as a wrong footprint.
    """
    radians = math.radians(pad["rotation_deg"])
    cosine, sine = abs(math.cos(radians)), abs(math.sin(radians))
    size_x, size_y = pad["size"]["x_mm"], pad["size"]["y_mm"]
    return (size_x * cosine + size_y * sine, size_x * sine + size_y * cosine)


def test_rotating_a_footprint_turns_its_non_square_pads(tmp_path: Path) -> None:
    """A pad's stored ``at`` angle is its world angle, so a pose change must re-stamp it.

    Verified against pcbnew: rotating a footprint to 270 rewrites ``(at -0.5 0)`` as
    ``(at -0.5 0 270)`` -- the x/y stay footprint-local and only the angle moves.  Before this
    was fixed the pads kept world angle 0 while the footprint claimed 270, so a 0.8 x 0.6 land
    pattern stayed wide when it should have become tall and overlapped its neighbours.
    """
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "rotate-pads")["workspace"])

    applied = apply_pcb_placement_patch(
        str(workspace),
        [{"op": "rotate_footprint", "target": {"kicad_uuid": "fp-r"},
          "arguments": {"rotation_deg": 270.0}}],
        dry_run=False, run_drc=False)
    assert applied["success"] and applied["changed"]

    candidate = workspace / "candidate.kicad_pcb"
    assert '(pad "1" smd rect (at -0.5 0 270.0)' in candidate.read_text(encoding="utf-8")

    graph = read_pcb_graph(candidate)
    r1 = next(item for item in graph["objects"]["footprints"] if item["reference"] == "R1")
    assert r1["rotation_deg"] == 270.0
    pad = next(item for item in graph["objects"]["pads"]
               if item["reference"] == "R1" and item["number"] == "1")
    # Absolute world angle on the pad; zero once the footprint's own rotation is taken back out.
    assert pad["rotation_deg"] == 270.0
    assert pad["local_rotation_deg"] == 0.0
    # 0.8 wide x 0.6 tall in the library becomes 0.6 x 0.8 stood on end.
    width, height = _pad_world_extent(pad)
    assert (round(width, 6), round(height, 6)) == (0.6, 0.8)


def test_rotation_moves_a_pad_angle_by_the_delta_not_by_assignment(tmp_path: Path) -> None:
    """A pad that carries its own library angle must keep that offset across a pose change."""
    angled = PLACEMENT_BOARD.replace('(pad "1" smd rect (at -0.5 0) (size 0.8 0.6)',
                           '(pad "1" smd rect (at -0.5 0 45) (size 0.8 0.6)')
    assert angled != PLACEMENT_BOARD
    active = tmp_path / "angled.kicad_pcb"
    active.write_text(angled, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "rotate-delta")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"

    apply_pcb_placement_patch(
        str(workspace),
        [{"op": "rotate_footprint", "target": {"kicad_uuid": "fp-r"},
          "arguments": {"rotation_deg": 270.0}}], dry_run=False, run_drc=False)
    # pcbnew turns (at -0.5 0 45) on a footprint at 0 into (at -0.5 0 315) at 270: 45 - 0 + 270.
    assert '(pad "1" smd rect (at -0.5 0 315.0)' in candidate.read_text(encoding="utf-8")

    apply_pcb_placement_patch(
        str(workspace),
        [{"op": "rotate_footprint", "target": {"kicad_uuid": "fp-r"},
          "arguments": {"rotation_deg": 90.0}}], dry_run=False, run_drc=False)
    # 315 - 270 + 90 keeps the 45 degree library offset rather than assigning the new pose.
    assert '(pad "1" smd rect (at -0.5 0 135.0)' in candidate.read_text(encoding="utf-8")

    apply_pcb_placement_patch(
        str(workspace),
        [{"op": "rotate_footprint", "target": {"kicad_uuid": "fp-r"},
          "arguments": {"rotation_deg": 45.0}}], dry_run=False, run_drc=False)
    # Back to a world angle of 90 for the pad, and the footprint keeps its own 45.
    graph = read_pcb_graph(candidate)
    pad = next(item for item in graph["objects"]["pads"]
               if item["reference"] == "R1" and item["number"] == "1")
    assert pad["rotation_deg"] == 90.0 and pad["local_rotation_deg"] == 45.0


def test_returning_a_footprint_to_zero_drops_the_explicit_pad_angle(tmp_path: Path) -> None:
    """KiCad omits the field at world angle 0 rather than writing an explicit 0."""
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "rotate-zero")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"

    for rotation in (270.0, 0.0):
        apply_pcb_placement_patch(
            str(workspace),
            [{"op": "rotate_footprint", "target": {"kicad_uuid": "fp-r"},
              "arguments": {"rotation_deg": rotation}}], dry_run=False, run_drc=False)

    assert '(pad "1" smd rect (at -0.5 0)' in candidate.read_text(encoding="utf-8")


def test_occupancy_grid_and_congestion_delta_are_foreign_and_self_excluded() -> None:
    cell_mm, radius_mm = 2.0, 6.0
    mover, obstacle = _env_fp(), _env_fp()
    own = _envelope_cells(mover, _pose(10, 10), cell_mm)
    old_bbox = (9.0, 9.0, 11.0, 11.0)

    # Obstacle just outside the old neighborhood but inside the "onto" neighborhood.
    near = _build_occupancy_grid({"m": mover, "o": obstacle},
                                 {"m": _pose(10, 10), "o": _pose(10, 0)}, cell_mm)
    onto_bbox = (5.0, 5.0, 7.0, 7.0)
    assert _foreign_region_sum(near, own, old_bbox, cell_mm, radius_mm) == 0
    assert _congestion_delta(near, own, old_bbox, onto_bbox, cell_mm, radius_mm) > 0

    # Obstacle inside the old neighborhood but outside the "far" neighborhood.
    near_far = _build_occupancy_grid({"m": mover, "o": obstacle},
                                     {"m": _pose(10, 10), "o": _pose(5, 5)}, cell_mm)
    far_bbox = (19.0, 19.0, 21.0, 21.0)
    assert _foreign_region_sum(near_far, own, old_bbox, cell_mm, radius_mm) > 0
    assert _congestion_delta(near_far, own, old_bbox, far_bbox, cell_mm, radius_mm) < 0

    # Self-exclusion: a lone mover's own neighborhood holds zero foreign envelopes, while the raw
    # grid still contains the mover's own cells.
    alone = _build_occupancy_grid({"m": mover}, {"m": _pose(10, 10)}, cell_mm)
    assert _foreign_region_sum(alone, own, old_bbox, cell_mm, radius_mm) == 0
    assert sum(alone.values()) == len(own) > 0


def test_congestion_term_keeps_length_primary(tmp_path: Path) -> None:
    # M starts in empty space; any move toward T drags T's envelope into the neighborhood, so the
    # chosen (shortest) move carries a positive congestion delta. Length still wins.
    plan = plan_pad_distance_refinement(_net_board(tmp_path), clearance_mm=0.25,
                                        trust_region_mm=6.0, footprint_ids=["footprint:fp-m"])
    moves = {item["reference"]: item for item in plan["moved_footprints"]}
    assert "M1" in moves
    move = moves["M1"]
    assert move["to"][0] < move["from"][0]
    assert move["congestion_delta"] > 0
    assert plan["objective"]["improvement_mm"] > 0


def test_congestion_term_breaks_a_length_tie_toward_the_emptier_move(tmp_path: Path) -> None:
    # M(34,20), T(30,20). With a generous candidate budget the three co-minimal legal sites (each
    # 2.5 mm from T) are the axial (32.5,20) and the symmetric pair (30,22.5)/(30,17.5). O2/O3 sit
    # below T, so the lower site is the congested one and the upper site's neighborhood excludes
    # them entirely — the congestion term must pick (30,22.5).
    path = _net_board(tmp_path, [("O2", "fp-o2", 30, 12), ("O3", "fp-o3", 32, 12)],
                      t_at=(30, 20), m_at=(34, 20))
    plan = plan_pad_distance_refinement(path, clearance_mm=0.25, trust_region_mm=6.0,
                                        footprint_ids=["footprint:fp-m"],
                                        max_candidates_per_footprint=300)
    moves = {item["reference"]: item for item in plan["moved_footprints"]}
    assert "M1" in moves
    to = moves["M1"]["to"]
    assert to == [30.0, 22.5, 0.0], f"expected the emptiest (upper) tie site, got {to}"
    assert plan["congestion"]["delta_total"] < 0
    assert plan["objective"]["improvement_mm"] > 0


def test_refinement_reports_congestion_fields_on_the_plan_surface(tmp_path: Path) -> None:
    plan = plan_pad_distance_refinement(_board(tmp_path), clearance_mm=0.25, trust_region_mm=6.0,
                                        max_rounds=3)
    cong = plan["congestion"]
    assert cong["delta_total"] == pytest.approx(
        sum(item["congestion_delta"] for item in plan["moved_footprints"]), abs=1e-5)
    assert all("congestion_delta" in item for item in plan["moved_footprints"])


def test_congestion_term_works_without_a_board_outline(tmp_path: Path) -> None:
    plan = plan_pad_distance_refinement(_net_board(tmp_path, outline=False), clearance_mm=0.25,
                                        trust_region_mm=6.0, footprint_ids=["footprint:fp-m"])
    assert plan["success"]
    assert "congestion" in plan
