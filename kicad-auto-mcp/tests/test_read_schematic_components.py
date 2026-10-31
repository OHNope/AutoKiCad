"""Flat component (BOM) read: one row per schematic symbol in a single call."""

from __future__ import annotations

from pathlib import Path

from kicad_auto_mcp.tools.read_tools import read_schematic_components


_SCHEMATIC = '''(kicad_sch (version 20240108) (generator eeschema)
  (symbol (lib_id "Device:R") (at 1.27 1.27 0)
    (property "Reference" "R1" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (property "Value" "10k" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (pin "1" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (instances (project "x" (path "/" (reference "R1"))))
  )
  (symbol (lib_id "power:GND") (at 2.54 2.54 0)
    (property "Reference" "#GND01" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (property "Value" "GND" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (pin "1" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (instances (project "x" (path "/" (reference "#GND01"))))
  )
)
'''


def _schematic(tmp_path: Path) -> Path:
    path = tmp_path / "design.kicad_sch"
    path.write_text(_SCHEMATIC, encoding="utf-8")
    return path


def test_flat_component_read_returns_reference_symbol_and_footprint(tmp_path: Path) -> None:
    result = read_schematic_components(str(_schematic(tmp_path)))
    assert result["success"] and result["count"] == 1
    row = result["components"][0]
    assert row == {
        "reference": "R1", "symbol_lib_id": "Device:R",
        "footprint_lib_id": "Resistor_SMD:R_0603_1608Metric",
        "value": "10k", "datasheet": "~",
    }


def test_flat_component_read_excludes_power_symbols_unless_requested(tmp_path: Path) -> None:
    path = _schematic(tmp_path)
    assert read_schematic_components(str(path))["count"] == 1
    assert read_schematic_components(str(path), include_virtual=True)["count"] == 2
    filtered = read_schematic_components(str(path), include_virtual=True, references=["#GND01"])
    assert [item["reference"] for item in filtered["components"]] == ["#GND01"]


