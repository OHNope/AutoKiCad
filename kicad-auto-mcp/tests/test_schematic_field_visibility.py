from __future__ import annotations

import pytest
from pathlib import Path

from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.schematic import load
from kicad_auto_mcp.sch.authoring import create_schematic_file


def _property(root: list[object], reference: str, name: str) -> list[object]:
    for symbol in root[1:]:
        if not isinstance(symbol, list) or not symbol or str(symbol[0]) != "symbol":
            continue
        fields = [item for item in symbol if isinstance(item, list) and item and str(item[0]) == "property"]
        if next((item for item in fields if len(item) >= 3 and item[1] == "Reference" and item[2] == reference), None):
            return next(item for item in fields if len(item) >= 3 and item[1] == name)
    raise AssertionError(f"missing {reference}.{name}")


@pytest.mark.kicad
def test_set_field_visibility_hides_and_restores_property_without_changing_value(tmp_path: Path) -> None:
    schematic = tmp_path / "fields.kicad_sch"
    create_schematic_file(schematic, "Field visibility")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "power:PWR_FLAG", "reference": "#FLG01", "position": [50.8, 50.8],
        "value": "PWR_FLAG", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)

    default_hidden = _property(load(schematic), "#FLG01", "Value")
    assert default_hidden[2] == "PWR_FLAG"
    assert any(isinstance(item, list) and item and str(item[0]) == "effects" and "hide" in map(str, item)
               for item in default_hidden)

    apply_operations(schematic, [{"op": "set_field_visibility", "target": {
        "locator": {"reference": "#FLG01"},
    }, "arguments": {"field": "Value", "visible": False}}], dry_run=False)
    hidden = _property(load(schematic), "#FLG01", "Value")
    assert hidden[2] == "PWR_FLAG"
    assert any(isinstance(item, list) and item and str(item[0]) == "effects" and "hide" in map(str, item)
               for item in hidden)

    apply_operations(schematic, [{"op": "set_field_visibility", "target": {
        "locator": {"reference": "#FLG01"},
    }, "arguments": {"field": "Value", "visible": True}}], dry_run=False)
    shown = _property(load(schematic), "#FLG01", "Value")
    assert shown[2] == "PWR_FLAG"
    assert all(not (isinstance(item, list) and item and str(item[0]) == "effects" and "hide" in map(str, item))
               for item in shown)
