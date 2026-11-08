from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
from referencing import Registry, Resource

pytestmark = pytest.mark.slow

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.pcb.pcb_placement_constraints import (_apply_edge_anchors, _compile_relationships,
                                                      _constraint_error, _relation_polygons)
from kicad_auto_mcp.pcb.pcb_placement_geometry import _envelope_polygons
from kicad_auto_mcp.pcb.pcb_layout import plan_pcb_layout
from kicad_auto_mcp.pcb.pcb_repair import plan_local_displacement
from kicad_auto_mcp.pcb.pcb_routing_rules import RoutingRules
from kicad_auto_mcp.core.geometry import polygons_bbox


def semantic_board(swapped: bool = False, body_overhang: bool = False, pad_overhang: bool = False) -> str:
    sw1_x, sw2_x = ((36, 14) if swapped else (14, 36))
    switch_lock = "locked" if swapped else ""
    body_min = -8 if body_overhang else -6
    pad_y = -8 if pad_overhang else 0
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "GND") (net 2 "RESET") (net 3 "BOOT")
      (footprint "RF_Module:Generic" (layer "F.Cu") (uuid "54ccc305-cf88-566f-bff3-3e7d6d97d7fb") (at 25 15)
        (property "Reference" "U1") (property "Value" "RadioModule")
        (fp_line (start -24 -27.75) (end -24 -6.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start -24 -6.75) (end -9.75 -6.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start -9.75 -6.75) (end -9.75 13.45) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start -9.75 13.45) (end 9.75 13.45) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start 9.75 13.45) (end 9.75 -6.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start 9.75 -6.75) (end 24 -6.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start 24 -6.75) (end 24 -27.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_line (start 24 -27.75) (end -24 -27.75) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
        (fp_rect (start -9 {body_min}) (end 9 13) (stroke (width 0.05) (type solid)) (fill none) (layer "F.Fab"))
        (pad "1" smd rect (at -8 {pad_y}) (size 1 1) (layers "F.Cu") (net 2 "RESET"))
        (pad "2" smd rect (at 8 0) (size 1 1) (layers "F.Cu") (net 3 "BOOT"))
        (pad "3" smd rect (at 0 2) (size 1 1) (layers "F.Cu") (net 1 "GND")))
      (footprint "Button:Generic" (layer "F.Cu") {switch_lock} (uuid "da664be1-61df-5e41-b1ba-26976bf495e2") (at {sw1_x} 22)
        (property "Reference" "SW1") (property "Value" "Button")
        (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 2 "RESET")))
      (footprint "Button:Generic" (layer "F.Cu") {switch_lock} (uuid "54c15073-cf08-5314-9f5e-7ddb410af0ee") (at {sw2_x} 22)
        (property "Reference" "SW2") (property "Value" "Button")
        (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net 3 "BOOT")))
      (gr_line (start 0 0) (end 50 0) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
      (gr_line (start 50 0) (end 50 30) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
      (gr_line (start 50 30) (end 0 30) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
      (gr_line (start 0 30) (end 0 0) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts")))'''


def constraints(include_evidence: bool = True) -> list[dict]:
    evidence = [{"source": "datasheet", "page": 31}] if include_evidence else []
    geometry = {"geometry": {"polygons": [[
        {"x_mm": -24, "y_mm": -27.75}, {"x_mm": 24, "y_mm": -27.75},
        {"x_mm": 24, "y_mm": -6.75}, {"x_mm": -24, "y_mm": -6.75},
    ]]}}
    return [
        {"kind": "antenna_edge_anchor", "object_id": "footprint:54ccc305-cf88-566f-bff3-3e7d6d97d7fb", "board_side": "top",
         "rotation_deg": 0, "anchor_feature": {"type": "local_line", "axis": "y", "offset_mm": -6.75},
         "body_inside_board": True, "pads_inside_board": True, "antenna_region_relation": "outside_board",
         "free_axis": "x", "strength": "hard", "evidence_refs": evidence,
         "antenna_keepout": geometry, "antenna_region": geometry},
        {"kind": "relative_placement", "constraint_id": "sw1-left", "relation": "left_of",
         "source_object_id": "footprint:da664be1-61df-5e41-b1ba-26976bf495e2", "target_object_id": "footprint:54ccc305-cf88-566f-bff3-3e7d6d97d7fb",
         "strength": "hard", "minimum_gap_mm": 0.5, "evidence_refs": evidence},
        {"kind": "relative_placement", "constraint_id": "sw2-right", "relation": "right_of",
         "source_object_id": "footprint:54c15073-cf08-5314-9f5e-7ddb410af0ee", "target_object_id": "footprint:54ccc305-cf88-566f-bff3-3e7d6d97d7fb",
         "strength": "hard", "minimum_gap_mm": 0.5, "evidence_refs": evidence},
        {"kind": "relative_placement", "constraint_id": "sw1-reset", "relation": "served_pad_proximity",
         "source_object_id": "footprint:da664be1-61df-5e41-b1ba-26976bf495e2", "target_object_id": "footprint:54ccc305-cf88-566f-bff3-3e7d6d97d7fb",
         "source_pad_group": ["1"], "served_pad_group": ["1"], "target_distance_mm": 18,
         "strength": "soft", "weight": 2, "evidence_refs": evidence},
    ]


def test_antenna_anchor_relative_controls_and_schema(tmp_path: Path) -> None:
    board = tmp_path / "semantic.kicad_pcb"
    board.write_text(semantic_board(), encoding="utf-8")
    plan = plan_pcb_layout(board, clearance_mm=0.2, grid_mm=0.5, seed=4,
                           force_iterations=2, anneal_iterations=10,
                           placement_constraints=constraints(), board_outline_source="existing_saved_edge_cuts")
    assert plan["success"]
    poses = {item["footprint"]["fallback_key"]: item for item in plan["candidate"]["poses"]}
    assert poses["U1"]["y_mm"] == pytest.approx(6.75)
    assert poses["U1"]["rotation_deg"] == 0
    assert poses["U1"]["lock_state"] == "soft_locked"
    assert poses["SW1"]["x_mm"] < poses["U1"]["x_mm"] < poses["SW2"]["x_mm"]
    assert plan["candidate"]["acceptance_report"]["antenna_keepout_clearance"]
    schema = json.loads((Path(__file__).parents[2] /
                         "docs/contracts/pcb-generation/schemas/placement_candidate.v1.schema.json").read_text())
    common = json.loads((Path(__file__).parents[2] /
                         "docs/contracts/pcb-generation/schemas/common.v1.schema.json").read_text())
    registry = Registry().with_resources([
        (common["$id"], Resource.from_contents(common)),
        ("https://kicad-auto.local/schemas/pcb-generation/common.v1.schema.json",
         Resource.from_contents(common)),
    ])
    jsonschema.Draft202012Validator(schema, registry=registry).validate(plan["candidate"])


def test_antenna_body_envelope_is_rebound_after_board_roundtrip(tmp_path: Path) -> None:
    board = tmp_path / "roundtrip.kicad_pcb"
    board.write_text(semantic_board(), encoding="utf-8")
    write_board_operations(board, [{"op": "move_footprint", "target": {
        "object_id": "footprint:54ccc305-cf88-566f-bff3-3e7d6d97d7fb", "kicad_uuid": "54ccc305-cf88-566f-bff3-3e7d6d97d7fb",
    }, "arguments": {"position": [25.0, 6.75]}}])

    graph = read_pcb_graph(board)
    footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
    poses = {object_id: {"x_mm": item["position"]["x_mm"],
                         "y_mm": item["position"]["y_mm"],
                         "rotation_deg": item["rotation_deg"]}
             for object_id, item in footprints.items()}
    _apply_edge_anchors(graph, footprints, poses, constraints(), 0.2, apply_pose=False)
    radio = footprints["footprint:54ccc305-cf88-566f-bff3-3e7d6d97d7fb"]
    relation_bbox = polygons_bbox(_relation_polygons(poses[radio["object_id"]], radio))
    courtyard_bbox = polygons_bbox(_envelope_polygons(poses[radio["object_id"]],
                                                       {**radio, "layout_anchor": None}))

    assert relation_bbox == pytest.approx((16.0, 0.75, 34.0, 19.75))
    assert courtyard_bbox == pytest.approx((1.0, -21.0, 49.0, 20.2))
    assert relation_bbox[2] - relation_bbox[0] < courtyard_bbox[2] - courtyard_bbox[0]


def test_local_displacement_can_improve_semantic_layout_without_signal_groups(tmp_path: Path) -> None:
    board = tmp_path / "semantic-repair.kicad_pcb"
    board.write_text(semantic_board().replace("(at 14 22)", "(at 5 22)")
                     .replace("(at 36 22)", "(at 40 22)"), encoding="utf-8")
    write_board_operations(board, [{"op": "move_footprint", "target": {
        "object_id": "footprint:54ccc305-cf88-566f-bff3-3e7d6d97d7fb", "kicad_uuid": "54ccc305-cf88-566f-bff3-3e7d6d97d7fb",
    }, "arguments": {"position": [25.0, 6.75]}}])
    repair_constraints = [dict(item) for item in constraints()]
    repair_constraints[-1] = {**repair_constraints[-1], "target_distance_mm": 4.0}
    feedback = {"schema_version": "pcb_layout_feedback.v1", "required": False,
                "reason": None, "pad_escape_deficits": [], "channel_overflow": [],
                "blocking_clusters": [], "feedback_resource_count": 0}

    plan = plan_local_displacement(
        board, feedback, [], RoutingRules(track_width_mm=0.25, clearance_mm=0.2, via_size_mm=0.8, via_drill_mm=0.0),
        grid_mm=0.5, trust_region_mm=2.0,
        max_candidates=8, footprint_ids=["footprint:da664be1-61df-5e41-b1ba-26976bf495e2"],
        placement_constraints=repair_constraints,
    )

    assert plan["success"]
    assert plan["affected_net_pad_groups"] == []
    assert plan["routing_score_improvement"] == 0
    assert plan["layout_score_improvement"] > 0


@pytest.mark.parametrize("variant, match", [
    ("evidence", "evidence_refs"), ("body", "placement_unresolved"), ("pads", "placement_unresolved")])
def test_controlled_overhang_fails_closed(tmp_path: Path, variant: str, match: str) -> None:
    board = tmp_path / f"{variant}.kicad_pcb"
    board.write_text(semantic_board(body_overhang=variant == "body", pad_overhang=variant == "pads"),
                     encoding="utf-8")
    if variant == "evidence":
        with pytest.raises(ValueError, match=match):
            plan_pcb_layout(board, force_iterations=0, anneal_iterations=0,
                            placement_constraints=constraints(False), board_outline_source="existing_saved_edge_cuts")
    else:
        plan = plan_pcb_layout(board, force_iterations=0, anneal_iterations=0,
                               placement_constraints=constraints(), board_outline_source="existing_saved_edge_cuts")
        assert not plan["success"]
        assert any(item["kind"] == match for item in plan["candidate"]["legalization"]["hard_violations"])


def test_swapped_hard_direction_reports_direct_conflicts(tmp_path: Path) -> None:
    board = tmp_path / "swapped.kicad_pcb"
    board.write_text(semantic_board(swapped=True), encoding="utf-8")
    plan = plan_pcb_layout(board, force_iterations=0, anneal_iterations=0,
                           placement_constraints=constraints(), board_outline_source="existing_saved_edge_cuts")
    assert not plan["success"]
    ids = {item["constraint_id"] for item in plan["candidate"]["legalization"]["conflict_set"]}
    assert ids & {"sw1-left", "sw2-right"}


def test_net_aware_objective_and_explicit_refinement_disable(tmp_path: Path) -> None:
    board = tmp_path / "net-aware.kicad_pcb"
    board.write_text(semantic_board(), encoding="utf-8")
    plan = plan_pcb_layout(board, force_iterations=0, anneal_iterations=0,
                           placement_constraints=constraints(), board_outline_source="existing_saved_edge_cuts")
    metrics = plan["candidate"]["metrics"]
    assert metrics["net_objective_contributions"]["plane"] == 0
    assert plan["candidate"]["refinement"]["status"] == "refinement_disabled"


def test_external_antenna_variant_gets_no_implicit_overhang(tmp_path: Path) -> None:
    board = tmp_path / "external-antenna.kicad_pcb"
    board.write_text(semantic_board().replace("RadioModule", "ExternalAntennaModule"), encoding="utf-8")
    plan = plan_pcb_layout(board, force_iterations=0, anneal_iterations=0, board_outline_source="existing_saved_edge_cuts")
    assert not plan["success"]
    assert plan["candidate"]["acceptance_report"]["antenna_edge_rule"] is None


def test_orientation_toward_scores_where_a_rotated_part_actually_faces() -> None:
    """A part rotated 90 degrees points its local +x upwards in the board's y-down frame."""
    poses = {"src": {"x_mm": 10.0, "y_mm": 10.0, "rotation_deg": 90.0},
             "up": {"x_mm": 10.0, "y_mm": 0.0, "rotation_deg": 0.0},
             "down": {"x_mm": 10.0, "y_mm": 20.0, "rotation_deg": 0.0}}
    footprints = {name: {"reference": name, "locked": False, "placement_envelope": None,
                         "envelopes": None} for name in poses}
    relation = {"kind": "orientation_toward", "source": "src", "local_facing_deg": 0.0,
                "tolerance_deg": 5.0, "minimum_gap_mm": 0.0}
    graph = {"objects": {"pads": []}}
    toward_up = _constraint_error(graph, {**relation, "target": "up"}, poses, footprints)
    toward_down = _constraint_error(graph, {**relation, "target": "down"}, poses, footprints)
    assert toward_up == pytest.approx(0.0)
    assert toward_down > 100.0


def _mirror_footprints(names: tuple[str, ...]) -> dict[str, dict]:
    return {name: {"reference": name, "object_id": name, "locked": False,
                   "placement_envelope": None, "envelopes": None} for name in names}


def test_mirror_pair_scores_positions_and_the_rotation_rule() -> None:
    """A reflection conjugates a rotation to its inverse, so the mirrored pose is -theta."""
    poses = {"left": {"x_mm": 10.0, "y_mm": 30.0, "rotation_deg": 90.0},
             "right": {"x_mm": 50.0, "y_mm": 30.0, "rotation_deg": 270.0},
             "skewed": {"x_mm": 50.0, "y_mm": 33.0, "rotation_deg": 270.0},
             "unturned": {"x_mm": 50.0, "y_mm": 30.0, "rotation_deg": 90.0}}
    footprints = _mirror_footprints(tuple(poses))
    graph = {"objects": {"pads": []}}
    relation = {"kind": "mirror_pair", "source": "left", "axis": "vertical",
                "axis_position_mm": 30.0, "rotation_rule": "mirror",
                "tolerance_mm": 0.0, "rotation_tolerance_deg": 0.0}

    assert _constraint_error(graph, {**relation, "target": "right"}, poses,
                             footprints) == pytest.approx(0.0)
    # 3mm off the shared axis coordinate is reported in mm.
    assert _constraint_error(graph, {**relation, "target": "skewed"}, poses,
                             footprints) == pytest.approx(3.0)
    # Same rotation instead of the mirrored one is 180 degrees of error.
    assert _constraint_error(graph, {**relation, "target": "unturned"}, poses,
                             footprints) == pytest.approx(180.0)
    assert _constraint_error(graph, {**relation, "target": "unturned",
                                     "rotation_rule": "same"}, poses,
                             footprints) == pytest.approx(0.0)
    assert _constraint_error(graph, {**relation, "target": "unturned",
                                     "rotation_rule": "free"}, poses,
                             footprints) == pytest.approx(0.0)

    # Without an axis position only the shared coordinate is constrained.
    free = {"left": {"x_mm": 10.0, "y_mm": 30.0, "rotation_deg": 0.0},
            "far": {"x_mm": 200.0, "y_mm": 30.0, "rotation_deg": 0.0}}
    free_footprints = _mirror_footprints(tuple(free))
    free_axis = {**relation, "target": "far", "axis_position_mm": None}
    assert _constraint_error(graph, free_axis, free, free_footprints) == pytest.approx(0.0)
    assert _constraint_error(graph, {**free_axis, "axis": "horizontal"}, free,
                             free_footprints) == pytest.approx(190.0)


def test_mirror_pair_compiles_and_rejects_malformed_input() -> None:
    footprints = {"footprint:a": {"object_id": "footprint:a", "reference": "J1"},
                  "footprint:b": {"object_id": "footprint:b", "reference": "J2"}}
    base = {"kind": "mirror_pair", "constraint_id": "sym-1", "strength": "hard",
            "source_object_id": "footprint:a", "target_object_id": "footprint:b",
            "axis": "vertical", "axis_position_mm": 25.0, "evidence_refs": ["mech-1"]}

    compiled = _compile_relationships(footprints, [base])
    assert compiled[0]["rotation_rule"] == "mirror"
    assert compiled[0]["axis_position_mm"] == 25.0
    assert compiled[0]["strength"] == "hard"

    for override, match in (({"axis": "diagonal"}, "axis must be vertical or horizontal"),
                            ({"rotation_rule": "inverted"}, "rotation_rule must be"),
                            ({"target_object_id": "footprint:a"}, "must differ"),
                            ({"tolerance_mm": -1.0}, "tolerances must be non-negative"),
                            ({"axis_position_mm": "middle"}, "axis_position_mm must be")):
        with pytest.raises(ValueError, match=match):
            _compile_relationships(footprints, [{**base, **override}])
