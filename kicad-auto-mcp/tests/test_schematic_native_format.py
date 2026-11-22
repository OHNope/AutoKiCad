"""Schematic writes keep eeschema's native layout, so a one-field edit is a one-line git diff.

The fixture was saved by eeschema 10 (``kicad-cli sch upgrade --force``) and carries the layout
edge cases: ``(xy ...)`` runs sharing a line, a raw tab inside a quoted text and a non-ASCII value.
"""

from __future__ import annotations

import difflib
import json
import shutil
from pathlib import Path

import pytest

from kicad_auto_mcp.app.sch_workflow import SCHEMA_VERSION, workflow_state_path
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.schematic import dumps
from kicad_auto_mcp.core.sexpr_lite import child, children, loads
from kicad_auto_mcp.tools.schematic_label_tools import edit_schematic_symbol_properties

FIXTURE = Path(__file__).parent / "fixtures" / "native_kicad10.kicad_sch"


def _top_level_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    current: list[str] = []
    for line in text.splitlines(keepends=True)[1:-1]:
        if line.startswith("\t(") and current:
            blocks.append("".join(current))
            current = []
        current.append(line)
    return [*blocks, "".join(current)]


def test_dumps_reproduces_an_eeschema_file_byte_for_byte() -> None:
    native = FIXTURE.read_text(encoding="utf-8")
    assert dumps(loads(native)) == native


def test_symbol_property_edit_changes_only_the_edited_line(tmp_path: Path) -> None:
    path = tmp_path / "native.kicad_sch"
    shutil.copyfile(FIXTURE, path)
    before = path.read_text(encoding="utf-8")

    result = edit_schematic_symbol_properties(str(path), {"reference": "R1"}, {"Value": "22k"},
                                              dry_run=False)

    assert result["success"], result.get("message")
    after = path.read_text(encoding="utf-8")
    assert len(after.splitlines()) == len(before.splitlines())
    changed = [old for old, new in zip(_top_level_blocks(before), _top_level_blocks(after)) if old != new]
    assert len(changed) == 1 and '(property "Reference" "R1"' in changed[0]
    edits = [line for line in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=0)
             if line[:1] in "+-" and line[:3] not in ("+++", "---")]
    assert edits == ['-\t\t(property "Value" "10k"', '+\t\t(property "Value" "22k"']


def test_batch_property_edit_sets_and_deletes_fields_in_one_plan(tmp_path: Path) -> None:
    # nose-camera 2026-10-15: clearing a leftover kicad_auto_layout_block_id took a dry run and
    # an apply per symbol, and "deleting" it meant setting "".
    path = tmp_path / "native.kicad_sch"
    shutil.copyfile(FIXTURE, path)
    tag = edit_schematic_symbol_properties(str(path), edits=[
        {"target": {"reference": reference},
         "properties": {"kicad_auto_layout_block_id": "mounting_holes"}}
        for reference in ("R1", "C1")], dry_run=False)
    assert tag["success"], tag.get("message")
    assert path.read_text(encoding="utf-8").count('"kicad_auto_layout_block_id"') == 2

    plan = edit_schematic_symbol_properties(str(path), edits=[
        {"target": {"reference": "R1"}, "delete_properties": ["kicad_auto_layout_block_id"]},
        {"target": {"reference": "C1"}, "delete_properties": ["kicad_auto_layout_block_id"],
         "properties": {"Value": "1u"}}])
    assert plan["success"] and plan["plan_id"], plan.get("message")
    identity_plan = edit_schematic_symbol_properties(str(path), {"reference": "R1"},
                                                     {"lib_id": "Device:C"})
    state_path = workflow_state_path(path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"status": "complete", "schema_version": SCHEMA_VERSION,
                                      "schematic_path": str(path.resolve())}))
    with pytest.raises(ValueError, match="lib_id"):
        edit_schematic_symbol_properties(str(path), plan_id=identity_plan["plan_id"], dry_run=False)
    applied = edit_schematic_symbol_properties(str(path), plan_id=plan["plan_id"], dry_run=False)

    assert applied["success"], applied.get("message")
    text = path.read_text(encoding="utf-8")
    assert "kicad_auto_layout_block_id" not in text and '(property "Value" "1u"' in text
    with pytest.raises((KicadAutoError, ValueError), match="cannot be deleted"):
        edit_schematic_symbol_properties(str(path), {"reference": "R1"},
                                         delete_properties=["Footprint"])


def test_added_symbol_instance_is_keyed_by_sheet_path_and_project(tmp_path: Path) -> None:
    """eeschema's parity netlist drops the pins of a symbol whose instance path carries its own uuid."""
    path = tmp_path / "board.kicad_sch"
    root_uuid = create_schematic_file(path)["root_uuid"]
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8], "value": "10k"}}], dry_run=False)

    symbol = next(item for item in children(loads(path.read_text(encoding="utf-8")), "symbol"))
    project = child(child(symbol, "instances"), "project")
    assert project[1] == "board"
    assert child(project, "path")[1] == f"/{root_uuid}"


def test_dumps_writes_coordinates_as_eeschema_does() -> None:
    tree = loads('(kicad_sch (property "Reference" "U1" (at 88.9 77.47 0)))')
    tree[1][3] = [tree[1][3][0], 88.9, 77.47 - 2.54, 0.0]

    assert "(at 88.9 74.93 0)" in dumps(tree)
