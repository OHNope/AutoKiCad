import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "apply_netclasses.py"
spec = importlib.util.spec_from_file_location("apply_netclasses", SCRIPT)
apply_netclasses = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apply_netclasses)


@pytest.mark.parametrize("board", [
    # KiCad 9: nets referenced by code through the top-level net table.
    '(kicad_pcb (net 0 "") (net 3 "+5V") (footprint "x" (pad "1" smd rect (net 3 "+5V")))'
    ' (segment (start 0 0) (end 1 0) (width 0.5) (layer "F.Cu") (net 3)))',
    # KiCad 10: no net table, nets referenced by name.
    '(kicad_pcb (footprint "x" (pad "1" smd rect (net "+5V")))'
    ' (segment (start 0 0) (end 1 0) (width 0.5) (layer "F.Cu") (net "+5V")))',
])
def test_observed_track_widths_resolve_nets_in_both_board_formats(tmp_path: Path, board: str) -> None:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(board, encoding="utf-8")

    names, widths = apply_netclasses.load_pcb_nets_and_widths(path)

    assert set(names) == {"+5V"}
    assert widths == {"+5V": {0.5}}
