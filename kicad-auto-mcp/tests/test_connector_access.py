from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import jsonschema
import pytest

from kicad_auto_mcp.pcb.connector_access import (
    board_direction, connector_anchor_patch_violations, required_rotation, review_component_roles)
from kicad_auto_mcp.core.hash_utils import component_binding_key
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.tools.pcb_displacement_tools import review_pcb_component_roles
from kicad_auto_mcp.pcb.pcb_placement_constraints import _apply_edge_anchors
from kicad_auto_mcp.pcb.pcb_semantic_constraints import compile_semantic_placement_constraints
from kicad_auto_mcp.pcb.semantic_placement import (
    ROLES_SCOPE, recover_pcb_placement_semantics, validate_pcb_guidance)
from kicad_auto_mcp.sch.component_roles import component_role_closure


FIXTURES = Path(__file__).parent / "fixtures" / "connector_access"
BOARD = FIXTURES / "camera-adapter-connectors.kicad_pcb"
HDGC = "Adapter_Local:HDGC_1.0K-GT-15PB_1x15_P1.00mm_Vertical"
JUDGED = [{"kind": "ai_judgement", "reasoning": "right-angle FPC; the opening faces local +y"}]


def _connector(reference: str, edge: str = "nearest", opening: str = "outward",
               face: str = "+y", mounting: str = "right_angle", **extra) -> dict:
    return {"reference": reference, "object_ref_id": f"object.{reference}", "role": "connector",
            "description": "camera FPC connector", "sources": JUDGED,
            "connector": {"mounting": mounting, "mating_face": face, "edge_access": "required",
                          "access_edge": edge, "opening_direction": opening, **extra}}


def _roles(*items: dict) -> dict:
    return {"schema_version": "component_roles.v1", "analysis_id": "sem-test", "items": list(items)}


def _board_with_poses(tmp_path: Path, j1: str, j2: str) -> Path:
    text = BOARD.read_text()
    text = text.replace("(at 133 86.5 180)", f"(at {j1})", 1).replace("(at 130 61)", f"(at {j2})", 1)
    path = tmp_path / "board.kicad_pcb"
    path.write_text(text)
    return path


def _sc035hgs_roles(j1_edge: str = "nearest", j2_edge: str = "nearest") -> dict:
    return _roles(_connector("J1", j1_edge), _connector("J2", j2_edge),
                  _connector("J3", "vertical", "up", face="up", mounting="vertical"))


# --- review -----------------------------------------------------------------------------------

def test_prefix_sc035hgs_board_fails_connector_access_for_j1_and_j2() -> None:
    report = review_component_roles(read_pcb_graph(BOARD), _sc035hgs_roles())
    assert report["status"] == "fail"
    assert {(item["reference"], item["code"]) for item in report["findings"]} == {
        ("J1", "connector_opening_misoriented"), ("J2", "connector_opening_misoriented")}
    by_reference = {item["reference"]: item for item in report["connectors"]}
    assert (by_reference["J1"]["opening_board_direction"],
            by_reference["J1"]["expected_board_direction"]) == ("top", "bottom")
    assert by_reference["J3"]["status"] == "pass"


def test_corrected_orientation_passes(tmp_path: Path) -> None:
    board = _board_with_poses(tmp_path, "133 86.5", "130 61 180")
    report = review_component_roles(read_pcb_graph(board), _sc035hgs_roles("bottom", "top"))
    assert report["status"] == "pass" and report["user_question"] is None


def test_missing_records_and_open_questions_block_with_one_batched_question() -> None:
    graph = read_pcb_graph(BOARD)
    assert [item["code"] for item in review_component_roles(graph, None)["findings"]] == [
        "component_roles_not_supplied"]
    roles = _sc035hgs_roles()
    roles["items"] = roles["items"][1:]
    roles["items"][0]["needs_user"] = "Does the J2 camera cable enter from the top edge?"
    roles["items"][1]["needs_user"] = "Is J3 mated by a stacked board?"
    report = review_component_roles(graph, roles)
    codes = {(item["reference"], item["code"]) for item in report["findings"]}
    assert ("J1", "component_role_missing") in codes
    assert ("J2", "component_role_needs_user") in codes and ("J3", "component_role_needs_user") in codes
    assert report["user_question"].count("\n- ") == 2


def test_onboard_antenna_must_face_and_reach_its_nearest_edge() -> None:
    graph = read_pcb_graph(BOARD)
    # J1 sits near the bottom edge rotated 180: library -y faces the board bottom, but its body
    # ends more than 1 mm inside the edge.
    for side, codes in (("-y", ["antenna_not_at_edge"]), ("+y", ["antenna_not_facing_edge"])):
        module = {"reference": "J1", "object_ref_id": "object.J1", "role": "module",
                  "description": "radio module", "sources": JUDGED, "onboard_antenna": True,
                  "antenna_side": side}
        report = review_component_roles(graph, _roles(module, _connector("J2"),
                                                      _connector("J3", "vertical", "up", "up",
                                                                 "vertical")))
        assert [item["code"] for item in report["findings"] if item["reference"] == "J1"] == codes


def test_review_tool_reads_component_roles(tmp_path: Path) -> None:
    roles = tmp_path / "component_roles.json"
    roles.write_text(json.dumps(_sc035hgs_roles()))
    result = review_pcb_component_roles(str(BOARD), str(roles))
    assert result["success"] is True and result["validation"]["verdict"] == "rejected"


@pytest.mark.parametrize("opening, codes", [("up", ["connector_opening_misoriented"]),
                                             ("down", [])])
def test_back_side_vertical_connector_opens_down(opening: str, codes: list[str]) -> None:
    # cam adapter: a stacked header flipped to B.Cu mates downward onto the main board.
    graph = read_pcb_graph(BOARD)
    j3 = next(item for item in graph["objects"]["footprints"] if item["reference"] == "J3")
    j3["layer"] = "B.Cu"
    roles = _roles(_connector("J1"), _connector("J2"),
                   _connector("J3", "stacked", opening, face="up", mounting="stacked"))
    report = review_component_roles(graph, roles)
    record = next(item for item in report["connectors"] if item["reference"] == "J3")
    assert record["opening_board_direction"] == "down"
    assert [item["code"] for item in report["findings"] if item["reference"] == "J3"] == codes


def test_mating_face_rotation_math_and_back_side_mirror() -> None:
    assert [board_direction("+y", rotation) for rotation in (0, 90, 180, 270)] == [
        "bottom", "right", "top", "left"]
    assert board_direction("+y", 0, "B.Cu") == "top"
    assert board_direction("up", 90, "B.Cu") == "down"
    assert required_rotation("+y", "top") == 180.0


# --- records and semantic gate ----------------------------------------------------------------

def test_record_closure_checks_sources_and_self_contradictions_only() -> None:
    # Vertical JST-XH: the 2026-10-31 runs defaulted it to outward, which a face of up rules out.
    vertical_outward = _connector("J1", face="up", mounting="vertical")
    resistor = {"reference": "R1", "object_ref_id": "object.R1", "role": "passive",
                "description": "10k pull-up", "sources": [{"kind": "datasheet", "reasoning": "x"}]}
    esd = {"reference": "U5", "object_ref_id": "object.U5", "role": "protection",
           "description": "USBLC6-2SC6 ESD array",
           "sources": [{"kind": "web_page", "source_ref": "source.web.st", "reasoning": "ST page"}]}
    result = component_role_closure(_roles(vertical_outward, resistor, esd),
                                    ["J1", "R1", "U5", "U2"], {"source.web.st"})
    assert result["missing"] == ["U2"] and not result["closed"]
    assert any("mating_face=up" in error for error in result["errors"])
    assert any("datasheet source cites a persisted source_ref" in error for error in result["errors"])
    assert not any("U5" in error for error in result["errors"])
    module = {"reference": "U2", "object_ref_id": "object.U2", "role": "module",
              "description": "ESP32-S3-WROOM-1", "sources": JUDGED}
    assert any("must state onboard_antenna" in error for error in
               component_role_closure(_roles(module), ["U2"])["errors"])


# No interface intent, no nets: the signal paths scope closes trivially.
NO_SIGNALS = {"signal_intent": {"schema_version": "signal_intent.v1", "analysis_id": "sem-u2",
                                "interfaces": []},
              "nets": [], "power_nets": set()}


def _module_record() -> dict:
    return {"reference": "U2", "object_ref_id": "object.U2", "role": "module",
            "description": "ESP32-S3-WROOM-1, PCB antenna", "sources": JUDGED,
            "onboard_antenna": True, "antenna_side": "-y"}


def test_antenna_declared_by_a_record_never_falls_open() -> None:
    # 2-layer run: U2 had no MPN, and recovery called the antenna scope not_applicable.
    rows = [{"reference": "U2", "footprint_lib_id": "RF_Module:ESP32-S3-WROOM-1",
             "exact_mpn": ""}]
    roles = _roles(_module_record())
    guidance, coverage = recover_pcb_placement_semantics(
        "sem-u2", [], {}, {"items": []}, [], roles, ["U2"], signal_declaration={},
        **NO_SIGNALS)
    scopes = {scope["scope_id"]: scope for scope in guidance["placement_scopes"]}
    assert scopes["pcb_placement.antenna"]["status"] == "blocked"
    assert "no exact-MPN binding" in scopes["pcb_placement.antenna"]["gaps"][0]
    assert scopes[ROLES_SCOPE]["status"] == "complete"
    assert "source.unresolved" not in json.dumps(guidance)
    claimed = deepcopy(guidance)
    claimed["placement_scopes"][0].update(status="not_applicable", gaps=[])
    errors = validate_pcb_guidance(claimed, {"items": []}, {"items": []}, {"items": []}, rows,
                                   roles, **NO_SIGNALS)["errors"]
    assert any("cannot be not_applicable" in error for error in errors)
    open_roles = _roles()
    claimed["placement_scopes"][1]["status"] = "complete"
    errors = validate_pcb_guidance(claimed, {"items": []}, {"items": []}, {"items": []}, rows,
                                   open_roles, **NO_SIGNALS)["errors"]
    assert any("component roles are not closed: no record for U2" in error for error in errors)


# --- placement --------------------------------------------------------------------------------

def test_connector_record_compiles_to_schema_valid_single_rotation_edge_anchor() -> None:
    graph = read_pcb_graph(BOARD)
    compiled = compile_semantic_placement_constraints(
        graph, component_roles=_roles(_connector("J1", max_edge_gap_mm=4.0), _connector("J2")))
    anchors = {item["connector_access"]["reference"]: item for item in compiled["constraints"]
               if item["kind"] == "edge_anchor"}
    assert (anchors["J1"]["side"], anchors["J1"]["rotation_deg"], anchors["J1"]["free_axis"]) == \
        ("bottom", 0.0, "x")
    assert (anchors["J2"]["side"], anchors["J2"]["rotation_deg"]) == ("top", 180.0)
    schema = json.loads((Path(__file__).parents[2] / "docs/contracts/pcb-generation/schemas/"
                         "placement_constraints.v1.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(compiled)
    footprints = {item["object_id"]: deepcopy(item) for item in graph["objects"]["footprints"]}
    poses = {key: {"x_mm": item["position"]["x_mm"], "y_mm": item["position"]["y_mm"],
                   "rotation_deg": item["rotation_deg"]} for key, item in footprints.items()}
    _apply_edge_anchors(graph, footprints, poses, [anchors["J1"]], clearance=0.2)
    # The record's max_edge_gap_mm reaches the placement check instead of the 2 mm default.
    poses[anchors["J1"]["object_id"]]["y_mm"] -= 3.0
    _apply_edge_anchors(graph, footprints, poses, [anchors["J1"]], clearance=0.2, apply_pose=False)
    # The placement gate reports a part off its anchor (rec12: an unplaced sch2pcb part) as a
    # hard violation instead of failing the whole validation.
    poses[anchors["J1"]["object_id"]]["rotation_deg"] += 90.0
    mismatches: list[dict] = []
    _apply_edge_anchors(graph, footprints, poses, [anchors["J1"]], clearance=0.2, apply_pose=False,
                        mismatches=mismatches)
    assert [(row["reference"], row["strength"]) for row in mismatches] == [("J1", "hard")]


def test_patch_guard_rejects_rotation_and_off_edge_moves_of_anchored_connector() -> None:
    graph = read_pcb_graph(BOARD)
    j2 = next(item for item in graph["objects"]["footprints"] if item["reference"] == "J2")
    anchor = {"kind": "edge_anchor", "constraint_id": "guidance.j2.connector_edge_anchor",
              "object_id": j2["object_id"], "side": "top", "rotation_deg": 0.0,
              "free_axis": "x", "connector_access": {"reference": "J2"}}
    target = {"kicad_uuid": j2["kicad_uuid"]}
    x, y = j2["position"]["x_mm"], j2["position"]["y_mm"]
    rotate = [{"op": "rotate_footprint", "target": target, "arguments": {"rotation_deg": 90}}]
    off_edge = [{"op": "move_footprint", "target": target, "arguments": {"position": [x, y + 3]}}]
    along = [{"op": "place_footprint", "target": target,
              "arguments": {"position": [x + 2, y], "rotation_deg": 0}}]
    assert connector_anchor_patch_violations([anchor], graph, rotate)
    assert connector_anchor_patch_violations([anchor], graph, off_edge)
    assert connector_anchor_patch_violations([anchor], graph, along) == []


def test_patch_guard_judges_a_rotate_and_move_at_the_new_orientation() -> None:
    # rec11 J1 (S2P-VH, mating face +y, housing to local y=13.9): sch2pcb leaves it at rotation 0
    # off the board; one place_footprint turns it to the left-edge anchor and moves it there.
    footprint = {"kicad_uuid": "j1", "object_id": "footprint:j1", "reference": "J1",
                 "position": {"x_mm": 180.0, "y_mm": 30.0}, "rotation_deg": 0.0,
                 "bbox": {"min_x_mm": 177.55, "min_y_mm": 27.5, "max_x_mm": 186.41,
                          "max_y_mm": 43.9}}
    graph = {"objects": {"footprints": [footprint]},
             "board": {"outline_bbox": {"min_x_mm": 90.0, "min_y_mm": 65.0, "max_x_mm": 162.0,
                                        "max_y_mm": 137.0}}}
    anchor = {"kind": "edge_anchor", "constraint_id": "component_roles.J1.connector_edge_anchor",
              "object_id": "footprint:j1", "side": "left", "rotation_deg": 270.0,
              "free_axis": "y", "connector_access": {"reference": "J1"}}

    def place(x: float) -> list[dict]:
        return [{"op": "place_footprint", "target": {"kicad_uuid": "j1"},
                 "arguments": {"position": [x, 123.5], "rotation_deg": 270.0}}]

    assert connector_anchor_patch_violations([anchor], graph, place(104.5)) == []
    assert connector_anchor_patch_violations([anchor], graph, place(110.0))
