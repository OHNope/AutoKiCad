"""Placement gate: side-aware envelopes, pad access and fine-pitch field escape capacity.

Regressions from the Stamp-P4 camera adapter run (2026-10-09): a B.Cu header blocked every F.Cu
part above it; four 0402s between a routed lane and the board edge passed the gate with every pad
boxed in; and a 2x8 0.4 mm header whose second row sat 0.7 mm from the edge passed although its
inner row needed more vias between the rows than the project via fits.
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from kicad_auto_mcp.pcb.pcb_placement_fanout import PinClearance
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_layout import plan_pcb_layout
from kicad_auto_mcp.core.geometry import point_in_polygon
from kicad_auto_mcp.pcb.pcb_placement_corridors import (
    SIGNAL_PATH, build_routing_corridors, corridor_polygons,
)
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement
from board_fixtures import skew_window


def _board(tmp_path: Path, body: str, outline: tuple[float, float, float, float],
           *, via: tuple[float, float] = (0.6, 0.3)) -> Path:
    x0, y0, x1, y1 = outline
    edges = "".join(
        f'  (gr_line (start {a} {b}) (end {c} {d}) (stroke (width 0.05) (type default)) '
        f'(layer "Edge.Cuts") (uuid "edge-{index}"))\n'
        for index, (a, b, c, d) in enumerate(((x0, y0, x1, y0), (x1, y0, x1, y1),
                                              (x1, y1, x0, y1), (x0, y1, x0, y0))))
    path = tmp_path / "access.kicad_pcb"
    path.write_text('(kicad_pcb (version 20240108) (generator pcbnew)\n'
                    '  (general (thickness 1.6))\n'
                    '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                    '  (setup (pad_to_mask_clearance 0))\n'
                    f'{body}{edges})\n', encoding="utf-8")
    path.with_suffix(".kicad_pro").write_text(json.dumps({
        "board": {"design_settings": {"rules": {
            "min_copper_edge_clearance": 0.5, "min_track_width": 0.09}}},
        "net_settings": {"classes": [{"name": "Default", "track_width": 0.2, "clearance": 0.2,
                                      "via_diameter": via[0], "via_drill": via[1]}]},
    }), encoding="utf-8")
    return path


def _nets(names: list[str]) -> str:
    return '  (net 0 "")' + "".join(f' (net {index + 1} "{name}")'
                                   for index, name in enumerate(names)) + "\n"


def _pad(number: str, x: float, y: float, size: tuple[float, float], net: tuple[int, str] | None,
         layer: str = "F") -> str:
    net_text = f' (net {net[0]} "{net[1]}")' if net else ""
    return (f'    (pad "{number}" smd rect (at {x:.4f} {y:.4f}) (size {size[0]} {size[1]}) '
            f'(layers "{layer}.Cu" "{layer}.Mask"){net_text})\n')


def _footprint(reference: str, at: tuple[float, float], layer: str, courtyard: float,
               pads: str, courtyard_y: float | None = None) -> str:
    half_y = courtyard if courtyard_y is None else courtyard_y
    return (f'  (footprint "Test:{reference}" (layer "{layer}.Cu") (uuid "{footprint_id(reference)}") '
            f'(at {at[0]} {at[1]})\n'
            f'    (property "Reference" "{reference}") (property "Value" "X")\n'
            f'    (fp_rect (start {-courtyard} {-half_y}) (end {courtyard} {half_y}) '
            f'(stroke (width 0.05) (type default)) (fill none) (layer "{layer}.CrtYd"))\n'
            f'{pads}  )\n')


def footprint_id(reference: str) -> str:
    return str(uuid5(NAMESPACE_URL, "kicad-auto-test-access:" + reference))


HEADER_NETS = [f"S{index}" for index in range(1, 17)] + ["GND"]


def _header(layer: str = "B") -> str:
    """A Panasonic A4S-like 2x8 0.4 mm header at (20, 20): rows 1.75 mm apart, GND mounting pads."""
    pads = "".join(_pad(str(index + 1), (index // 2 - 3.5) * 0.4, 0.875 if index % 2 else -0.875,
                        (0.23, 0.65), (index + 1, f"S{index + 1}"), layer)
                   for index in range(16))
    pads += "".join(_pad("MP", x, y, (0.45, 0.53), (17, "GND"), layer)
                    for x in (-2.2, 2.2) for y in (-0.565, 0.565))
    return _footprint("J1", (20, 20), layer, 2.75, pads, 1.45)


def _header_partner() -> str:
    """The far ends of the header nets, so every header pad is on a routed net."""
    pads = "".join(_pad(str(index + 1), (index - 8) * 1.5, 0, (1, 1), (index + 1, name))
                   for index, name in enumerate(HEADER_NETS))
    return _footprint("U1", (20, 10), "F", 13.5, pads, 1)


def test_an_f_cu_part_may_sit_above_a_b_cu_part(tmp_path: Path) -> None:
    resistor = (_pad("1", -0.51, 0, (0.54, 0.64), None) +
                _pad("2", 0.51, 0, (0.54, 0.64), None))
    above = _footprint("R1", (20, 20), "F", 0.93, resistor, 0.47)
    board = _board(tmp_path, _nets(HEADER_NETS) + _header() + _header_partner() + above,
                   (5, 5, 35, 30))

    gate = validate_placement(board, clearance_mm=0.2)
    assert gate["envelope_collisions"] == []
    assert gate["gate"]["kicad_courtyard_overlap_count"] == 0

    # A drilled pin does reach the other side, exactly where KiCad's pth_inside_courtyard looks.
    through = above.replace('smd rect', 'thru_hole circle').replace(
        '(layers "F.Cu" "F.Mask")', '(drill 0.3) (layers "*.Cu" "*.Mask")')
    board = _board(tmp_path, _nets(HEADER_NETS) + _header() + _header_partner() + through,
                   (5, 5, 35, 30))
    collisions = validate_placement(board, clearance_mm=0.2)["envelope_collisions"]
    assert [(item["second"]["reference"], item["envelope_basis"]) for item in collisions] == [
        ("R1", "through_hole")]


def test_a_pad_boxed_in_by_neighbours_and_the_edge_with_no_via_site_is_blocking(
        tmp_path: Path) -> None:
    # Four 0402s at 2.1 mm pitch (0.54 mm pad gaps), the board edge 0.48 mm below the pads and a
    # routed lane 0.25 mm above them.  Even necked to the 0.09 mm floor, R2.1 can neither leave
    # on F.Cu nor drop a 0.6 mm via.
    resistors = "".join(
        _footprint(reference, (x, 20), "F", 0.93,
                   _pad("1", -0.51, 0, (0.54, 0.64), (1, "SIG") if reference == "R2" else None) +
                   _pad("2", 0.51, 0, (0.54, 0.64), None), 0.47)
        for reference, x in (("R1", 10.0), ("R2", 12.1), ("R3", 14.2), ("R4", 16.3)))
    partner = _footprint("TP1", (12, 10), "F", 1, _pad("1", 0, 0, (1, 1), (1, "SIG")))
    lane = ('  (segment (start 2 19.33) (end 28 19.33) (width 0.2) (layer "F.Cu") (net 2) '
            '(uuid "lane"))\n')
    board = _board(tmp_path, _nets(["SIG", "LANE"]) + resistors + partner + lane,
                   (0, 5, 30, 20.8))

    gate = validate_placement(board, clearance_mm=0.1)
    closed = [item for item in gate["fanout_feasibility"]["findings"]
              if item["kind"] == "pad_access_closed"]
    assert [item["pad_alias"] for item in closed] == ["R2.1"]
    assert closed[0]["blocking"] is True and closed[0]["access"] is None
    assert {row["label"] for row in closed[0]["blockers"]} >= {"R1", "LANE", "board edge"}
    assert gate["gate"]["passed"] is False
    assert gate["gate"]["pad_access_closed_count"] == 1


def test_a_two_row_header_whose_inner_row_cannot_get_enough_vias_is_blocking(
        tmp_path: Path) -> None:
    # The header's second row ends 0.7 mm from the edge: its pads must leave between the rows,
    # where one lane of 0.6 mm vias and one track past each mounting pad give four exits for six.
    body = _nets(HEADER_NETS) + _header() + _header_partner()
    board = _board(tmp_path, body, (5, 5, 35, 21.9))

    gate = validate_placement(board, clearance_mm=0.2)
    [field] = gate["fanout_feasibility"]["field_findings"]
    assert field["blocking"] is True
    assert field["demand_pads"] == ["J1.4", "J1.6", "J1.8", "J1.10", "J1.12", "J1.14"]
    assert field["escape_capacity"] < field["demand_pad_count"]
    assert gate["gate"]["pin_field_escape_blocked_count"] == 1
    assert gate["gate"]["passed"] is False

    # At a 0.3 mm via the same channel holds a via per pad: the verdict follows the via floor.
    board = _board(tmp_path, body, (5, 5, 35, 21.9), via=(0.3, 0.15))
    [field] = validate_placement(board, clearance_mm=0.2)["fanout_feasibility"]["field_findings"]
    assert field["blocking"] is False


USB_PAIR = [{"nets": ["DP", "DN"], "profile": {
    "schema_version": "special_routing_profile.v1", "profile_id": "usb", "kind": "differential_pair",
    "evidence_refs": [], "trace_width_mm": 0.2, "target_spacing_mm": 0.4,
    "skew": skew_window(0.5)}}]


def _pair_board(tmp_path: Path, resistor_at: tuple[float, float]) -> Path:
    """A USB pair from J1 at x=10 to U1 at x=30 and an unrelated 0402 at ``resistor_at``."""
    ends = "".join(
        _footprint(reference, (x, 20), "F", 1.2,
                   _pad("1", 0, -0.4, (0.6, 0.3), (1, "DP")) +
                   _pad("2", 0, 0.4, (0.6, 0.3), (2, "DN")), 1.0)
        for reference, x in (("J1", 10), ("U1", 30)))
    resistor = _footprint("R1", resistor_at, "F", 0.93,
                          _pad("1", -0.51, 0, (0.54, 0.64), (3, "SDA")) +
                          _pad("2", 0.51, 0, (0.54, 0.64), (3, "SDA")), 0.47)
    return _board(tmp_path, _nets(["DP", "DN", "SDA"]) + ends + resistor, (0, 10, 40, 30))


def test_a_resistor_across_a_declared_pair_corridor_blocks_naming_the_pair(
        tmp_path: Path) -> None:
    # Before the pair is routed nothing is in R1's way, so only the reserved corridor sees it.
    gate = validate_placement(_pair_board(tmp_path, (20, 20)), clearance_mm=0.2,
                              declared_pairs=USB_PAIR)

    [intrusion] = gate["corridor_intrusions"]
    assert (intrusion["corridor_id"], intrusion["corridor_kind"], intrusion["intruder"]) == (
        "pair:usb", "differential_pair", "R1")
    assert intrusion["corridor_nets"] == ["DP", "DN"]
    assert intrusion["blocking"] is True and intrusion["shortfall_mm"] > 0
    assert gate["gate"]["passed"] is False
    [corridor] = [row for row in gate["routing_corridors"] if row["corridor_id"] == "pair:usb"]
    assert corridor["copper_width_mm"] == 0.6 and corridor["polygons_mm"]


def test_a_resistor_clear_of_the_pair_corridor_passes(tmp_path: Path) -> None:
    gate = validate_placement(_pair_board(tmp_path, (20, 23)), clearance_mm=0.2,
                              declared_pairs=USB_PAIR)

    assert gate["corridor_intrusions"] == []
    assert gate["corridors_reserved"]["by_kind"] == {"differential_pair": 1}
    assert gate["gate"]["passed"] is True


def _lga_board(tmp_path: Path, pad_mm: float = 0.3) -> Path:
    """A 4x4 0.5 mm LGA U2 whose sixteen nets all run to U1."""
    names = [f"B{index}" for index in range(16)]
    array = "".join(_pad(str(index + 1), (index % 4 - 1.5) * 0.5, (index // 4 - 1.5) * 0.5,
                         (pad_mm, pad_mm), (index + 1, name)) for index, name in enumerate(names))
    partner = "".join(_pad(str(index + 1), (index - 8) * 1.5, 0, (1, 1), (index + 1, name))
                      for index, name in enumerate(names))
    body = (_nets(names) + _footprint("U2", (20, 20), "F", 1.2, array) +
            _footprint("U1", (20, 10), "F", 13.5, partner, 1))
    return _board(tmp_path, body, (5, 5, 35, 30))


def _unchecked(gate: dict) -> dict:
    [item] = [item for item in gate["fanout_feasibility"]["field_findings"]
              if item["kind"] == "pin_field_escape_unchecked"]
    return item


def _track_wall(uuid: str, box: tuple[float, float, float, float]) -> str:
    """A rule area forbidding tracks and vias but not footprints."""
    x0, y0, x1, y1 = box
    return (f'  (zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (uuid "{uuid}")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) '
            '(copperpour allowed) (footprints allowed))\n'
            f'    (polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))))\n')


def test_a_pair_corridor_follows_the_path_routing_can_take(tmp_path: Path) -> None:
    # J1 (5, 5) and U1 (35, 25) are diagonal, but track-free rule areas leave the pair only an
    # L: down the left side, then along a 2 mm channel at y 23.5..25.5.  A resistor on the
    # straight line between the ends is not in the pair's way; one in the channel is.
    def gate(resistor_at: tuple[float, float]) -> dict:
        ends = "".join(_footprint(reference, at, "F", 1.2,
                                  _pad("1", 0, -0.4, (0.6, 0.3), (1, "DP")) +
                                  _pad("2", 0, 0.4, (0.6, 0.3), (2, "DN")), 1.0)
                       for reference, at in (("J1", (5, 5)), ("U1", (35, 25))))
        resistor = _footprint("R1", resistor_at, "F", 0.93,
                              _pad("1", -0.51, 0, (0.54, 0.64), (3, "SDA")) +
                              _pad("2", 0.51, 0, (0.54, 0.64), (3, "SDA")), 0.47)
        walls = _track_wall("upper", (7, 0, 40, 23.5)) + _track_wall("lower", (0, 25.5, 40, 30))
        board = _board(tmp_path, _nets(["DP", "DN", "SDA"]) + ends + resistor + walls,
                       (0, 0, 40, 30))
        return validate_placement(board, clearance_mm=0.2, declared_pairs=USB_PAIR)

    beside = gate((20, 15))
    assert beside["corridor_intrusions"] == []
    assert beside["corridors_reserved"]["corridors"][0]["geometry"] == "coarse_path"

    [intrusion] = gate((20, 24.5))["corridor_intrusions"]
    assert (intrusion["intruder"], intrusion["corridor_id"], intrusion["blocking"]) == (
        "R1", "pair:usb", True)


def test_a_signal_path_trunk_follows_the_path_routing_can_take(tmp_path: Path) -> None:
    # rec11: a keep-out forced an L-shaped trunk and the straight band missed it, so the
    # shortening pass moved pull-ups onto the real path.  Same L channel as the pair above.
    ends = "".join(_footprint(reference, at, "F", 1.2, _pad("1", 0, 0, (0.6, 0.3), (1, "SIG")), 1.0)
                   for reference, at in (("J1", (5, 5)), ("U1", (35, 25))))
    walls = _track_wall("upper", (7, 0, 40, 23.5)) + _track_wall("lower", (0, 25.5, 40, 30))
    graph = read_pcb_graph(_board(tmp_path, _nets(["SIG"]) + ends + walls, (0, 0, 40, 30)))
    intent = {"signal_paths": [{"path_id": "sig", "anchor": ("J1", "1"), "series": [],
                                "receiver": ("U1", "1"), "source": "pcb_guidance.signal_paths"}]}
    corridors, _ = build_routing_corridors(
        graph, clearance_mm=0.2, pin_clearance=PinClearance(0.2), track_width_mm=0.2,
        default_track_width_mm=0.2, net_track_widths_mm=None, access_rules=None, intent=intent)
    [trunk] = [row for row in corridors if row["kind"] == SIGNAL_PATH]
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    poses = {key: {"x_mm": item["position"]["x_mm"], "y_mm": item["position"]["y_mm"],
                   "rotation_deg": item["rotation_deg"]} for key, item in footprints.items()}
    polygons = corridor_polygons(trunk, poses, footprints)
    covers = [any(point_in_polygon(point, polygon, include_boundary=True) for polygon in polygons)
              for point in ((20.0, 23.85), (20.0, 15.0))]
    assert covers == [True, False]


def test_a_pair_declared_to_the_gate_is_kept_clear_by_automatic_layout(tmp_path: Path) -> None:
    # The pair ends are locked; R1 sits across the band between them.  The gate is told about
    # the pair once; automatic layout, which takes no pair argument, must move R1 off it.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "workspace.json").write_text("{}", encoding="utf-8")
    board = _pair_board(workspace, (20, 20))
    board.write_text(board.read_text(encoding="utf-8").replace(
        f'(layer "F.Cu") (uuid "{footprint_id("J1")}")',
        f'(layer "F.Cu") (uuid "{footprint_id("J1")}") (locked yes)').replace(
        f'(layer "F.Cu") (uuid "{footprint_id("U1")}")',
        f'(layer "F.Cu") (uuid "{footprint_id("U1")}") (locked yes)'),
        encoding="utf-8")
    assert validate_placement(board, clearance_mm=0.2,
                              declared_pairs=USB_PAIR)["gate"]["corridor_blocking_count"] == 1

    plan = plan_pcb_layout(board, clearance_mm=0.2, force_iterations=0, anneal_iterations=0,
                           placement_constraints=[], candidate_count=1,
                           board_outline_source="existing_saved_edge_cuts")
    [pose] = [item for item in plan["candidate"]["poses"]
              if item["footprint"]["fallback_key"] == "R1"]
    assert abs(pose["y_mm"] - 20) > 0.47 + 0.3 + 0.2


def test_automatic_layout_steps_a_part_out_of_a_fine_pitch_escape_fan(tmp_path: Path) -> None:
    # R1 is legal at (20, 17.5) but sits in the fan J1's upper row escapes through, a warning
    # corridor.  Half a millimetre clears it, cheaper than the corridor's soft cost.
    def locked(text: str, reference: str) -> str:
        return text.replace(f'(uuid "fp-{reference}")', f'(uuid "fp-{reference}") (locked yes)')

    resistor = _footprint("R1", (20, 17.5), "F", 0.93,
                          _pad("1", -0.51, 0, (0.54, 0.64), None) +
                          _pad("2", 0.51, 0, (0.54, 0.64), None), 0.47)
    partner = locked(_header_partner().replace("(at 20 10)", "(at 20 4)"), "U1")
    board = _board(tmp_path, _nets(HEADER_NETS) + locked(_header("F"), "J1") + partner + resistor,
                   (0, 0, 40, 30))
    [warning] = validate_placement(board, clearance_mm=0.2)["corridor_intrusions"]
    assert (warning["intruder"], warning["corridor_kind"], warning["blocking"]) == (
        "R1", "pin_field_escape", False)

    plan = plan_pcb_layout(board, clearance_mm=0.2, force_iterations=0, anneal_iterations=0,
                           placement_constraints=[], candidate_count=1,
                           board_outline_source="existing_saved_edge_cuts")
    [pose] = [item for item in plan["candidate"]["poses"]
              if item["footprint"]["fallback_key"] == "R1"]
    assert pose["y_mm"] < 17.5


def test_a_three_row_pad_array_reports_escape_capacity_not_checked(tmp_path: Path) -> None:
    # A 4x4 0.5 mm LGA: its four interior pads escape between other pads or by via, which the
    # two-row field model cannot judge -- the gate must say so instead of passing silently.
    gate = validate_placement(_lga_board(tmp_path), clearance_mm=0.1)

    unchecked = _unchecked(gate)
    assert unchecked["reference"] == "U2" and unchecked["blocking"] is True
    assert unchecked["interior_pads"] == ["U2.6", "U2.7", "U2.10", "U2.11"]
    assert "escape capacity not checked" in unchecked["message"]
    assert gate["gate"]["escape_capacity_unchecked_count"] == 1
    assert gate["gate"]["passed"] is False
    assert "escape_capacity_of_3plus_row_pin_fields" in gate["not_checked"]


def test_a_user_accepted_pad_array_passes_until_its_footprint_changes(tmp_path: Path) -> None:
    from kicad_auto_mcp.tools.pcb_displacement_tools import confirm_pcb_pin_field_escape

    board = _lga_board(tmp_path)
    recorded = confirm_pcb_pin_field_escape(str(board), "U2", "user: fan-out is via-in-pad")
    assert recorded["binding"]["library_id"] == "Test:U2"

    gate = validate_placement(board, clearance_mm=0.1)
    accepted = _unchecked(gate)
    assert accepted["blocking"] is False
    assert accepted["user_accepted"]["confirmation_id"] == recorded["confirmation_id"]
    assert gate["gate"]["passed"] is True
    assert gate["gate"]["escape_capacity_unchecked_accepted_count"] == 1

    # The same reference with another land pattern is not what the user accepted.
    swapped = validate_placement(_lga_board(tmp_path, pad_mm=0.25), clearance_mm=0.1)
    assert _unchecked(swapped)["blocking"] is True
    assert _unchecked(swapped)["confirmation_invalidated"]["changed"] == ["pad_geometry"]
    assert swapped["gate"]["passed"] is False


def test_a_declared_signal_path_reserves_its_trunk_against_other_parts(tmp_path: Path) -> None:
    graph = read_pcb_graph(_pair_board(tmp_path, (20, 20)))
    intent = {"signal_paths": [{"path_id": "dp", "anchor": ("J1", "1"), "series": [],
                                "receiver": ("U1", "1"), "source": "pcb_guidance.signal_paths"}]}
    corridors, skipped = build_routing_corridors(
        graph, clearance_mm=0.2, pin_clearance=PinClearance(0.2), track_width_mm=0.2, default_track_width_mm=0.2,
        net_track_widths_mm=None, access_rules=None, intent=intent)
    [trunk] = [row for row in corridors if row["kind"] == SIGNAL_PATH]
    assert skipped == [] and trunk["blocking"] is False and len(trunk["segments"]) == 1
    # Only the chain's own parts are exempt: R1 (another net) warns, and so would a pull-up on DP.
    exempt = {item.removeprefix("footprint:") for item in trunk["exempt_footprint_ids"]}
    assert exempt == {footprint_id("J1"), footprint_id("U1")}
