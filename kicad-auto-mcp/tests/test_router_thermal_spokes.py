"""Routes keep the thermal spokes a zone-connected pad of another net needs.

sc035hgs 3V3 (2026-10-08): a clearance-legal F.Cu track ran 0.24 mm above U5.3 (GND, thermal
relief to the F.Cu pour) and left it one spoke; KiCad reported starved_thermal after a refill.
Here a GND pad in a thermal pour has exactly two viable spokes (foreign pads take the other two),
and a straight SIG route would cross the upper one.
"""

from __future__ import annotations

from pathlib import Path

from board_fixtures import pad_footprint, write_board
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes

NETS = {1: "GND", 2: "SIG", 3: "OTHER"}
ZONE = '''(zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "z-gnd") (hatch edge 0.5)
    (connect_pads (clearance 0.2)) (min_thickness 0.2)
    (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
    (polygon (pts (xy 1 1) (xy 19 1) (xy 19 9) (xy 1 9))))'''
SOLID_PAD = ('(footprint "T:P" (layer "F.Cu") (uuid "fp-s") (at 3 8) (property "Reference" "C9")'
             ' (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND")'
             ' (zone_connect 2) (uuid "solid")))')


def _board(tmp_path: Path) -> Path:
    body = "\n  ".join([
        pad_footprint("g", "U5", 10, 5, 1, "GND"),
        pad_footprint("blk-r", "R1", 11.35, 5, 3, "OTHER", size=0.4),
        pad_footprint("blk-d", "R2", 10, 5.85, 3, "OTHER", size=0.4),
        pad_footprint("s1", "J1", 4, 4.2, 2, "SIG", size=0.5),
        pad_footprint("s2", "J2", 16, 4.2, 2, "SIG", size=0.5),
        SOLID_PAD, ZONE])
    # The GND pad is 1.0 x 0.5 like U5.3.
    body = body.replace('(at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "GND") (uuid "g")',
                        '(at 0 0) (size 1.0 0.5) (layers "F.Cu") (net 1 "GND") (uuid "g")')
    return write_board(tmp_path, NETS, body)


def test_zone_thermal_settings_and_pad_overrides_are_parsed(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(tmp_path))
    zone = graph["objects"]["zones"][0]
    assert (zone["pad_connection"], zone["thermal_gap_mm"], zone["thermal_bridge_width_mm"]) == \
        ("thermal", 0.3, 0.3)
    solid = next(p for p in graph["objects"]["pads"] if p["kicad_uuid"] == "solid")
    assert solid["zone_connect"] == "solid"


def test_route_keeps_the_last_two_spokes_of_another_nets_thermal_pad(tmp_path: Path) -> None:
    board = _board(tmp_path)
    plan = plan_pcb_negotiated_routes(str(board), nets=["SIG"], response_profile="full",
                                      artifact_backed=False)
    assert plan["success"] is True, plan
    reservation = plan["metrics"]["thermal_spoke_reservation"]
    assert reservation["enabled"] is True and reservation["reserved_spoke_count"] == 2
    assert "thermal_spoke_findings" not in plan
