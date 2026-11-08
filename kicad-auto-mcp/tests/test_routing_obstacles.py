"""What blocks a route: pads and keepouts do, component courtyards do not, and obstacle
explanations and pad-target errors name the geometry the router actually indexed."""

from __future__ import annotations

from pathlib import Path
import pytest

from kicad_auto_mcp.tools.pcb_routing_plan_tools import explain_pcb_obstacle, plan_pcb_signal_route


def _courtyard_router_board(
    *,
    foreign_pad: bool = False,
    full_height_pad: bool = False,
    board_keepout: bool = False,
    fp_keepout: bool = False,
) -> str:
    """Two net-1 pads (J1 x=2, J2 x=18) with a passive U1 body over the corridor.

    U1's courtyard spans world (8,3)-(12,7) on the corridor between the pads.
    ``foreign_pad`` gives U1 a small net-2 pad on the corridor, ``full_height_pad``
    gives it a net-2 pad that spans the whole board height (a guaranteed seal),
    ``board_keepout`` adds a forbid.tracks board keepout spanning the full height,
    and ``fp_keepout`` embeds a forbid.tracks keepout in U1 spanning the height.
    """
    u1_pads = ""
    if foreign_pad:
        u1_pads += ('\n        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
                    '(net 2 "BLOCK") (uuid "pad-u"))')
    elif full_height_pad:
        u1_pads += ('\n        (pad "1" smd rect (at 0 0) (size 3 12) (layers "F.Cu") '
                    '(net 2 "BLOCK") (uuid "pad-u"))')
    fp_zone = ""
    if fp_keepout:
        fp_zone = '''
        (zone
          (layers "F.Cu")
          (uuid "fp-keepout")
          (hatch edge 0.508)
          (keepout (tracks not_allowed) (vias not_allowed) (pads allowed)
                   (copperpour not_allowed) (footprints allowed))
          (polygon (pts (xy 9 -1) (xy 11 -1) (xy 11 11) (xy 9 11))))'''
    board_zone = ""
    if board_keepout:
        board_zone = '''      (zone (net 0) (net_name "") (layer "F.Cu") (uuid "ko-1")
        (hatch edge 0.508)
        (keepout (tracks not_allowed) (vias not_allowed) (pads allowed)
                 (copperpour not_allowed) (footprints allowed))
        (polygon (pts (xy 9 -1) (xy 11 -1) (xy 11 11) (xy 9 11))))'''
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "SIG") (net 2 "BLOCK")
      (footprint "Test:P" (layer "F.Cu") (uuid "f0e385e5-5c19-58c1-8556-108ef67956ce") (at 2 5)
        (property "Reference" "J1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))
      (footprint "Test:P" (layer "F.Cu") (uuid "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e") (at 18 5)
        (property "Reference" "J2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))
      (footprint "Test:Body" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 10 5)
        (property "Reference" "U1") (property "Value" "Body")
        (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd")){u1_pads}{fp_zone})
      {board_zone}
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def test_track_routes_over_a_component_courtyard(tmp_path: Path) -> None:
    """A component body (courtyard) is not a copper obstacle: a straight track
    routes over U1's body between its pads.  Before the courtyard change this
    corridor was sealed by U1's envelope and the route failed."""
    board = tmp_path / "courtyard.kicad_pcb"
    board.write_text(_courtyard_router_board(), encoding="utf-8")
    planned = plan_pcb_signal_route(str(board), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                    layer="F.Cu", allow_vias=False)
    assert planned["success"] is True, planned


def test_foreign_pad_is_still_indexed_as_an_obstacle(tmp_path: Path) -> None:
    """A pad on a component still blocks routing: the router must model it as an
    obstacle with its clearance, even though the surrounding courtyard is free."""
    board = tmp_path / "pad-obstacle.kicad_pcb"
    board.write_text(_courtyard_router_board(foreign_pad=True), encoding="utf-8")
    explained = explain_pcb_obstacle(str(board), "pad:pad-u", track_width_mm=0.25,
                                     clearance_mm=0.2, net=1, layers=["F.Cu"])
    assert explained["success"] is True and explained["modelled"] is True
    shapes = [s for s in explained["shapes"] if s["kind"] == "pad"]
    assert shapes, explained["shapes"]
    rect = shapes[0]["blocked_rect_mm"]
    # 1 mm pad + 2 x (0.2 clearance + 0.125 half track width).
    assert abs(rect["width_mm"] - 1.65) < 1e-9
    assert abs(rect["height_mm"] - 1.65) < 1e-9


def test_full_height_foreign_pad_still_blocks_a_route(tmp_path: Path) -> None:
    """A pad that spans the corridor still blocks: the track cannot short a
    foreign pad even when the pad's own component body would be routable."""
    board = tmp_path / "pad-wall.kicad_pcb"
    board.write_text(_courtyard_router_board(full_height_pad=True), encoding="utf-8")
    planned = plan_pcb_signal_route(str(board), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                    layer="F.Cu", allow_vias=False)
    assert planned["success"] is False, planned


@pytest.mark.parametrize("keepout", ["board_keepout", "fp_keepout"])
def test_board_keepout_still_blocks_a_route(tmp_path: Path, keepout: str) -> None:
    """A forbid.tracks keepout, board-level or footprint-embedded, still blocks
    independent of courtyards."""
    board = tmp_path / f"{keepout}.kicad_pcb"
    board.write_text(_courtyard_router_board(**{keepout: True}), encoding="utf-8")
    planned = plan_pcb_signal_route(str(board), "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                    layer="F.Cu", allow_vias=False)
    assert planned["success"] is False, planned


def test_explain_pcb_obstacle_on_a_footprint_reports_pads_and_keepouts(tmp_path: Path) -> None:
    """Querying a footprint reports its pads and its keepouts, never a courtyard polygon."""
    board = tmp_path / "footprint-obstacle.kicad_pcb"
    board.write_text(_courtyard_router_board(foreign_pad=True, fp_keepout=True),
                     encoding="utf-8")
    explained = explain_pcb_obstacle(str(board), "U1", track_width_mm=0.25,
                                     clearance_mm=0.2, layers=["F.Cu"])
    assert explained["success"] is True and explained["modelled"] is True
    assert explained["alias"] == "U1"
    kinds = {shape["kind"] for shape in explained["shapes"]}
    assert "pad" in kinds, kinds
    assert "keepout" in kinds, kinds
    assert {shape.get("owner_footprint_reference") for shape in explained["shapes"]} == {"U1"}
    assert "pad:" not in str(explained)
    assert "footprint" not in kinds, \
        "a courtyard polygon must no longer be reported for a footprint"


def test_unknown_pad_error_is_no_such_pad_not_a_geometry_seal() -> None:
    """Gap-3 regression: a pad id that reaches a routing binary and comes back unknown must
    surface as a caller-input error (`no_such_pad` / `ambiguous_pad`), never as a generic
    provider error that reads like the `failure_kind: geometry` of a genuine seal.  The Python
    pad resolver already raises a typed PadAliasError first; this is the safety net for any
    path that leaks a raw id through.
    """
    from kicad_auto_mcp.core.errors import provider_error
    from kicad_auto_mcp.runtime import server_core

    missing = provider_error("routing-engine", "unknown_pad",
                             "route: unknown pad pad:00000000-0000-0000-0000-000000000000")
    assert (missing.code, missing.category) == ("no_such_pad", "input")
    assert server_core.error_response(missing)["error_code"] == "no_such_pad"

    ambiguous = provider_error("routing-review", "ambiguous_pad", "pad target pad:x matched 2 objects")
    assert server_core.error_response(ambiguous)["error_code"] == "ambiguous_pad"

    # A refusal with no input code of its own stays the provider's.
    other = provider_error("routing-engine", "internal_assertion", "route: internal assertion failed")
    assert server_core.error_response(other)["error_code"] == "provider_rejected"
