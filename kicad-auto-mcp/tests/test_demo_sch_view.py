"""The demo video's schematic stops: every change of a step belongs to exactly one stop.

Premise: a stop's brackets frame what that stop animates, so a change left out of every stop
plays outside the brackets.  Keeping only the three largest groups did that on a real recording
(power symbols and labels sweeping in all over the sheet while one corner was framed).
"""

from __future__ import annotations

from kicad_auto_mcp.pcb.demo_sch_view import _group


def test_scattered_changes_fold_into_the_stop_limit_without_dropping_any() -> None:
    # five far-apart changes, two of them close enough to share a stop
    boxes = [(0, 0, 10, 10), (12, 0, 20, 10), (500, 0, 510, 10), (0, 500, 10, 510), (900, 900, 910, 910)]
    groups = _group(boxes, gap=5, limit=3)
    assert len(groups) == 3
    assert sorted(i for members in groups for i in members) == list(range(len(boxes)))
    assert any({0, 1} <= set(members) for members in groups)
