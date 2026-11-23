"""The review's signal-path, reference-plane, stackup and power-via checks, and the region triage.

Each check gets one board where it fires and one where it stays quiet, built as KiCad text and
read through ``read_pcb_graph`` so the checks see the graph the runner gives them.  The
reference-plane transition has the three counterexamples a "same-net via nearby" shortcut gets
wrong, plus a split crossing on a mixed-net plane layer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_reference_plane import (ReferenceCopper, adjacent_coverage,
                                                    signal_over_power, split_crossing, transition,
                                                    via_slot)
from kicad_auto_mcp.pcb.pcb_render import _build_labels, _pad_text
from kicad_auto_mcp.pcb.pcb_review_triage import _Objects, net_confidence, triage_regions
from kicad_auto_mcp.pcb.pcb_signal_paths import (BRANCH_CHECK, MATCH_CHECK, SERIES_CHECK,
                                                 XSIGNAL_CHECK, branch_only_vias,
                                                 evaluate_signal_paths)
from kicad_auto_mcp.pcb.pcb_via_current import evaluate_via_current

NETS = ("GND", "+3V3", "SIG", "CLK_A", "CLK_B", "D0", "+5V")
NO_STACKUP = {"status": "absent", "layers": [], "board_thickness_mm": 1.6}
NO_SOURCES: frozenset[str] = frozenset()


def board(tmp_path: Path, body: str, name: str = "b") -> dict:
    """A four-layer board (F.Cu, In1.Cu, In2.Cu, B.Cu) with ``body`` and its graph."""
    path = tmp_path / f"{name}.kicad_pcb"
    nets = " ".join(f'(net {index} "{net}")' for index, net in enumerate(NETS, 1))
    path.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        "  (general (thickness 1.6))\n"
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)\n'
        '          (44 "Edge.Cuts" user))\n'
        f'  (net 0 "") {nets}\n'
        f"  {body}\n)", encoding="utf-8")
    return read_pcb_graph(path)


def net(name: str) -> int:
    return NETS.index(name) + 1


def fill(name: str, layer: str, box: tuple[float, float, float, float], uid: str) -> str:
    x0, y0, x1, y1 = box
    pts = f"(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))"
    return (f'(zone (net {net(name)}) (net_name "{name}") (layer "{layer}") (uuid "{uid}") '
            f"(connect_pads (clearance 0.2)) (min_thickness 0.2) (polygon {pts}) "
            f'(filled_polygon (layer "{layer}") {pts}))')


def track(name: str, layer: str, start: tuple[float, float], end: tuple[float, float],
          uid: str) -> str:
    return (f"(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width 0.2) "
            f'(layer "{layer}") (net {net(name)}) (uuid "{uid}"))')


def via(name: str, at: tuple[float, float], uid: str, layers: str = '"F.Cu" "B.Cu"',
        kind: str = "", size: float = 0.6, drill: float = 0.3) -> str:
    return (f"(via {kind} (at {at[0]} {at[1]}) (size {size}) (drill {drill}) (layers {layers}) "
            f'(net {net(name)}) (uuid "{uid}"))')


def part(reference: str, at: tuple[float, float], pads: list[tuple[str, float, str]]) -> str:
    """A front footprint at ``at`` with 0.6 mm square pads ``(number, x offset, net)``."""
    body = "".join(f'(pad "{number}" smd rect (at {dx} 0) (size 0.6 0.6) (layers "F.Cu") '
                   f'(net {net(name)} "{name}") (uuid "{reference}-{number}"))'
                   for number, dx, name in pads)
    return (f'(footprint "Test:P" (layer "F.Cu") (uuid "fp-{reference}") (at {at[0]} {at[1]}) '
            f'(property "Reference" "{reference}") {body})')


def checks_on(graph: dict) -> ReferenceCopper:
    return ReferenceCopper(graph, NO_STACKUP)


# --- reference plane --------------------------------------------------------------------------


def test_adjacent_coverage_flags_a_run_off_the_plane(tmp_path: Path) -> None:
    graph = board(tmp_path, fill("GND", "In1.Cu", (0, 0, 20, 20), "z1")
                  + track("SIG", "F.Cu", (5, 10), (35, 10), "t1"))
    result = adjacent_coverage(graph, checks_on(graph), {})
    assert result["status"] == "fail"
    assert result["findings"][0]["measured"]["gap_mm"] > 10


def test_adjacent_coverage_passes_over_a_whole_plane(tmp_path: Path) -> None:
    graph = board(tmp_path, fill("GND", "In1.Cu", (0, 0, 40, 20), "z1")
                  + track("SIG", "F.Cu", (5, 10), (35, 10), "t1"))
    assert adjacent_coverage(graph, checks_on(graph), {})["status"] == "pass"


def test_transition_on_the_same_plane_passes(tmp_path: Path) -> None:
    """F.Cu and In2.Cu both reference the In1 GND plane: no return discontinuity."""
    graph = board(tmp_path, fill("GND", "In1.Cu", (0, 0, 40, 20), "z1")
                  + track("SIG", "F.Cu", (5, 10), (10, 10), "t1")
                  + via("SIG", (10, 10), "v1", '"F.Cu" "In2.Cu"', "blind")
                  + track("SIG", "In2.Cu", (10, 10), (20, 10), "t2"))
    result = transition(graph, checks_on(graph), {}, set())
    assert result["status"] == "pass", result["findings"]


def two_gnd_planes(extra: str) -> str:
    return (fill("GND", "In1.Cu", (0, 0, 40, 20), "z1") + fill("GND", "In2.Cu", (0, 0, 40, 20), "z2")
            + track("SIG", "F.Cu", (5, 10), (10, 10), "t1") + via("SIG", (10, 10), "v1")
            + track("SIG", "B.Cu", (10, 10), (20, 10), "t2") + extra)


def test_transition_between_two_gnd_planes_needs_a_via_joining_both(tmp_path: Path) -> None:
    """A nearby GND via that reaches only In1 does not carry the return to In2."""
    graph = board(tmp_path, two_gnd_planes(via("GND", (11, 10), "g1", '"F.Cu" "In1.Cu"', "blind")))
    result = transition(graph, checks_on(graph), {}, set())
    assert result["status"] == "fail"
    assert result["findings"][0]["measured"]["case"] == "same_net_planes_unjoined"


def test_transition_between_two_gnd_planes_with_a_stitch_passes(tmp_path: Path) -> None:
    graph = board(tmp_path, two_gnd_planes(via("GND", (11, 10), "g1")))
    assert transition(graph, checks_on(graph), {}, set())["status"] == "pass"


def test_gnd_to_power_transition_is_not_fixed_by_a_gnd_via(tmp_path: Path) -> None:
    graph = board(tmp_path, fill("GND", "In1.Cu", (0, 0, 40, 20), "z1")
                  + fill("+3V3", "In2.Cu", (0, 0, 40, 20), "z2")
                  + track("SIG", "F.Cu", (5, 10), (10, 10), "t1") + via("SIG", (10, 10), "v1")
                  + track("SIG", "B.Cu", (10, 10), (20, 10), "t2") + via("GND", (11, 10), "g1"))
    intent = {"SIG": {"class": "clock", "evidence": True}}
    result = transition(graph, checks_on(graph), intent, set())
    finding = result["findings"][0]
    assert (result["status"], finding["measured"]["case"]) == ("fail", "reference_net_change")
    assert finding["level"] == "must"
    # The same via on a declared branch's stub is at most a should.
    branch = {item["object_id"] for item in graph["objects"]["vias"] if item["net_name"] == "SIG"}
    assert transition(graph, checks_on(graph), intent, branch)["findings"][0]["level"] == "should"


def test_split_crossing_on_a_mixed_net_plane_layer(tmp_path: Path) -> None:
    split = fill("GND", "In1.Cu", (0, 0, 20, 20), "z1") + fill("+3V3", "In1.Cu", (20, 0, 40, 20), "z2")
    crossing = board(tmp_path, split + track("SIG", "F.Cu", (10, 10), (30, 10), "t1"), "cross")
    result = split_crossing(crossing, checks_on(crossing), {})
    assert result["status"] == "fail"
    assert {result["findings"][0]["measured"]["from_reference"][1],
            result["findings"][0]["measured"]["to_reference"][1]} == {"GND", "+3V3"}
    inside = board(tmp_path, split + track("SIG", "F.Cu", (5, 10), (15, 10), "t1"), "inside")
    assert split_crossing(inside, checks_on(inside), {})["status"] == "pass"


def test_via_slot_flags_antipads_that_nearly_touch(tmp_path: Path) -> None:
    plane = fill("GND", "In1.Cu", (0, 0, 40, 20), "z1")
    power = fill("+3V3", "In2.Cu", (0, 0, 40, 20), "z2")
    # Both planes see the through via; each sees a different blind via. Only the
    # shared via connects the two narrow webs, so there is one repair region.
    close = board(tmp_path, plane + power + via("SIG", (10, 10), "a")
                  + via("SIG", (9.1, 10), "b", '"F.Cu" "In1.Cu"', "blind")
                  + via("SIG", (10.9, 10), "c", '"In2.Cu" "B.Cu"', "blind"), "close")
    [group] = via_slot(close, checks_on(close))["findings"]
    assert group["finding_id"] == "pcb.reference_plane.via_slot.via:a"
    assert set(group["measured"]["via_ids"]) == {"via:a", "via:b", "via:c"}
    assert {(p["layer"], p["plane_net"]) for p in group["measured"]["affected_planes"]} == {
        ("In1.Cu", "GND"), ("In2.Cu", "+3V3")}
    assert group["measured"]["web_mm"] < 0.3 and not group["measured"]["slot"]
    apart = board(tmp_path, plane + via("+3V3", (10, 10), "a") + via("+3V3", (13, 10), "b"), "apart")
    assert via_slot(apart, checks_on(apart))["status"] == "pass"


def test_signal_over_power_reports_an_outer_layer_on_a_power_plane(tmp_path: Path) -> None:
    signal = track("SIG", "F.Cu", (5, 10), (15, 10), "t1")
    power = board(tmp_path, fill("+3V3", "In1.Cu", (0, 0, 40, 20), "z1") + signal, "power")
    result = signal_over_power(power, checks_on(power))
    assert result["status"] == "fail" and result["findings"][0]["bbox_mm"] is None
    ground = board(tmp_path, fill("GND", "In1.Cu", (0, 0, 40, 20), "z1") + signal, "ground")
    assert signal_over_power(ground, checks_on(ground))["status"] == "pass"


# --- signal paths ---------------------------------------------------------------------------


def clock_path(**extra) -> dict:
    return {"path_id": "sd_clk", "class": "clock", "direction": "unidirectional",
            "driver": "U1.27", "receivers": ["J2.5"], "branches": [], "evidence_refs": [],
            "series_elements": [{"ref": "R1", "driver_side_pin": "1",
                                 "role": "source_termination", "placement": "near_driver"}],
            **extra}


def series_board(tmp_path: Path, r1_x: float) -> dict:
    return board(tmp_path, part("U1", (0, 0), [("27", 0, "CLK_A")])
                 + part("R1", (r1_x, 0), [("1", 0, "CLK_A"), ("2", 1.5, "CLK_B")])
                 + part("J2", (30, 0), [("5", 0, "CLK_B")]), f"series{r1_x}")


def test_series_termination_far_from_its_driver_fails(tmp_path: Path) -> None:
    graph = series_board(tmp_path, 20)
    result = evaluate_signal_paths(graph, {"signal_paths": [clock_path()]}, NO_SOURCES, NO_STACKUP)[SERIES_CHECK]
    assert result["status"] == "fail"
    assert result["findings"][0]["pads"] == ["U1.27", "R1.1"]


def test_series_termination_next_to_its_driver_passes(tmp_path: Path) -> None:
    graph = series_board(tmp_path, 2)
    assert evaluate_signal_paths(graph, {"signal_paths": [clock_path()]}, NO_SOURCES, NO_STACKUP)[SERIES_CHECK]["status"] \
        == "pass"


def data_board(tmp_path: Path, d0_route: list[tuple[float, float]], *, stub: bool = False) -> dict:
    """U1.1 -> J2.1 on D0 along ``d0_route``, U1.2 -> J2.2 straight on SIG, R3.1 on D0."""
    segments = "".join(track("D0", "F.Cu", a, b, f"d{index}")
                       for index, (a, b) in enumerate(zip(d0_route, d0_route[1:])))
    r3_y = 10 if stub else 0
    return board(tmp_path, part("U1", (0, 0), [("1", 0, "D0")])
                 + part("U2", (0, 5), [("2", 0, "SIG")])
                 + part("J2", (10, 0), [("1", 0, "D0")]) + part("J3", (10, 5), [("2", 0, "SIG")])
                 + part("R3", (5, r3_y), [("1", 0, "D0")]) + segments
                 + (track("D0", "F.Cu", (5, 0), (5, 10), "stub") if stub else "")
                 + track("SIG", "F.Cu", (0, 5), (10, 5), "s1"), f"data{len(d0_route)}{stub}")


def data_path(**extra) -> dict:
    return {"path_id": "d0", "class": "data", "direction": "unidirectional", "driver": "U1.1",
            "receivers": ["J2.1"], "series_elements": [], "branches": [], "evidence_refs": [],
            **extra}


def test_xsignal_detour_fails_and_a_straight_run_passes(tmp_path: Path) -> None:
    detour = data_board(tmp_path, [(0, 0), (0, 20), (10, 20), (10, 0)])
    result = evaluate_signal_paths(detour, {"signal_paths": [data_path()]}, NO_SOURCES, NO_STACKUP)[XSIGNAL_CHECK]
    assert result["status"] == "fail" and result["lengths"]["d0"]["detour_ratio"] > 4
    straight = data_board(tmp_path, [(0, 0), (10, 0)])
    assert evaluate_signal_paths(straight, {"signal_paths": [data_path()]}, NO_SOURCES, NO_STACKUP)[XSIGNAL_CHECK][
        "status"] == "pass"


def test_xsignal_joins_copper_that_overlaps_without_sharing_an_end(tmp_path: Path) -> None:
    """rec8 SD_D0: a track ending 0.35 mm from a via's centre, and a track starting on another's
    body, are connected copper for KiCad, so the path is measured, not undecided."""
    graph = board(tmp_path, part("U1", (0, 0), [("1", 0, "D0")]) + part("J2", (10, 0), [("1", 0, "D0")])
                  + track("D0", "F.Cu", (0, 0), (4, 0), "a") + via("D0", (4.35, 0), "v1")
                  + track("D0", "B.Cu", (4.35, 0), (7, 0), "b") + via("D0", (7, 0), "v2")
                  + track("D0", "F.Cu", (7, 0), (8, 0), "c") + track("D0", "F.Cu", (8.15, 0.1), (10, 0), "d"))
    measured = evaluate_signal_paths(graph, {"signal_paths": [data_path()]}, NO_SOURCES, NO_STACKUP)[XSIGNAL_CHECK][
        "lengths"]["d0"]
    assert measured["missing_legs"] == [] and measured["via_count"] == 2
    assert 9.5 < measured["length_mm"] < 10.5


def test_match_group_limit_from_evidence_is_must(tmp_path: Path) -> None:
    group = {"group_id": "sd", "reference_path": "sig",
             "timing": {"basis": "limit", "window_mm": 1.27,
                        "internal_skew": {"ps": 0, "note": "bare parts"}},
             "evidence_refs": ["espressif-p4-layout"]}
    sig = {**data_path(), "path_id": "sig", "driver": "U2.2", "receivers": ["J3.2"],
           "match_group": group}
    detour = data_board(tmp_path, [(0, 0), (0, 20), (10, 20), (10, 0)])
    result = evaluate_signal_paths(detour, {"signal_paths": [
        sig, data_path(match_group=group)]}, frozenset({"espressif-p4-layout"}), NO_STACKUP)[MATCH_CHECK]
    assert (result["status"], result["level"]) == ("fail", "must")
    matched = data_board(tmp_path, [(0, 0), (10, 0)])
    assert evaluate_signal_paths(matched, {"signal_paths": [
        sig, data_path(match_group=group)]}, NO_SOURCES, NO_STACKUP)[MATCH_CHECK]["status"] == "pass"


def test_branch_stub_long_pull_up_fails_and_an_inline_one_passes(tmp_path: Path) -> None:
    path = data_path(branches=[{"ref": "R3", "role": "pull_up"}])
    stub = data_board(tmp_path, [(0, 0), (5, 0), (10, 0)], stub=True)
    result = evaluate_signal_paths(stub, {"signal_paths": [path]}, NO_SOURCES, NO_STACKUP)[BRANCH_CHECK]
    assert result["status"] == "fail" and result["findings"][0]["measured"]["stub_mm"] >= 10
    inline = data_board(tmp_path, [(0, 0), (5, 0), (10, 0)])
    assert evaluate_signal_paths(inline, {"signal_paths": [path]}, NO_SOURCES, NO_STACKUP)[BRANCH_CHECK]["status"] == "pass"


def test_signal_path_checks_are_not_applicable_without_a_handoff(tmp_path: Path) -> None:
    graph = data_board(tmp_path, [(0, 0), (10, 0)])
    results = evaluate_signal_paths(graph, None, NO_SOURCES, NO_STACKUP)
    assert {result["status"] for result in results.values()} == {"not_applicable"}
    assert all(result["reason"] for result in results.values())


# --- power vias -------------------------------------------------------------------------------


RAIL = {"rails": [{"net": "+5V", "power_budget": {
    "continuous_current_a": 3.0, "current_basis": "datasheet", "evidence_refs": ["regulator"],
    "temperature_rise_c": 10.0}}]}
SOURCED = {"status": "read", "layers": [], "board_thickness_mm": 1.6}


def test_via_current_too_few_vias_with_sourced_inputs_is_must(tmp_path: Path) -> None:
    graph = board(tmp_path, via("+5V", (10, 10), "p1"))
    result = evaluate_via_current(graph, SOURCED, RAIL, via_plating_mm=0.025)
    assert (result["status"], result["level"]) == ("fail", "must")
    assert evaluate_via_current(graph, SOURCED, RAIL)["level"] == "should"


def test_via_current_enough_vias_passes(tmp_path: Path) -> None:
    graph = board(tmp_path, "".join(via("+5V", (10 + 0.8 * index, 10), f"p{index}")
                                    for index in range(5)))
    assert evaluate_via_current(graph, SOURCED, RAIL, via_plating_mm=0.025)["status"] == "pass"


# --- triage -----------------------------------------------------------------------------------


def finding(finding_id: str, box: list[float] | None, level: str = "should",
            check_id: str = "pcb.reference_plane.adjacent_coverage", net_name: str = "SIG",
            exceedance: float = 1.0) -> dict:
    return {"finding_id": finding_id, "check_id": check_id, "outcome": "fail", "level": level,
            "net_name": net_name, "signal_class": None, "exceedance": exceedance,
            "bbox_mm": box, "objects": [], "pads": [], "message": finding_id, "measured": {}}


def test_triage_puts_blockers_first_merges_neighbours_and_keeps_board_level_apart(
        tmp_path: Path) -> None:
    graph = board(tmp_path, "")
    report = {"net_intent": {}, "reference_blocks": {}, "checks": {"x": {"findings": [
        finding("big.a", [0, 0, 1, 1], exceedance=5.0),
        finding("big.b", [2, 0, 3, 1], exceedance=5.0),
        finding("blocker", [50, 50, 51, 51], level="must"),
        finding("small", [100, 0, 101, 1], exceedance=0.2),
        finding("stackup", None, check_id="pcb.stackup.signal_over_power"),
        # A rail without a power_budget: unknown, nothing to exceed.
        {**finding("unbudgeted", [150, 0, 151, 1], check_id="pcb.power.entry_current"),
         "outcome": "unknown", "exceedance": None},
    ]}}}
    triage = triage_regions(report, graph)
    assert [region["findings"] for region in triage["regions"]] == [
        ["blocker"], ["big.a", "big.b"], ["small"]]
    assert [region["findings"] for region in triage["reported_regions"]] == [["unbudgeted"]]
    assert triage["regions"][0]["blocker"] is True
    assert [row["finding_id"] for row in triage["board_level"]] == ["stackup"]
    assert triage["route_quality"] == "unavailable"


def test_triage_caps_a_region_so_it_cannot_swallow_the_board(tmp_path: Path) -> None:
    graph = board(tmp_path, "")
    chain = [finding(f"f{index}", [index * 3.0, 0, index * 3.0 + 1, 1]) for index in range(30)]
    report = {"net_intent": {}, "reference_blocks": {}, "checks": {"x": {"findings": chain}}}
    regions = triage_regions(report, graph)
    every = regions["regions"] + regions["reported_regions"]
    assert len(every) > 1
    assert all(region["bbox_mm"][2] - region["bbox_mm"][0] <= 30.0 for region in every)


def test_net_confidence_folds_electrical_deductions_into_route_confidence(tmp_path: Path) -> None:
    graph = board(tmp_path, "")
    route = {"per_net": [{"net_name": "SIG", "confidence": 0.7, "confidence_deductions":
                          {"detour": 0.3}, "objects": {}}]}
    rows = net_confidence([finding("gap", [0, 0, 1, 1])], _Objects(graph), route, {})
    assert rows["SIG"]["electrical_deductions"] == {"return_path": 0.1}
    assert rows["SIG"]["confidence"] == pytest.approx(0.6)
    assert rows["SIG"]["band"] == "medium"


# --- rendering --------------------------------------------------------------------------------


def test_labels_only_letter_pads_on_rendered_copper() -> None:
    extract = {"pads": [
        {"alias": "U1.1", "net": "SIG", "x": 1, "y": 1, "size": [1, 1], "layers": ["F.Cu"]},
        {"alias": "U2.1", "net": "SIG", "x": 3, "y": 1, "size": [1, 1], "layers": ["B.Cu"]}],
        "tracks": [], "footprints": [
            {"ref": "U1", "x": 1, "y": 1, "side": "front"},
            {"ref": "U2", "x": 3, "y": 1, "side": "back"}]}
    labels = _build_labels(extract, {"pads": True}, [0, 0, 10, 10], layers=["F.Cu"])
    assert {label["pad"]["alias"] for label in labels if label["kind"] == "pad"} == {"U1.1"}
    assert {label["text"] for label in labels if label["kind"] == "footprint"} == {"U1"}


def test_rotated_pad_text_turns_with_the_pad() -> None:
    colors = {"pad": "#FFFFFF", "halo": "#000000"}
    pad = {"x": 5, "y": 5, "size": [2.0, 0.5], "rotation_deg": 90}
    text = _pad_text(pad, ["U1.27"], colors=colors)
    assert 'rotate(-90.000 5.0000 5.0000)' in text
    assert _pad_text({**pad, "rotation_deg": 0}, ["U1.27"], colors=colors).count("rotate") == 0


def test_only_a_declared_branch_stub_makes_its_vias_branch_vias(tmp_path: Path) -> None:
    graph = board(tmp_path, part("U1", (0, 0), [("1", 0, "D0")]) + part("J2", (10, 0), [("1", 0, "D0")])
                  + part("R3", (5, 10), [("1", 0, "D0")])
                  + track("D0", "F.Cu", (0, 0), (10, 0), "m1")
                  + track("D0", "F.Cu", (5, 0), (5, 3), "b1") + via("D0", (5, 3), "v1")
                  + track("D0", "B.Cu", (5, 3), (5, 7), "b2") + via("D0", (5, 7), "v2")
                  + track("D0", "F.Cu", (5, 7), (5, 10), "b3"), "branch")
    ids = {item["object_id"] for item in graph["objects"]["vias"]}
    declared = data_path(branches=[{"ref": "R3", "role": "pull_up"}])
    assert branch_only_vias(graph, [declared]) == ids
    # The same stub undeclared keeps its vias at the net's level.
    assert branch_only_vias(graph, [data_path()]) == set()
