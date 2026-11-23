"""Retro sc035hgs gate fixes: fan-out double subtraction, source-envelope blocking, pilot keying,
pilot budget cap and the power pin-field warning (algo-decisions A6, A1.3, A9; api-gaps C8/C9).

The fixture is an FH12-like 0.5 mm-pitch single-row FFC connector ``J2``: 0.3 mm pads with a
0.2 mm gap.  At track 0.2 / clearance 0.2 every pin escapes axially (the centreline channel is
0.1 mm), which the old double subtraction reported as sealed on every pin.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_layer_roles import default_four_layer_board_text
from kicad_auto_mcp.pcb.pcb_placement_fanout import (PinClearance, CLASSIFICATION_SINGLE_MOVEABLE,
                                                 CLASSIFICATION_SOURCE_ENVELOPE,
                                                 fanout_feasibility)
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement
from kicad_auto_mcp.tools.pcb_power_sizing_tools import plan_pcb_power_distribution
from kicad_auto_mcp.pcb.pcb_routing_gates import (PilotPassRequired, recommend_pilot_budget,
                                              record_pilot, require_pilot)

PITCH = 0.5
NETS = ["S1", "S2", "DVDD", "S4", "S5", "S6"]


def _fh12_body(*, blockers: bool = False) -> str:
    nets = " ".join(f'(net {index + 1} "{name}")' for index, name in enumerate(NETS))
    j2_pads = "\n".join(
        f'    (pad "{index + 1}" smd rect (at {(index - 2.5) * PITCH:.3f} 0) (size 0.3 1.3) '
        f'(layers "F.Cu" "F.Mask") (net {index + 1} "{name}") (uuid "pad-j2-{index + 1}"))'
        for index, name in enumerate(NETS))
    u1_pads = "\n".join(
        f'    (pad "{index + 1}" smd rect (at {(index - 2.5) * 1.5:.3f} 0) (size 1 1) '
        f'(layers "F.Cu" "F.Mask") (net {index + 1} "{name}") (uuid "pad-u1-{index + 1}"))'
        for index, name in enumerate(NETS))
    extra = ""
    if blockers:
        # Foreign envelopes 0.3 mm above and below the pin row: inside the 0.6 mm escape band.
        extra = "".join(f'''
  (footprint "Test:X" (layer "F.Cu") (uuid "fp-{ref}") (at 10 {y})
    (property "Reference" "{ref}") (property "Value" "X")
    (fp_rect (start -2 -0.5) (end 2 0.5)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd")))'''
                        for ref, y in (("X1", 18.85), ("X2", 21.15)))
    return f'''
  (net 0 "") {nets}
  (footprint "Conn:FH12-6S-0.5SH" (layer "F.Cu") (uuid "fp-j2") (at 10 20)
    (property "Reference" "J2") (property "Value" "FH12")
    (fp_rect (start -1.7 -0.7) (end 1.7 0.7)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
{j2_pads})
  (footprint "Test:U" (layer "F.Cu") (uuid "fp-u1") (at 40 20)
    (property "Reference" "U1") (property "Value" "IC")
    (fp_rect (start -5 -1) (end 5 1)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
{u1_pads}){extra}
  (gr_line (start 0 0) (end 60 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 60 0) (end 60 40) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 60 40) (end 0 40) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start 0 40) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4"))
'''


def _board(tmp_path: Path, *, blockers: bool = False, project: dict | None = None) -> Path:
    text = default_four_layer_board_text().rstrip()
    board = tmp_path / "fh12.kicad_pcb"
    board.write_text(text[:-1] + _fh12_body(blockers=blockers) + ")\n", encoding="utf-8")
    if project is not None:
        board.with_suffix(".kicad_pro").write_text(json.dumps(project), encoding="utf-8")
    return board


def _project(patterns: list[dict] | None = None) -> dict:
    return {"meta": {"filename": "fh12.kicad_pro", "version": 3},
            "net_settings": {"classes": [
                {"name": "Default", "track_width": 0.2, "clearance": 0.2,
                 "via_diameter": 0.6, "via_drill": 0.3},
                {"name": "PWR", "track_width": 0.35, "clearance": 0.2,
                 "via_diameter": 0.6, "via_drill": 0.3}],
                "netclass_patterns": patterns or []}}


@pytest.fixture(autouse=True)
def _no_width_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_NETCLASS_WIDTH_CACHE", "off")


def test_fh12_half_mm_pitch_escape_is_not_sealed(tmp_path: Path) -> None:
    result = fanout_feasibility(read_pcb_graph(_board(tmp_path)),
                                track_width_mm=0.2, clearance=PinClearance(0.2))
    assert result["findings"] == []


def test_truly_blocked_pin_field_is_sealed_but_informative(tmp_path: Path) -> None:
    board = _board(tmp_path)
    # 0.35 mm cannot leave a 0.3 mm pad at 0.5 mm pitch with 0.2 mm clearance: the centreline
    # channel is -0.05 mm.  Keyed by net *name*, not str(net_code).
    fanout = fanout_feasibility(read_pcb_graph(board), track_width_mm=0.2, clearance=PinClearance(0.2),
                                net_track_widths_mm={"DVDD": 0.35})
    assert [item["pad_alias"] for item in fanout["findings"]] == ["J2.3"]
    finding = fanout["findings"][0]
    assert finding["classification"] == CLASSIFICATION_SOURCE_ENVELOPE
    assert finding["blocking"] is False
    assert finding["escape_band_mm"] == pytest.approx(-0.05)

    gate = validate_placement(board, clearance_mm=0.2, track_width_mm=0.2,
                              net_track_widths_mm={"DVDD": 0.35})
    assert gate["gate"]["passed"] is True
    assert gate["gate"]["blocking_finding_count"] == 0
    assert gate["gate"]["informative_finding_count"] == 1
    assert gate["fanout_sealed"]["findings"][0]["pad_alias"] == "J2.3"
    assert gate["fanout_sealed"]["track_width_source"] == "per_net"


def test_gate_uses_project_netclass_widths_before_defaulting(tmp_path: Path) -> None:
    board = _board(tmp_path, project=_project([{"netclass": "PWR", "pattern": "DVDD"}]))
    gate = validate_placement(board, clearance_mm=0.2)
    fanout = gate["fanout_feasibility"]
    assert fanout["scalar_track_width_source"] == "project_netclass"
    assert fanout["net_track_width_source"] == "project_netclass_per_net"
    assert [item["pad_alias"] for item in fanout["findings"]] == ["J2.3"]
    assert gate["gate"]["passed"] is True


def test_foreign_envelope_seal_still_blocks(tmp_path: Path) -> None:
    fanout = fanout_feasibility(read_pcb_graph(_board(tmp_path, blockers=True)),
                                track_width_mm=0.2, clearance=PinClearance(0.2))
    middle = [item for item in fanout["findings"] if item["pad_alias"] == "J2.3"]
    assert middle and middle[0]["classification"] == CLASSIFICATION_SINGLE_MOVEABLE
    assert middle[0]["blocking"] is True


def test_unknown_net_name_key_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown nets"):
        fanout_feasibility(read_pcb_graph(_board(tmp_path)), track_width_mm=0.2,
                           clearance=PinClearance(0.2), net_track_widths_mm={"NOPE": 0.3})


PARAMS = {"grid_mm": 0.05, "layer": "F.Cu", "allow_vias": True, "selected_layers": None,
          "via_type": "through", "track_width_mm": 0.2, "clearance_mm": 0.2,
          "time_budget_ms": 15_000}


def test_pilot_survives_a_pose_nudge_but_not_a_parameter_change(tmp_path: Path) -> None:
    record_pilot(tmp_path, "sha-before-nudge", net_count=2, parameters=PARAMS,
                 verdict="viable", net_codes=[1, 2])
    full = {**PARAMS, "time_budget_ms": 90_000}
    block = require_pilot(tmp_path, "sha-after-nudge", 6, parameters=full,
                          net_codes=[1, 2, 3, 4, 5, 6])
    assert block["satisfied"] is True
    assert block["keyed_on"] == "parameters_and_net_set"
    assert block["pilot_board_hash_matches"] is False
    with pytest.raises(PilotPassRequired):
        require_pilot(tmp_path, "sha-after-nudge", 6, parameters={**full, "grid_mm": 0.1},
                      net_codes=[1, 2, 3, 4, 5, 6])
    with pytest.raises(PilotPassRequired):
        require_pilot(tmp_path, "sha-after-nudge", 6, parameters=full, net_codes=[3, 4, 5, 6])


def test_pilot_budget_is_capped_below_the_transport_timeout(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_ROUTING_TIMEOUT_S", "60")
    graph = {"board": {"outline_bbox": {"min_x_mm": 0, "min_y_mm": 0,
                                        "max_x_mm": 10, "max_y_mm": 10}},
             "objects": {"pads": [{}] * 200, "footprints": [{}] * 60,
                         "tracks": [{}] * 50, "vias": []}}
    budget = recommend_pilot_budget(graph, 6)
    assert budget["transport_ceiling_ms"] < 60_000
    assert budget["recommended_time_budget_ms"] <= budget["transport_ceiling_ms"]
    assert budget["adaptive_retry"]["retry_time_budget_ms"] <= budget["transport_ceiling_ms"]
    assert budget["capped_by_transport"] is True


def test_power_width_exceeding_the_pin_field_warns_with_the_pad(tmp_path: Path) -> None:
    board = _board(tmp_path, project=_project())
    plan = plan_pcb_power_distribution(str(board), [{
        "net_name": "DVDD", "continuous_current_a": 0.6, "max_voltage_drop_mv": 10,
        "worst_case_length_mm": 20, "current_basis": "source_limit", "layers": ["F.Cu"],
        "evidence_refs": ["test"]}])
    assert plan["success"] is True
    rail = plan["rails"][0]
    assert rail["netclass_track_width_mm"] > 0.3
    detail = next(item for item in plan["warning_details"]
                  if item["code"] == "width_exceeds_pin_field")
    assert detail["pad"] == "J2.3"
    assert detail["pin_field_limit_mm"] == pytest.approx(0.3)
    tradeoff = rail["source_limit_tradeoff"]
    assert tradeoff["fraction_of_limit"] == pytest.approx(0.1)
    assert tradeoff["netclass_track_width_mm"] < rail["netclass_track_width_mm"]


def test_paste_only_pads_are_not_pin_field_neighbours(tmp_path: Path) -> None:
    board = _board(tmp_path, project=_project())
    # A paste aperture 0.015 mm from J2.3 (DVDD): no copper, no number.
    text = board.read_text(encoding="utf-8").replace(
        '(uuid "pad-j2-3"))',
        '(uuid "pad-j2-3"))\n    (pad "" smd rect (at -0.235 0) (size 0.2 0.2) (layers "F.Paste")'
        ' (uuid "pad-j2-paste"))', 1)
    board.write_text(text, encoding="utf-8")
    rail = {"net_name": "DVDD", "continuous_current_a": 0.6, "max_voltage_drop_mv": 10,
            "worst_case_length_mm": 20, "current_basis": "source_limit", "layers": ["F.Cu"],
            "evidence_refs": ["test"]}
    conflict = plan_pcb_power_distribution(str(board), [rail])["rails"][0]["pin_field_conflicts"][0]
    assert conflict["neighbour_pad"] in {"J2.2", "J2.4"}
    assert conflict["pin_pitch_mm"] == pytest.approx(PITCH)
    assert conflict["clearance_mm"] == pytest.approx(0.2)
    # The connector's courtyard clearance rule is the clearance that prices its pin field.
    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "kicad_auto_local_clearance:J2"\n'
        '  (condition "A.Type != \'Zone\' && B.Type != \'Zone\' && (A.NetName == \'DVDD\') && '
        'A.intersectsCourtyard(\'J2\') && B.intersectsCourtyard(\'J2\')")\n'
        '  (constraint clearance (min 0.15mm)))\n', encoding="utf-8")
    conflict = plan_pcb_power_distribution(str(board), [rail])["rails"][0]["pin_field_conflicts"][0]
    assert conflict["clearance_mm"] == pytest.approx(0.15)
    assert conflict["pin_field_limit_mm"] == pytest.approx(PITCH - 0.15)
