"""The skew budget's arithmetic: the delay model against a field solve, each basis, and the range."""

from __future__ import annotations

import pytest

from kicad_auto_mcp.pcb.pcb_timing_budget import (LayerDelays, judge, path_delay, required_additions,
                                                  skew_budget, skew_uncertainty)

INTERNAL = {"internal_skew": {"ps": 0, "note": "bare parts"}}
#: JLC04161H-7628 as KiCad writes it.
STACKUP = {"status": "read", "board_thickness_mm": 1.6, "layers": [
    {"name": "F.Mask", "kind": "top solder mask", "thickness_mm": 0.01, "epsilon_r": 3.3},
    {"name": "F.Cu", "kind": "copper", "thickness_mm": 0.035, "epsilon_r": None},
    {"name": "dielectric 1", "kind": "prepreg", "thickness_mm": 0.2104, "epsilon_r": 4.4},
    {"name": "In1.Cu", "kind": "copper", "thickness_mm": 0.0152, "epsilon_r": None},
    {"name": "dielectric 2", "kind": "core", "thickness_mm": 1.065, "epsilon_r": 4.6},
    {"name": "In2.Cu", "kind": "copper", "thickness_mm": 0.0152, "epsilon_r": None},
    {"name": "dielectric 3", "kind": "prepreg", "thickness_mm": 0.2104, "epsilon_r": 4.4},
    {"name": "B.Cu", "kind": "copper", "thickness_mm": 0.035, "epsilon_r": None},
    {"name": "B.Mask", "kind": "bottom solder mask", "thickness_mm": 0.01, "epsilon_r": 3.3}]}
COPPER = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
ABSENT = {"status": "absent", "layers": [], "board_thickness_mm": None}


def test_outer_layer_delay_agrees_with_a_field_solve_of_this_stackup() -> None:
    delays = LayerDelays(STACKUP, COPPER)
    # A 2D Laplace solve of 0.2 mm track, 0.2104 mm prepreg, 10 um mask gave 5.94 ps/mm.
    assert delays.per_mm("F.Cu", 0.2) == pytest.approx(5.94, rel=0.01)
    assert delays.per_mm("B.Cu", 0.2) == delays.per_mm("F.Cu", 0.2)
    assert delays.per_mm("In1.Cu", 0.2) == pytest.approx(7.1, rel=0.02)
    assert delays.copper_uncertainty < LayerDelays(ABSENT, COPPER).copper_uncertainty


def test_a_via_costs_time_a_length_only_measure_does_not_see() -> None:
    delays = LayerDelays(STACKUP, COPPER)
    copper, via = path_delay(delays, [("F.Cu", 0.2, 10.0)], [("F.Cu", "B.Cu"), ("B.Cu", "F.Cu")])
    assert copper == pytest.approx(59.4, rel=0.01)
    assert via == pytest.approx(22.2, rel=0.01)


def test_setup_hold_budget_is_asymmetric_and_can_be_must() -> None:
    budget = skew_budget({"basis": "setup_hold", "clock_mhz": 40, "launch_min_ns": 12.5,
                          "launch_max_ns": 14.0, "setup_ns": 6, "hold_ns": 2, **INTERNAL},
                         LayerDelays(ABSENT, COPPER), 0.01)
    assert (budget.level, budget.lo_ps, budget.hi_ps) == ("must", -10500.0, 5000.0)


def test_clock_budget_follows_the_speed_and_stays_should() -> None:
    delays = LayerDelays(ABSENT, COPPER)
    slow = skew_budget({"basis": "clock", "clock_mhz": 40, **INTERNAL}, delays, 0.01)
    fast = skew_budget({"basis": "clock", "clock_mhz": 200, **INTERNAL}, delays, 0.01)
    assert (slow.level, slow.hi_ps, fast.hi_ps) == ("should", 250.0, 50.0)


def test_the_verdict_is_a_range() -> None:
    delays = LayerDelays(STACKUP, COPPER)
    budget = skew_budget({"basis": "limit", "skew_ps": 50, "internal_skew": {"ps": 20, "note": "n"}},
                         delays, 0.01)
    assert skew_uncertainty(delays, budget, 0.0, 0.0) == 20.0
    assert judge(budget, 25.0, 20.0) == "pass"
    assert judge(budget, 40.0, 20.0) == "undetermined"
    assert judge(budget, 75.0, 20.0) == "fail"


def test_required_additions_are_the_least_that_pass() -> None:
    budget = skew_budget({"basis": "limit", "skew_ps": 10, **INTERNAL}, LayerDelays(ABSENT, COPPER), 0.01)
    # d3 past the top lifts the reference by 15; d1 then has to reach the budget's lower edge.
    added = required_additions(budget, "clk", {"clk": (100.0, 0.0), "d3": (125.0, 0.0), "d1": (80.0, 0.0)})
    assert added == {"clk": 15.0, "d3": 0.0, "d1": 25.0}
    assert required_additions(budget, "clk", {"clk": (100.0, 0.0), "d1": (100.0, 11.0)}) is None
