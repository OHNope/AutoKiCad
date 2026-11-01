"""Contacts are judged on a pad's real copper, not its bounding box (M15a)."""

from __future__ import annotations

from kicad_auto_mcp.core.geometry import pad_contains_point
from kicad_auto_mcp.pcb.pcb_postfill import FilledPolygonIndex


def _pad(shape: str, **extra) -> dict:
    return {"shape": shape, "pad_type": "smd", "position": {"x_mm": 0.0, "y_mm": 0.0},
            "rotation_deg": 0.0, "size": {"x_mm": 2.0, "y_mm": 2.0}, **extra}


def test_a_bounding_box_corner_is_not_round_or_chamfered_copper() -> None:
    corner = (0.95, 0.95)
    assert pad_contains_point(_pad("rect"), corner)
    assert not pad_contains_point(_pad("circle"), corner)
    assert not pad_contains_point(_pad("rect", chamfer_ratio=0.25,
                                       chamfer_corners=["top_right"]), corner)
    assert pad_contains_point(_pad("circle"), (0.0, 0.0))


def test_a_pour_reaching_only_the_box_corner_does_not_serve_a_round_pad() -> None:
    pour = FilledPolygonIndex([(0.9, 0.9), (3.0, 0.9), (3.0, 3.0), (0.9, 3.0)])
    assert pour.touches_pad(_pad("rect"))
    assert not pour.touches_pad(_pad("circle"))
