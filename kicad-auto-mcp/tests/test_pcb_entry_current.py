"""``pcb.power.entry_current`` and the ``set_pad_zone_connection`` op that repairs it.

A through-hole power pin joined to its plane by thermal spokes carries far less than one flooded
solid; the check measures the copper that actually crosses a ring just outside the pad.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_entry_current import evaluate_entry_current
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations

FOOTPRINT = "3b0a3c3e-6f0e-4c58-9d2b-1f1f6c1f0001"
NO_STACKUP = {"status": "absent", "layers": [], "board_thickness_mm": 1.6}
STACKUP = {"status": "read", "board_thickness_mm": 1.6, "layers": [
    {"name": name, "kind": "copper", "thickness_mm": thickness, "epsilon_r": None}
    for name, thickness in (("F.Cu", 0.035), ("In1.Cu", 0.0152), ("In2.Cu", 0.0152),
                            ("B.Cu", 0.035))]}


def rect(x0: float, y0: float, x1: float, y1: float) -> str:
    return f"(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))"


def spokes() -> list[str]:
    """Four 0.3 mm bridges from the pad at (10, 10) into the plane, as a thermal fill leaves."""
    return [rect(9.85, 10, 10.15, 14), rect(9.85, 6, 10.15, 10),
            rect(10, 9.85, 14, 10.15), rect(6, 9.85, 10, 10.15)]


def board(tmp_path: Path, fills: list[str]) -> Path:
    path = tmp_path / "entry.kicad_pcb"
    filled = " ".join(f'(filled_polygon (layer "In2.Cu") {pts})' for pts in fills)
    path.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        '  (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)\n'
        '          (44 "Edge.Cuts" user))\n'
        '  (net 0 "") (net 1 "+5V") (net 2 "GND")\n'
        f'  (footprint "Test:VH" (locked yes) (layer "F.Cu") (uuid "{FOOTPRINT}") (at 10 10)\n'
        '    (property "Reference" "J1" (at 0 -3 0) (layer "F.SilkS")'
        ' (uuid "3b0a3c3e-6f0e-4c58-9d2b-1f1f6c1f0002"))\n'
        '    (pad "1" thru_hole circle (at 0 0) (size 2.7 2.7) (drill 1.7) (layers "*.Cu" "*.Mask")'
        ' (net 1 "+5V") (uuid "3b0a3c3e-6f0e-4c58-9d2b-1f1f6c1f0003")))\n'
        '  (zone (net 1) (net_name "+5V") (layer "In2.Cu") (uuid "3b0a3c3e-6f0e-4c58-9d2b-1f1f6c1f0004")'
        f' (connect_pads (clearance 0.25)) (min_thickness 0.2) (polygon {rect(0, 0, 20, 20)}) {filled})\n'
        ")", encoding="utf-8")
    return path


def rail(budget: bool = True, role: str = "power_out") -> dict:
    row = {"net": "+5V", "source_pins": [{"reference": "J1", "pin": "1", "role": role}]}
    if budget:
        row["power_budget"] = {"continuous_current_a": 2.0, "current_basis": "datasheet",
                               "evidence_refs": ["load"], "temperature_rise_c": 10.0}
    return {"ground_net": "GND", "rails": [row]}


def test_thermal_spokes_fail_the_rail_and_a_solid_flood_carries_it(tmp_path: Path) -> None:
    spoked = evaluate_entry_current(read_pcb_graph(board(tmp_path, spokes())), STACKUP, rail())
    assert (spoked["status"], spoked["level"]) == ("fail", "must")
    in2 = next(row for row in spoked["pads"][0]["layers"] if row["layer"] == "In2.Cu")
    assert in2["width_mm"] == pytest.approx(1.2, abs=0.05)
    assert evaluate_entry_current(read_pcb_graph(board(tmp_path, spokes())), NO_STACKUP,
                                  rail())["level"] == "should"
    solid = evaluate_entry_current(read_pcb_graph(board(tmp_path, [rect(0, 0, 20, 20)])),
                                   STACKUP, rail())
    assert solid["status"] == "pass"


def test_an_unbudgeted_external_supply_is_unknown_with_its_ground_return(tmp_path: Path) -> None:
    result = evaluate_entry_current(read_pcb_graph(board(tmp_path, spokes())), STACKUP,
                                    rail(budget=False, role="external_supply"))
    assert (result["status"], result["level"]) == ("unknown", "should")
    # J1 has no GND pad here, so its ground return is reported as missing, not skipped.
    assert {finding["pads"][0] for finding in result["findings"]} == {"J1.1", "J1.GND"}


def test_set_pad_zone_connection_overrides_a_locked_pad_and_drops_the_net_fill(
        tmp_path: Path) -> None:
    path = board(tmp_path, spokes())
    target = {"kicad_uuid": FOOTPRINT}
    result = write_board_operations(path, [{"op": "set_pad_zone_connection", "target": target,
                                            "arguments": {"pad": "1", "zone_connection": "solid"}}])
    assert result[0]["fill_invalidated"] is True
    graph = read_pcb_graph(path)
    assert graph["objects"]["pads"][0]["zone_connect"] == "solid"
    assert graph["objects"]["zones"][0]["filled"] is False
    write_board_operations(path, [{"op": "set_pad_zone_connection", "target": target,
                                   "arguments": {"pad": "1", "zone_connection": "inherit"}}])
    assert "zone_connect" not in read_pcb_graph(path)["objects"]["pads"][0]
    with pytest.raises(ValueError, match="no pad 9"):
        write_board_operations(path, [{"op": "set_pad_zone_connection", "target": target,
                                       "arguments": {"pad": "9", "zone_connection": "solid"}}])
