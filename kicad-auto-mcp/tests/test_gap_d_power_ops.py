"""Gap D: typed power budgets, id-bound power apply, footprint lock and silkscreen field ops."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from kicad_auto_mcp.pcb.pcb_board import field_hidden, footprint_field, load_board, node_uuid, read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.core.sexpr_lite import child as _child, children as _children
from kicad_auto_mcp.pcb.pcb_contracts import PowerRailBudget
from kicad_auto_mcp.pcb.pcb_displacement import plan_pad_distance_refinement
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_layer_roles import default_four_layer_board_text
from kicad_auto_mcp.pcb.pcb_pad_aliases import resolve_pcb_patch_operation_targets
from kicad_auto_mcp.tools.pcb_power_sizing_tools import (apply_pcb_power_distribution_rules,
                                                   plan_pcb_power_distribution)
from kicad_auto_mcp.tools.pcb_silkscreen import plan_silkscreen_cleanup
from kicad_auto_mcp.tools.pcb_displacement_tools import apply_pcb_placement_patch

RAIL = {"net_name": "VCC", "continuous_current_a": 1.0, "max_voltage_drop_mv": 50,
        "worst_case_length_mm": 30, "current_basis": "user_confirmed", "layers": ["F.Cu"],
        "evidence_refs": ["test"]}

_EDGES = "".join(
    f'  (gr_line (start {a}) (end {b}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e{i}"))\n'
    for i, (a, b) in enumerate((("0 0", "80 0"), ("80 0", "80 60"), ("80 60", "0 60"), ("0 60", "0 0"))))

BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (49 "F.Fab" user) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "AUX")
  (footprint "Test:U" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 70 20)
    (property "Reference" "U1" (at 0 0) (layer "F.SilkS")) (property "Value" "MCU" (at 0 3) (layer "F.Fab"))
    (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -1 0) (size 0.8 0.8) (layers "F.Cu" "F.Mask") (net 1 "AUX") (uuid "7934a620-8e12-54d8-835b-35b9659382df")))
  (footprint "Test:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 40 40 90)
    (property "Reference" "R1" (at 0 -1.5 90) (layer "F.SilkS")) (property "Value" "10k" (at 0 1.5 90) (layer "F.Fab"))
    (fp_rect (start -1 -0.5) (end 1 0.5) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -0.5 0) (size 0.8 0.6) (layers "F.Cu" "F.Mask") (net 1 "AUX") (uuid "fafbee8c-8210-5299-9251-e6b085b332a2")))
''' + _EDGES + ")\n"


def _power_board(tmp_path: Path) -> Path:
    text = default_four_layer_board_text().rstrip()
    board = tmp_path / "power.kicad_pcb"
    board.write_text(text[:-1] + '\n  (net 0 "") (net 1 "VCC")\n' + _EDGES + ")\n", encoding="utf-8")
    board.with_suffix(".kicad_pro").write_text(json.dumps({
        "meta": {"filename": "power.kicad_pro", "version": 3},
        "net_settings": {"classes": [{"name": "Default", "track_width": 0.2, "clearance": 0.2,
                                      "via_diameter": 0.6, "via_drill": 0.3}],
                         "netclass_patterns": []}}), encoding="utf-8")
    return board


def _fp(board: Path, reference: str) -> dict:
    return next(item for item in read_pcb_graph(board)["objects"]["footprints"]
                if item["reference"] == reference)


def test_power_rail_model_rejects_unknown_fields_and_accepts_the_budget() -> None:
    assert PowerRailBudget.model_validate(RAIL).current_basis == "user_confirmed"
    with pytest.raises(ValidationError):
        PowerRailBudget.model_validate({**RAIL, "current_a": 1.0})
    with pytest.raises(ValidationError):
        PowerRailBudget.model_validate({**RAIL, "evidence_refs": []})


def test_apply_by_plan_id_needs_no_caller_hashes_and_detects_staleness(tmp_path: Path) -> None:
    board = _power_board(tmp_path)
    plan = plan_pcb_power_distribution(str(board), [RAIL])
    assert plan["success"] and plan["plan"]["plan_id"].startswith("plan:power-distribution:")
    calculated = plan["rails"][0]["netclass_track_width_mm"]

    low = plan_pcb_power_distribution(str(board), [RAIL],
                                      width_overrides_mm={"VCC": calculated / 2})
    assert low["success"] is False and "below the calculated minimum" in low["message"]

    margin = plan_pcb_power_distribution(str(board), [RAIL],
                                         width_overrides_mm={"VCC": calculated + 0.25})
    applied = apply_pcb_power_distribution_rules(
        str(board), margin["plan"]["plan_id"], dry_run=False)
    assert applied["status"] == "committed" and applied["applied"]
    assert json.loads((board.parent / applied["detail_artifact"].removeprefix("artifact:")).read_text())["detail"]["design_margin"][0]["design_margin_mm"] == pytest.approx(0.25)
    project = json.loads(board.with_suffix(".kicad_pro").read_text())
    netclass = next(item for item in project["net_settings"]["classes"] if item["name"] == "PWR_VCC")
    assert netclass["track_width"] == pytest.approx(calculated + 0.25)

    # The project write above makes the plan stale; so does any board edit.
    again = apply_pcb_power_distribution_rules(str(board), plan["plan"]["plan_id"])
    assert again["error_code"] == "plan_stale"
    fresh = plan_pcb_power_distribution(str(board), [RAIL])
    board.write_text(board.read_text() + "\n")
    stale = apply_pcb_power_distribution_rules(str(board), fresh["plan"]["plan_id"])
    assert stale["error_code"] == "plan_stale"


def test_set_footprint_locked_round_trips_and_freezes_refinement(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "lock")["workspace"])
    lock = [{"op": "set_footprint_locked", "target": {"reference": "R1"}, "arguments": {"locked": True}}]
    applied = apply_pcb_placement_patch(str(workspace), lock, dry_run=False, run_drc=False)
    assert applied["success"], applied
    candidate = workspace / "candidate.kicad_pcb"
    assert _fp(candidate, "R1")["locked"] is True and "(locked yes)" in candidate.read_text()

    plan = plan_pad_distance_refinement(candidate, clearance_mm=0.2)
    assert {"reference": "R1", "reason": "locked"}.items() <= next(
        item for item in plan["frozen_footprints"] if item["reference"] == "R1").items()
    with pytest.raises(ValueError, match="is locked"):
        write_board_operations(candidate, [{"op": "move_footprint", "target": {"kicad_uuid": "19127d30-25b8-5827-a058-4a6c21a37943"},
                                          "arguments": {"position": [30, 30]}}])

    write_board_operations(candidate, [{"op": "set_footprint_locked", "target": {"kicad_uuid": "19127d30-25b8-5827-a058-4a6c21a37943"},
                                      "arguments": {"locked": False}}])
    assert _fp(candidate, "R1")["locked"] is False


def test_move_footprint_field_writes_board_position_layer_and_visibility(tmp_path: Path) -> None:
    board = tmp_path / "field.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    result = write_board_operations(board, [{"op": "move_footprint_field", "target": {"kicad_uuid": "19127d30-25b8-5827-a058-4a6c21a37943"},
                                           "arguments": {"field": "Reference", "position": [42.0, 41.0],
                                                         "rotation_deg": 0, "layer": "F.Fab",
                                                         "visible": False}}])
    op = result[0]
    assert op["position"] == pytest.approx([42.0, 41.0])
    assert (op["layer"], op["visible"], op["rotation_deg"]) == ("F.Fab", False, 0.0)
    footprint = next(node for node in _children(load_board(board), "footprint") if node_uuid(node) == "19127d30-25b8-5827-a058-4a6c21a37943")
    field = footprint_field(footprint, "Reference")
    at = _child(field, "at")
    # Footprint at 90 deg: board (+2, +1) from the origin is local (-1, +2).
    assert [float(at[1]), float(at[2])] == pytest.approx([-1.0, 2.0]) and len(at) == 3
    assert str(_child(field, "layer")[1]) == "F.Fab" and field_hidden(field)


def test_silkscreen_planner_moves_a_reference_off_its_pad(tmp_path: Path) -> None:
    board = tmp_path / "silk.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    plan = plan_silkscreen_cleanup(board, clearance_mm=0.1)
    assert plan["counts_before"]["silk_over_copper"] >= 1
    assert plan["counts_after_estimated"]["conflicting_fields"] == 0
    moved = {op["target"]["reference"] for op in plan["operations"]}
    assert "U1" in moved
    operations = resolve_pcb_patch_operation_targets(read_pcb_graph(board), plan["operations"])
    write_board_operations(board, operations)
    assert plan_silkscreen_cleanup(board, clearance_mm=0.1)["counts_before"]["conflicting_fields"] == 0


def test_board_without_stackup_takes_copper_thickness_and_defaults_to_outer_layers(
        tmp_path: Path) -> None:
    # 2026-10-31 runs: a stripped 2-layer board has no setup.stackup and nothing could add one,
    # and a 4-layer default folded thin inner copper into the outer-layer width.
    board = tmp_path / "bare.kicad_pcb"
    board.write_text(BOARD.replace('(net 1 "AUX")', '(net 1 "VCC")'), encoding="utf-8")
    rail = {key: value for key, value in RAIL.items() if key != "layers"}
    rail["current_basis"] = "estimated"
    refused = plan_pcb_power_distribution(str(board), [rail])
    assert refused["success"] is False and "copper_thickness_mm" in json.dumps(refused)
    planned = plan_pcb_power_distribution(str(board), [rail],
                                          copper_thickness_mm={"F.Cu": 0.035, "B.Cu": 0.035})
    assert planned["success"] is True, planned
    assert sorted(planned["rails"][0]["per_layer"]) == ["B.Cu", "F.Cu"]
    assert any("estimated" in warning for warning in planned["warnings"])
    four = _power_board(tmp_path)
    outer = plan_pcb_power_distribution(str(four), [rail])
    assert sorted(outer["rails"][0]["per_layer"]) == ["B.Cu", "F.Cu"]


def test_calculated_width_never_lowers_a_wider_power_netclass(tmp_path: Path) -> None:
    # sc035hgs C-109J: a hand-set 0.3 mm PWR_* class went down to the 0.1 mm minimum and the
    # negotiated router then laid the rail at 0.1 mm.
    board = _power_board(tmp_path)
    project_path = board.with_suffix(".kicad_pro")
    project = json.loads(project_path.read_text())
    project["net_settings"]["classes"].append({"name": "PWR_VCC", "track_width": 1.5,
                                               "clearance": 0.3, "via_diameter": 0.8,
                                               "via_drill": 0.4})
    project_path.write_text(json.dumps(project), encoding="utf-8")

    plan = plan_pcb_power_distribution(str(board), [RAIL])
    calculated = plan["rails"][0]["netclass_track_width_mm"]
    assert calculated < 1.5
    applied = apply_pcb_power_distribution_rules(str(board), plan["plan"]["plan_id"], dry_run=False)
    assert applied["applied"], applied
    detail = json.loads((board.parent / applied["detail_artifact"].removeprefix("artifact:")).read_text())["detail"]
    (row,) = detail["netclass_track_widths"]
    assert row["existing_width_mm"] == 1.5 and row["calculated_width_mm"] == calculated
    assert row["applied_width_mm"] == 1.5 and row["source"] == "existing_wider"
    written = json.loads(project_path.read_text())
    netclass = next(item for item in written["net_settings"]["classes"] if item["name"] == "PWR_VCC")
    assert netclass["track_width"] == 1.5 and netclass["clearance"] == 0.3
    assert calculated not in written["board"]["design_settings"]["track_widths"]

    # An explicit override is the one way to set the width below the existing one.
    override = plan_pcb_power_distribution(str(board), [RAIL],
                                           width_overrides_mm={"VCC": calculated + 0.1})
    applied = apply_pcb_power_distribution_rules(str(board), override["plan"]["plan_id"],
                                                 dry_run=False)
    detail = json.loads((board.parent / applied["detail_artifact"].removeprefix("artifact:")).read_text())["detail"]
    (row,) = detail["netclass_track_widths"]
    assert row["source"] == "width_override"
    assert row["applied_width_mm"] == pytest.approx(calculated + 0.1)
