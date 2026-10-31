from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.schematic import load, read_graph
from kicad_auto_mcp.tools.schematic_label_tools import move_schematic_symbol, set_schematic_field_position


GRID = 1.27


def _on_grid(point: list[float]) -> bool:
    return all(abs(value / GRID - round(value / GRID)) < 1e-6 for value in point)


def _make_flag(path: Path) -> None:
    create_schematic_file(path, "Grid snap")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "power:PWR_FLAG", "reference": "#FLG01", "position": [50.8, 50.8],
        "value": "PWR_FLAG", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)


def _field_position(path: Path, reference: str, field_name: str) -> list[float]:
    for symbol in load(path)[1:]:
        if not isinstance(symbol, list) or not symbol or str(symbol[0]) != "symbol":
            continue
        properties = [item for item in symbol if isinstance(item, list) and item and str(item[0]) == "property"]
        if not any(len(item) >= 3 and item[1] == "Reference" and item[2] == reference
                   for item in properties):
            continue
        field = next(item for item in properties if len(item) >= 3 and item[1] == field_name)
        at = next(item for item in field if isinstance(item, list) and item and str(item[0]) == "at")
        return [float(at[1]), float(at[2])]
    raise AssertionError(f"missing {reference}.{field_name}")


@pytest.mark.kicad
def test_symbol_and_field_moves_snap_before_the_candidate_is_written(tmp_path: Path) -> None:
    schematic = tmp_path / "move-grid.kicad_sch"
    _make_flag(schematic)
    target = read_graph(schematic)["symbols"][0]["mcp_ref"]

    moved = move_schematic_symbol(str(schematic), target, [50.0, 50.0], dry_run=False)
    field = set_schematic_field_position(str(schematic), target, "Value", [51.0, 51.0], dry_run=False)

    assert moved.success is True
    assert moved.checks["grid_snap"]["adjustments"] == [{
        "operation_index": 0, "op": "transform_symbol", "argument": "position",
        "requested": [50.0, 50.0], "applied": [49.53, 49.53],
    }]
    assert field.success is True
    assert field.checks["grid_snap"]["adjustment_count"] == 1
    assert _on_grid(read_graph(schematic)["symbols"][0]["position"])
    assert _on_grid(_field_position(schematic, "#FLG01", "Value"))


@pytest.mark.kicad
def test_rigid_block_translation_snaps_its_delta_for_all_selected_objects(tmp_path: Path) -> None:
    schematic = tmp_path / "block-grid.kicad_sch"
    _make_flag(schematic)
    before = read_graph(schematic)["symbols"][0]["position"]
    apply_operations(schematic, [{"op": "translate_schematic_objects", "arguments": {
        "selectors": {"symbols": ["#FLG01"], "wires": [], "labels": [], "junctions": [],
                      "no_connects": [], "texts": [], "rectangles": []},
        "delta": [1.0, 2.0],
    }}], dry_run=False)

    after = read_graph(schematic)["symbols"][0]["position"]
    assert after == pytest.approx([before[0] + 1.27, before[1] + 2.54])
    assert _on_grid(after)
