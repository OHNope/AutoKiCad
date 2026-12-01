"""Gap A (sc035hgs rework): plane fan-out pad identity, copper-only "served", GND keepout
exemption, bounded compact receipt, and same-net same-layer zone splits.  Inline boards, no DRC."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from board_fixtures import PLANE_FANOUT_RULES, create_zones
from kicad_auto_mcp.pcb.pcb_layer_roles import default_four_layer_board_text
from kicad_auto_mcp.pcb.pcb_pad_aliases import PadAliasError
from kicad_auto_mcp.pcb.pcb_plane_fanout import plan_plane_fanout

NETS = '(net 0 "") (net 1 "GND") (net 2 "SIG1") (net 3 "SIG2") (net 5 "MIPI_P")'
PLANE = '''(zone (net 1) (net_name "GND") (layer "In1.Cu") (uuid "z-gnd") (hatch edge 0.5)
    (connect_pads (clearance 0.2)) (min_thickness 0.25)
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))
  (gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e"))'''


def _pad(number: str, x: float, y: float, net: int, name: str, uuid: str) -> str:
    return (f'(pad "{number}" smd rect (at {x} {y}) (size 0.6 0.6) (layers "F.Cu") '
            f'(net {net} "{name}") (uuid "{uuid}"))')


def _fp(ref: str, x: float, y: float, *pads: str) -> str:
    return (f'(footprint "Test:{ref}" (layer "F.Cu") (uuid "fp-{ref}") (at {x} {y}) '
            f'(property "Reference" "{ref}") (property "Value" "X") {" ".join(pads)})')


def _board(path: Path, *items: str) -> Path:
    text = default_four_layer_board_text().rstrip()
    path.write_text(text[:-1] + "\n".join([NETS, *items, PLANE]) + "\n)\n", encoding="utf-8")
    return path


def _rows(plan: dict) -> dict[str, dict]:
    return {row["pad"]: row for row in plan["pads"]}


def _j1(tmp_path: Path, *extra: str) -> Path:
    # Pin 9 and a GND mount tab both numbered "9", 6 mm apart (the sc035hgs J1 shape).
    return _board(tmp_path / "j1.kicad_pcb",
                  _fp("J1", 10, 10, _pad("9", -3, 0, 1, "GND", "u-a"),
                      _pad("9", 3, 0, 1, "GND", "u-b"), _pad("1", 0, 0, 2, "SIG1", "u-s")),
                  *extra)


def test_duplicate_number_pads_are_served_separately_under_unique_aliases(tmp_path: Path) -> None:
    rows = _rows(plan_plane_fanout(_j1(tmp_path), "GND", **PLANE_FANOUT_RULES))
    assert set(rows) == {"J1.obj1", "J1.obj2"}
    assert rows["J1.obj1"]["status"] == rows["J1.obj2"]["status"] == "planned"
    assert rows["J1.obj1"]["via_at"][0] < 10 < rows["J1.obj2"]["via_at"][0]
    with pytest.raises(PadAliasError, match="J1.obj1 @"):
        plan_plane_fanout(_j1(tmp_path), "GND", **PLANE_FANOUT_RULES, pad_aliases=["J1.9"])


def test_bridge_group_sibling_via_does_not_serve_a_pad_without_copper(tmp_path: Path) -> None:
    # Pin obj1 already has its own stub + through via; the tab obj2 has no copper at all.
    served = ('(segment (start 7 10) (end 7 11) (width 0.3) (layer "F.Cu") (net 1) (uuid "t1"))'
              '(via (at 7 11) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v1"))')
    board = _j1(tmp_path, served)
    rows = _rows(plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES))
    assert rows["J1.obj1"]["status"] == "already_served"
    plan = plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES, pad_aliases=["J1.obj2"])
    assert plan["status"] == "planned"
    assert [row["pad"] for row in plan["pads"]] == ["J1.obj2"]
    assert plan["pads"][0]["status"] == "planned"


def test_pad_in_fill_that_holds_a_through_via_is_served(tmp_path: Path) -> None:
    fill = '''(zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "z-top") (hatch edge 0.5)
    (connect_pads yes (clearance 0.2)) (min_thickness 0.25)
    (polygon (pts (xy 11 8) (xy 15 8) (xy 15 12) (xy 11 12)))
    (filled_polygon (layer "F.Cu") (pts (xy 12.5 9) (xy 15 9) (xy 15 11) (xy 12.5 11))))
  (via (at 14.5 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v-fill"))'''
    rows = _rows(plan_plane_fanout(_j1(tmp_path, fill), "GND", **PLANE_FANOUT_RULES))
    assert rows["J1.obj2"]["status"] == "already_served"   # solid fill covers the tab centre
    assert rows["J1.obj1"]["status"] == "planned"


def test_opposite_layer_trace_and_via_in_a_plane_void_do_not_serve_surface_pads(tmp_path: Path) -> None:
    # The back trace projects onto the first front pad. The second pad actually reaches
    # a via, but KiCad's saved inner fill stops short of that via.
    copper = '''(segment (start 7 10) (end 3 10) (width 0.2) (layer "B.Cu") (net 1) (uuid "back"))
        (via (at 3 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "good"))
        (via blind (at 7.62 10) (size 0.6) (drill 0.3) (layers "In1.Cu" "In2.Cu") (net 1) (uuid "buried"))
        (segment (start 13 10) (end 14 10) (width 0.2) (layer "F.Cu") (net 1) (uuid "front"))
        (via (at 14 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "void"))'''
    board = _j1(tmp_path, copper)
    board.write_text(board.read_text().replace('(polygon (pts (xy 0 0)',
        '(filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 11 1) (xy 11 19) (xy 1 19))) '
        '(polygon (pts (xy 0 0)'))
    rows = _rows(plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES))
    assert all(row["status"] != "already_served" for row in rows.values())
    assert all(row.get("via_at") not in ([14, 10], [7.62, 10]) for row in rows.values())


def test_a_via_on_an_isolated_reference_fragment_is_not_a_landing_site(tmp_path: Path) -> None:
    # Both inner-layer islands carry a via and a top pad. The small right-hand island
    # is too far from the connected body to repair at this reach.
    copper = '''(via (at 7 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "left"))
                (via (at 13 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "right"))'''
    board = _j1(tmp_path, copper)
    board.write_text(board.read_text().replace('(polygon (pts (xy 0 0)',
        '(filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 8 1) (xy 8 19) (xy 1 19))) '
        '(filled_polygon (layer "In1.Cu") (island) (pts (xy 12 9) (xy 14 9) (xy 14 11) (xy 12 11))) '
        '(polygon (pts (xy 0 0)'))
    plan = plan_plane_fanout(board, "GND", max_reach_mm=0.5, **PLANE_FANOUT_RULES)
    assert _rows(plan)["J1.obj1"]["status"] == "already_served"
    assert _rows(plan)["J1.obj2"]["status"] == "unserved"
    assert not plan["operations"]


def test_compact_receipt_carries_a_bounded_plane_fanout_summary(tmp_path: Path) -> None:
    from kicad_auto_mcp.tools.pcb_workspace_tools import (fanout_pcb_workspace_plane_vias,
                                                    plan_pcb_plane_fanout)

    active = _j1(tmp_path)
    workspace = create_workspace(active, tmp_path / "runs", "fanout")["workspace"]
    planned = plan_pcb_plane_fanout(str(Path(workspace) / "candidate.kicad_pcb"), "GND")
    result = fanout_pcb_workspace_plane_vias(workspace, planned["plan"]["plan_id"])
    for summary in (planned["plane_fanout"], result["detail"]["plane_fanout"]):
        assert summary["planned_count"] == 2
        assert summary["counts"] == {"planned": 2}
    assert result["applied"] is False


_EDGE = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND")
  (gr_rect (start 0 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e"))
)'''


def test_same_net_same_layer_zones_split_by_region_but_never_overlap(tmp_path: Path) -> None:
    active = tmp_path / "zones.kicad_pcb"
    active.write_text(_EDGE, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "zones")["workspace"])
    left = [[0, 0], [10, 0], [10, 10], [0, 10]]
    right = [[10, 0], [20, 0], [20, 10], [10, 10]]
    receipt = create_zones(workspace, [
        {"net_name": "GND", "layer": "B.Cu", "outline": left, "pad_connection": "solid"},
        {"net_name": "GND", "layer": "B.Cu", "outline": right, "pad_connection": "thermal"},
    ], fill=False, dry_run=True, run_drc=False)
    assert [z["pad_connection"] for z in receipt.detail["zones"]] == ["solid", "thermal"]
    with pytest.raises(ValueError, match="duplicate zone .*overlap"):
        create_zones(workspace, [
            {"net_name": "GND", "layer": "B.Cu", "outline": left},
            {"net_name": "GND", "layer": "B.Cu", "outline": [[5, 0], [15, 0], [15, 10], [5, 10]]},
        ], fill=False, dry_run=True, run_drc=False)
    # Against a zone already on the candidate: the adjacent region is fine, an overlap is not.
    create_zones(workspace, [{"net_name": "GND", "layer": "B.Cu", "outline": left}],
                           fill=False, dry_run=False, run_drc=False)
    create_zones(workspace, [{"net_name": "GND", "layer": "B.Cu", "outline": right}],
                           fill=False, dry_run=True, run_drc=False)
    with pytest.raises(ValueError, match="already has a zone .* overlaps"):
        create_zones(workspace, [{"net_name": "GND", "layer": "B.Cu", "outline": left}],
                               fill=False, dry_run=True, run_drc=False)


@pytest.mark.parametrize("imported_stack", [False, True])
def test_pad_on_a_pour_fragment_without_a_via_is_not_served(tmp_path: Path, imported_stack: bool) -> None:
    # sc035hgs C14.2: an F.Cu GND island held only by the pad is not the plane, even though
    # the same zone's other island reaches a through via.
    top = '''(zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "z-top") (hatch edge 0.5)
    (connect_pads yes (clearance 0.2)) (min_thickness 0.25)
    (polygon (pts (xy 1 1) (xy 19 1) (xy 19 19) (xy 1 19)))
    (filled_polygon (layer "F.Cu") (pts (xy 1 1) (xy 12 1) (xy 12 19) (xy 1 19)))
    (filled_polygon (layer "F.Cu") (pts (xy 14 8) (xy 18 8) (xy 18 12) (xy 14 12))))
  (via (at 6 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v-body"))'''
    board = _board(tmp_path / "split.kicad_pcb", top, _fp("R1", 16, 10, _pad("2", 0, 0, 1, "GND", "u-1")),
                   _fp("R2", 4, 10, _pad("2", 0, 0, 1, "GND", "u-2")))
    if imported_stack:
        board.write_text(board.read_text().replace('"In1.Cu" power', '"In1.Cu" signal')
                         .replace('"In2.Cu" power', '"In2.Cu" signal'))
    rows = _rows(plan_plane_fanout(board, "GND", **PLANE_FANOUT_RULES))
    assert rows["R2.2"]["status"] == "already_served"
    assert rows["R1.2"]["status"] == "planned"
