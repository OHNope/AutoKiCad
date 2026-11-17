"""Differential-pair special routes through ``plan_pcb_special_routes`` (the engine's pair
router: lane fan-outs, a coupled body at the target pitch, bumps for skew)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb import pcb_routing, pcb_special_routing
from kicad_auto_mcp.pcb.pcb_pair_routing import independent_escape_allowed
from kicad_auto_mcp.pcb.pcb_routing_policy import preflight_differential_pair_declarations
from kicad_auto_mcp.pcb.pcb_special_routing import plan_special_routes
from kicad_auto_mcp.core.hash_utils import file_sha256
from board_fixtures import CAN_SKEW, skew_window


def test_failure_reason_helper_replaces_json_null_with_bounded_reason() -> None:
    assert pcb_routing.failure_reason_or_default(
        {"failure_reason": None, "failure_evidence": {"reason": "corridor sealed"}},
        "pair leg failed",
    ) == "corridor sealed"
    assert pcb_routing.failure_reason_or_default(
        {"failure_reason": "provider explanation"}, "pair leg failed"
    ) == "provider explanation"


def diff_pair_board() -> str:
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 3 "D_P") (net 4 "D_N")
      (footprint "Test:Pair" (layer "F.Cu") (uuid "fp-pos")
        (property "Reference" "J1") (property "Value" "Pair")
        (pad "1" smd rect (at 5 4.5) (size 0.3 0.3) (layers "F.Cu") (net 3 "D_P") (uuid "pos-a"))
        (pad "2" smd rect (at 15 4.5) (size 0.3 0.3) (layers "F.Cu") (net 3 "D_P") (uuid "pos-b"))
        (pad "3" smd rect (at 5 5.5) (size 0.3 0.3) (layers "F.Cu") (net 4 "D_N") (uuid "neg-a"))
        (pad "4" smd rect (at 15 5.5) (size 0.3 0.3) (layers "F.Cu") (net 4 "D_N") (uuid "neg-b")))
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def test_differential_pair_routes_as_a_rigid_corridor(tmp_path: Path) -> None:
    board = tmp_path / "pair.kicad_pcb"
    board.write_text(diff_pair_board(), encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v1",
               "profile_id": "usb-pair", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1,
               "skew": skew_window(0.1), "escape_radius_mm": 1.5,
               "minimum_track_width_mm": 0.2}
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    plan = plan_special_routes(board, profile, groups, 0.2, 0.2,
                               grid_mm=0.1, layer="F.Cu", allow_vias=False)
    assert plan["success"], plan
    assert plan["operations"], "the pair must emit copper"
    assert plan["metrics"]["skew_mm"] == 0.0, plan["metrics"]
    spacing = plan["routing"]["spacing"]
    assert abs(spacing["minimum_mm"] - 0.5) < 1e-6, spacing
    assert all(check["pass"] for check in plan["constraint_checks"]), plan["constraint_checks"]


def test_differential_pair_requires_evidence_and_target_spacing(tmp_path: Path) -> None:
    board = tmp_path / "pair.kicad_pcb"
    board.write_text(diff_pair_board(), encoding="utf-8")
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    with pytest.raises(ValueError, match="evidence_refs"):
        plan_special_routes(board, {"schema_version": "special_routing_profile.v1",
                                    "profile_id": "x", "kind": "differential_pair", "coupling": "continuous",
                                    "evidence_refs": [], "skew": skew_window(0.1)},
                            groups, 0.2, 0.2)


def test_independent_fallback_comes_from_coupling_not_evidence_wording(tmp_path: Path) -> None:
    disclaims = [{"source": "fixture", "note": "the original was not continuously coupled"}]
    claims = [{"source": "fixture", "note": "routed coupled end to end"}]
    assert not independent_escape_allowed({"coupling": "continuous", "evidence_refs": disclaims})
    assert independent_escape_allowed({"coupling": "independent_fallback_allowed",
                                        "evidence_refs": claims})

    board = tmp_path / "pair.kicad_pcb"
    board.write_text(diff_pair_board(), encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v1", "profile_id": "can",
               "kind": "differential_pair", "evidence_refs": disclaims, "skew": skew_window(1.0),
               "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1}
    with pytest.raises(ValueError, match="profile.coupling must be"):
        plan_special_routes(board, profile, [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]],
                            0.2, 0.2)
    with pytest.raises(ValueError, match=r"declared_pairs\[0\].profile.coupling must be"):
        preflight_differential_pair_declarations([{"nets": ["D_P", "D_N"], "profile": profile}])


def test_multipad_differential_pair_routes_explicit_matched_leg(tmp_path: Path) -> None:
    board = tmp_path / "pair-v2.kicad_pcb"
    board.write_text(diff_pair_board(), encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v2",
               "profile_id": "usb-pair-v2", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1,
               "skew": skew_window(0.1), "escape_radius_mm": 1.5,
               "minimum_track_width_mm": 0.2,
               "pair_nodes": [
                   {"positive_pad_id": "pad:pos-a", "negative_pad_id": "pad:neg-a"},
                   {"positive_pad_id": "pad:pos-b", "negative_pad_id": "pad:neg-b"},
               ],
               "pair_legs": [[0, 1]]}
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    plan = plan_special_routes(board, profile, groups, 0.2, 0.2,
                               grid_mm=0.1, layer="F.Cu", allow_vias=False)
    assert plan["success"], plan
    # One leg is one coupled pair route.
    assert plan["routing"]["router"] == "routing-engine.pair"
    assert plan["operations"]


def test_multipad_differential_pair_routes_duplicate_bridge_before_trunk(tmp_path: Path) -> None:
    board = tmp_path / "pair-v2-bridge.kicad_pcb"
    board.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 3 "D_P") (net 4 "D_N")
      (footprint "Test:Pair" (layer "F.Cu") (uuid "fp-j1")
        (property "Reference" "J1") (property "Value" "Pair")
        (pad "P0" smd rect (at 5 4) (size 0.3 0.3) (layers "F.Cu") (net 3 "D_P") (uuid "p0"))
        (pad "N0" smd rect (at 5 4.5) (size 0.3 0.3) (layers "F.Cu") (net 4 "D_N") (uuid "n0"))
        (pad "P1" smd rect (at 5 5) (size 0.3 0.3) (layers "F.Cu") (net 3 "D_P") (uuid "p1"))
        (pad "N1" smd rect (at 5 5.5) (size 0.3 0.3) (layers "F.Cu") (net 4 "D_N") (uuid "n1")))
      (footprint "Test:Sink" (layer "F.Cu") (uuid "fp-u1")
        (property "Reference" "U1") (property "Value" "Sink")
        (pad "P2" smd rect (at 15 4.25) (size 0.3 0.3) (layers "F.Cu") (net 3 "D_P") (uuid "p2"))
        (pad "N2" smd rect (at 15 4.75) (size 0.3 0.3) (layers "F.Cu") (net 4 "D_N") (uuid "n2")))
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))''', encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v2",
               "profile_id": "usb-bridge-trunk-v2", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.45, "spacing_tolerance_mm": 0.05,
               "skew": skew_window(1.0), "escape_radius_mm": 1.5,
               "minimum_track_width_mm": 0.2,
               "pair_nodes": [
                   {"positive_pad_id": "pad:p0", "negative_pad_id": "pad:n0"},
                   {"positive_pad_id": "pad:p1", "negative_pad_id": "pad:n1"},
                   {"positive_pad_id": "pad:p2", "negative_pad_id": "pad:n2"}],
               "pair_legs": [[0, 1], [1, 2]]}
    groups = [["pad:p0", "pad:p1", "pad:p2"], ["pad:n0", "pad:n1", "pad:n2"]]
    plan = plan_special_routes(board, profile, groups, 0.2, 0.2,
                               grid_mm=0.1, layer="F.Cu", allow_vias=False)
    assert plan["success"], plan
    assert plan["routing"]["kind"] == "differential_pair_v2"
    assert plan["routing"]["metrics"]["leg_count"] == 2
    assert all(check["pass"] for check in plan["constraint_checks"]), plan["constraint_checks"]


def test_special_route_ripup_preserves_partial_multi_pad_net(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = {"objects": {
        "pads": [
            {"object_id": "p0", "net": 7},
            {"object_id": "p1", "net": 7},
            {"object_id": "p2", "net": 7},
        ],
        "tracks": [{"object_id": "segment:old", "kicad_uuid": "old", "net": 7},
                   {"object_id": "segment:foreign", "kicad_uuid": "foreign", "net": 0}],
        "vias": [{"object_id": "via:old", "kicad_uuid": "old-via", "net": 7}],
        "zones": [],
    }}
    monkeypatch.setattr(pcb_special_routing, "read_pcb_graph", lambda _board: graph)

    partial = pcb_special_routing._special_route_ripup_operations(
        Path("fixture.kicad_pcb"), [["p0", "p1"]],
    )
    assert partial == []

    complete = pcb_special_routing._special_route_ripup_operations(
        Path("fixture.kicad_pcb"), [["p0", "p1", "p2"]],
    )
    assert {operation["op"] for operation in complete} == {"remove_track", "remove_via"}
    # Only the pair's own copper is cleaned; a foreign net's track is never ripped.
    assert {operation["target"]["object_id"] for operation in complete} == {
        "segment:old", "via:old"}


def test_pair_centerline_hides_only_target_net_copper() -> None:
    graph = {"objects": {
        "tracks": [
            {"object_id": "target", "net": 7},
            {"object_id": "foreign", "net": 99},
        ],
        "vias": [{"object_id": "target-via", "net": 7}],
    }}
    filtered = pcb_routing.graph_without_net_copper(graph, {7})
    assert [item["object_id"] for item in filtered["objects"]["tracks"]] == ["foreign"]
    assert filtered["objects"]["vias"] == []


def _escape_pad(n: str, x: float, y: float, net: int | None = None, name: str | None = None,
                size: tuple[float, float] = (0.3, 1.15)) -> str:
    nstr = f'(net {net} "{name}")' if net is not None else ""
    return (f'(pad "{n}" smd rect (at {x} {y}) (size {size[0]} {size[1]}) '
            f'(layers "F.Cu") (uuid "pad-{n}") {nstr})')


def _escape_board(far: list[str] | None = None, top: float = -5, bottom: float = 8) -> str:
    """A J1-like fine-pitch escape: a single row of 0.5 mm pitch pads with the
    differential pair on two adjacent pins between SH pads (0.2 mm edge gaps),
    spreading to a far pair (by default in the same orientation at 0.8 mm)."""
    far = far if far is not None else [_escape_pad("P2", 15.6, 6.0, net=2, name="D_P"),
                                       _escape_pad("N2", 16.4, 6.0, net=3, name="D_N")]
    body = "\n      ".join([
        _escape_pad("sh1", -0.75, 0.0, net=1, name="SH"),
        _escape_pad("P", -0.25, 0.0, net=2, name="D_P"),
        _escape_pad("N", 0.25, 0.0, net=3, name="D_N"),
        _escape_pad("sh2", 0.75, 0.0, net=1, name="SH"),
        *far,
    ])
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "SH") (net 2 "D_P") (net 3 "D_N")
  (footprint "Test:Pair" (layer "F.Cu") (uuid "fp-esc")
    (property "Reference" "J1") (property "Value" "Pair")
      {body})
  (gr_line (start -5 {top}) (end 25 {top}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 25 {top}) (end 25 {bottom}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 25 {bottom}) (end -5 {bottom}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start -5 {bottom}) (end -5 {top}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def _escape_plan(tmp_path: Path, neck_width_mm: float, escape_radius_mm: float,
                 board_text: str | None = None, skew_window_mm: float = 0.5) -> dict:
    board = tmp_path / "escape.kicad_pcb"
    board.write_text(board_text or _escape_board(), encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v1",
               "profile_id": "j1-pair", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.8, "spacing_tolerance_mm": 0.1,
               "skew": skew_window(skew_window_mm), "minimum_track_width_mm": neck_width_mm,
               "escape_radius_mm": escape_radius_mm}
    groups = [["pad:pad-P", "pad:pad-P2"], ["pad:pad-N", "pad:pad-N2"]]
    return plan_special_routes(board, profile, groups, 0.2, 0.2,
                               grid_mm=0.1, layer="F.Cu", allow_vias=False)


def _assert_clears_sh_pads(tracks: list[dict]) -> None:
    for track in tracks:
        for x in (-0.75, 0.75):
            gap = _pad_gap(track["start"], track["end"], (x, 0.0), (0.3, 1.15))
            assert gap - track["width_mm"] / 2 >= 0.2 - 1e-6, track


@pytest.mark.parametrize("positive_on_top", [True, False])
def test_a_right_angle_far_pair_lands_each_lane_on_its_own_pad(
        tmp_path: Path, positive_on_top: bool) -> None:
    # The far pads stand on a vertical axis, at right angles to the near row, so the
    # lanes have to enter them horizontally -- P on P2 and N on N2, whichever of the
    # two is on top.  A quarter turn of a 0.8 mm-pitch pair puts about 1.3 mm more
    # on the outer lane, hence the skew allowance.
    p_y, n_y = (-0.4, 0.4) if positive_on_top else (0.4, -0.4)
    far = [_escape_pad("P2", 16.0, p_y, net=2, name="D_P", size=(1.15, 0.3)),
           _escape_pad("N2", 16.0, n_y, net=3, name="D_N", size=(1.15, 0.3))]
    plan = _escape_plan(tmp_path, 0.2, 1.0, _escape_board(far), skew_window_mm=1.5)
    assert plan["success"], plan.get("failure_reason")
    tracks = [op["arguments"] for op in plan["operations"] if op["op"] == "add_track"]
    assert _lane_is_simple_path(tracks, 2, (-0.25, 0.0), (16.0, p_y))
    assert _lane_is_simple_path(tracks, 3, (0.25, 0.0), (16.0, n_y))
    _assert_clears_sh_pads(tracks)
    assert all(check["pass"] for check in plan["constraint_checks"]), plan["constraint_checks"]


def test_a_sharp_turn_beside_the_pads_keeps_both_lanes_from_folding(tmp_path: Path) -> None:
    # The far pair sits 1.5 mm to the side of and 2.5 mm below the fine-pitch row, so
    # the pair turns inside both escape regions.  Each lane must still run as one
    # simple path from its pad to its pad: an inner lane that doubles back at a turn
    # is not a route.
    far = [_escape_pad("P2", 1.1, 2.5, net=2, name="D_P"),
           _escape_pad("N2", 1.9, 2.5, net=3, name="D_N")]
    plan = _escape_plan(tmp_path, 0.2, 1.0, _escape_board(far))
    assert plan["success"], plan.get("failure_reason")
    tracks = [op["arguments"] for op in plan["operations"] if op["op"] == "add_track"]
    assert _lane_is_simple_path(tracks, 2, (-0.25, 0.0), (1.1, 2.5)), tracks
    assert _lane_is_simple_path(tracks, 3, (0.25, 0.0), (1.9, 2.5)), tracks
    _assert_clears_sh_pads(tracks)
    assert all(check["pass"] for check in plan["constraint_checks"]), plan["constraint_checks"]


def _lane_is_simple_path(tracks: list[dict], net: int, start: tuple[float, float],
                         end: tuple[float, float]) -> bool:
    """Whether the net's tracks form one path from `start` to `end` that never turns
    back by more than 90 degrees and never touches itself away from its joints."""
    key = lambda p: (round(p[0], 4), round(p[1], 4))  # noqa: E731
    pieces = [(key(t["start"]), key(t["end"])) for t in tracks
              if t["net"] == net and key(t["start"]) != key(t["end"])]
    ends = {key(start), key(end)}
    degree: dict[tuple[float, float], int] = {}
    for piece in pieces:
        for point in piece:
            degree[point] = degree.get(point, 0) + 1
    if any(degree.get(point) != 1 for point in ends) or any(
            count != 2 for point, count in degree.items() if point not in ends):
        return False
    for i, a in enumerate(pieces):
        for b in pieces[i + 1:]:
            shared = set(a) & set(b)
            if shared:
                joint = shared.pop()
                out_a = [q - j for q, j in zip(a[0] if a[1] == joint else a[1], joint)]
                out_b = [q - j for q, j in zip(b[0] if b[1] == joint else b[1], joint)]
                if out_a[0] * out_b[0] + out_a[1] * out_b[1] > 1e-9:
                    return False
            elif _segments_touch(a, b):
                return False
    return True


def _segments_touch(a: tuple, b: tuple) -> bool:
    def side(p, q, r) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    if (side(*a, b[0]) * side(*a, b[1]) < 0) and (side(*b, a[0]) * side(*b, a[1]) < 0):
        return True
    return _segment_gap(list(a[0]), list(a[1]), list(b[0]), list(b[1])) < 1e-6


def _segment_gap(a: list[float], b: list[float], p: list[float], q: list[float]) -> float:
    """Distance between two segments that do not cross."""
    def point(x: list[float], s: list[float], e: list[float]) -> float:
        dx, dy = e[0] - s[0], e[1] - s[1]
        t = max(0.0, min(1.0, ((x[0] - s[0]) * dx + (x[1] - s[1]) * dy) / (dx * dx + dy * dy)))
        return math.hypot(x[0] - s[0] - t * dx, x[1] - s[1] - t * dy)
    return min(point(a, p, q), point(b, p, q), point(p, a, b), point(q, a, b))


def _pad_gap(a: list[float], b: list[float], centre: tuple[float, float],
             size: tuple[float, float]) -> float:
    """Distance from a segment to a rectangular pad (0 when it enters the pad)."""
    x0, x1 = centre[0] - size[0] / 2, centre[0] + size[0] / 2
    y0, y1 = centre[1] - size[1] / 2, centre[1] + size[1] / 2
    mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]
    if any(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in (a, b, mid)):
        return 0.0
    corners = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
    return min(_segment_gap(a, b, corners[i], corners[(i + 1) % 4]) for i in range(4))


def test_pair_keeps_a_neighbouring_netclass_clearance(tmp_path: Path) -> None:
    # An HV track runs 0.55 mm (edge) below the pair's straight path: legal at the
    # 0.2 mm Default clearance, not at the HV class's 0.8 mm.
    board = tmp_path / "pair.kicad_pcb"
    hv_track = ('(segment (start 9 4.0) (end 11 4.0) (width 0.2) (layer "F.Cu") '
                '(net 5) (uuid "hv"))\n      (footprint "Test:HV" (layer "F.Cu") (uuid "fp-hv") '
                '(property "Reference" "J9") (pad "1" smd rect (at 18 9) (size 0.3 0.3) '
                '(layers "F.Cu") (net 5 "HV") (uuid "hv-pad"))))')
    board.write_text(diff_pair_board()[:-1].replace(
        '(net 4 "D_N")', '(net 4 "D_N") (net 5 "HV")', 1) + "\n      " + hv_track,
        encoding="utf-8")
    classes = [{"name": "Default", "clearance": 0.2, "track_width": 0.2,
                "via_diameter": 0.6, "via_drill": 0.3},
               {"name": "HV", "clearance": 0.8, "track_width": 0.2,
                "via_diameter": 0.6, "via_drill": 0.3}]
    board.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": {
        "classes": classes, "netclass_patterns": [{"netclass": "HV", "pattern": "HV"}]}}),
        encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v1",
               "profile_id": "usb-pair", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1,
               "skew": skew_window(0.5), "escape_radius_mm": 1.5,
               "minimum_track_width_mm": 0.2}
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    plan = plan_special_routes(board, profile, groups, 0.2, 0.2,
                               grid_mm=0.1, layer="F.Cu", allow_vias=False)
    assert plan["success"], plan.get("failure_reason")
    for op in plan["operations"]:
        arguments = op["arguments"]
        if op["op"] == "add_track":
            gap = _segment_gap(arguments["start"], arguments["end"], [9, 4.0], [11, 4.0])
            assert gap - (arguments["width_mm"] + 0.2) / 2 >= 0.8 - 1e-6, op


def test_escape_neckdown_validation_is_fail_closed(tmp_path: Path) -> None:
    board = tmp_path / "escape.kicad_pcb"
    board.write_text(_escape_board(), encoding="utf-8")
    groups = [["pad:pad-P", "pad:pad-P2"], ["pad:pad-N", "pad:pad-N2"]]
    # escape_radius_mm present but no legal neck width -> refused at validation.
    bad_profile = {"schema_version": "special_routing_profile.v1", "profile_id": "x",
                   "kind": "differential_pair", "coupling": "continuous", "evidence_refs": [{"source": "fixture"}],
                   "target_spacing_mm": 0.8, "spacing_tolerance_mm": 0.1,
                   "skew": skew_window(0.5), "escape_radius_mm": 1.5}
    with pytest.raises(ValueError, match="minimum_track_width_mm"):
        plan_special_routes(board, bad_profile, groups, 0.2, 0.2,
                            grid_mm=0.1, layer="F.Cu", allow_vias=False)


def test_a_hand_written_topology_is_refused_with_the_fix(tmp_path: Path) -> None:
    board = tmp_path / "topology.kicad_pcb"
    board.write_text(diff_pair_board(), encoding="utf-8")
    profile = {**_wall_profile(), "topology": {"max_backtracks": 0}}
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]

    with pytest.raises(ValueError, match="`topology` was removed"):
        plan_special_routes(board, profile, groups, 0.2, 0.2,
                            grid_mm=0.1, layer="F.Cu", allow_vias=False)


@pytest.mark.parametrize("search", [{"allow_diagonal": False},
                                    {"topology_strategy": "euclidean_mst"}])
def test_a_pair_refuses_search_options_it_has_no_meaning_for(tmp_path: Path, search: dict) -> None:
    from kicad_auto_mcp.tools.pcb_route_execution_tools import plan_pcb_special_routes

    board = tmp_path / "pair.kicad_pcb"
    board.write_text(diff_pair_board(), encoding="utf-8")
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]

    plan = plan_pcb_special_routes(str(board), _wall_profile(), groups, track_width_mm=0.2,
                                   clearance_mm=0.2, layer="F.Cu", allow_vias=False,
                                   search={"grid_mm": 0.1, **search})

    assert plan["success"] is False and plan["error_code"] == "invalid_request", plan
    assert f"search.{next(iter(search))}" in plan["message"]


def test_reference_board_is_a_hash_bound_feasibility_floor(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board = tmp_path / "source.kicad_pcb"
    reference = tmp_path / "reference.kicad_pcb"
    source_text = diff_pair_board()
    board.write_text(source_text, encoding="utf-8")
    reference.write_text(source_text[:-1] + '''
      (segment (start 5 4.5) (end 15 4.5) (width 0.2) (layer "F.Cu") (net 3) (uuid "ref-pos"))
      (segment (start 5 5.5) (end 15 5.5) (width 0.2) (layer "F.Cu") (net 4) (uuid "ref-neg")))''',
                     encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v2",
               "profile_id": "reference-floor", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1,
               "skew": skew_window(0.1),
               "pair_nodes": [
                   {"positive_pad_id": "pad:pos-a", "negative_pad_id": "pad:neg-a"},
                   {"positive_pad_id": "pad:pos-b", "negative_pad_id": "pad:neg-b"}],
               "pair_legs": [[0, 1]],
               "reference_board": {
                   "path": str(reference),
                   "sha256": file_sha256(reference),
               }}
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]

    def no_solver(*args, **kwargs):
        return {"success": False, "status": "not_found",
                "failure_kind": "geometry", "failure_reason": "fixture solver failure",
                "operations": [], "context": {"board_hash": ""}}

    monkeypatch.setattr(pcb_special_routing, "route_differential_pair_profile", no_solver)
    plan = plan_special_routes(board, profile, groups, 0.2, 0.2,
                               grid_mm=0.1, layer="F.Cu", allow_vias=False)
    assert plan["success"], plan
    assert plan["candidate_selection"]["selected"] == "reference_board"
    assert plan["routing"]["reference_baseline"]["sha256"] == profile["reference_board"]["sha256"]
    assert plan["metrics"]["lengths_mm"] == pytest.approx([10.0, 10.0], abs=1e-6)
    assert len([op for op in plan["operations"] if op["op"] == "add_track"]) == 2


def test_reference_board_hash_mismatch_fails_closed(tmp_path: Path) -> None:
    board = tmp_path / "source.kicad_pcb"
    reference = tmp_path / "reference.kicad_pcb"
    source_text = diff_pair_board()
    board.write_text(source_text, encoding="utf-8")
    reference.write_text(source_text, encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v2",
               "profile_id": "stale-reference", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1,
               "skew": skew_window(0.1),
               "pair_nodes": [
                   {"positive_pad_id": "pad:pos-a", "negative_pad_id": "pad:neg-a"},
                   {"positive_pad_id": "pad:pos-b", "negative_pad_id": "pad:neg-b"}],
               "pair_legs": [[0, 1]],
               "reference_board": {"path": str(reference), "sha256": "sha256:" + "0" * 64}}
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    plan = plan_special_routes(board, profile, groups, 0.2, 0.2,
                               grid_mm=0.1, layer="F.Cu", allow_vias=False)
    assert not plan["success"]
    assert plan["status"] == "reference_baseline_invalid"
    assert "SHA-256" in plan["reference_baseline_error"]


def test_reference_board_bundle_replays_multiple_signal_nets_without_solver(
        tmp_path: Path) -> None:
    board = tmp_path / "bundle-source.kicad_pcb"
    reference = tmp_path / "bundle-reference.kicad_pcb"
    source_text = diff_pair_board()
    board.write_text(source_text, encoding="utf-8")
    reference.write_text(source_text[:-1] + '''
      (segment (start 5 4.5) (end 15 4.5) (width 0.2) (layer "F.Cu") (net 3) (uuid "ref-pos"))
      (segment (start 5 5.5) (end 15 5.5) (width 0.2) (layer "F.Cu") (net 4) (uuid "ref-neg")))''',
                     encoding="utf-8")
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    profile = {
        "schema_version": "special_routing_profile.v1",
        "profile_id": "reference-bundle",
        "kind": "reference_board_bundle",
        "evidence_refs": [{"source": "fixture"}],
        "reference_board": {
            "path": str(reference),
            "sha256": file_sha256(reference),
            "mode": "replay_only",
        },
    }

    plan = plan_special_routes(board, profile, groups, 0.2, 0.2,
                               grid_mm=0.1, layer="F.Cu", allow_vias=False)

    assert plan["success"], plan
    assert plan["candidate_selection"]["selected"] == "reference_board"
    assert plan["candidate_selection"]["solver"]["status"] == "reference_replay_only"
    assert plan["routing"]["kind"] == "reference_board_baseline"
    assert len(plan["routing"]["routes"]) == 2
    assert all(check["pass"] for check in plan["constraint_checks"]), plan["constraint_checks"]


def _wall_board(gap_mm: float) -> str:
    """A 0.5 mm-pitch pair crossing a J1 wall of foreign pads through one ``gap_mm`` slot.

    Positive runs y=4.25 and negative y=4.75 from J2 (x=3) to U1 (x=17); J1's pads at x=10 close
    everything but the slot, and its courtyard covers the wall.
    """
    half = gap_mm / 2.0
    spans = [(0.3, 4.5 - half), (4.5 + half, 9.7)]
    wall = "\n        ".join(
        f'(pad "{index}" smd rect (at 0 {(low + high) / 2.0 - 5.0:.4f}) (size 0.6 {high - low:.4f}) '
        f'(layers "F.Cu") (net 1 "GND") (uuid "wall-{index}"))'
        for index, (low, high) in enumerate(spans, start=1))
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (47 "F.CrtYd" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "GND") (net 3 "D_P") (net 4 "D_N")
      (footprint "Test:Wall" (layer "F.Cu") (uuid "fp-wall") (at 10 5)
        (property "Reference" "J1") (property "Value" "Wall")
        (fp_rect (start -1 -5) (end 1 5) (stroke (width 0.05) (type default)) (layer "F.CrtYd") (uuid "cy"))
        {wall})
      (footprint "Test:Left" (layer "F.Cu") (uuid "fp-left")
        (property "Reference" "J2") (property "Value" "Left")
        (pad "1" smd rect (at 3 4.25) (size 0.3 0.3) (layers "F.Cu") (net 3 "D_P") (uuid "pos-a"))
        (pad "2" smd rect (at 3 4.75) (size 0.3 0.3) (layers "F.Cu") (net 4 "D_N") (uuid "neg-a")))
      (footprint "Test:Right" (layer "F.Cu") (uuid "fp-right")
        (property "Reference" "U1") (property "Value" "Right")
        (pad "1" smd rect (at 17 4.25) (size 0.3 0.3) (layers "F.Cu") (net 3 "D_P") (uuid "pos-b"))
        (pad "2" smd rect (at 17 4.75) (size 0.3 0.3) (layers "F.Cu") (net 4 "D_N") (uuid "neg-b")))
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def _wall_profile(**extra) -> dict:
    return {"schema_version": "special_routing_profile.v2", "profile_id": "wall-pair",
            "kind": "differential_pair", "coupling": "continuous", "evidence_refs": [{"source": "fixture"}],
            "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1, "skew": skew_window(0.5),
            "pair_nodes": [{"positive_pad_id": "pad:pos-a", "negative_pad_id": "pad:neg-a"},
                           {"positive_pad_id": "pad:pos-b", "negative_pad_id": "pad:neg-b"}],
            "pair_legs": [[0, 1]], **extra}


WALL_GROUPS = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]


def test_pair_escape_fitting_only_under_a_courtyard_clearance_rule_routes(tmp_path: Path) -> None:
    board = tmp_path / "wall.kicad_pcb"
    # A 1.05 mm slot: the pair (0.5 pitch, 0.2 tracks) needs 1.1 at the 0.2 mm board clearance,
    # 1.0 at 0.15.
    board.write_text(_wall_board(1.05), encoding="utf-8")
    blocked = plan_special_routes(board, _wall_profile(), WALL_GROUPS, 0.2, 0.2,
                                  grid_mm=0.05, layer="F.Cu", allow_vias=False)
    assert not blocked["success"]

    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "kicad_auto_local_clearance:J1"\n'
        "  (constraint clearance (min 0.15mm))\n"
        "  (condition \"A.intersectsCourtyard('J1') && B.intersectsCourtyard('J1')\"))\n",
        encoding="utf-8")
    plan = plan_special_routes(board, _wall_profile(), WALL_GROUPS, 0.2, 0.2,
                               grid_mm=0.05, layer="F.Cu", allow_vias=False)
    assert plan["success"], plan.get("failure_reason")
    assert {op["arguments"]["width_mm"] for op in plan["operations"]
            if op["op"] == "add_track"} == {0.2}


def _segment_gap(a, b, c, d) -> float:
    def point(p, s, e):
        dx, dy = e[0] - s[0], e[1] - s[1]
        length = dx * dx + dy * dy
        t = 0.0 if length == 0 else max(0.0, min(1.0, ((p[0] - s[0]) * dx + (p[1] - s[1]) * dy) / length))
        return math.hypot(p[0] - s[0] - t * dx, p[1] - s[1] - t * dy)

    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    if side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0:
        return 0.0
    return min(point(a, c, d), point(b, c, d), point(c, a, b), point(d, a, b))


def test_a_later_pair_leg_keeps_clear_of_the_earlier_legs_other_polarity(tmp_path: Path) -> None:
    # 2026-10-20 Stamp-P4 CAN: connector -> ESD -> transceiver whose P/N order is inverted.  The
    # engine treated the earlier leg as replaceable copper of its own nets, so the second leg ran
    # its positive lane over the first leg's negative stub at the ESD pads (a KiCad short).
    board = tmp_path / "pair-tree.kicad_pcb"
    board.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 3 "CAN_H") (net 4 "CAN_L")
      (footprint "Test:Conn" (layer "F.Cu") (uuid "fp-j3")
        (property "Reference" "J3") (property "Value" "Conn")
        (pad "1" smd rect (at 3 9) (size 0.8 0.8) (layers "F.Cu") (net 3 "CAN_H") (uuid "j1"))
        (pad "2" smd rect (at 5.5 9) (size 0.8 0.8) (layers "F.Cu") (net 4 "CAN_L") (uuid "j2")))
      (footprint "Test:Esd" (layer "F.Cu") (uuid "fp-d1")
        (property "Reference" "D1") (property "Value" "Esd")
        (pad "1" smd rect (at 11 6) (size 0.6 0.6) (layers "F.Cu") (net 3 "CAN_H") (uuid "d1"))
        (pad "2" smd rect (at 11 7.9) (size 0.6 0.6) (layers "F.Cu") (net 4 "CAN_L") (uuid "d2")))
      (footprint "Test:Xcvr" (layer "F.Cu") (uuid "fp-u3")
        (property "Reference" "U3") (property "Value" "Xcvr")
        (pad "6" smd rect (at 22 6.4) (size 0.6 0.6) (layers "F.Cu") (net 4 "CAN_L") (uuid "u6"))
        (pad "7" smd rect (at 22 7.7) (size 0.6 0.6) (layers "F.Cu") (net 3 "CAN_H") (uuid "u7")))
      (gr_line (start 0 0) (end 26 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 26 0) (end 26 12) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 26 12) (end 0 12) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 12) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))''', encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v2",
               "profile_id": "can-tree", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.45, "spacing_tolerance_mm": 0.05,
               "skew": CAN_SKEW, "escape_radius_mm": 3.0, "minimum_track_width_mm": 0.2,
               "pair_nodes": [
                   {"positive_pad_id": "pad:j1", "negative_pad_id": "pad:j2"},
                   {"positive_pad_id": "pad:d1", "negative_pad_id": "pad:d2"},
                   {"positive_pad_id": "pad:u7", "negative_pad_id": "pad:u6"}],
               "pair_legs": [[0, 1], [1, 2]]}
    groups = [["pad:j1", "pad:d1", "pad:u7"], ["pad:j2", "pad:d2", "pad:u6"]]
    plan = plan_special_routes(board, profile, groups, 0.2, 0.2, grid_mm=0.1)
    assert plan["success"], plan

    tracks = [op["arguments"] for op in plan["operations"] if op["op"] == "add_track"]
    gaps = [_segment_gap(a["start"], a["end"], b["start"], b["end"])
            for index, a in enumerate(tracks) for b in tracks[index + 1:]
            if a["net"] != b["net"] and a["layer"] == b["layer"]]
    assert min(gaps) >= 0.4 - 1e-6  # width 0.2 + clearance 0.2, centre to centre


def test_a_mirrored_leg_crosses_once_and_the_termination_taps_as_stubs(tmp_path: Path) -> None:
    # rec11 r3, CAN: J3 -> D1 (ESD) -> U3 with the U3 pins mirrored, and a termination (R8 on H,
    # JP1 on L) hanging off D1.  The router took the termination as a coupled leg (failed), and
    # resolved the mirror with vias on both lanes or a U: 27/24 mm, 2 vias each, 2.9 mm skew. Hand
    # routing crossed once: one net on its layer, the other hopping it. U3's row sits on the board
    # edge between its GND pins, so no lane can come round behind it.
    board = tmp_path / "can-tree.kicad_pcb"
    board.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 3 "CAN_H") (net 4 "CAN_L") (net 5 "GND")
      (footprint "Test:Conn" (layer "F.Cu") (uuid "fp-j3")
        (property "Reference" "J3") (property "Value" "Conn")
        (pad "1" smd rect (at 3 5.7) (size 0.8 0.8) (layers "F.Cu") (net 3 "CAN_H") (uuid "j1"))
        (pad "2" smd rect (at 3 8.2) (size 0.8 0.8) (layers "F.Cu") (net 4 "CAN_L") (uuid "j2")))
      (footprint "Test:Esd" (layer "F.Cu") (uuid "fp-d1")
        (property "Reference" "D1") (property "Value" "Esd")
        (pad "1" smd rect (at 8 6) (size 0.6 0.6) (layers "F.Cu") (net 3 "CAN_H") (uuid "d1"))
        (pad "2" smd rect (at 8 7.9) (size 0.6 0.6) (layers "F.Cu") (net 4 "CAN_L") (uuid "d2")))
      (footprint "Test:Xcvr" (layer "F.Cu") (uuid "fp-u3")
        (property "Reference" "U3") (property "Value" "Xcvr")
        (pad "5" smd rect (at 15 5.045) (size 0.6 0.6) (layers "F.Cu") (net 5 "GND") (uuid "u5"))
        (pad "6" smd rect (at 15 6.315) (size 0.6 0.6) (layers "F.Cu") (net 4 "CAN_L") (uuid "u6"))
        (pad "7" smd rect (at 15 7.585) (size 0.6 0.6) (layers "F.Cu") (net 3 "CAN_H") (uuid "u7"))
        (pad "8" smd rect (at 15 8.855) (size 0.6 0.6) (layers "F.Cu") (net 5 "GND") (uuid "u8")))
      (footprint "Test:Res" (layer "F.Cu") (uuid "fp-r8")
        (property "Reference" "R8") (property "Value" "120R")
        (pad "1" smd rect (at 11 3.5) (size 0.6 0.6) (layers "F.Cu") (net 3 "CAN_H") (uuid "r1")))
      (footprint "Test:Jumper" (layer "F.Cu") (uuid "fp-jp1")
        (property "Reference" "JP1") (property "Value" "TERM")
        (pad "2" smd rect (at 11 10.5) (size 0.6 0.6) (layers "F.Cu") (net 4 "CAN_L") (uuid "jp2")))
      (gr_line (start 0 0) (end 15.6 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 15.6 0) (end 15.6 14) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 15.6 14) (end 0 14) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 14) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))''', encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v2",
               "profile_id": "can-tree", "kind": "differential_pair", "coupling": "continuous",
               "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.45, "spacing_tolerance_mm": 0.05,
               "skew": CAN_SKEW, "escape_radius_mm": 3.0, "minimum_track_width_mm": 0.2,
               "pair_nodes": [
                   {"positive_pad_id": "pad:j1", "negative_pad_id": "pad:j2"},
                   {"positive_pad_id": "pad:d1", "negative_pad_id": "pad:d2"},
                   {"positive_pad_id": "pad:u7", "negative_pad_id": "pad:u6"},
                   {"positive_pad_id": "pad:r1", "negative_pad_id": "pad:jp2"}],
               "pair_legs": [[0, 1], [1, 2], [1, 3]], "pair_ends": [0, 2]}
    groups = [["pad:j1", "pad:d1", "pad:u7", "pad:r1"], ["pad:j2", "pad:d2", "pad:u6", "pad:jp2"]]

    with pytest.raises(ValueError, match="pair_ends"):
        plan_special_routes(board, {k: v for k, v in profile.items() if k != "pair_ends"},
                            groups, 0.2, 0.2, grid_mm=0.1)
    plan = plan_special_routes(board, profile, groups, 0.2, 0.2, grid_mm=0.1)

    assert plan["success"], plan.get("failure_reason")
    legs = {leg["leg_index"]: leg for leg in plan["routing"]["legs"]}
    # J3 -> D1 lies within escape_radius_mm of its ends: two lanes, not a coupled body.
    assert legs[0]["kind"] == "pair_escape_leg"
    assert legs[1]["kind"] == "differential_pair_polarity_crossing"
    assert legs[2]["role"] == "stub"
    assert sorted(plan["routing"]["metrics"]["via_counts"]) == [0, 2]
    (skew,) = [check for check in plan["constraint_checks"] if check["check"] == "length_skew"]
    assert skew["pass"], skew


def test_a_pair_plans_under_its_own_netclass_clearance_by_default(tmp_path: Path) -> None:
    # KiCad DRC holds P against N to the pair's class clearance; Default's is too small.
    from kicad_auto_mcp.tools.pcb_route_execution_tools import plan_pcb_special_routes

    board = tmp_path / "pair.kicad_pcb"
    board.write_text(diff_pair_board(), encoding="utf-8")
    classes = [{"name": "Default", "clearance": 0.2, "track_width": 0.2,
                "via_diameter": 0.6, "via_drill": 0.3},
               {"name": "DP", "clearance": 0.25, "track_width": 0.2,
                "via_diameter": 0.6, "via_drill": 0.3}]
    board.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": {
        "classes": classes, "netclass_patterns": [{"netclass": "DP", "pattern": "D_*"}]}}),
        encoding="utf-8")
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]

    plan = plan_pcb_special_routes(str(board), _wall_profile(), groups, track_width_mm=0.2,
                                   layer="F.Cu", allow_vias=False, search={"grid_mm": 0.1})

    assert plan["design_rules"]["values"]["clearance_mm"] == 0.25, plan.get("design_rules")
