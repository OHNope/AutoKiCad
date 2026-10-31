"""Netlist classification: plane / differential-pair / signal from the board graph."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.tools.pcb_connectivity_tools import classify_pcb_nets
from kicad_auto_mcp.pcb.pcb_layer_roles import classify_pcb_net_rows
from kicad_auto_mcp.pcb.pcb_routing_policy import routing_scope_audit


_NETS = [(1, "GND"), (2, "+3.3V"), (3, "+5V"), (4, "D+"), (5, "D-"),
         (6, "CAN_H"), (7, "CAN_L"), (8, "SIG")]


def _board(tmp_path: Path) -> Path:
    path = tmp_path / "classify.kicad_pcb"
    nets = "".join(f'  (net {code} "{name}")' for code, name in _NETS)
    pads = "".join(
        f'  (footprint "Test:P{code}{suffix}" (layer "F.Cu") (at {5 + code + offset} {5})'
        f'    (property "Reference" "P{code}{suffix}") (property "Value" "P")'
        f'    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")'
        f'      (net {code} "{name}") (uuid "u{code}{suffix}")))'
        for code, name in _NETS for suffix, offset in (("A", 0), ("B", 2)))
    path.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        "  (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal))\n"
        f"{nets}\n{pads}\n)\n",
        encoding="utf-8",
    )
    return path


def test_classify_plane_diff_and_signal(tmp_path: Path) -> None:
    result = classify_pcb_nets(str(_board(tmp_path)), artifact_backed=False)
    assert result["success"]
    by_name = {row["net_name"]: row for row in result["nets"]}
    assert result["by_class"] == {"plane": 3, "differential_pair": 2, "signal": 3}
    assert by_name["GND"]["classification"] == "plane"
    assert by_name["+3.3V"]["classification"] == "plane"
    assert by_name["+5V"]["classification"] == "plane"
    # D+/D- pair by name convention; the polarities name each other.
    assert by_name["D+"]["classification"] == "differential_pair"
    assert by_name["D+"]["paired_net"] == "D-"
    assert by_name["D-"]["classification"] == "differential_pair"
    assert by_name["D-"]["paired_net"] == "D+"
    # CAN_H/CAN_L is not a KiCad name-convention pair (P/N, +/- only) -- consistent
    # with the review tool; a real CAN pair must be declared explicitly.
    assert by_name["CAN_H"]["classification"] == "signal"
    assert by_name["CAN_L"]["classification"] == "signal"
    assert by_name["SIG"]["classification"] == "signal"

    filtered = classify_pcb_nets(str(_board(tmp_path)), nets=["GND", "SIG"],
                                 artifact_backed=False)
    assert [row["net_name"] for row in filtered["nets"]] == ["GND", "SIG"]
    assert filtered["by_class"]["plane"] == 1


def test_routing_scope_audit_keeps_nonordinary_stages_explicit(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(tmp_path))
    rows, _ = classify_pcb_net_rows(graph)
    selected = {int(row["code"]) for row in rows if row["net_name"] == "SIG"}

    scope = routing_scope_audit(graph, selected)

    assert scope["selected_net_count"] == 1
    assert scope["selected_class_counts"] == {"plane": 0, "differential_pair": 0, "signal": 1}
    assert scope["deferred_class_counts"] == {"plane": 3, "differential_pair": 2, "signal": 2}
    deferred = {item["net_name"]: item for item in scope["deferred_nets"]}
    assert deferred["GND"]["reason"] == "requires_plane_or_power_implementation"
    assert deferred["D+"]["reason"] == "requires_declared_special_route"
    assert deferred["CAN_H"]["reason"] == "not_selected"


@pytest.mark.parametrize(("name", "rail", "ground"), [
    ("GND", True, True), ("/Power/GND", True, True), ("/Power/VSS", True, True),
    ("AGND_ISO", True, True), ("+3V3", True, False), ("3.3V", True, False),
    ("12V", True, False), ("VBUS", True, False), ("USB_VBUS", True, False),
    ("1V8_DOVDD", True, False), ("VIN+", True, False),
    ("USB_DP", False, False), ("VSYNC", False, False), ("PWDN_CTRL_3V3", False, False),
])
def test_one_rail_rule_for_every_net_name_consumer(name: str, rail: bool, ground: bool) -> None:
    """Placement, routing scope, gates, repair and schematic labels all ask net_names; these are
    the names their private lists used to disagree on."""
    from kicad_auto_mcp.core.net_names import is_ground_net_name, is_rail_net_name
    from kicad_auto_mcp.pcb.pcb_layer_roles import plane_net_role

    assert (is_rail_net_name(name), is_ground_net_name(name)) == (rail, ground)
    if rail:
        assert plane_net_role(name) == ("ground_plane" if ground else "power_plane")
