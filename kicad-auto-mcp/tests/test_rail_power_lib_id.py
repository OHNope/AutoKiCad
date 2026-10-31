import pytest
from pathlib import Path

from kicad_auto_mcp.sch.schematic_pin_anchors import rail_power_lib_id


_SCHEMATIC = """(kicad_sch
  (version 20260306)
  (generator "eeschema")
  (uuid "00000000-0000-0000-0000-000000000001")
  (paper "A4")
  (lib_symbols
    (symbol "orcad_import:PWR_DOVDD_1V8_VCC"
      (power)
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "#PWR" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Value" "DOVDD_1V8" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
      (symbol "PWR_DOVDD_1V8_VCC_1_1"
        (pin power_in line (at 0 0 90) (length 0) hide
          (name "DOVDD_1V8" (effects (font (size 1.27 1.27))))
          (number "1" (effects (font (size 1.27 1.27)))))
      )
    )
  )
  (symbol
    (lib_id "orcad_import:PWR_DOVDD_1V8_VCC")
    (at 50.8 50.8 0)
    (unit 1)
    (in_bom yes) (on_board yes) (dnp no)
    (uuid "00000000-0000-0000-0000-000000000002")
    (property "Reference" "#PWR01" (at 50.8 53.34 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Value" "DOVDD_1V8" (at 50.8 48.26 0) (effects (font (size 1.27 1.27))))
  )
)
"""


@pytest.mark.kicad
def test_an_imported_power_symbol_already_on_the_sheet_draws_its_rail(tmp_path: Path) -> None:
    schematic = tmp_path / "rails.kicad_sch"
    schematic.write_text(_SCHEMATIC, encoding="utf-8")

    assert rail_power_lib_id(schematic, "DOVDD_1V8") == "orcad_import:PWR_DOVDD_1V8_VCC"
    # A rail no power symbol on the sheet draws still comes from KiCad's power library.
    assert rail_power_lib_id(schematic, "+3V3") == "power:+3V3"


def test_a_power_symbol_with_an_offset_pin_is_shifted_onto_the_pin_tip() -> None:
    from kicad_auto_mcp.sch.schematic_power_attachment import (PowerAttachmentScene,
                                                           plan_pin_power_attachment)

    graph = {"symbols": [], "wires": [], "labels": [], "junctions": [], "no_connects": []}
    pin = {"reference": "Q3", "position": [190.5, 119.38], "outward_angle": 180,
           "mcp_ref": None}
    scene = PowerAttachmentScene(graph, [pin], lambda lib_id: 90.0,
                                 lambda lib_id, angle: (2.54, 2.54))

    plan = plan_pin_power_attachment(scene, pin, [{
        "lib_id": "orcad_import:PWR_DOVDD_1V8_VCC", "reference": "#PWR001", "value": "DOVDD_1V8"}])

    add = next(op for op in plan["operations"] if op["op"] == "add_symbol")
    assert add["arguments"]["position"] == [187.96, 116.84]
    assert plan["placement"]["position"] == [190.5, 119.38]
