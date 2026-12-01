"""Plane fan-out rework (sc035hgs retro A3): dogbone vias, via sharing, loop-aware decoupling
vias, degraded long stubs and the high-speed via keepout.  Small inline boards, no DRC."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.core.geometry import point_segment_distance
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.pcb.pcb_layer_roles import classify_pcb_net_rows
from kicad_auto_mcp.pcb.pcb_plane_fanout import plan_plane_fanout
from kicad_auto_mcp.pcb.pcb_routing_invariants import find_via_in_pad_violations
from board_fixtures import (PLANE_FANOUT_NETS, PLANE_FANOUT_RULES, gnd_plane_four_layer_board,
                            pad_grid_footprint)

def _rows(plan: dict) -> dict[str, dict]:
    return {row["pad"]: row for row in plan["pads"]}


def test_via_may_touch_its_own_pad_and_passes_the_via_in_pad_invariant(tmp_path: Path) -> None:
    board = gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("R1", 10, 10, [("1", -1.0, 0, 2, "SIG1"), ("2", 0.5, 0, 1, "GND")]))
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES)
    row = _rows(plan)["R1.2"]
    assert row["status"] == "planned"
    # Dogbone: via centre ~R beyond the pad edge, closer than the old edge+R+clearance floor.
    assert row["stub_beyond_pad_mm"] < 0.3 + 0.2
    assert row["stub_width_mm"] == 0.5  # min(pad minor 0.6, 0.5)
    write_board_operations(board, plan["operations"])
    assert find_via_in_pad_violations(read_pcb_graph(board)) == []


def test_two_adjacent_same_net_pads_share_one_via(tmp_path: Path) -> None:
    board = gnd_plane_four_layer_board(tmp_path,
                   pad_grid_footprint("R1", 10, 10, [("1", -0.8, 0, 2, "SIG1"), ("2", 0.5, 0, 1, "GND")]),
                   pad_grid_footprint("R2", 10, 11.4, [("1", -0.8, 0, 3, "SIG2"), ("2", 0.5, 0, 1, "GND")]))
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES)
    rows = _rows(plan)
    assert plan["vias_planned"] == 1
    assert rows["R1.2"]["via_at"] == rows["R2.2"]["via_at"]
    assert rows["R1.2"]["via_shared_with"] == ["R2.2"]
    assert [op["op"] for op in plan["operations"]].count("add_via") == 1



def test_adjacent_decoupling_caps_each_get_their_own_via(tmp_path: Path) -> None:
    # Same geometry as the shared-via test, but both partners are +3V3: no sharing.
    board = gnd_plane_four_layer_board(tmp_path,
                   pad_grid_footprint("C1", 10, 10, [("1", -0.8, 0, 4, "+3V3"), ("2", 0.5, 0, 1, "GND")]),
                   pad_grid_footprint("C2", 10, 11.4, [("1", -0.8, 0, 4, "+3V3"), ("2", 0.5, 0, 1, "GND")]))
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES)
    rows = _rows(plan)
    assert plan["vias_planned"] == 2
    assert rows["C1.2"]["via_at"] != rows["C2.2"]["via_at"]
    assert not any("via_shared_with" in r or "joined_to" in r or "via_reused" in r
                   for r in rows.values())

def test_decoupling_via_goes_on_the_partner_via_side(tmp_path: Path) -> None:
    # C5: +3V3 pad at (9.5, 10), GND pad at (10.5, 10); the +3V3 via sits above (y = 9.0).
    board = gnd_plane_four_layer_board(tmp_path,
                   pad_grid_footprint("C5", 10, 10, [("1", -0.5, 0, 4, "+3V3"), ("2", 0.5, 0, 1, "GND")]),
                   '(via (at 9.5 9.0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 4) (uuid "v33"))')
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES)
    row = _rows(plan)["C5.2"]
    assert row["loop_target"] == {"kind": "partner_via", "at": [9.5, 9.0]}
    assert row["via_at"][1] < 10.0 - 0.3  # above the GND pad, facing the +3V3 via


def test_long_stub_is_degraded_and_high_speed_keepout_pushes_the_via(tmp_path: Path) -> None:
    # A 2 mm wide foreign B.Cu track under the pad: every legal via is > 1 mm beyond the pad.
    track = ('(segment (start 7 10) (end 13 10) (width 2.0) (layer "B.Cu") (net 2) (uuid "t-wide"))')
    board = gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("R1", 10, 10, [("1", -1.5, 0, 3, "SIG2"), ("2", 0, 0, 1, "GND")]),
                   track)
    row = _rows(plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES))["R1.2"]
    assert row["status"] == "degraded" and row["stub_beyond_pad_mm"] > 1.0

    # Pad at the left board edge, foreign pads above and below: the free dogbone goes right,
    # 0.985 mm from the MIPI_P centreline.  The 3w keepout (0.6 mm edge to edge) forbids that.
    pair = '(segment (start 2.6 5) (end 2.6 15) (width 0.2) (layer "F.Cu") (net 5) (uuid "t-hs"))'
    fence = [pad_grid_footprint("R3", 1.0, 9.2, [("1", 0, 0, 2, "SIG1")]), pad_grid_footprint("R4", 1.0, 10.8, [("1", 0, 0, 3, "SIG2")])]
    # A distant MIPI_P pad makes it a real board net the keepout resolver can name.
    hs_pad = pad_grid_footprint("J9", 18.0, 18.0, [("1", 0, 0, 5, "MIPI_P")])
    board = gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("R1", 1.0, 10, [("2", 0, 0, 1, "GND")]), *fence, pair, hs_pad)
    free = _rows(plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES))["R1.2"]
    assert abs(free["via_at"][0] - 2.6) - 0.3 - 0.1 < 0.6
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES, high_speed_keepout_nets=["MIPI_P"],
                             high_speed_keepout_exempt_nets=[])
    assert plan["high_speed_keepout"]["distance_mm"] == 0.6  # 3 x the 0.2 mm pair track
    kept = _rows(plan)["R1.2"]
    if kept["status"] == "unserved":
        assert "high_speed_keepout" in kept["blocked_by"]
    else:
        assert abs(kept["via_at"][0] - 2.6) - 0.3 - 0.1 >= 0.6 - 1e-6

    assert plan["high_speed_keepout"]["applied"] is True
    # By default the GND fan-out is exempt from the keepout and keeps the free dogbone.
    exempt = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES, high_speed_keepout_nets=["MIPI_P"])
    assert exempt["high_speed_keepout"]["applied"] is False
    assert _rows(exempt)["R1.2"]["via_at"] == free["via_at"]


def _via_keepout(uuid: str, x0: float, y0: float, x1: float, y1: float) -> str:
    return (f'(zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (uuid "{uuid}") (hatch edge 0.5) '
            '(keepout (tracks allowed) (vias not_allowed) (pads allowed) (copperpour allowed) '
            '(footprints allowed)) '
            f'(polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))))')


def test_stub_to_a_site_off_every_octilinear_ray_is_a_dogleg_never_any_angle(tmp_path: Path) -> None:
    # sc035hgs U1.5: the via went to a site 62.6 degrees off the pad on a straight stub.  Here
    # via keepouts leave one free window up and to the right of an off-grid pad centre that no
    # 0/45/90 ray from the pad crosses, so the only clean stub is a 45-degree dogleg.
    px, py = 10.000037, 10.00004
    # A rule area forbidding vias keeps a via out of it, not a clearance away: the window
    # admits via centres within 0.15 mm of its middle.
    cx, cy, half = px + 0.5, py - 1.45, 0.45
    keepouts = [_via_keepout("k-l", 0, 0, cx - half, 20), _via_keepout("k-r", cx + half, 0, 20, 20),
                _via_keepout("k-t", cx - half, 0, cx + half, cy - half),
                _via_keepout("k-b", cx - half, cy + half, cx + half, 20)]
    # A tall 0.5 x 1.0 pad (U1.5's shape): a straight stub leaves through its short top edge.
    pad = '(pad "2" smd rect (at 0 0) (size 0.5 1.0) (layers "F.Cu") (net 1 "GND") (uuid "R1-2"))'
    footprint = (f'(footprint "Test:R1" (layer "F.Cu") (uuid "fp-R1") (at {px} {py}) '
                 f'(property "Reference" "R1") (property "Value" "X") {pad})')
    board = gnd_plane_four_layer_board(tmp_path, footprint, *keepouts)
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES)
    row = _rows(plan)["R1.2"]
    assert row["status"] in ("planned", "degraded") and row["stub_segments"] == 2
    assert abs(row["via_at"][0] - cx) <= 0.15 + 1e-6 and abs(row["via_at"][1] - cy) <= 0.15 + 1e-6
    tracks = [op["arguments"] for op in plan["operations"] if op["op"] == "add_track"]
    for track in tracks:
        dx, dy = (abs(b - a) for a, b in zip(track["start"], track["end"]))
        assert dx < 1e-9 or dy < 1e-9 or abs(dx - dy) < 1e-9, track
    assert tracks[0]["start"] == [round(px, 4), round(py, 4)]
    assert tracks[-1]["end"] == row["via_at"]


def test_plane_stub_can_turn_around_copper_to_the_only_via_window(tmp_path: Path) -> None:
    # A foreign pad blocks the direct exit. Via-only rule areas leave a 0.2 mm window for
    # the via centre on the far side, forcing the stub to turn away and then come back.
    keepouts = [_via_keepout("left", 0, 0, 11.6, 20), _via_keepout("right", 12.4, 0, 20, 20),
                _via_keepout("top", 11.6, 0, 12.4, 9.6), _via_keepout("bottom", 11.6, 10.4, 12.4, 20)]
    pads = [("1", 0, 0, 1, "GND"), ("2", 1.5, 0, 2, "SIG1")]
    board = gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("J1", 9, 10, pads), *keepouts)
    plan = plan_plane_fanout(board, "GND", track_width_mm=0.2, max_reach_mm=4, **PLANE_FANOUT_RULES)
    row = _rows(plan)["J1.1"]
    assert row["status"] in {"planned", "degraded"}, row
    assert all(abs(a - b) <= 0.100001 for a, b in zip(row["via_at"], [12, 10]))
    assert row["stub_segments"] >= 3


def test_two_layer_board_fans_out_to_the_other_sides_pour(tmp_path: Path) -> None:
    # 2026-10-31 2-layer run: no layer is a plane, so plane fan-out always refused the GND net.
    board = tmp_path / "two.kicad_pcb"
    board.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
''' + PLANE_FANOUT_NETS + pad_grid_footprint(
        "R1", 10, 10, [("1", -1.0, 0, 2, "SIG1"), ("2", 0.5, 0, 1, "GND")]) + '''
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "z-gnd") (hatch edge 0.5)
    (connect_pads (clearance 0.2)) (min_thickness 0.25)
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))
  (gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e"))
)
''', encoding="utf-8")
    rows, _ = classify_pcb_net_rows(read_pcb_graph(board))
    ground = next(row for row in rows if row["net_name"] == "GND")
    # The workflow may fan out to this pour even though both layers still allow signal traces.
    assert ground["fanout_layers"] == ["B.Cu"] and ground["plane_mode"] == "power_track"
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES)
    assert plan["success"] is True, plan
    assert _rows(plan)["R1.2"]["status"] == "planned"


def test_a_via_the_seal_check_refuses_is_moved_and_one_that_keeps_sealing_is_dropped(tmp_path: Path) -> None:
    board = gnd_plane_four_layer_board(tmp_path, pad_grid_footprint("R1", 10, 10, [("1", -1.0, 0, 2, "SIG1"), ("2", 0.5, 0, 1, "GND")]))
    sig = next(p["object_id"] for p in read_pcb_graph(board)["objects"]["pads"] if p["number"] == "1")
    sites: list[list[float]] = []

    def refuse_first(groups: list[list[dict]]) -> list[dict]:
        sites.append(next(op["arguments"]["at"] for op in groups[0] if op["op"] == "add_via"))
        return [{"group": 0, "pad_id": sig}] if len(sites) == 1 else []

    row = _rows(plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES, seal_check=refuse_first))["R1.2"]
    assert row["status"] == "planned" and row["seal_avoided"] == ["R1.1"]
    assert row["via_at"] == sites[1] != sites[0]

    always = _rows(plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES,
                                     seal_check=lambda groups: [{"group": 0, "pad_id": sig}]))["R1.2"]
    assert always == {"pad": "R1.2", "status": "unserved", "reason": "seals_pad", "would_seal": ["R1.1"]}


def test_a_via_in_a_fine_pitch_neighbours_escape_moves_beside_the_row_on_a_pad_edge_leg(
        tmp_path: Path) -> None:
    # sc035hgs C-109J: the DOVDD via on J2.22 sat right above its pad, in the way MCLK leaves
    # J2.21 (0.5 mm pitch).  The hand fix: a stub straight up past the pad edge by the clearance,
    # then 45 degrees to a via beside the row.  Here GND is J2.22, SIG1 (MCLK) J2.21 with its
    # partner far below, and a +3V3 track under the row keeps every via above it.
    from kicad_auto_mcp.pcb.pcb_routing_engine import seal_check

    pads = " ".join(f'(pad "{n}" smd rect (at {dx} 0) (size 0.3 1.0) (layers "F.Cu") (net {net} "{name}") '
                    f'(uuid "J2-{n}"))' for n, dx, net, name in
                    (("20", -0.75, 3, "SIG2"), ("21", -0.25, 2, "SIG1"), ("22", 0.25, 1, "GND"),
                     ("23", 0.75, 4, "+3V3")))
    connector = (f'(footprint "Test:J2" (layer "F.Cu") (uuid "fp-J2") (at 10 10) '
                 f'(property "Reference" "J2") (property "Value" "X") {pads})')
    board = gnd_plane_four_layer_board(
        tmp_path, connector, pad_grid_footprint("R9", 10, 16, [("1", 0, 0, 2, "SIG1")]),
        '(segment (start 5 11) (end 15 11) (width 0.2) (layer "F.Cu") (net 4) (uuid "v33"))')
    graph = read_pcb_graph(board)
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES, seal_check=lambda groups: seal_check(
        board, graph, groups, rules=PLANE_FANOUT_RULES["rules"], mode="pin_access", timeout_s=60.0))
    row = _rows(plan)["J2.22"]
    assert row["status"] in ("planned", "degraded"), row
    # Out of MCLK's corridor: straight up from J2.21's top edge, 0.3 mm (escape half-width and
    # clearance) plus the via's radius clear of it.
    assert point_segment_distance(tuple(row["via_at"]), (9.75, 9.5), (9.75, 9.0)) >= 0.6 - 1e-6, row
    tracks = [op["arguments"] for op in plan["operations"] if op["op"] == "add_track"]
    assert len(tracks) == 2, tracks
    up, leg = tracks
    assert up["start"][0] == up["end"][0] == 10.25 and up["end"][1] < 10.0 - 0.5, up
    dx, dy = (abs(b - a) for a, b in zip(leg["start"], leg["end"]))
    assert abs(dx - dy) < 1e-6 and leg["end"][0] > 10.25, leg


@pytest.mark.kicad
def test_a_fanout_beside_a_higher_clearance_netclass_passes_the_rules_gate_and_kicad_drc(
        tmp_path: Path) -> None:
    # sc035hgs C-109J: GND dogbones planned at Default's clearance sat 0.128 mm from DP_CSI_*
    # copper whose class asks 0.1778 mm, and KiCad DRC refused the apply.  The engine judges the
    # fan-out under the project rules, store_plan's gate checks the plan once more, and KiCad DRC
    # (the final judge) accepts what both passed.
    import json
    from unittest.mock import patch

    from kicad_auto_mcp.core.geometry import segment_distance
    from kicad_auto_mcp.pcb.pcb_generation import create_workspace
    from kicad_auto_mcp.pcb.pcb_plan_apply import plan_fanout
    from kicad_auto_mcp.tools.pcb_workspace_tools import (fanout_pcb_workspace_plane_vias,
                                                        plan_pcb_plane_fanout)

    # SIG2 pads above, below and left of the GND pad; a SIG1 track ends 0.85 mm to its right.
    # The straight dogbone to the right sits 0.24 mm from SIG1, a dogleg just above it 0.257.
    signal = (11.25, 10.0), (13.0, 10.0)
    board = gnd_plane_four_layer_board(
        tmp_path, pad_grid_footprint("R1", 10, 10, [("2", 0, 0, 1, "GND")]),
        *(pad_grid_footprint(ref, x, y, [("1", 0, 0, 3, "SIG2")])
          for ref, x, y in (("R2", 10, 9.2), ("R3", 10, 10.8), ("R4", 9.2, 10))),
        '(segment (start 11.25 10) (end 13 10) (width 0.2) (layer "F.Cu") (net 2) (uuid "sig1"))')
    # The plane is filled, so a new via lands in copper (the refill itself is KiCad IPC's).
    plane = "(polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))"
    board.write_text(board.read_text().replace(plane, plane[:-1] + ' (filled_polygon (layer "In1.Cu")'
                                               ' (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))'),
                     encoding="utf-8")

    def project(signal_clearance: float) -> None:
        classes = [{"name": name, "clearance": clearance, "track_width": 0.2, "via_diameter": 0.6,
                    "via_drill": 0.3} for name, clearance in (("Default", 0.15), ("DP", signal_clearance))]
        board.with_suffix(".kicad_pro").write_text(json.dumps({
            "meta": {"filename": "fanout.kicad_pro", "version": 3},
            "net_settings": {"classes": classes,
                             "netclass_patterns": [{"netclass": "DP", "pattern": "SIG1"}]}}),
            encoding="utf-8")

    def gaps(vias: list[tuple[tuple[float, float], float]],
             tracks: list[tuple[tuple[float, float], tuple[float, float], float]]) -> list[float]:
        return [point_segment_distance(at, *signal) - 0.1 - size / 2 for at, size in vias] + \
            [segment_distance(a, b, *signal) - 0.1 - width / 2 for a, b, width in tracks]

    # Under Default's rule for SIG1 the planner takes the straight dogbone.
    project(0.15)
    loose = plan_fanout(board, net_name="GND", via_size_mm=None, via_drill_mm=None,
                        track_width_mm=None, max_reach_mm=2.0, pad_aliases=None, cluster_mm=1.5,
                        degraded_stub_mm=1.0, high_speed_keepout=None)["operations"]
    assert min(gaps([(tuple(op["arguments"]["at"]), op["arguments"]["size_mm"]) for op in loose
                     if op["op"] == "add_via"],
                    [(tuple(op["arguments"]["start"]), tuple(op["arguments"]["end"]),
                      op["arguments"]["width_mm"]) for op in loose if op["op"] == "add_track"])) < 0.25

    project(0.25)
    workspace = create_workspace(board, tmp_path / "runs", "netclass")["workspace"]
    candidate = Path(workspace) / "candidate.kicad_pcb"
    planned = plan_pcb_plane_fanout(str(candidate), "GND")
    assert planned["plan"]["applicable_when_planned"], planned
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones",
               return_value={"success": True, "provider": "kicad-ipc", "zone_count": 1,
                             "filled_zone_count": 1, "filled_polygon_count": 1}):
        applied = fanout_pcb_workspace_plane_vias(workspace, planned["plan"]["plan_id"],
                                                  dry_run=False, response_profile="full")
    assert applied["status"] == "committed", applied
    objects = read_pcb_graph(candidate)["objects"]
    vias = [((via["position"]["x_mm"], via["position"]["y_mm"]), via["size_mm"])
            for via in objects["vias"] if via["net"] == 1]
    tracks = [((t["start"]["x_mm"], t["start"]["y_mm"]), (t["end"]["x_mm"], t["end"]["y_mm"]),
               t["width_mm"]) for t in objects["tracks"] if t["net"] == 1]
    assert vias and tracks
    assert min(gaps(vias, tracks)) >= 0.25 - 1e-6


def test_a_pad_starved_by_an_earlier_via_s_drill_spacing_is_served_on_a_retry(
        tmp_path: Path) -> None:
    # rec12 (fixtures/rec12_fanout/README.md): C4.1 went first and its via took the drill
    # spacing of every U3.3 site; with U3.3 first, C4.1 still has a site below.
    fixture = Path(__file__).parent / "fixtures" / "rec12_fanout"
    for name in ("u3-c4.kicad_pcb", "u3-c4.kicad_pro"):
        (tmp_path / name).write_bytes((fixture / name).read_bytes())
    plan = plan_plane_fanout(tmp_path / "u3-c4.kicad_pcb", "+5V", **PLANE_FANOUT_RULES,
                             high_speed_keepout_nets=["/CAN_H", "/CAN_L"])
    rows = _rows(plan)
    assert (rows["U3.3"]["status"], rows["C4.1"]["status"]) == ("planned", "planned")
