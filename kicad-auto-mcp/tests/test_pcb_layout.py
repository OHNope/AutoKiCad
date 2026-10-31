from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from board_fixtures import clean_drc
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_pcb_operations
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_workspace_layout import layout_workspace
from kicad_auto_mcp.pcb.pcb_layout import plan_pcb_layout
from kicad_auto_mcp.tools.pcb_workspace_tools import plan_pcb_initial_layout
from kicad_auto_mcp.core.hash_utils import file_sha256


def layout_board() -> str:
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "SIG") (net 2 "AUX")
      (footprint "Test:Anchor" (layer "F.Cu") locked (uuid "fp-anchor") (at 3 5)
        (property "Reference" "J1") (property "Value" "Anchor")
        (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net 1 "SIG") (uuid "pad-anchor")))
      (footprint "Test:U" (layer "F.Cu") (uuid "fp-u") (at 3 5)
        (property "Reference" "U1") (property "Value" "Device")
        (fp_rect (start -2 -1.5) (end 2 1.5) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-u1"))
        (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 2 "AUX") (uuid "pad-u2"))
        (pad "3" smd rect (at 0 1) (size 0.5 0.5) (layers "F.Cu") (net 0 "") (uuid "pad-u3")))
      (footprint "Test:R" (layer "F.Cu") (uuid "fp-r") (at 3 5)
        (property "Reference" "R1") (property "Value" "R")
        (fp_rect (start -1 -0.75) (end 1 0.75) (stroke (width 0.05) (type default)) (fill none) (layer "F.Fab"))
        (pad "1" smd rect (at -0.5 0) (size 1 1) (layers "F.Cu") (net 2 "AUX") (uuid "pad-r1"))
        (pad "2" smd rect (at 0.5 0) (size 1 1) (layers "F.Cu") (net 0 "") (uuid "pad-r2")))
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def keepout_board() -> str:
    zone = '''(zone (net 0) (net_name "") (layer "F.Cu") (uuid "ko-1")
        (hatch edge 0.5)
        (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints not_allowed))
        (polygon (pts (xy 7 2) (xy 12 2) (xy 12 8) (xy 9.5 6) (xy 7 8))))'''
    return layout_board().replace('(gr_line (start 0 0)', zone + '\n      (gr_line (start 0 0)').replace('(uuid "fp-u") (at 3 5)', '(uuid "fp-u") (at 9 5)')


def orientation_board() -> str:
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "SIG") (net 2 "GND")
      (footprint "Test:Target" (layer "F.Cu") locked (uuid "fp-target") (at 10 10)
        (property "Reference" "U1") (property "Value" "Target")
        (fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-target")))
      (footprint "Button:Generic" (layer "F.Cu") (uuid "fp-switch") (at 5 10)
        (property "Reference" "SW1") (property "Value" "Button")
        (fp_rect (start -1.5 -1.5) (end 1.5 1.5) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net 2 "GND") (uuid "pad-switch-gnd"))
        (pad "2" smd rect (at 0 2) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-switch-sig")))
      (gr_line (start 0 0) (end 30 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 30 0) (end 30 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 30 20) (end 0 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 20) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts" ) (uuid "e4")))'''


def concave_board() -> str:
    outline = '''(gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 4) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 4) (end 10 4) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 10 4) (end 10 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4"))
      (gr_line (start 10 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e5"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e6"))'''
    rectangular = '''(gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4"))'''
    return layout_board().replace(rectangular, outline).replace('(uuid "fp-u") (at 3 5)',
                                                                '(uuid "fp-u") (at 15 7)')


def crossing_board() -> str:
    footprints = "\n".join(
        f'''(footprint "Test:P" (layer "F.Cu") locked (uuid "fp-{reference.lower()}") (at {x} {y})
        (property "Reference" "{reference}") (property "Value" "P")
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu")
          (net {net} "N{net}") (uuid "pad-{reference.lower()}")))'''
        for reference, x, y, net in (("A1", 4, 4, 1), ("A2", 16, 16, 1),
                                      ("B1", 4, 16, 2), ("B2", 16, 4, 2)))
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "N1") (net 2 "N2")
      {footprints}
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 20) (end 0 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 20) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def test_pose_mutation_rejects_locked_and_roundtrips(tmp_path: Path) -> None:
    board = tmp_path / "candidate.kicad_pcb"
    board.write_text(layout_board(), encoding="utf-8")
    result = apply_pcb_operations(board, [{"op": "move_footprint", "target": {"object_id": "footprint:fp-u", "kicad_uuid": "fp-u"},
                                           "arguments": {"position": [8, 5]}}], dry_run=False, run_drc=False)
    assert result["success"]
    moved = next(item for item in read_pcb_graph(board)["objects"]["footprints"] if item["reference"] == "U1")
    assert moved["position"] == {"x_mm": 8.0, "y_mm": 5.0}

    try:
        apply_pcb_operations(board, [{"op": "move_footprint", "target": {"object_id": "footprint:fp-anchor", "kicad_uuid": "fp-anchor"},
                                      "arguments": {"position": [4, 5]}}])
    except ValueError as exc:
        assert "locked" in str(exc)
    else:
        raise AssertionError("locked footprint mutation was accepted")


def test_layout_plan_is_deterministic_and_legalizes_overlap(tmp_path: Path) -> None:
    board = tmp_path / "layout.kicad_pcb"
    board.write_text(layout_board(), encoding="utf-8")
    first = plan_pcb_layout(board, clearance_mm=0.25, grid_mm=0.5, seed=7,
                            force_iterations=5, anneal_iterations=40, board_outline_source="existing_saved_edge_cuts")
    second = plan_pcb_layout(board, clearance_mm=0.25, grid_mm=0.5, seed=7,
                             force_iterations=5, anneal_iterations=40, board_outline_source="existing_saved_edge_cuts")
    assert first["success"] and first["candidate"]["legalization"]["status"] == "pass"
    assert first["candidate"]["metrics"]["overlap_area_mm2"] == 0
    assert first["candidate"]["poses"] == second["candidate"]["poses"]
    anchor = next(item for item in first["candidate"]["poses"] if item["footprint"]["object_ref_id"] == "footprint:fp-anchor")
    assert anchor["lock_state"] == "locked" and (anchor["x_mm"], anchor["y_mm"]) == (3.0, 5.0)
    assert first["operations"]


def test_preboard_global_layout_uses_virtual_window_without_freezing_semantic_anchor(
        tmp_path: Path) -> None:
    board = tmp_path / "preboard.kicad_pcb"
    board.write_text(layout_board().split("      (gr_line", 1)[0] + ")", encoding="utf-8")
    plan = plan_pcb_layout(
        board, clearance_mm=0.25, grid_mm=0.5, seed=3, force_iterations=2,
        anneal_iterations=5, preboard=True,
        placement_constraints=[{
            "kind": "functional_block", "block_id": "logic",
            "members": ["U1", "R1"], "anchor_object_id": "footprint:fp-u",
            "weight": 3.0,
        }],
    )
    assert plan["success"]
    report = plan["candidate"]["acceptance_report"]
    assert report["containment_mode"] == "deferred_until_board_outline"
    assert report["footprint_board_bound_legality"] is False
    assert report["preboard_relative_geometry_legality"] is True
    u1 = next(item for item in plan["candidate"]["poses"]
              if item["footprint"]["object_ref_id"] == "footprint:fp-u")
    assert u1["lock_state"] == "movable"
    assert (u1["x_mm"], u1["y_mm"]) != (3.0, 5.0)


def test_courtyard_and_footprint_keepout_drive_legalization(tmp_path: Path) -> None:
    board = tmp_path / "keepout.kicad_pcb"
    board.write_text(keepout_board(), encoding="utf-8")
    graph = read_pcb_graph(board)
    u1 = next(item for item in graph["objects"]["footprints"] if item["reference"] == "U1")
    r1 = next(item for item in graph["objects"]["footprints"] if item["reference"] == "R1")
    assert u1["placement_envelope"]["source"] == "courtyard"
    assert r1["placement_envelope"]["source"] == "fab"
    assert graph["objects"]["keepouts"][0]["forbid"]["footprints"] is True
    assert graph["objects"]["keepouts"][0]["forbid"]["tracks"] is False

    plan = plan_pcb_layout(board, clearance_mm=0.25, grid_mm=0.5, seed=11,
                           force_iterations=3, anneal_iterations=20, board_outline_source="existing_saved_edge_cuts")
    assert plan["success"]
    pose = next(item for item in plan["candidate"]["poses"] if item["footprint"]["object_ref_id"] == "footprint:fp-u")
    assert not (7 <= pose["x_mm"] <= 12 and 2 <= pose["y_mm"] <= 8)


def test_legalizer_enumerates_quarter_turns_for_served_pads(tmp_path: Path) -> None:
    board = tmp_path / "orientation.kicad_pcb"
    board.write_text(orientation_board(), encoding="utf-8")
    plan = plan_pcb_layout(
        board, clearance_mm=0.25, grid_mm=0.5, seed=5, force_iterations=0,
        anneal_iterations=0, candidate_count=1, placement_constraints=[{
            "kind": "relative_placement", "constraint_id": "switch-service",
            "relation": "served_pad_proximity", "source_object_id": "footprint:fp-switch",
            "target_object_id": "footprint:fp-target", "source_pad_group": ["2"],
            "served_pad_group": ["1"], "target_distance_mm": 4.0,
            "strength": "soft", "weight": 10.0,
            "evidence_refs": [{"source": "test:orientation"}],
        }], board_outline_source="existing_saved_edge_cuts",
    )

    assert plan["success"]
    switch = next(item for item in plan["candidate"]["poses"]
                  if item["footprint"]["object_ref_id"] == "footprint:fp-switch")
    assert switch["rotation_deg"] in {90.0, 180.0, 270.0}
    service = next(item for item in plan["candidate"]["constraint_results"]
                   if item["constraint_id"] == "switch-service")
    assert service["error"] == 0


def test_concave_line_outline_legalization_uses_polygon_not_bbox(tmp_path: Path) -> None:
    board = tmp_path / "concave.kicad_pcb"
    board.write_text(concave_board(), encoding="utf-8")
    plan = plan_pcb_layout(board, clearance_mm=0.25, grid_mm=0.5, seed=0,
                           force_iterations=0, anneal_iterations=0, board_outline_source="existing_saved_edge_cuts")
    assert plan["success"]
    pose = next(item for item in plan["candidate"]["poses"]
                if item["footprint"]["object_ref_id"] == "footprint:fp-u")
    # The upper-right quadrant is inside the outline bbox but outside the L-shaped board.
    assert pose["x_mm"] <= 7.75 or pose["y_mm"] <= 2.25


def test_open_line_outline_is_rejected_fail_closed(tmp_path: Path) -> None:
    board = tmp_path / "open.kicad_pcb"
    board.write_text(layout_board().replace(
        '(gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4"))',
        ''), encoding="utf-8")
    try:
        plan_pcb_layout(board, board_outline_source="existing_saved_edge_cuts")
    except ValueError as exc:
        assert "closed" in str(exc) or "non-branching" in str(exc)
    else:
        raise AssertionError("open board outline was accepted")


def test_layout_metrics_include_cross_net_mst_crossing_penalty(tmp_path: Path) -> None:
    board = tmp_path / "crossing.kicad_pcb"
    board.write_text(crossing_board(), encoding="utf-8")
    plan = plan_pcb_layout(board, force_iterations=0, anneal_iterations=0, board_outline_source="existing_saved_edge_cuts")
    metrics = plan["candidate"]["metrics"]
    assert metrics["estimated_connection_count"] == 2
    assert metrics["estimated_connection_crossings"] == 1
    assert metrics["routing_crossing_penalty"] > 0


def test_edge_anchor_is_preserved_through_force_and_annealing(tmp_path: Path) -> None:
    board = tmp_path / "anchor.kicad_pcb"
    board.write_text(layout_board(), encoding="utf-8")
    plan = plan_pcb_layout(board, clearance_mm=0.25, grid_mm=0.5, seed=19,
                           force_iterations=8, anneal_iterations=80,
                           placement_constraints=[{"kind": "edge_anchor", "reference": "U1", "side": "right",
                                                   "margin_mm": 0.5, "along_mm": 5.0, "rotation_deg": 90}], board_outline_source="existing_saved_edge_cuts")
    assert plan["success"]
    pose = next(item for item in plan["candidate"]["poses"] if item["footprint"]["object_ref_id"] == "footprint:fp-u")
    assert pose["lock_state"] == "soft_locked"
    assert pose["rotation_deg"] == 90
    assert pose["y_mm"] == 5.0
    # U1's rotated courtyard is 3 mm wide; right edge sits 0.5 mm + clearance from x=20.
    assert pose["x_mm"] == 17.75
    assert plan["candidate"]["metrics"]["constraint_count"] == 1


def test_proximity_constraint_preserves_explicit_distance_bounds(tmp_path: Path) -> None:
    board = tmp_path / "proximity-bounds.kicad_pcb"
    board.write_text(layout_board(), encoding="utf-8")
    plan = plan_pcb_layout(
        board, clearance_mm=0.25, grid_mm=0.5, seed=3,
        force_iterations=0, anneal_iterations=0,
        placement_constraints=[{
            "kind": "proximity", "source_reference": "R1", "target_reference": "U1",
            "target_distance_mm": 4.0, "minimum_distance_mm": 3.0, "max_distance_mm": 4.0,
            "strength": "hard", "evidence_refs": [{"source_ref": "test"}],
        }], board_outline_source="existing_saved_edge_cuts",
    )

    assert plan["success"]
    bound = next(item for item in plan["candidate"]["constraint_results"]
                 if item["kind"] == "proximity")
    assert bound["satisfied"]


def test_workspace_layout_persists_candidate_and_keeps_active_unchanged(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    before = active.read_bytes()
    workspace = Path(create_workspace(active, tmp_path / "runs", "layout-1")["workspace"])
    with clean_drc():
        preview = layout_workspace(workspace, clearance_mm=0.25, grid_mm=0.5, seed=3,
                                   force_iterations=5, anneal_iterations=30, dry_run=True,
                                   board_outline_source="existing_saved_edge_cuts")
        result = layout_workspace(
            workspace, dry_run=False, plan_id=preview["plan_id"],
            expected_base_board_sha256=preview["base_board_sha256"],
            expected_constraints_sha256=preview["constraints_sha256"], run_drc=False,
        )
    assert result["success"] and result["apply"] is not None
    assert active.read_bytes() == before
    assert (workspace / "placement-candidate.json").is_file()
    assert (workspace / "placement-acceptance-report.json").is_file()
    assert result["apply"]["manifest"]["patches"][-1]["operations"]
    assert result["active_unchanged"] and result["candidate_modified"]
    assert result["no_routing_performed"]
    assert result["track_count_before"] == result["track_count_after"]
    assert result["via_count_before"] == result["via_count_after"]
    assert result["zone_count_before"] == result["zone_count_after"]
    assert result["placement_acceptance_report"]["blocking_drc_count"] is None
    assert result["placement_acceptance_report"]["informational_drc_count"] is None
    assert result["recommended_file_to_open"].endswith("candidate.kicad_pcb")


def test_workspace_layout_without_outline_source_returns_needs_user(tmp_path: Path) -> None:
    active = tmp_path / "active-no-outline.kicad_pcb"
    active.write_text(layout_board().split("      (gr_line", 1)[0] + ")", encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "no-outline")["workspace"])
    result = layout_workspace(workspace, dry_run=True)
    assert result["status"] == "needs_user"
    assert result["reason"] == "board_outline_source_missing"
    assert result["active_unchanged"] and not result["candidate_modified"]
    assert result["track_count_before"] == result["track_count_after"]


def test_workspace_layout_apply_requires_hash_bound_plan(tmp_path: Path) -> None:
    active = tmp_path / "active-no-plan.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "no-plan")['workspace'])

    with pytest.raises(ValueError, match="requires plan_id"):
        layout_workspace(workspace, dry_run=False, run_drc=False,
                         board_outline_source="existing_saved_edge_cuts")


def test_workspace_layout_replays_plan_without_relegalization(tmp_path: Path) -> None:
    active = tmp_path / "active-plan.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "plan-reuse")['workspace'])

    with patch("kicad_auto_mcp.pcb.pcb_workspace_layout.plan_pcb_layout", wraps=plan_pcb_layout) as planner:
        preview = layout_workspace(
            workspace, clearance_mm=0.25, grid_mm=0.5, seed=3,
            force_iterations=2, anneal_iterations=5, dry_run=True,
            board_outline_source="existing_saved_edge_cuts", run_drc=False,
        )
        applied = layout_workspace(
            workspace, dry_run=False, run_drc=False, plan_id=preview["plan_id"],
            expected_base_board_sha256=preview["base_board_sha256"],
            expected_constraints_sha256=preview["constraints_sha256"],
        )

    assert planner.call_count == 1
    assert applied["plan_id"] == preview["plan_id"]
    assert applied["candidate_id"] == preview["candidate_id"]
    assert [item["op"] for item in preview["plan"]["operations"]] == [
        item["operation"] for item in applied["apply"]["result"]["operations"]
    ]


def test_workspace_layout_rejects_replaced_manifest_bound_plan(tmp_path: Path) -> None:
    active = tmp_path / "active-plan-binding.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "plan-binding")['workspace'])
    preview = layout_workspace(
        workspace, force_iterations=0, anneal_iterations=0, dry_run=True,
        board_outline_source="existing_saved_edge_cuts", run_drc=False,
    )
    plan_path = workspace / "plans" / f"{preview['plan_id']}.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["status"] = "rejected"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    with pytest.raises(ValueError, match="snapshot changed"):
        layout_workspace(
            workspace, dry_run=False, run_drc=False, plan_id=preview["plan_id"],
            expected_base_board_sha256=preview["base_board_sha256"],
            expected_constraints_sha256=preview["constraints_sha256"],
        )


def test_workspace_layout_accepts_constraint_artifact_ref(tmp_path: Path) -> None:
    active = tmp_path / "active-constraints.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "constraint-ref")['workspace'])
    source = workspace / "input-constraints.json"
    source.write_text(json.dumps({"schema_version": "placement_constraints.v1", "constraints": []}),
                      encoding="utf-8")
    source_hash = file_sha256(source)

    result = layout_workspace(
        workspace, force_iterations=0, anneal_iterations=0, dry_run=True,
        board_outline_source="existing_saved_edge_cuts", run_drc=False,
        constraints_artifact_ref={"artifact_id": "artifact:input-constraints.json",
                                  "path": "input-constraints.json", "sha256": source_hash},
    )

    assert result["success"]
    assert result["constraints_source"] == "explicit"
    assert result["constraints_sha256"]


def test_workspace_layout_reports_project_netclass_clearance_source(tmp_path: Path) -> None:
    active = tmp_path / "active-rules.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    (tmp_path / "active-rules.kicad_pro").write_text(json.dumps({
        "net_settings": {"classes": [{"name": "Default", "clearance": 0.18}]},
    }), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "rules-clearance")['workspace'])

    result = layout_workspace(
        workspace, force_iterations=0, anneal_iterations=0, dry_run=True,
        board_outline_source="existing_saved_edge_cuts", run_drc=False,
    )

    assert result["clearance_mm"] == 0.18
    assert result["clearance_source"] == "project_netclass"


def test_workspace_layout_does_not_silently_fallback_from_requested_project_clearance(
        tmp_path: Path) -> None:
    active = tmp_path / "active-missing-rules.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "missing-rules")['workspace'])

    with pytest.raises(ValueError, match="project_netclass clearance is unavailable"):
        layout_workspace(
            workspace, clearance_source="project_netclass", force_iterations=0,
            anneal_iterations=0, dry_run=True,
            board_outline_source="existing_saved_edge_cuts", run_drc=False,
        )


def test_workspace_layout_plan_rejects_changed_constraint_artifact(tmp_path: Path) -> None:
    active = tmp_path / "active-plan-stale.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "plan-stale")['workspace'])
    preview = layout_workspace(
        workspace, force_iterations=0, anneal_iterations=0, dry_run=True,
        board_outline_source="existing_saved_edge_cuts", run_drc=False,
    )
    constraints = workspace / "placement-constraints.json"
    constraints.write_text(constraints.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="snapshot changed"):
        layout_workspace(
            workspace, dry_run=False, run_drc=False, plan_id=preview["plan_id"],
            expected_base_board_sha256=preview["base_board_sha256"],
            expected_constraints_sha256=preview["constraints_sha256"],
        )


def test_workspace_layout_timeout_restores_workspace_and_persists_canceled_receipt(
        tmp_path: Path) -> None:
    active = tmp_path / "active-timeout.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "timeout")['workspace'])
    candidate = workspace / "candidate.kicad_pcb"
    manifest = workspace / "workspace.json"
    preview = layout_workspace(
        workspace, force_iterations=50, anneal_iterations=100, dry_run=True,
        board_outline_source="existing_saved_edge_cuts", run_drc=False,
    )
    candidate_before, manifest_before = candidate.read_bytes(), manifest.read_bytes()

    result = layout_workspace(
        workspace, dry_run=False, run_drc=False, plan_id=preview["plan_id"],
        expected_base_board_sha256=preview["base_board_sha256"],
        expected_constraints_sha256=preview["constraints_sha256"], max_runtime_ms=1,
    )

    assert result["status"] == "canceled"
    assert candidate.read_bytes() == candidate_before
    assert manifest.read_bytes() == manifest_before
    assert (workspace / "placement-candidate.json").exists()
    assert (workspace / "plans" / f"{preview['plan_id']}.json").exists()
    receipt_path = workspace / result["operation_receipt"]["path"]
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "canceled"
    assert receipt["abort_reason"] == "timeout"


def test_workspace_layout_rejects_semantic_closure_without_compiled_constraints(tmp_path: Path) -> None:
    active = tmp_path / "semantic-gate.kicad_pcb"
    active.write_text(layout_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "semantic-gate")["workspace"])
    semantic = tmp_path / "semantic_manifest.json"
    semantic.write_text(json.dumps({
        "schema_version": "semantic_manifest.v1",
        "items": [{"block_id": "missing-bindings", "member_object_refs": [
            "object.not_on_board", "object.also_missing",
        ]}],
    }), encoding="utf-8")
    closure = {"schema_version": "pcb_generation_manual_input_closure.v1",
               "semantic_manifest": {"path": str(semantic),
                                      "sha256": file_sha256(semantic)}}
    (workspace / "input_closure.json").write_text(json.dumps(closure), encoding="utf-8")
    manifest_path = workspace / "workspace.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["input_closure"] = {"path": "input_closure.json"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = layout_workspace(workspace, force_iterations=0, anneal_iterations=0,
                              board_outline_source="existing_saved_edge_cuts")

    assert not result["success"]
    assert result["reason"] == "placement_constraints_missing"
    assert result["placement_constraints"]["semantic_required"]
    assert result["placement_constraints"]["constraints"] == []
    assert (workspace / "placement-constraints.json").is_file()


def test_public_layout_plan_requires_explicit_outline_authority_even_with_edge_cuts(
        tmp_path: Path) -> None:
    board = tmp_path / "outline-present.kicad_pcb"
    board.write_text(layout_board(), encoding="utf-8")

    result = plan_pcb_initial_layout(str(board))

    assert result["success"] is False
    assert result["status"] == "needs_user"
    assert result["reason"] == "board_outline_source_missing"
