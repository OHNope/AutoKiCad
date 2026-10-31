from pathlib import Path

from kicad_auto_mcp.tools.schematic_write_verification import _fast_candidate_checks


_SCHEMATIC = """(kicad_sch
  (version 20260306)
  (generator "eeschema")
  (uuid "00000000-0000-0000-0000-000000000001")
  (paper "A4")
  (lib_symbols
    (symbol "Mechanical:MountingHole"
      (exclude_from_sim no) (in_bom no) (on_board yes)
      (property "Reference" "H" (at 0 5.08 0) (effects (font (size 1.27 1.27))))
      (property "Value" "MountingHole" (at 0 3.175 0) (effects (font (size 1.27 1.27))))
      (symbol "MountingHole_0_1"
        (circle (center 0 0) (radius 1.27) (stroke (width 1.27) (type default)) (fill (type none)))
      )
    )
  )
  (symbol
    (lib_id "Mechanical:MountingHole")
    (at 50.8 50.8 0)
    (unit 1)
    (in_bom no) (on_board yes) (in_pos_files no) (dnp no)
    (uuid "00000000-0000-0000-0000-000000000002")
    (property "Reference" "H1" (at 53.34 49.53 0) (effects (font (size 1.27 1.27))))
    (property "Value" "MountingHole" (at 53.34 52.07 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "MountingHole:MountingHole_3mm" (at 50.8 50.8 0) (hide yes)
      (effects (font (size 1.27 1.27))))
  )
  (symbol
    (lib_id "Missing:Part")
    (at 76.2 50.8 0)
    (unit 1)
    (in_bom yes) (on_board yes) (dnp no)
    (uuid "00000000-0000-0000-0000-000000000003")
    (property "Reference" "U1" (at 78.74 49.53 0) (effects (font (size 1.27 1.27))))
    (property "Value" "Part" (at 78.74 52.07 0) (effects (font (size 1.27 1.27))))
  )
)
"""


def test_pinless_library_symbol_is_not_an_unresolved_symbol(tmp_path: Path) -> None:
    schematic = tmp_path / "holes.kicad_sch"
    schematic.write_text(_SCHEMATIC, encoding="utf-8")

    findings = _fast_candidate_checks(schematic)["findings"]
    unresolved = sorted(item["reference"] for item in findings
                        if item["code"] == "symbol_without_resolved_pins")

    # H1 resolves to a library symbol that defines no pins; U1 has no definition at all.
    assert unresolved == ["U1"]
