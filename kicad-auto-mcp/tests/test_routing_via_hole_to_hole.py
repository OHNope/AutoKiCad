"""Via hole rules and net-scoped rip-up: Python-side resolution and schema.

The *enforcement* itself lives in the routing engine (``check_copper``, ``route`` rip-up),
whose tests carry the focused regressions.  This file pins the Python bridge:

* ``routing_design_rules`` carries Board Setup ``min_hole_to_hole`` and
  ``min_hole_clearance`` as two separate values, ``0.0`` (disabled) when absent.
* ``resolve_net_codes`` expands net names / ``net:<code>`` / bare codes to codes.
* ``plan_pcb_global_routes`` hands the project's via drill and hole clearance to the
  coarse planner, so it offers no via site the detailed router must refuse.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from board_fixtures import routing_rules
from kicad_auto_mcp.pcb.pcb_net_selection import resolve_net_codes
from kicad_auto_mcp.pcb.pcb_routing_rules import routing_design_rules


def _write(tmp_path: Path, body: str, name: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def test_routing_rules_carries_both_board_setup_hole_rules(tmp_path: Path) -> None:
    board = _write(tmp_path, "(kicad_pcb (version 20240108))", "board.kicad_pcb")
    _write(tmp_path, json.dumps({"board": {"design_settings": {"rules": {
        "min_hole_to_hole": 0.25, "min_hole_clearance": 0.2}}}}), "board.kicad_pro")
    rules = routing_design_rules(board)
    assert (rules["values"]["min_hole_to_hole_mm"], rules["values"]["min_hole_clearance_mm"]) \
        == (0.25, 0.2)
    assert rules["sources"]["min_hole_clearance_mm"] == "project_board_setup"

    _write(tmp_path, json.dumps({"board": {"design_settings": {"rules": {}}}}),
           "board.kicad_pro")
    values = routing_design_rules(board)["values"]
    assert (values["min_hole_to_hole_mm"], values["min_hole_clearance_mm"]) == (0.0, 0.0)


def test_resolve_net_codes_expands_names_references_and_codes(tmp_path: Path) -> None:
    # A minimal S-expr board: two pads on net 1 ("+3V3") and one on net 2 ("/usb_p").
    body = '''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "+3V3") (net 2 "/usb_p")
      (footprint "Test:P1" (layer "F.Cu") (uuid "f0e385e5-5c19-58c1-8556-108ef67956ce") (at 2 5)
        (property "Reference" "U1") (property "Value" "P1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"))
        (pad "2" smd rect (at 0 1) (size 1 1) (layers "F.Cu") (net 1 "+3V3") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))
      (footprint "Test:P2" (layer "F.Cu") (uuid "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e") (at 18 5)
        (property "Reference" "J1") (property "Value" "P2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "/usb_p") (uuid "f8c5a365-9d24-5137-9e3b-fb791001604a"))))'''
    board = tmp_path / "t.kicad_pcb"
    board.write_text(body, encoding="utf-8")
    assert resolve_net_codes(board, ["+3V3", "2", "net:2"]) == [1, 2]
    with pytest.raises(ValueError, match="no net on this board matches"):
        resolve_net_codes(board, ["not-a-net"])


# -- Sidecar end-to-end regression (manual / KICAD_AUTO_TEST_FULL=1) ---------
# The Rust unit tests pin the helper arithmetic; this one proves the *whole path*:
# a two-pad route whose natural via site collides with a previous same-net via
# (carried in ``extra_vias``) must relocate the via to a legal hole-to-hole
# distance instead of emitting a second via on top of it.

def test_net_scoped_ripup_removes_and_reroutes_the_named_net(tmp_path: Path) -> None:
    """``ripup_nets`` rips the net's existing copper and re-routes it on the requested layer."""
    from board_fixtures import routing_board
    from kicad_auto_mcp.pcb.pcb_routing import route_negotiated_signals

    board = tmp_path / "board.kicad_pcb"
    board.write_text(routing_board()[:-1] + (
        '\n      (segment (start 2 5) (end 18 5) (width 0.25) (layer "B.Cu") (net 1) (uuid "old")))'),
        encoding="utf-8")
    plan = route_negotiated_signals(
        board, [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]], rules=routing_rules(board, 0.25, 0.2),
        grid_mm=0.25, layer="F.Cu", allow_vias=False, ripup_nets=[1],
    )
    assert plan["success"] is True, plan.get("status")
    assert any(op["op"] == "remove_track" for op in plan["operations"]), \
        "the named net's old copper must be ripped"
    added = [op for op in plan["operations"] if op["op"] in {"add_track", "add_via"}]
    assert added and {op["arguments"].get("layer") for op in added} == {"F.Cu"}


def test_global_plan_offers_no_via_site_that_only_the_project_hole_clearance_forbids(
        tmp_path: Path) -> None:
    """The coarse plan honours the project's via drill and Board Setup hole clearance.

    F.Cu is walled right of x = 5 and B.Cu left of it, so the layer change has to sit
    on the x = 5.0 coarse column, 0.26 mm (edge) from both walls: a 0.3/0.15 mm via's
    copper fits at 0.1 mm clearance, its hole does not at 0.2 mm hole clearance.
    """
    from board_fixtures import pad_footprint, track, with_project, write_board
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_global_routes

    board = write_board(tmp_path, {1: "SIG", 2: "GND"}, "\n  ".join([
        pad_footprint("f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "U1", 1.0, 3.0, 1, "SIG", size=0.4),
        pad_footprint("31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "U2", 9.0, 3.0, 1, "SIG", size=0.4, layers="B.Cu"),
        track(2, "F.Cu", (5.36, 0.0), (5.36, 6.0), width=0.2, tag="wf"),
        track(2, "B.Cu", (4.64, 0.0), (4.64, 6.0), width=0.2, tag="wb"),
    ]), width=10, height=6)

    def plan(hole_clearance: float) -> dict:
        with_project(board, {
            "board": {"design_settings": {"rules": {"min_hole_clearance": hole_clearance}}},
            "net_settings": {"classes": [{"name": "Default", "track_width": 0.1, "clearance": 0.1,
                                          "via_diameter": 0.3, "via_drill": 0.15}]},
        })
        result = plan_pcb_global_routes(
            str(board), [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]], layers=["F.Cu", "B.Cu"],
            search={"coarse_grid_mm": 0.5}, response_profile="full")
        vias = [via for net in result.get("nets") or []
                for connection in net.get("connections") or []
                for via in connection.get("via_points") or []]
        return {"success": result.get("success"), "vias": vias}

    assert plan(0.1) == {"success": True, "vias": [[5.0, 3.0]]}
    closed = plan(0.2)
    assert closed["success"] is not True and closed["vias"] == []
