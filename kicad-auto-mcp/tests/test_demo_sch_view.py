"""The demo video's camera: every change of a step belongs to one stop, and the camera moves
between stops without a zoom or drift of its own.

Premises: a stop's brackets frame what that stop animates, so a change left out of every stop
plays outside the brackets (keeping only the three largest groups did that on a real recording);
and a hop between two nearby views of one size must not scale on the way, while a zoom must not
slide its target sideways (both read as camera shake in a rendered video).
"""

from __future__ import annotations

import math

import pytest

from kicad_auto_mcp.pcb.demo_canvas import fly
from kicad_auto_mcp.pcb.demo_sch_view import _group


def test_scattered_changes_fold_into_the_stop_limit_without_dropping_any() -> None:
    # five far-apart changes, two of them close enough to share a stop
    boxes = [(0, 0, 10, 10), (12, 0, 20, 10), (500, 0, 510, 10), (0, 500, 10, 510), (900, 900, 910, 910)]
    groups = _group(boxes, gap=5, limit=3)
    assert len(groups) == 3
    assert sorted(i for members in groups for i in members) == list(range(len(boxes)))
    assert any({0, 1} <= set(members) for members in groups)


def test_camera_hops_without_a_zoom_of_their_own_and_zooms_onto_a_fixed_point() -> None:
    steps = [k / 20 for k in range(21)]
    pan = [fly((0.0, 0.0, 100.0), (60.0, 10.0, 100.0), e) for e in steps]
    assert all(math.isclose(w, 100.0) for _, _, w in pan)
    # zoom: the point on screen at the same place in both views stays there all the way
    a, b = (0.0, 0.0, 100.0), (10.0, 5.0, 40.0)
    s = ((a[0] - b[0]) / (b[2] - a[2]), (a[1] - b[1]) / (b[2] - a[2]))
    fixed = (a[0] + a[2] * s[0], a[1] + a[2] * s[1])
    for x, y, w in (fly(a, b, e) for e in steps):
        assert math.isclose((fixed[0] - x) / w, s[0], abs_tol=1e-9)
        assert math.isclose((fixed[1] - y) / w, s[1], abs_tol=1e-9)
    # a long hop pulls back on the way and still starts and ends on its views
    far = (500.0, 0.0, 100.0)
    assert fly(a, far, 1e-9) == pytest.approx(a, abs=1e-6)
    assert fly(a, far, 1 - 1e-9) == pytest.approx(far, abs=1e-6)
    assert fly(a, far, 0.5)[2] > 150.0
