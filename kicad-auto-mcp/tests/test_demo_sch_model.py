"""The demo video's schematic diff: a shifted object is a move, a turned one is not.

Premise: a move is played by sliding the object's own render from the old place to the new
one, which is only true to KiCad's render when the object kept its drawing.  A rotated part
slid as a move left the step's first frame off from KiCad's render of the old sheet (seen on a
real recording).
"""

from __future__ import annotations

import shutil
from pathlib import Path

from kicad_auto_mcp.core.sexpr_lite import child, tag
from kicad_auto_mcp.pcb.demo_sch_model import diff, items
from kicad_auto_mcp.sch.schematic import dumps, load, property_value

FIXTURE = Path(__file__).parent / "fixtures" / "native_kicad10.kicad_sch"


def _pose(path: Path, reference: str, dx: float, angle: float) -> None:
    root = load(path)
    for node in root[1:]:
        if isinstance(node, list) and node and tag(node[0]) == "symbol" and property_value(node, "Reference") == reference:
            at = child(node, "at")
            at[1] = float(at[1]) + dx
            at[3] = angle
    path.write_text(dumps(root), encoding="utf-8")


def test_a_shifted_symbol_is_a_move_and_a_turned_one_is_a_change(tmp_path: Path) -> None:
    sheet = tmp_path / "sheet.kicad_sch"
    shutil.copy(FIXTURE, sheet)
    before = items(sheet)
    _pose(sheet, "R1", 10.0, 0)
    _pose(sheet, "C1", 10.0, 90)
    after = diff(before, items(sheet))
    refs = {item.uuid: item.look[1] for item in before.values() if item.kind == "symbol"}
    assert [(m.dx, m.dy, [refs[u] for u in m.uuids]) for m in after.moves] == [(10.0, 0.0, ["R1"])]
    assert [refs[item.uuid] for item in after.changed] == ["C1"]
    assert not after.added and not after.removed
