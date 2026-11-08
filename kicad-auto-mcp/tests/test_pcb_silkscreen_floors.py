"""Silkscreen text below the fabrication floor, board-level text ops and project library tables."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from kicad_auto_mcp.core.library_tables import rebase_project_library_tables
from kicad_auto_mcp.pcb.pcb_board import footprint_field, load_board, node_uuid, read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.core.sexpr_lite import child as _child, children as _children
from kicad_auto_mcp.pcb.pcb_contracts import MoveFootprintFieldArguments, UpdateBoardTextArguments
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_lifecycle import resume_workspace
from kicad_auto_mcp.pcb.pcb_pad_aliases import resolve_pcb_patch_operation_targets
from kicad_auto_mcp.tools.pcb_silkscreen import plan_silkscreen_cleanup

_EDGES = "".join(
    f'  (gr_line (start {a}) (end {b}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8001-{i:012d}"))\n'
    for i, (a, b) in enumerate((("0 0", "80 0"), ("80 0", "80 60"), ("80 60", "0 60"), ("0 60", "0 0"))))

BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (36 "B.SilkS" user) (49 "F.Fab" user)
    (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "AUX")
  (footprint "Test:R" (layer "F.Cu") (uuid "10000000-0000-4000-8000-000000000001") (at 40 30)
    (property "Reference" "R1" (at 0 -2) (layer "F.SilkS")
      (effects (font (size 0.635 0.508) (thickness 0.127))))
    (property "Value" "10k" (at 0 2) (layer "F.Fab"))
    (fp_rect (start -1 -0.5) (end 1 0.5) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 1 "AUX") (uuid "10000000-0000-4000-8000-000000000002")))
  (gr_text "TITLE" (at 10 50 0) (layer "F.SilkS") (uuid "10000000-0000-4000-8000-000000000003")
    (effects (font (size 0.635 0.635) (thickness 0.127)) (justify left)))
''' + _EDGES + ")\n"

PROJECT = {"meta": {"filename": "silk.kicad_pro", "version": 3},
           "board": {"design_settings": {"rules": {"min_text_height": 1.0, "min_text_thickness": 0.15}}},
           "net_settings": {"classes": [{"name": "Default", "track_width": 0.2, "clearance": 0.2,
                                         "via_diameter": 0.6, "via_drill": 0.3}], "netclass_patterns": []}}


def _board(tmp_path: Path, project: bool = True) -> Path:
    board = tmp_path / "silk.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    if project:
        board.with_suffix(".kicad_pro").write_text(json.dumps(PROJECT), encoding="utf-8")
    return board


def _font(node: list) -> tuple[list[float], float]:
    font = _child(_child(node, "effects"), "font")
    return [float(v) for v in _child(font, "size")[1:3]], float(_child(font, "thickness")[1])


def _gr_text(board: Path, uuid: str) -> list | None:
    return next((node for node in _children(load_board(board), "gr_text") if node_uuid(node) == uuid), None)


def test_field_text_size_writes_height_keeps_aspect_and_sets_stroke(tmp_path: Path) -> None:
    board = _board(tmp_path)
    result = write_board_operations(board, [{"op": "move_footprint_field", "target": {"kicad_uuid": "10000000-0000-4000-8000-000000000001"},
                                           "arguments": {"field": "Reference", "text_height_mm": 1.0,
                                                         "text_thickness_mm": 0.15}}])
    op = result[0]
    assert (op["text_height_mm"], op["text_thickness_mm"]) == (1.0, 0.15)
    footprint = next(node for node in _children(load_board(board), "footprint") if node_uuid(node) == "10000000-0000-4000-8000-000000000001")
    size, thickness = _font(footprint_field(footprint, "Reference"))
    assert size == pytest.approx([1.0, 0.8]) and thickness == pytest.approx(0.15)


def test_update_board_text_edits_content_pose_size_and_mirrors_on_the_back(tmp_path: Path) -> None:
    board = _board(tmp_path)
    result = write_board_operations(board, [{"op": "update_board_text", "target": {"object_id": "board_text:10000000-0000-4000-8000-000000000003"},
                                           "arguments": {"text": "NEW", "position": [12.0, 51.0],
                                                         "rotation_deg": 90, "layer": "B.SilkS",
                                                         "text_height_mm": 1.2, "text_thickness_mm": 0.18}}])
    op = result[0]
    assert (op["text"], op["layer"], op["rotation_deg"]) == ("NEW", "B.SilkS", 90.0)
    node = _gr_text(board, "10000000-0000-4000-8000-000000000003")
    assert str(node[1]) == "NEW"
    at = _child(node, "at")
    assert [float(at[1]), float(at[2]), float(at[3])] == pytest.approx([12.0, 51.0, 90.0])
    assert _font(node) == (pytest.approx([1.2, 1.2]), pytest.approx(0.18))
    justify = [str(item) for item in _child(_child(node, "effects"), "justify")[1:]]
    assert "mirror" in justify and "left" in justify


def test_remove_board_text_needs_an_exact_uuid(tmp_path: Path) -> None:
    board = _board(tmp_path)
    with pytest.raises(ValueError, match="matched 0 objects"):
        write_board_operations(board, [{"op": "remove_board_text", "target": {"kicad_uuid": "nope"}}])
    write_board_operations(board, [{"op": "remove_board_text", "target": {"kicad_uuid": "10000000-0000-4000-8000-000000000003"}}])
    assert _gr_text(board, "10000000-0000-4000-8000-000000000003") is None


def test_contracts_accept_size_only_and_reject_an_empty_board_text_update() -> None:
    assert MoveFootprintFieldArguments(text_height_mm=1.0).text_height_mm == 1.0
    with pytest.raises(ValidationError):
        MoveFootprintFieldArguments()
    with pytest.raises(ValidationError):
        UpdateBoardTextArguments()
    with pytest.raises(ValidationError):
        MoveFootprintFieldArguments(text_thickness_mm=0)


def test_planner_raises_silk_text_to_the_board_setup_floor(tmp_path: Path) -> None:
    board = _board(tmp_path)
    plan = plan_silkscreen_cleanup(board, clearance_mm=0.1)
    assert plan["text_floors_mm"] == {"min_text_height": 1.0, "min_text_thickness": 0.15}
    assert plan["counts_before"]["text_below_floor"] == 2
    assert plan["counts_after_estimated"]["text_below_floor"] == 0
    by_op = {op["op"]: op for op in plan["operations"]}
    assert by_op["update_board_text"]["arguments"] == {"text_height_mm": 1.0, "text_thickness_mm": 0.15}
    field_op = by_op["move_footprint_field"]
    assert field_op["arguments"]["text_height_mm"] == 1.0 and field_op["arguments"]["text_thickness_mm"] == 0.15
    assert plan["board_texts"][0]["resized"] is True and plan["board_texts"][0]["reasons"] == []
    operations = resolve_pcb_patch_operation_targets(read_pcb_graph(board), plan["operations"])
    write_board_operations(board, operations)
    again = plan_silkscreen_cleanup(board, clearance_mm=0.1)
    assert again["counts_before"]["text_below_floor"] == 0 and again["operations"] == []


def test_planner_without_floors_or_normalization_leaves_text_size_alone(tmp_path: Path) -> None:
    no_project = tmp_path / "no_project"
    no_project.mkdir()
    for plan in (plan_silkscreen_cleanup(_board(tmp_path), normalize_text=False),
                 plan_silkscreen_cleanup(_board(no_project, project=False))):
        assert not any("text_height_mm" in op["arguments"] for op in plan["operations"])
        assert all(op["op"] != "update_board_text" for op in plan["operations"])


def test_board_text_is_an_obstacle_for_footprint_fields(tmp_path: Path) -> None:
    text = BOARD.replace('(gr_text "TITLE" (at 10 50 0)', '(gr_text "TITLE" (at 39 28 0)')
    board = tmp_path / "silk.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    plan = plan_silkscreen_cleanup(board, clearance_mm=0.1, normalize_text=False)
    assert plan["counts_before"]["silk_overlap"] >= 1
    assert plan["counts_after_estimated"]["silk_overlap"] == 0


def test_rebase_project_library_tables_pins_kiprjmod_and_keeps_existing(tmp_path: Path) -> None:
    source, target = tmp_path / "project", tmp_path / "workspace"
    source.mkdir(), target.mkdir()
    (source / "fp-lib-table").write_text(
        '(fp_lib_table (version 7)\n (lib (name "A") (type "KiCad") (uri "${KIPRJMOD}/a.pretty") (options "") (descr ""))\n'
        ' (lib (name "B") (type "KiCad") (uri "libs/b.pretty") (options "") (descr ""))\n'
        ' (lib (name "C") (type "KiCad") (uri "${KICAD10_FOOTPRINT_DIR}/c.pretty") (options "") (descr "")))\n',
        encoding="utf-8")
    receipts = {item["table"]: item for item in rebase_project_library_tables(source, target)}
    assert receipts["fp-lib-table"]["status"] == "written"
    assert receipts["sym-lib-table"]["status"] == "absent_in_source"
    written = (target / "fp-lib-table").read_text(encoding="utf-8")
    assert f'(uri "{source.resolve()}/a.pretty")' in written
    assert f'(uri "{source.resolve() / "libs/b.pretty"}")' in written
    assert '${KICAD10_FOOTPRINT_DIR}/c.pretty' in written and "${KIPRJMOD}" not in written
    (target / "fp-lib-table").write_text("(fp_lib_table (version 7))\n", encoding="utf-8")
    again = {item["table"]: item for item in rebase_project_library_tables(source, target)}
    assert again["fp-lib-table"]["status"] == "kept_existing"


def test_workspace_creation_and_resume_carry_the_project_library_tables(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    board = _board(project)
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (version 7) (lib (name "A") (type "KiCad") (uri "${KIPRJMOD}/a.pretty") (options "") (descr "")))\n',
        encoding="utf-8")
    created = create_workspace(board, tmp_path / "runs", generation_id="gen-libs")
    workspace = Path(created["workspace"])
    assert f'{project.resolve()}/a.pretty' in (workspace / "fp-lib-table").read_text(encoding="utf-8")
    statuses = {item["table"]: item["status"] for item in created["manifest"]["library_tables"]}
    assert statuses == {"fp-lib-table": "written", "sym-lib-table": "absent_in_source"}
    (workspace / "fp-lib-table").unlink()
    resumed = resume_workspace(workspace)
    assert {item["table"]: item["status"] for item in resumed["library_tables"]}["fp-lib-table"] == "written"
    assert (workspace / "fp-lib-table").is_file()


def test_planner_never_places_a_reference_on_another_footprints_body(tmp_path: Path) -> None:
    # A second part directly above R1: the first candidate slot (above R1) lies inside its courtyard.
    neighbour = '''  (footprint "Test:U" (layer "F.Cu") (uuid "10000000-0000-4000-8000-000000000004") (at 40 27)
    (property "Reference" "U1" (at 0 -3) (layer "F.Fab")) (property "Value" "X" (at 0 3) (layer "F.Fab"))
    (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -1.5 -1.5) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net 1 "AUX") (uuid "10000000-0000-4000-8000-000000000005")))
'''
    text = BOARD.replace('  (gr_text "TITLE"', neighbour + '  (gr_text "TITLE"')
    # R1's reference starts on its own pad, so the planner has to move it.
    text = text.replace('(property "Reference" "R1" (at 0 -2)', '(property "Reference" "R1" (at -0.5 0)')
    board = tmp_path / "silk.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    plan = plan_silkscreen_cleanup(board, clearance_mm=0.1)
    # The slot above R1 is free of pads and silk but overlaps U1's courtyard, so it must be skipped.
    action = next(move["action"] for move in plan["moves"] if move["reference"] == "R1")
    assert action.startswith("move_") and not action.startswith("move_above")
    assert plan["counts_after_estimated"]["silk_over_footprint"] == 0


def test_left_justified_fields_are_placed_by_their_anchor_and_round_trip(tmp_path: Path) -> None:
    # KiCad's ``at`` is the left edge of a ``justify left`` text.  A neighbour pad sits where a
    # left-justified "R1" would land if its anchor were treated as the text centre.
    neighbour = '''  (footprint "Test:U" (layer "F.Cu") (uuid "10000000-0000-4000-8000-000000000004") (at 50 50)
    (property "Reference" "U1" (at 0 -3) (layer "F.Fab")) (property "Value" "X" (at 0 3) (layer "F.Fab"))
    (pad "1" smd rect (at -8.6 -21.2) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net 1 "AUX") (uuid "10000000-0000-4000-8000-000000000005")))
'''
    text = BOARD.replace('  (gr_text "TITLE"', neighbour + '  (gr_text "TITLE"')
    text = text.replace('(property "Reference" "R1" (at 0 -2) (layer "F.SilkS")\n      (effects (font (size 0.635 0.508) (thickness 0.127))))',
                        '(property "Reference" "R1" (at -0.5 0) (layer "F.SilkS")\n      (effects (font (size 1 0.8) (thickness 0.15)) (justify left)))')
    board = tmp_path / "silk.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    plan = plan_silkscreen_cleanup(board, clearance_mm=0.1)
    assert plan["counts_before"]["conflicting_fields"] >= 1
    operations = resolve_pcb_patch_operation_targets(read_pcb_graph(board), plan["operations"])
    write_board_operations(board, operations)
    again = plan_silkscreen_cleanup(board, clearance_mm=0.1)
    assert again["counts_before"]["conflicting_fields"] == 0, again["counts_before"]


def test_board_silk_graphics_are_obstacles_for_board_text(tmp_path: Path) -> None:
    logo = ('  (gr_line (start 9 50) (end 14 50) (stroke (width 0.15) (type default)) (layer "F.SilkS") '
            '(uuid "10000000-0000-4000-8000-000000000006"))\n')
    board = tmp_path / "silk.kicad_pcb"
    board.write_text(BOARD.replace('  (gr_text "TITLE"', logo + '  (gr_text "TITLE"'), encoding="utf-8")
    plan = plan_silkscreen_cleanup(board, clearance_mm=0.1, normalize_text=False)
    finding = next(item for item in plan["board_texts"] if item["text"] == "TITLE")
    assert "silk_overlap" in finding["reasons"]


def test_text_box_follows_kicad_justification() -> None:
    from kicad_auto_mcp.tools.pcb_silkscreen import _justified_box

    size, stroke = (1.0, 1.0), 0.15
    left = _justified_box((40.0, 30.0), 0.0, "R1", size, stroke, {"left"})
    right = _justified_box((40.0, 30.0), 0.0, "R1", size, stroke, {"right"})
    centred = _justified_box((40.0, 30.0), 0.0, "R1", size, stroke, set())
    mirrored = _justified_box((40.0, 30.0), 0.0, "R1", size, stroke, {"left", "mirror"})
    assert left[0] == pytest.approx(40.0) and left[2] > 41.0          # extends right of the anchor
    assert right[2] == pytest.approx(40.0) and right[0] < 39.0        # extends left of the anchor
    assert (centred[0] + centred[2]) / 2 == pytest.approx(40.0)
    assert mirrored[2] == pytest.approx(40.0)                         # back side reads mirrored
    vertical = _justified_box((40.0, 30.0), 90.0, "R1", size, stroke, {"left"})
    assert vertical[3] == pytest.approx(30.0) and vertical[1] < 29.0  # 90 deg: runs up from the anchor
