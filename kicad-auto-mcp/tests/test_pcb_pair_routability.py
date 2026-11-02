from __future__ import annotations

import pytest

from kicad_auto_mcp.core.geometry import place_point
from kicad_auto_mcp.pcb.pcb_pair_routability import pair_routability

PAIR = {"pair_id": "can", "nets": ["H", "L"], "pitch_mm": 0.45, "max_skew_mm": 1.0}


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
    profile = {"profile_id": "d", "target_spacing_mm": 0.45, "max_skew_mm": 1.0}

    result = validate_placement(board, clearance_mm=0.2,
                                declared_pairs=[{"nets": ["D_P", "D_N"], "profile": profile}])

    assert result["gate"]["pair_polarity_inverted_count"] == 1
    assert result["gate"]["passed"] is True  # informative, never blocking
    (finding,) = result["pair_routability_findings"]
    assert {finding["leg"]["from"], finding["leg"]["to"]} == {"J1", "J2"}
