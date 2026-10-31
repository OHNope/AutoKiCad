"""A field's hidden state must read the same in kicad-auto's and KiCad 8+'s spelling."""

from kicad_auto_mcp.sch.schematic import _properties
from kicad_auto_mcp.core.sexpr_lite import loads

FONT = "(font (size 1.27 1.27))"


def _visible(symbol: str) -> dict[str, bool]:
    return {field["name"]: field["visible"] for field in _properties(loads(symbol))}


def test_kicad_saved_hide_yes_reads_like_the_legacy_effects_hide() -> None:
    legacy = (f'(symbol (property "Reference" "#PWR1" (at 0 0 0) (effects {FONT} hide))'
              f' (property "Value" "GND" (at 0 2 0) (effects {FONT})))')
    kicad = (f'(symbol (property "Reference" "#PWR1" (at 0 0 0) (hide yes) (show_name no)'
             f' (effects {FONT})) (property "Value" "GND" (at 0 2 0) (show_name no) (effects {FONT})))')
    assert _visible(legacy) == _visible(kicad) == {"Reference": False, "Value": True}


def test_hide_no_and_hide_inside_effects_as_a_form() -> None:
    symbol = (f'(symbol (property "A" "" (at 0 0 0) (hide no) (effects {FONT}))'
              f' (property "B" "" (at 0 0 0) (effects {FONT} (hide yes))))')
    assert _visible(symbol) == {"A": True, "B": False}
