"""Plane fan-out rework (sc035hgs retro A3): dogbone vias, via sharing, loop-aware decoupling
vias, degraded long stubs and the high-speed via keepout.  Small inline boards, no DRC."""

from __future__ import annotations

from pathlib import Path

from kicad_auto_mcp.core.geometry import point_segment_distance
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_pcb_operations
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
    apply_pcb_operations(board, plan["operations"], dry_run=False, run_drc=False)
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
    cx, cy, half = px + 0.5, py - 1.45, 0.65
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


def test_a_courtyard_clearance_rule_opens_a_via_site_between_foreign_escapes(tmp_path: Path) -> None:
    # A 0.4 mm-pitch header row: GND between two signal pads whose escapes (0.12 mm wide) run
    # north and south.  At the 0.2 mm board clearance no via fits between those escapes; the footprint's
    # 0.15 mm courtyard rule (add_local_clearance_rule) does admit one, exactly as KiCad DRC does.
    footprint = pad_grid_footprint("J1", 10, 10, [("1", -0.4, 0, 2, "SIG1"), ("2", 0, 0, 1, "GND"),
                                                  ("3", 0.4, 0, 3, "SIG2")], size=0.23)
    footprint = footprint[:-1] + (' (fp_rect (start -1 -3) (end 1 0.6) (stroke (width 0.05) (type default))'
                                  ' (layer "F.CrtYd") (uuid "cy")))')
    escapes = "".join(f'(segment (start {x} {y0}) (end {x} {y1}) (width 0.12) (layer "F.Cu") (net {n}) (uuid "e{n}{y1}"))'
                      for x, n in ((9.6, 2), (10.4, 3)) for y0, y1 in ((10, 7.4), (10, 12.6)))
    board = gnd_plane_four_layer_board(tmp_path, footprint, escapes)
    rules = dict(PLANE_FANOUT_RULES, via_size_mm=0.3, via_drill_mm=0.15, track_width_mm=0.1, max_reach_mm=1.5)
    blocked = _rows(plan_plane_fanout(board, "GND", **rules))["J1.2"]
    assert blocked["status"] == "unserved"

    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "kicad_auto_local_clearance:J1"\n  (constraint clearance (min 0.15mm))\n'
        "  (condition \"A.intersectsCourtyard('J1') && B.intersectsCourtyard('J1')\"))\n", encoding="utf-8")
    row = _rows(plan_plane_fanout(board, "GND", **rules))["J1.2"]
    assert row["status"] == "planned"
    x, y = row["via_at"]
    assert abs(x - 10.0) < 1e-6 and 7.4 < y < 12.6


def test_a_fanout_via_keeps_min_hole_clearance_from_foreign_copper(tmp_path: Path) -> None:
    # A 0.3/0.15 mm via has a 0.075 mm ring: at 0.15 mm copper clearance a foreign track may
    # sit 0.225 mm from its drill, under the 0.25 mm hole clearance.  The track above the pad
    # admits the dogbone site by copper clearance only; the via must go elsewhere.
    tracks = [((10.9, 8), (10.9, 12)), ((9.25, 8), (9.25, 12)), ((8, 10.75), (12, 10.75)),
              ((8, 9.135), (12, 9.135))]
    board = gnd_plane_four_layer_board(
        tmp_path, pad_grid_footprint("R1", 10, 10, [("2", 0, 0, 1, "GND")]),
        *(f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.2) (layer "F.Cu") '
          f'(net 2) (uuid "t{i}"))' for i, (a, b) in enumerate(tracks)))
    plan = plan_plane_fanout(board, "GND", via_size_mm=0.3, via_drill_mm=0.15, clearance_mm=0.15,
                             min_hole_to_hole_mm=0.25, min_hole_clearance_mm=0.25,
                             edge_clearance_mm=0.5, track_width_mm=0.15)
    vias = [op["arguments"]["at"] for op in plan["operations"] if op["op"] == "add_via"]
    assert vias, plan["pads"]
    for at in vias:
        for a, b in tracks:
            assert point_segment_distance(tuple(at), a, b) - 0.1 >= 0.075 + 0.25 - 1e-6, (at, a, b)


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
