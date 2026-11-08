from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.app import plan_store
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_layout import plan_pcb_layout
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.pcb.pcb_generation_input import persist_pcb_generation_input
from kicad_auto_mcp.tools.pcb_workspace_tools import layout_pcb_workspace, plan_pcb_initial_layout


BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "SIG")
  (footprint "Test:U" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 5 5)
    (property "Reference" "U1") (property "Value" "MCU")
    (fp_rect (start -2 -1) (end 2 1)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at 1 0) (size 1 0.8) (layers "F.Cu" "F.Mask" "F.Paste")
      (net 1 "SIG") (uuid "pad-u")))
  (footprint "Test:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 10 5 90)
    (property "Reference" "R1") (property "Value" "10k")
    (fp_rect (start -1 -0.5) (end 1 0.5)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -0.5 0) (size 0.8 0.6) (layers "F.Cu" "F.Mask" "F.Paste")
      (net 1 "SIG") (uuid "pad-r")))
  (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def test_generation_input_contains_explicit_solver_projection(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    created = create_workspace(active, tmp_path / "runs", "input-packet")
    workspace = Path(created["workspace"])

    reference = created["manifest"]["generation_input"]
    packet = json.loads((workspace / reference["path"]).read_text(encoding="utf-8"))

    assert packet["schema_version"] == "pcb_generation_input.v2"
    assert packet["board_boundary"]["status"] == "exact"
    assert {item["reference"] for item in packet["required_components"]} == {"U1", "R1"}
    assert len(packet["component_blocks"]) == 2
    r1 = next(item for item in packet["component_blocks"] if item["reference"] == "R1")
    assert r1["source_rotation_deg"] == 90.0
    assert r1["pads"][0]["position_relative_to_center_mm"] == {"x_mm": -0.5, "y_mm": 0.0}
    assert r1["pads"][0]["width_mm"] == 0.8
    assert len(packet["netlist"]) == 1


def _planned_layout(tmp_path: Path, name: str) -> tuple[Path, str]:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", name)["workspace"])
    planned = plan_pcb_initial_layout(
        str(workspace / "candidate.kicad_pcb"), "existing_saved_edge_cuts", clearance_mm=0.25,
        search={"grid_mm": 0.5, "seed": 7, "force_iterations": 0, "anneal_iterations": 0})
    assert planned["success"], planned
    return workspace, planned["plan_id"]


def test_layout_plan_binds_the_exact_generation_input_packet(tmp_path: Path) -> None:
    workspace, plan_id = _planned_layout(tmp_path, "input-plan")
    plan = plan_store.load(workspace, plan_id, "layout_pcb_workspace").body
    reference = plan["generation_input_artifact_ref"]
    assert reference["schema_version"] == "pcb_generation_input.v2"
    assert plan["candidate"]["generation_input_artifact_ref"]["artifact_id"] == \
        reference["artifact_id"]


def test_layout_solver_consumes_per_component_rotation_codes(tmp_path: Path) -> None:
    board = tmp_path / "active.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")

    plan = plan_pcb_layout(
        board, force_iterations=0, anneal_iterations=0, candidate_count=1,
        generation_input={"component_blocks": [
            {"component_id": "footprint:19127d30-25b8-5827-a058-4a6c21a37943", "allowed_rotation_codes": [0]},
        ]}, board_outline_source="existing_saved_edge_cuts",
    )

    r1 = next(item for item in plan["candidate"]["poses"]
              if item["footprint"]["object_ref_id"] == "footprint:19127d30-25b8-5827-a058-4a6c21a37943")
    assert r1["rotation_deg"] == 0.0


def test_layout_apply_rejects_a_changed_generation_input_packet(tmp_path: Path) -> None:
    workspace, plan_id = _planned_layout(tmp_path, "input-stale")
    plan = plan_store.load(workspace, plan_id, "layout_pcb_workspace").body
    input_path = workspace / plan["generation_input_artifact_ref"]["path"]
    input_path.write_text(input_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    refused = layout_pcb_workspace(str(workspace), plan_id, dry_run=False, run_drc=False)
    assert refused["error_code"] == "stale_snapshot"
    assert "generation input artifact hash is stale" in refused["message"]


# U1's courtyard is an L, so its bounding box claims a quarter of the area the part never occupies.
# The notch sits away from U1's pad at (1, 0): a courtyard that excluded its own pad would be
# extended by it (test_pcb_footprint_envelope.py), which is not what this test measures.
L_SHAPED_COURTYARD = '''(fp_poly
      (pts (xy -2 -1) (xy 2 -1) (xy 2 1) (xy 0 1) (xy 0 0) (xy -2 0))
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))'''


def test_component_dimensions_declare_how_much_the_bbox_overstates(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD.replace('''(fp_rect (start -2 -1) (end 2 1)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))''',
                                    L_SHAPED_COURTYARD), encoding="utf-8")
    created = create_workspace(active, tmp_path / "runs", "dimensions")
    packet = json.loads((Path(created["workspace"]) /
                         created["manifest"]["generation_input"]["path"]).read_text(encoding="utf-8"))

    u1 = next(item for item in packet["component_blocks"] if item["reference"] == "U1")["dimensions"]
    assert (u1["width_mm"], u1["length_mm"]) == (4.0, 2.0)
    assert u1["measure"] == "axis_aligned_bounding_box"
    assert u1["source"] == "courtyard"
    # The L covers 6 of the bbox's 8 mm^2; that ratio alone says "do not trust the box".
    assert u1["envelope_area_mm2"] == pytest.approx(6.0)
    assert u1["bbox_fill_ratio"] == pytest.approx(0.75)
    assert u1["envelope_shape"] == "non_convex_polygon"
    assert u1["bbox_status"] == u1["status"] == "exact"
    assert "placement_envelope_compact" in u1["geometry_available_via"]

    r1 = next(item for item in packet["component_blocks"] if item["reference"] == "R1")["dimensions"]
    assert r1["envelope_shape"] == "rectangle"
    assert r1["bbox_fill_ratio"] == pytest.approx(1.0)


def test_a_workspace_bound_to_a_v1_generation_input_is_refused(tmp_path: Path) -> None:
    manifest = {"generation_input": {"schema_version": "pcb_generation_input.v1",
                                     "path": "inputs/old.json"}}
    with pytest.raises(KicadAutoError) as refused:
        persist_pcb_generation_input(tmp_path, manifest)
    assert refused.value.code == "artifact_format_outdated"
