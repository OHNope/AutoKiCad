"""The Python path to the engine's coupled pair router: one pair, a special route, a batch."""

from __future__ import annotations

from pathlib import Path

from kicad_auto_mcp.pcb.pcb_routing import route_pair
from board_fixtures import skew_window
from board_fixtures import routing_rules


def _pad(name: str, x: float, y: float, net: int, size: tuple[float, float]) -> str:
    nets = {1: "SH", 2: "D_P", 3: "D_N"}
    return (f'(pad "{name}" smd rect (at {x} {y}) (size {size[0]} {size[1]}) (layers "F.Cu") '
            f'(net {net} "{nets[net]}") (uuid "pad-{name}"))')


def _board(far_p: float, far_n: float) -> str:
    """A 0.5 mm-pitch row SH P N SH at the origin and a 0.8 mm pair 3 mm right and below,
    its pads on a vertical axis at ``far_p``/``far_n``."""
    row = (0.3, 1.15)
    pads = [_pad("sh1", -0.75, 0, 1, row), _pad("P", -0.25, 0, 2, row), _pad("N", 0.25, 0, 3, row),
            _pad("sh2", 0.75, 0, 1, row), _pad("P2", 3, far_p, 2, (1.15, 0.3)),
            _pad("N2", 3, far_n, 3, (1.15, 0.3))]
    edges = "\n  ".join(
        f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type default)) '
        f'(layer "Edge.Cuts") (uuid "e{i}"))'
        for i, (a, b) in enumerate([((-4, -4), (7, -4)), ((7, -4), (7, 7)), ((7, 7), (-4, 7)),
                                    ((-4, 7), (-4, -4))]))
    return ('(kicad_pcb (version 20240108) (generator pcbnew)\n  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (setup (pad_to_mask_clearance 0))\n  (net 0 "") (net 1 "SH") (net 2 "D_P") (net 3 "D_N")\n'
            '  (footprint "Test:Pair" (layer "F.Cu") (uuid "fp")\n'
            '    (property "Reference" "J1") (property "Value" "Pair")\n    '
            + "\n    ".join(pads) + f")\n  {edges})\n")


def _route(tmp_path: Path, far_p: float, far_n: float) -> dict:
    board = tmp_path / "pair.kicad_pcb"
    board.write_text(_board(far_p, far_n), encoding="utf-8")
    groups = [["pad:pad-P", "pad:pad-P2"], ["pad:pad-N", "pad:pad-N2"]]
    return route_pair(board, groups, rules=routing_rules(board, 0.2, 0.2), target_spacing_mm=0.8, grid_mm=0.1, layer="F.Cu",
                      allow_vias=False, skew_limit_mm=1.5, escape_radius_mm=1.0, neck_width_mm=0.2)


def test_route_pair_lands_each_lane_on_its_own_pad(tmp_path: Path) -> None:
    result = _route(tmp_path, 3.4, 2.6)
    assert result["success"], result.get("failure_reason")
    assert result["router"] == "routing-engine.pair"
    ends = {net: set() for net in (2, 3)}
    for op in result["operations"]:
        if op["op"] == "add_track":
            args = op["arguments"]
            ends[args["net"]].update({tuple(args["start"]), tuple(args["end"])})
    assert {(-0.25, 0.0), (3.0, 3.4)} <= ends[2] and {(0.25, 0.0), (3.0, 2.6)} <= ends[3]
    assert not {(0.25, 0.0), (3.0, 2.6)} & ends[2]


def test_plan_special_routes_routes_a_pair_in_the_engine(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_special_routing import plan_special_routes
    board = tmp_path / "pair.kicad_pcb"
    board.write_text(_board(3.4, 2.6), encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v1", "profile_id": "pair",
               "kind": "differential_pair", "coupling": "continuous", "evidence_refs": [{"source": "fixture"}],
               "target_spacing_mm": 0.8, "spacing_tolerance_mm": 0.1, "skew": skew_window(1.5),
               "minimum_track_width_mm": 0.2, "escape_radius_mm": 1.0}
    groups = [["pad:pad-P", "pad:pad-P2"], ["pad:pad-N", "pad:pad-N2"]]
    routed = plan_special_routes(board, profile, groups, routing_rules(board, 0.2, 0.2), grid_mm=0.1, layer="F.Cu",
                                 allow_vias=False)
    assert routed["success"], routed.get("failure_reason")
    assert routed["routing"]["router"] == "routing-engine.pair"


def test_a_negotiated_plan_routes_a_declared_pair_with_the_batch(tmp_path: Path) -> None:
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes
    text = _board(3.4, 2.6).replace('(net 3 "D_N")\n', '(net 3 "D_N") (net 4 "X")\n').replace(
        "\n  (gr_line",
        '\n  (footprint "Test:X" (layer "F.Cu") (uuid "fpx")\n'
        '    (property "Reference" "J2") (property "Value" "X")\n'
        '    (pad "1" smd rect (at -3 6) (size 0.6 0.6) (layers "F.Cu") (net 4 "X") (uuid "pad-x1"))\n'
        '    (pad "2" smd rect (at 6 6) (size 0.6 0.6) (layers "F.Cu") (net 4 "X") (uuid "pad-x2")))'
        "\n  (gr_line", 1)
    board = tmp_path / "batch.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    pair = {"net_pad_groups": [["J1.P", "J1.P2"], ["J1.N", "J1.N2"]], "target_spacing_mm": 0.8,
            "skew": skew_window(1.5), "escape_radius_mm": 1.0, "minimum_track_width_mm": 0.2}
    plan = plan_pcb_negotiated_routes(str(board), nets=["X"], differential_pairs=[pair],
                                      layer="F.Cu", allow_vias=False, search={"grid_mm": 0.1},
                                      response_profile="full")
    assert plan["success"] is True, plan
    assert plan["metrics"]["pair_count"] == 1
    assert all(route["success"] for route in plan["routes"]) and len(plan["routes"]) == 2
    nets = {op["arguments"]["net"] for op in plan["operations"] if op["op"] == "add_track"}
    assert nets == {2, 3, 4}
