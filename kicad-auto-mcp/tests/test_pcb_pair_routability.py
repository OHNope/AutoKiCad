from __future__ import annotations

import pytest

from kicad_auto_mcp.core.geometry import place_point
from kicad_auto_mcp.pcb.pcb_lane_order import lane_order_findings
from kicad_auto_mcp.pcb.pcb_pair_routability import pair_routability
from board_fixtures import skew_window

PAIR = {"pair_id": "can", "nets": ["H", "L"], "pitch_mm": 0.45, "skew_limit_mm": 1.0}


def _connector(ref: str, at: tuple[float, float], rotation: float, positive_x: float) -> tuple:
    """A two-pin connector, pins on local x at +-1.25, its body towards local +y (one-sided)."""
    footprint = {"object_id": f"footprint:{ref}", "reference": ref, "locked": False,
                 "position": {"x_mm": at[0], "y_mm": at[1]}, "rotation_deg": rotation,
                 "placement_envelope": {"local_bbox": {"min_x_mm": -2.5, "min_y_mm": -1.2,
                                                       "max_x_mm": 2.5, "max_y_mm": 6.0}}}
    pads = []
    for number, (x, net) in enumerate(((positive_x, "H"), (-positive_x, "L")), start=1):
        world = place_point(x, 0.0, at, rotation)
        pads.append({"object_id": f"pad:{ref}.{number}", "footprint_id": footprint["object_id"],
                     "reference": ref, "number": str(number), "net_name": net,
                     "layers": ["F.Cu"], "local_position": {"x_mm": x, "y_mm": 0.0},
                     "position": {"x_mm": world[0], "y_mm": world[1]},
                     "rotation_deg": rotation, "size": {"x_mm": 1.0, "y_mm": 1.0}})
    return footprint, pads


def _graph(*connectors: tuple) -> dict:
    return {"objects": {"footprints": [fp for fp, _ in connectors],
                        "pads": [pad for _, pads in connectors for pad in pads]}}


def test_facing_one_sided_ports_with_opposite_order_are_inverted_without_a_rotation_fix() -> None:
    # A leaves north, B (turned 180) faces it from above; B's pins are mirrored relative to A.
    graph = _graph(_connector("A", (0.0, 0.0), 0.0, -1.25), _connector("B", (0.0, -10.0), 180.0, -1.25))

    result = pair_routability(graph, [PAIR])

    (finding,) = [f for f in result["findings"] if f["kind"] == "pair_polarity_inverted"]
    assert finding["leg"]["status"] == "polarity_inverted"
    # Turning a one-sided port never changes which side its positive pad is on.
    assert finding["suggested_poses"] == []
    assert "swap the P/N pins" in finding["suggested_action"]

    swapped = _graph(_connector("A", (0.0, 0.0), 0.0, -1.25), _connector("B", (0.0, -10.0), 180.0, 1.25))
    assert pair_routability(swapped, [PAIR])["findings"] == []


def test_same_row_connectors_report_the_u_turn_skew_and_a_rotation_within_tolerance() -> None:
    # Both open to the north, side by side: the coupled route turns 180 degrees.
    graph = _graph(_connector("A", (0.0, 0.0), 0.0, -1.25), _connector("B", (8.0, 0.0), 0.0, 1.25))

    result = pair_routability(graph, [PAIR])

    (leg,) = result["pairs"][0]["legs"]
    assert leg["status"] == "consistent" and abs(leg["net_turn_deg"]) == 180.0
    (finding,) = [f for f in result["findings"] if f["kind"] == "pair_inherent_skew"]
    assert abs(finding["total_inherent_skew_mm"]) == pytest.approx(4 * 0.8284 * 0.45, abs=1e-3)
    assert finding["suggested_poses"]
    assert all(abs(pose["total_inherent_skew_mm"]) <= 1.0 for pose in finding["suggested_poses"])


def test_pad_nets_with_a_leading_slash_match_the_stripped_pair_nets() -> None:
    # KiCad names hierarchical-root nets "/CAN_H"; the pair intent carries "CAN_H".
    graph = _graph(_connector("A", (0.0, 0.0), 0.0, -1.25), _connector("B", (0.0, -10.0), 180.0, 1.25))
    for pad in graph["objects"]["pads"]:
        pad["net_name"] = "/" + pad["net_name"]

    (report,) = pair_routability(graph, [PAIR])["pairs"]

    assert report["status"] == "verified" and len(report["ports"]) == 2


def _kicad_connector(ref: str, at: str, positive_x: float) -> str:
    """The same one-sided connector as KiCad text: courtyard reaching 6 mm behind the pins."""
    pins = [(positive_x, 1, "D_P"), (-positive_x, 2, "D_N")]
    pads = "".join(f'(pad "{n}" smd rect (at {x} 0) (size 1 1) (layers "F.Cu" "F.Mask") '
                   f'(net {n} "{net}") (uuid "pad-{ref}-{n}"))' for x, n, net in pins)
    return (f'(footprint "Test:Conn" (layer "F.Cu") (uuid "fp-{ref}") (at {at}) '
            f'(property "Reference" "{ref}") (fp_rect (start -2.5 -1.2) (end 2.5 6) '
            f'(stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd")) {pads})')


def test_the_placement_gate_reports_a_declared_pair_with_inverted_ends(tmp_path) -> None:
    from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement

    edges = "".join(f'(gr_line (start {a}) (end {b}) (stroke (width 0.05) (type default)) '
                    f'(layer "Edge.Cuts") (uuid "e{i}"))'
                    for i, (a, b) in enumerate((("0 0", "40 0"), ("40 0", "40 40"),
                                                ("40 40", "0 40"), ("0 40", "0 0"))))
    board = tmp_path / "pair.kicad_pcb"
    board.write_text(
        '(kicad_pcb (version 20240108) (generator pcbnew) (general (thickness 1.6)) '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        '(setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "D_P") (net 2 "D_N") '
        + _kicad_connector("J1", "20 30", -1.25) + _kicad_connector("J2", "20 10 180", -1.25)
        + edges + ")", encoding="utf-8")
    profile = {"profile_id": "d", "target_spacing_mm": 0.45, "skew": skew_window(1.0)}

    result = validate_placement(board, clearance_mm=0.2,
                                declared_pairs=[{"nets": ["D_P", "D_N"], "profile": profile}])

    assert result["gate"]["pair_polarity_inverted_count"] == 1
    assert result["gate"]["passed"] is True  # informative, never blocking
    (finding,) = result["pair_routability_findings"]
    assert {finding["leg"]["from"], finding["leg"]["to"]} == {"J1", "J2"}


def _part(ref: str, at: tuple[float, float], pins: list[tuple[str, float, float, str]],
          box: tuple[float, float, float, float]) -> tuple:
    """A footprint at rotation 0 with ``(number, x, y, net)`` pins and a local placement box."""
    footprint = {"object_id": f"footprint:{ref}", "reference": ref, "locked": False,
                 "position": {"x_mm": at[0], "y_mm": at[1]}, "rotation_deg": 0.0,
                 "placement_envelope": {"local_bbox": dict(zip(
                     ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm"), box))}}
    pads = [{"object_id": f"pad:{ref}.{number}", "footprint_id": footprint["object_id"],
             "reference": ref, "number": number, "net_name": net, "layers": ["F.Cu"],
             "local_position": {"x_mm": x, "y_mm": y},
             "position": {"x_mm": at[0] + x, "y_mm": at[1] + y},
             "rotation_deg": 0.0, "size": {"x_mm": 0.6, "y_mm": 0.6}}
            for number, x, y, net in pins]
    return footprint, pads


def test_a_mirror_through_an_esd_part_needs_a_crossing_not_a_turn_of_the_esd_part() -> None:
    # rec11 r3: J3 (XH, L left / H right) feeds D1 (SOT-23 ESD, pins 1/2 facing J3, pin 3 behind)
    # and on to U3 (MCP2562, H left of L) -- a planar mirror. The gate suggested turning D1 by
    # 90/180 degrees, which cannot change the order for a part the pair passes through.
    connector = _connector("J3", (0.0, 0.0), 180.0, -1.25)
    esd = _part("D1", (0.0, 5.0), [("1", 0.95, -1.0, "H"), ("2", -0.95, -1.0, "L"),
                                   ("3", 0.0, 1.0, "GND")], (-1.5, -1.3, 1.5, 1.3))
    transceiver = _part("U3", (-1.0, 10.0), [("7", -1.25, 0.0, "H"), ("6", 1.25, 0.0, "L")],
                        (-2.5, -1.0, 2.5, 6.0))
    resistor = _part("R8", (4.0, 5.0), [("1", 0.0, 0.0, "H")], (-0.5, -0.5, 0.5, 0.5))
    jumper = _part("JP1", (4.0, 7.0), [("2", 0.0, 0.0, "L")], (-0.5, -0.5, 0.5, 0.5))
    graph = _graph(connector, esd, transceiver, resistor, jumper)
    pair = {**PAIR, "pair_nodes": [
        {"positive_pad_id": "J3.1", "negative_pad_id": "J3.2"},
        {"positive_pad_id": "D1.1", "negative_pad_id": "D1.2"},
        {"positive_pad_id": "U3.7", "negative_pad_id": "U3.6"},
        {"positive_pad_id": "R8.1", "negative_pad_id": "JP1.2"}],
        "pair_legs": [[0, 1], [1, 2], [1, 3]]}

    result = pair_routability(graph, [pair])

    assert result["pairs"][0]["legs_source"] == "declared_pair_nodes"
    (finding,) = [f for f in result["findings"] if f["kind"] == "pair_polarity_inverted"]
    assert (finding["leg"]["from"], finding["leg"]["to"]) == ("D1", "U3")
    assert all(pose["reference"] != "D1" for pose in finding["suggested_poses"])
    crossing = finding["suggested_crossing"]
    assert (crossing["straight_net"], crossing["hop_net"]) == ("L", "H")
    # Lining U3.6 up under D1.2 would leave H a 4.4 mm lateral run, (sqrt 2 - 1) * 4.4 = 1.82 mm
    # of skew against a 1.0 mm limit: centre U3's pins on D1's instead (1 mm right), an X.
    assert crossing["straight_alignment_inherent_skew_mm"] == pytest.approx(1.8225, abs=1e-3)
    assert crossing["alignment"] == "centred" and crossing["inherent_skew_mm"] == 0.0
    assert crossing["suggested_shift"]["reference"] == "U3"
    assert crossing["suggested_shift"]["dx_mm"] == pytest.approx(1.0)
    assert crossing["suggested_shift"]["dy_mm"] == pytest.approx(0.0)

def test_swapped_pair_lanes_need_one_hop_and_reversing_one_connector_is_worse() -> None:
    # Looking from J1 towards J2, the two footprints swap only a and b.
    connectors = []
    for ref, x, order in (("J1", 0, "abc"), ("J2", 20, "bac")):
        pins = [(lane + polarity, 0.0, -i + offset, lane + polarity)
                for i, lane in enumerate(order)
                for polarity, offset in (("P", 0.15), ("N", -0.15))]
        fp, pads = _part(ref, (x, -1), pins, (-1, -3, 1, 1))
        fp["layer"] = "F.Cu"
        connectors.append((fp, pads))
    graph = _graph(*connectors)
    graph["board"] = {"copper_layers": ["F.Cu", "B.Cu"]}
    declarations = [{"pair_id": name, "nets": [name + "P", name + "N"]} for name in "abc"]
    ports = pair_routability(graph, declarations)["lane_ends"]
    finding, = lane_order_findings(graph, ports, [], {})

    assert finding["order_a"] == list("abc") and finding["order_b"] == list("bac")
    assert finding["inversions"] == 1 and not finding["blocking"]
    hop, = finding["suggested_hopping_lanes"]
    assert hop in "ab" and finding["consequences"]["via_counts"][hop] == 2
    # A half turn creates two inversions at either end. It must never be offered as a fix.
    assert all(pose["rotation_deg"] != 180 for pose in finding["pose_alternatives"])
