"""Invariants of the shared geometry kernel that gates, placement checks and reports rely on."""

from __future__ import annotations

from pathlib import Path

import pytest

from board_fixtures import HEADER, edge_cuts_rectangle
from kicad_auto_mcp.core.geometry import (DisjointSet, pad_world_bbox, point_in_polygon,
                                     segment_distance)
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_layer_roles import occupied_copper_layers

FOUR_LAYER = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


def _pad_board(tmp_path: Path, footprint_angle: float, pad_angle: float | None,
               layer: str = "F.Cu") -> dict:
    angle = "" if pad_angle is None else f" {pad_angle}"
    text = (f'{HEADER}\n  (net 0 "") (net 1 "SIG")\n'
            f'  (footprint "T:P" (layer "{layer}") (uuid "fp") (at 10 5 {footprint_angle})\n'
            f'    (property "Reference" "J1")\n'
            f'    (pad "1" smd rect (at 0 0{angle}) (size 2 0.5) (layers "{layer}") '
            f'(net 1 "SIG") (uuid "p1")))\n{edge_cuts_rectangle(20, 10)})')
    path = tmp_path / "pad.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return read_pcb_graph(path)["objects"]["pads"][0]


def _extent(pad: dict) -> tuple[float, float]:
    x0, y0, x1, y1 = pad_world_bbox(pad)
    return round(x1 - x0, 6), round(y1 - y0, 6)


@pytest.mark.parametrize(("footprint_angle", "pad_angle", "extent"), [
    (0, None, (2.0, 0.5)),
    # KiCad writes the pad angle with the footprint rotation already in it.
    (90, 90, (0.5, 2.0)),
    (270, 270, (0.5, 2.0)),
    (180, 180, (2.0, 0.5)),
    # A pad stored unrotated inside a rotated footprint stays unrotated in the world.
    (270, None, (2.0, 0.5)),
])
@pytest.mark.parametrize("layer", ["F.Cu", "B.Cu"])
def test_pad_world_extent_follows_the_stored_pad_angle_alone(
        tmp_path: Path, footprint_angle: float, pad_angle: float | None,
        extent: tuple[float, float], layer: str) -> None:
    assert _extent(_pad_board(tmp_path, footprint_angle, pad_angle, layer)) == extent


def test_blind_via_occupies_every_layer_between_its_ends() -> None:
    via = {"via_type": "blind_buried", "layers": ["F.Cu", "In2.Cu"]}
    assert occupied_copper_layers(via, FOUR_LAYER) == {"F.Cu", "In1.Cu", "In2.Cu"}
    assert occupied_copper_layers({"pad_type": "thru_hole", "layers": ["*.Cu"]}, FOUR_LAYER) == set(FOUR_LAYER)


def test_polygon_containment_requires_an_explicit_boundary_rule() -> None:
    square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
    assert point_in_polygon((1.0, 0.5), square, include_boundary=True)
    assert not point_in_polygon((1.0, 0.5), square, include_boundary=False)
    with pytest.raises(TypeError):
        point_in_polygon((0.5, 0.5), square)  # type: ignore[call-arg]


def test_touching_segments_have_zero_distance_and_groups_keep_first_member_order() -> None:
    assert segment_distance((0, 0), (2, 0), (1, 0), (1, 3)) == 0.0
    groups = DisjointSet(["a", "b", "c", "d"])
    groups.union("c", "a")
    assert groups.groups() == [["a", "c"], ["b"], ["d"]]
