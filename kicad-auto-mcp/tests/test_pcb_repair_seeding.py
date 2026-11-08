"""Placement repair driven by the coarse plan's blocking clusters.

Nets A and B cross a wall of two footprints' pads (U1 above, U2 below) through a gap one track
wide; keep-outs close the wall's ends.  The coarse plan reports the gap as a blocking cluster
naming U1 and U2, and the repair loop moves one of them to open it.
"""

from __future__ import annotations

from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from kicad_auto_mcp.pcb.pcb_placement_loop import plan_placement_repair_loop
from kicad_auto_mcp.pcb.pcb_routing_rules import RoutingRules

RULES = RoutingRules(track_width_mm=0.25, clearance_mm=0.2, via_size_mm=0.8, via_drill_mm=0.0)


def _id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, "kicad-auto-test-repair:" + name))


def _footprint(uuid: str, reference: str, at: tuple[float, float], pads: str) -> str:
    return (f'(footprint "Test:{reference}" (layer "F.Cu") (uuid "{_id(uuid)}") (at {at[0]} {at[1]})\n'
            f'  (property "Reference" "{reference}") (property "Value" "X")\n  {pads})')


def _pad(number: str, at: tuple[float, float], size: tuple[float, float], net: int,
         name: str, uuid: str) -> str:
    return (f'(pad "{number}" smd rect (at {at[0]} {at[1]}) (size {size[0]} {size[1]}) '
            f'(layers "F.Cu") (net {net} "{name}") (uuid "{_id(uuid)}"))')


def _keepout(uuid: str, y0: float, y1: float) -> str:
    return (f'(zone (net 0) (net_name "") (layer "F.Cu") (uuid "{_id(uuid)}") (hatch edge 0.508)\n'
            '  (keepout (tracks not_allowed) (vias not_allowed) (pads allowed)\n'
            '           (copperpour not_allowed) (footprints allowed))\n'
            f'  (polygon (pts (xy 9 {y0}) (xy 11 {y0}) (xy 11 {y1}) (xy 9 {y1}))))')


def _board(tmp_path: Path) -> Path:
    edges = "\n".join(
        f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type default)) '
        f'(layer "Edge.Cuts") (uuid "e{i}"))'
        for i, (a, b) in enumerate([((0, 0), (20, 0)), ((20, 0), (20, 20)),
                                    ((20, 20), (0, 20)), ((0, 20), (0, 0))]))
    parts = [
        _footprint("fp-j1", "J1", (3, 10), _pad("1", (0, -2), (0.6, 0.6), 1, "A", "a1") +
                   _pad("2", (0, 2), (0.6, 0.6), 2, "B", "b1")),
        _footprint("fp-j2", "J2", (17, 10), _pad("1", (0, -2), (0.6, 0.6), 1, "A", "a2") +
                   _pad("2", (0, 2), (0.6, 0.6), 2, "B", "b2")),
        _footprint("fp-u1", "U1", (10, 5.8), _pad("1", (0, 0), (0.5, 7.5), 3, "WALL", "w1")),
        _footprint("fp-u2", "U2", (10, 14.2), _pad("1", (0, 0), (0.5, 7.5), 3, "WALL", "w2")),
        _keepout("ko-top", -1, 2.5), _keepout("ko-bottom", 17.5, 21), edges,
    ]
    path = tmp_path / "gap.kicad_pcb"
    path.write_text('(kicad_pcb (version 20240108) (generator pcbnew)\n'
                    '(general (thickness 1.6))\n'
                    '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                    '(setup (pad_to_mask_clearance 0))\n'
                    '(net 0 "") (net 1 "A") (net 2 "B") (net 3 "WALL")\n' +
                    "\n".join(parts) + ")\n", encoding="utf-8")
    return path


def test_repair_loop_moves_a_footprint_that_forms_the_congested_gap(tmp_path: Path) -> None:
    result = plan_placement_repair_loop(
        _board(tmp_path), [[f"pad:{_id('a1')}", f"pad:{_id('a2')}"],
                           [f"pad:{_id('b1')}", f"pad:{_id('b2')}"]], RULES,
        max_rounds=1, max_candidates=8, allow_vias=False,
    )
    assert not result["initial"]["routable"], result["initial"]
    assert result["status"] == "improved", result["rounds"]
    assert result["moved_footprint_ids"] in ([f"footprint:{_id('fp-u1')}"],
                                              [f"footprint:{_id('fp-u2')}"])
    assert result["best"]["routable"], result["best"]
