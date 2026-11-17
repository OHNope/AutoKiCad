"""The routing benchmark corpus: case definitions and their materialisation on disk.

A case is one call of a public planning tool on one board::

    {"id": "syn/close/t090-inv-x+1-y3", "category": "synthetic_close",
     "tool": "plan_pcb_special_routes", "arguments": {...},   # everything but board_path
     "board": "board.kicad_pcb", "nets": ["D_P", "D_N"],
     "groups": [[pad ids], ...],          # requested connections, checked after apply
     "pairs": [{"nets": [P, N], "profile": {...}}],   # pairs the evaluator measures
     "whole_nets": true,                  # every pad of ``nets`` is requested
     "drc_rules": {...} | null}           # rules written for DRC when the board has no .kicad_pro

Categories: ``synthetic_*`` are generated here, deterministically; ``fixture`` freezes the
pair-routing test boards of ``kicad-auto-mcp/tests`` (``fixtures/``); ``real_*`` come from
``local_cases.json`` (``routing_benchmark_local_cases.v2``): each names a ``dataset_case`` in the
generation dataset store, restored with every input it consumed (board, project, rules, plan
artifacts) and refused when any is missing; its paths are relative to that restored layout.
``negotiated_*`` exercise
the ordinary negotiated router.  Real boards are copied, never modified in place.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

from kicad_auto_mcp.core.dataset_store import restore_case as restore_dataset_case

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
UUID_NS = uuid.UUID("6f1c3c2e-0b7d-4f43-9d55-2b1f7f0e8a11")
EVIDENCE = [{"source": "routing_benchmark"}]


# --- board text -------------------------------------------------------------------------------


def _uid(*parts: Any) -> str:
    return str(uuid.uuid5(UUID_NS, "/".join(str(p) for p in parts)))


def _f(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


class Board:
    """A two-layer synthetic board: nets, single-layer SMD pads grouped in footprints, outline."""

    def __init__(self, key: str):
        self.key = key
        self.nets: dict[str, int] = {}
        self.footprints: list[tuple[str, list[str]]] = []
        self.pad_ids: dict[str, str] = {}

    def net(self, name: str) -> int:
        return self.nets.setdefault(name, len(self.nets) + 1)

    def footprint(self, ref: str, pads: list[tuple[str, float, float, float, float, str]]) -> None:
        """``pads``: (name, x, y, size_x, size_y, net name) in board coordinates."""
        lines = []
        for name, x, y, sx, sy, net in pads:
            pid = _uid(self.key, ref, name)
            self.pad_ids[f"{ref}.{name}"] = f"pad:{pid}"
            lines.append(f'(pad "{name}" smd rect (at {_f(x)} {_f(y)}) (size {_f(sx)} {_f(sy)}) '
                         f'(layers "F.Cu") (net {self.net(net)} "{net}") (uuid "{pid}"))')
        self.footprints.append((ref, lines))

    def text(self, box: tuple[float, float, float, float]) -> str:
        x0, y0, x1, y1 = box
        nets = " ".join(f'(net {code} "{name}")' for name, code in self.nets.items())
        fps = "\n  ".join(
            f'(footprint "Bench:{ref}" (layer "F.Cu") (uuid "{_uid(self.key, "fp", ref)}")\n'
            f'    (property "Reference" "{ref}") (property "Value" "{ref}")\n    '
            + "\n    ".join(lines) + ")"
            for ref, lines in self.footprints)
        corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        edges = "\n  ".join(
            f'(gr_line (start {_f(a[0])} {_f(a[1])}) (end {_f(b[0])} {_f(b[1])}) '
            f'(stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "{_uid(self.key, "edge", i)}"))'
            for i, (a, b) in enumerate(zip(corners, corners[1:] + corners[:1])))
        return (f'(kicad_pcb (version 20240108) (generator pcbnew)\n'
                f'  (general (thickness 1.6))\n'
                f'  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                f'  (setup (pad_to_mask_clearance 0))\n'
                f'  (net 0 "") {nets}\n  {fps}\n  {edges})\n')


def _rot(x: float, y: float, deg: int) -> tuple[float, float]:
    a = math.radians(deg)
    return (round(x * math.cos(a) - y * math.sin(a), 6), round(x * math.sin(a) + y * math.cos(a), 6))


def _rotated_size(sx: float, sy: float, deg: int) -> tuple[float, float]:
    return (sy, sx) if deg % 180 else (sx, sy)


def _far_pair(board: Board, cx: float, cy: float, deg: int, inverted: bool, pitch: float,
              pad: tuple[float, float], blocker: bool) -> None:
    """The far pair: P/N on its local x axis, front (escape side) towards local -y.

    ``deg`` rotates the footprint (0 = facing the near row above it, 180 = facing away);
    ``inverted`` swaps P and N in the local frame.  A GND bar behind the pads (local +y) makes the
    facing direction matter, so 0 and 180 degrees are different cases.
    """
    sign = -1.0 if inverted else 1.0
    pads = []
    for name, lx in (("P", -sign * pitch / 2), ("N", sign * pitch / 2)):
        dx, dy = _rot(lx, 0.0, deg)
        pads.append((name, cx + dx, cy + dy, *_rotated_size(*pad, deg), "D_P" if name == "P" else "D_N"))
    if blocker:
        dx, dy = _rot(0.0, pad[1] / 2 + 0.45, deg)
        pads.append(("G", cx + dx, cy + dy, *_rotated_size(pitch + pad[0] + 0.8, 0.3, deg), "GND"))
    board.footprint("J2", pads)


def _near_fine(board: Board) -> None:
    """A J1-like 0.5 mm pitch row: SH, P, N, SH (the ``_escape_board`` near end)."""
    board.footprint("J1", [("1", -0.75, 0, 0.3, 1.15, "SH"), ("2", -0.25, 0, 0.3, 1.15, "D_P"),
                           ("3", 0.25, 0, 0.3, 1.15, "D_N"), ("4", 0.75, 0, 0.3, 1.15, "SH")])


def _near_plain(board: Board, pitch: float) -> None:
    board.footprint("J1", [("1", -pitch / 2, 0, 0.3, 0.3, "D_P"), ("2", pitch / 2, 0, 0.3, 0.3, "D_N")])


def _outline(points: list[tuple[float, float]], margin: float) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)


def _pair_case(case_id: str, category: str, board: Board, box, profile: dict[str, Any], *,
               layer: str, allow_vias: bool, width: float = 0.2, clearance: float = 0.2,
               grid: float = 0.1) -> dict[str, Any]:
    near_p, near_n = ("J1.2", "J1.3") if "J1.4" in board.pad_ids else ("J1.1", "J1.2")
    groups = [[board.pad_ids[near_p], board.pad_ids["J2.P"]], [board.pad_ids[near_n], board.pad_ids["J2.N"]]]
    if profile.get("schema_version") == "special_routing_profile.v2":
        profile = {**profile, "pair_nodes": [
            {"positive_pad_id": groups[0][0], "negative_pad_id": groups[1][0]},
            {"positive_pad_id": groups[0][1], "negative_pad_id": groups[1][1]}], "pair_legs": [[0, 1]]}
    return {
        "id": case_id, "category": category, "tool": "plan_pcb_special_routes",
        "board_text": board.text(box), "board": "board.kicad_pcb",
        "arguments": {"profile": profile, "net_pad_groups": groups, "track_width_mm": width,
                      "clearance_mm": clearance, "layer": layer, "allow_vias": allow_vias,
                      "via_size_mm": 0.6, "via_drill_mm": 0.3, "search": {"grid_mm": grid}},
        "nets": ["D_P", "D_N"], "groups": groups, "whole_nets": True,
        "pairs": [{"nets": ["D_P", "D_N"], "profile": profile}],
        "drc_rules": {"clearance_mm": clearance, "track_width_mm": width, "diff_pair_gap_mm": clearance},
    }


def _skew_window(window_mm: float) -> dict[str, Any]:
    """A fixture's skew limit, stated as a length window (``skew.timing`` basis ``limit``)."""
    return {"timing": {"basis": "limit", "window_mm": window_mm,
                       "internal_skew": {"ps": 0.0, "note": "benchmark fixture"}}}


def _fine_profile(**extra: Any) -> dict[str, Any]:
    return {"schema_version": "special_routing_profile.v1", "profile_id": "bench-fine",
            "kind": "differential_pair", "coupling": "continuous", "evidence_refs": EVIDENCE,
            "target_spacing_mm": 0.8, "spacing_tolerance_mm": 0.1, "skew": _skew_window(1.5), "minimum_track_width_mm": 0.2,
            "escape_radius_mm": 1.0, **extra}


def _plain_profile() -> dict[str, Any]:
    return {"schema_version": "special_routing_profile.v1", "profile_id": "bench-plain",
            "kind": "differential_pair", "coupling": "continuous", "evidence_refs": EVIDENCE,
            "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1, "skew": _skew_window(1.0), "minimum_track_width_mm": 0.2,
            "escape_radius_mm": 1.5}


def _fine_pair(case_id: str, category: str, cx: float, cy: float, deg: int, inverted: bool, *,
               profile: dict[str, Any] | None = None, layers: int = 1,
               obstacles: list[tuple[str, float, float, float, float, str]] | None = None,
               ) -> dict[str, Any]:
    board = Board(case_id)
    _near_fine(board)
    _far_pair(board, cx, cy, deg, inverted, 0.8, (0.3, 1.15), blocker=True)
    if obstacles:
        board.footprint("X1", obstacles)
    box = _outline([(-0.75, 0), (cx, cy)], 5.0)
    return _pair_case(case_id, category, board, box, profile or _fine_profile(),
                      layer="F.Cu" if layers == 1 else "auto", allow_vias=layers == 2)


def _tag(deg: int, inverted: bool) -> str:
    return f"t{deg:03d}-{'inv' if inverted else 'same'}"


ORIENTATIONS = (0, 90, 180, 270)


def synthetic_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    # (A) close-range sweep: far pair within ~5 mm of a 0.5 mm-pitch row with SH neighbours.
    # Same polarity order: 6 positions x 4 orientations.  Inverted order fails identically at
    # every position (it is reported at placement), so one position per orientation suffices.
    for dy in (2.0, 4.0):
        for dx in (-2, 0, 2):
            for deg in ORIENTATIONS:
                cases.append(_fine_pair(f"syn/close/{_tag(deg, False)}/x{dx:+d}-y{dy:g}",
                                        "synthetic_close", float(dx), dy, deg, False))
    for deg in ORIENTATIONS:
        cases.append(_fine_pair(f"syn/close/{_tag(deg, True)}/x+0-y3", "synthetic_close",
                                0.0, 3.0, deg, True))
    # (B) long range, one layer: 8/30 mm straight down and diagonally.
    for dist in (8.0, 30.0):
        for direction, (ux, uy) in (("down", (0.0, 1.0)), ("diag", (0.6, 0.8))):
            for deg in ORIENTATIONS:
                for inv in (False, True):
                    cases.append(_fine_pair(f"syn/long/{_tag(deg, inv)}/{direction}{dist:g}",
                                            "synthetic_long", round(ux * dist, 3), round(uy * dist, 3),
                                            deg, inv))
    # (C) two layers (vias allowed): long range facing/away, and close-range inverted cases.
    for dist in (8.0, 30.0):
        for deg in (0, 180):
            for inv in (False, True):
                cases.append(_fine_pair(f"syn/2layer/{_tag(deg, inv)}/down{dist:g}",
                                        "synthetic_2layer", 0.0, dist, deg, inv, layers=2))
    for dx in (0,):
        for deg in ORIENTATIONS:
            cases.append(_fine_pair(f"syn/2layer/{_tag(deg, True)}/x{dx:+d}-y3",
                                    "synthetic_2layer", float(dx), 3.0, deg, True, layers=2))
    # (D) escape regions (a v2 profile) instead of an escape radius.
    for dx in (0,):
        for deg in ORIENTATIONS:
            for inv in (False,):
                cx, cy = float(dx), 3.0
                profile = _fine_profile(schema_version="special_routing_profile.v2",
                                        escape_regions=[
                                            {"region_id": "near", "bbox_mm": [-1.6, -1.2, 1.6, 1.2]},
                                            {"region_id": "far", "bbox_mm": [cx - 1.6, cy - 1.6,
                                                                             cx + 1.6, cy + 1.6]}])
                profile.pop("escape_radius_mm")
                cases.append(_fine_pair(f"syn/regions/{_tag(deg, inv)}/x{dx:+d}-y3",
                                        "synthetic_regions", cx, cy, deg, inv, profile=profile))
    # (E) obstacles between a facing pair 10 mm apart, one and two layers.
    def row(xs: list[float], y: float, size: float = 0.6) -> list[tuple]:
        return [(f"w{i}", x, y, size, size, "GND") for i, x in enumerate(xs)]
    span = [round(-5.5 + 0.9 * i, 2) for i in range(13)]  # 0.6 mm pads at -5.5 .. 5.3
    obstacles = {
        "wall-gap-right": row([x for x in span if x < 0.6], 5.0),
        "pad-block-centre": [(f"b{i}{j}", -1.2 + 1.2 * i, 3.8 + 1.2 * j, 0.8, 0.8, "GND")
                             for i in range(3) for j in range(3)],
        "full-wall": row(span, 5.0),
        "opening-3.0": row([x for x in span if abs(x) > 1.2], 5.0),   # edge-to-edge -1.6 .. 1.4
        "opening-2.1": row([x for x in span if abs(x) > 0.85], 5.0),  # edge-to-edge -0.7 .. 1.4
    }
    for name, pads in obstacles.items():
        for layers in (1, 2):
            cases.append(_fine_pair(f"syn/obstacle/{name}/{layers}L", "synthetic_obstacle", 0.0, 10.0,
                                    0, False, layers=layers, obstacles=pads))
    # (F) a plain pair whose pads already sit at the target pitch (no fine-pitch neighbours).
    for dist in (5.0, 20.0):
        for deg in ORIENTATIONS:
            for inv in (False, True):
                case_id = f"syn/plain/{_tag(deg, inv)}/down{dist:g}"
                board = Board(case_id)
                _near_plain(board, 0.5)
                _far_pair(board, 0.0, dist, deg, inv, 0.5, (0.3, 0.3), blocker=True)
                cases.append(_pair_case(case_id, "synthetic_plain", board,
                                        _outline([(0, 0), (0, dist)], 5.0), _plain_profile(),
                                        layer="F.Cu", allow_vias=False))
    return cases


# --- negotiated (ordinary nets) -----------------------------------------------------------------


def _negotiated_case(case_id: str, board: Board, box, nets: dict[str, list[str]], *, layers: int,
                     ) -> dict[str, Any]:
    groups = [[board.pad_ids[p] for p in pads] for pads in nets.values()]
    return {
        "id": case_id, "category": "negotiated_synthetic", "tool": "plan_pcb_negotiated_routes",
        "board_text": board.text(box), "board": "board.kicad_pcb",
        "arguments": {"net_pad_groups": groups,
                      "rules": {"track_width_mm": 0.2, "clearance_mm": 0.2,
                                "via_size_mm": 0.6, "via_drill_mm": 0.3},
                      "layer": "F.Cu" if layers == 1 else "auto", "allow_vias": layers == 2},
        "nets": list(nets), "groups": groups, "whole_nets": True, "pairs": [],
        "drc_rules": {"clearance_mm": 0.2, "track_width_mm": 0.2, "diff_pair_gap_mm": 0.2},
    }


def negotiated_cases() -> list[dict[str, Any]]:
    cases = []

    def two_pad(board: Board, ref: str, net: str, a: tuple[float, float], b: tuple[float, float],
                size: tuple[float, float] = (0.6, 0.6)) -> list[str]:
        board.footprint(ref, [("1", *a, *size, net), ("2", *b, *size, net)])
        return [f"{ref}.1", f"{ref}.2"]

    for layers in (1, 2):
        b = Board(f"neg/cross2/{layers}L")
        nets = {"A": two_pad(b, "A", "A", (0, 5), (10, 5)), "B": two_pad(b, "B", "B", (5, 0), (5, 10))}
        cases.append(_negotiated_case(f"neg/cross2/{layers}L", b, (-3, -3, 13, 13), nets, layers=layers))
    b = Board("neg/bus3-straight")
    nets = {f"S{i}": two_pad(b, f"S{i}", f"S{i}", (0, 3 + i), (12, 3 + i)) for i in range(3)}
    cases.append(_negotiated_case("neg/bus3-straight", b, (-3, 0, 15, 9), nets, layers=1))
    b = Board("neg/bus3-reverse")
    nets = {f"S{i}": two_pad(b, f"S{i}", f"S{i}", (0, 3 + i), (12, 5 - i)) for i in range(3)}
    cases.append(_negotiated_case("neg/bus3-reverse", b, (-3, 0, 15, 9), nets, layers=2))
    for layers in (1, 2):
        b = Board(f"neg/wall-gap/{layers}L")
        b.footprint("W", [(f"w{i}", 6.0, y, 0.6, 0.6, "GND") for i, y in
                          enumerate([0.0, 0.9, 1.8, 2.7, 6.3, 7.2, 8.1, 9.0])])
        nets = {"A": two_pad(b, "A", "A", (0, 2), (12, 7)), "B": two_pad(b, "B", "B", (0, 7), (12, 2))}
        cases.append(_negotiated_case(f"neg/wall-gap/{layers}L", b, (-3, -2, 15, 11), nets, layers=layers))
    b = Board("neg/fine-fanout")
    b.footprint("U1", [(str(i), -0.5 + 0.5 * i, 0, 0.25, 0.8, f"F{i}") for i in range(3)])
    b.footprint("J1", [(str(i), -2.54 + 2.54 * i, 8, 1.0, 1.0, f"F{i}") for i in range(3)])
    nets = {f"F{i}": [f"U1.{i}", f"J1.{i}"] for i in range(3)}
    cases.append(_negotiated_case("neg/fine-fanout", b, (-5, -3, 5, 11), nets, layers=1))
    b = Board("neg/multipad")
    b.footprint("M", [("1", 0, 0, 0.6, 0.6, "M"), ("2", 8, 0, 0.6, 0.6, "M"), ("3", 4, 6, 0.6, 0.6, "M")])
    nets = {"M": ["M.1", "M.2", "M.3"], "B": two_pad(b, "B", "B", (4, -3), (4, 3))}
    cases.append(_negotiated_case("neg/multipad", b, (-3, -6, 11, 9), nets, layers=2))
    return cases


def _ordinary_case(case_id: str, category: str, board: Board, box, net: str, pads: list[str], *,
                  layers: int) -> dict[str, Any]:
    ids = [board.pad_ids[p] for p in pads]
    if category == "synthetic_two_pad":
        tool, request = "plan_pcb_signal_route", {"start_pad_id": ids[0], "end_pad_id": ids[1]}
    else:
        tool, request = "plan_pcb_multi_pad_route", {"pad_ids": ids}
    return {
        "id": case_id, "category": category, "tool": tool,
        "board_text": board.text(box), "board": "board.kicad_pcb",
        "arguments": {**request, "rules": {"track_width_mm": 0.2, "clearance_mm": 0.2,
                                           "via_size_mm": 0.6, "via_drill_mm": 0.3},
                      "layer": "F.Cu" if layers == 1 else "auto", "allow_vias": layers == 2},
        "nets": [net], "groups": [ids], "whole_nets": True, "pairs": [],
        "drc_rules": {"clearance_mm": 0.2, "track_width_mm": 0.2, "diff_pair_gap_mm": 0.2},
    }


def ordinary_cases() -> list[dict[str, Any]]:
    """Single-net plans: two-pad signals and multi-pad nets, with walls of foreign pads."""
    cases = []
    wall_gap = [(f"w{i}", 6.0, y, 0.6, 0.6, "GND") for i, y in enumerate([0.0, 0.9, 1.8, 6.3, 7.2, 8.1, 9.0])]
    full_wall = [(f"w{i}", 6.0, round(-1.8 + 0.9 * i, 2), 0.6, 0.6, "GND") for i in range(14)]
    for name, wall, layers in (("straight", None, 1), ("wall-gap", wall_gap, 1),
                               ("wall-gap", wall_gap, 2), ("full-wall", full_wall, 2)):
        case_id = f"syn/two-pad/{name}/{layers}L"
        b = Board(case_id)
        b.footprint("A", [("1", 0.0, 7.0, 0.6, 0.6, "S")])
        b.footprint("B", [("1", 12.0, 2.0, 0.6, 0.6, "S")])
        if wall:
            b.footprint("W", wall)
        cases.append(_ordinary_case(case_id, "synthetic_two_pad", b, (-3, -3, 15, 12), "S",
                                    ["A.1", "B.1"], layers=layers))
    for name, points, wall, layers in (
            ("star5", [(0, 0), (10, 0), (0, 10), (10, 10), (5, 5)], None, 2),
            ("rail6", [(0, 0), (3, 4), (6, 0), (9, 4), (12, 0), (15, 4)], None, 1),
            ("rail6-wall", [(0, 0), (3, 4), (6, 0), (9, 4), (12, 0), (15, 4)],
             [(f"w{i}", round(-1.5 + 1.2 * i, 2), 2.0, 0.8, 0.6, "GND") for i in range(15) if i != 7], 2)):
        case_id = f"syn/multi-pad/{name}/{layers}L"
        b = Board(case_id)
        b.footprint("M", [(str(i + 1), x, y, 0.6, 0.6, "M") for i, (x, y) in enumerate(points)])
        if wall:
            b.footprint("W", wall)
        xs, ys = [x for x, _ in points], [y for _, y in points]
        cases.append(_ordinary_case(case_id, "synthetic_multi_pad", b,
                                    (min(xs) - 3, min(ys) - 3, max(xs) + 3, max(ys) + 3), "M",
                                    [f"M.{i + 1}" for i in range(len(points))], layers=layers))
    return cases


# --- frozen test fixtures -------------------------------------------------------------------------


def _fixture_case(case_id: str, board: str, profile: dict[str, Any], groups: list[list[str]], *,
                  width: float = 0.2, clearance: float = 0.2, grid: float = 0.1,
                  layer: str = "F.Cu", allow_vias: bool = False,
                  nets: tuple[str, str] = ("D_P", "D_N")) -> dict[str, Any]:
    return {
        "id": case_id, "category": "fixture", "tool": "plan_pcb_special_routes",
        "fixture": board, "board": "board.kicad_pcb",
        "arguments": {"profile": profile, "net_pad_groups": groups, "track_width_mm": width,
                      "clearance_mm": clearance, "layer": layer, "allow_vias": allow_vias,
                      "via_size_mm": 0.6, "via_drill_mm": 0.3, "search": {"grid_mm": grid}},
        "nets": list(nets), "groups": groups, "whole_nets": len(groups[0]) == 2 or "bridge" in case_id,
        "pairs": [{"nets": list(nets), "profile": profile}],
        "drc_rules": {"clearance_mm": clearance, "track_width_mm": width, "diff_pair_gap_mm": clearance},
    }


def fixture_cases() -> list[dict[str, Any]]:
    """The real-routing pair fixtures of ``tests/test_pcb_diff_pair_routing.py`` (f3c466f)."""
    v1 = {"schema_version": "special_routing_profile.v1", "kind": "differential_pair",
          "coupling": "continuous", "evidence_refs": EVIDENCE}
    pair = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    nodes = [{"positive_pad_id": "pad:pos-a", "negative_pad_id": "pad:neg-a"},
             {"positive_pad_id": "pad:pos-b", "negative_pad_id": "pad:neg-b"}]
    usb = {**v1, "profile_id": "usb-pair", "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1,
           "skew": _skew_window(0.1), "escape_radius_mm": 1.5, "minimum_track_width_mm": 0.2}
    esc = [["pad:pad-P", "pad:pad-P2"], ["pad:pad-N", "pad:pad-N2"]]

    def escape(neck: float, radius: float, skew: float = 0.5) -> dict[str, Any]:
        return {**v1, "profile_id": "j1-pair", "target_spacing_mm": 0.8, "spacing_tolerance_mm": 0.1,
                "skew": _skew_window(skew), "minimum_track_width_mm": neck, "escape_radius_mm": radius}

    wall = {"schema_version": "special_routing_profile.v2", "profile_id": "wall-pair",
            "kind": "differential_pair", "coupling": "continuous", "evidence_refs": EVIDENCE,
            "target_spacing_mm": 2.0,
            "spacing_tolerance_mm": 0.1, "skew": _skew_window(0.5), "pair_nodes": nodes,
            "pair_legs": [[0, 1]]}

    # Once hand-routed through `layer` (v2 `topology`, removed in R7): the same pair on four layers.
    def inner(layer: str) -> dict[str, Any]:
        return {"schema_version": "special_routing_profile.v2", "profile_id": f"inner-pair-{layer}",
                "kind": "differential_pair", "coupling": "continuous", "evidence_refs": EVIDENCE,
                "target_spacing_mm": 1.0,
                "spacing_tolerance_mm": 0.1, "skew": _skew_window(5.0), "pair_nodes": nodes,
                "pair_legs": [[0, 1]]}

    # Once hand-routed with waypoints, via reservations and layer handoffs (v2 `topology`).
    topology = {**{k: v for k, v in usb.items() if k != "escape_radius_mm"},
                "schema_version": "special_routing_profile.v2", "profile_id": "usb-topology-v2",
                "skew": _skew_window(20.0), "pair_nodes": nodes, "pair_legs": [[0, 1]]}
    bridge_nodes = [{"positive_pad_id": f"pad:p{i}", "negative_pad_id": f"pad:n{i}"} for i in range(3)]
    return [
        _fixture_case("fx/rigid-corridor", "diff_pair_board", usb, pair),
        _fixture_case("fx/rigid-corridor-no-outline", "pair_no_outline", usb, pair),
        _fixture_case("fx/v2-explicit-leg", "diff_pair_board",
                      {**usb, "schema_version": "special_routing_profile.v2", "profile_id": "usb-pair-v2",
                       "pair_nodes": nodes, "pair_legs": [[0, 1]]}, pair),
        _fixture_case("fx/v2-bridge-trunk", "bridge_trunk",
                      {**v1, "schema_version": "special_routing_profile.v2",
                       "profile_id": "usb-bridge-trunk-v2", "target_spacing_mm": 0.45,
                       "spacing_tolerance_mm": 0.05, "skew": _skew_window(1.0), "escape_radius_mm": 1.5,
                       "minimum_track_width_mm": 0.2, "pair_nodes": bridge_nodes,
                       "pair_legs": [[0, 1], [1, 2]]},
                      [["pad:p0", "pad:p1", "pad:p2"], ["pad:n0", "pad:n1", "pad:n2"]]),
        _fixture_case("fx/topology-asymmetric-handoffs", "diff_pair_board", topology, pair,
                      layer="auto", allow_vias=True),
        _fixture_case("fx/wider-pitch-without-escape", "diff_pair_board",
                      {k: v for k, v in usb.items() if k not in {"escape_radius_mm",
                                                                 "minimum_track_width_mm"}}, pair),
        _fixture_case("fx/escape-without-neckdown", "escape_board",
                      {k: v for k, v in escape(0.2, 1.0).items()
                       if k not in {"escape_radius_mm", "minimum_track_width_mm"}}, esc),
        _fixture_case("fx/escape-jog-neck0.1", "escape_board", escape(0.1, 1.0), esc),
        _fixture_case("fx/escape-jog-neck0.2", "escape_board", escape(0.2, 1.0), esc),
        _fixture_case("fx/escape-radius0.6-no-room", "escape_board", escape(0.1, 0.6), esc),
        _fixture_case("fx/right-angle-p-top", "escape_right_angle_p_top", escape(0.2, 1.0, 1.5), esc),
        _fixture_case("fx/right-angle-n-top", "escape_right_angle_n_top", escape(0.2, 1.0, 1.5), esc),
        _fixture_case("fx/sharp-turn-beside-pads", "escape_sharp_turn", escape(0.2, 1.0), esc),
        _fixture_case("fx/inverted-no-room", "escape_inverted_no_room", escape(0.2, 1.0, 5.0), esc),
        _fixture_case("fx/hv-netclass-neighbour", "hv_neighbour", {**usb, "skew": _skew_window(0.5)}, pair),
        _fixture_case("fx/wall0.58-no-rule", "wall_058", wall, pair, grid=0.05),
        _fixture_case("fx/wall0.58-courtyard-rule", "wall_058_dru", wall, pair, grid=0.05),
        _fixture_case("fx/wall0.36-neck-no-region", "wall_036", {**wall, "minimum_track_width_mm": 0.1},
                      pair, clearance=0.1, grid=0.05),
        _fixture_case("fx/wall0.36-neck-in-region", "wall_036",
                      {**wall, "minimum_track_width_mm": 0.1,
                       "escape_regions": [{"region_id": "j1-wall", "bbox_mm": [9.4, 0.0, 10.6, 10.0]}]},
                      pair, clearance=0.1, grid=0.05),
        _fixture_case("fx/wall0.58-rigid-v1", "wall_058",
                      {**{k: v for k, v in wall.items() if k not in {"pair_nodes", "pair_legs"}},
                       "schema_version": "special_routing_profile.v1"}, pair),
        _fixture_case("fx/inner-handoff-In2", "four_layer_pair", inner("In2.Cu"), pair,
                      layer="auto", allow_vias=True),
        _fixture_case("fx/inner-handoff-In1-plane", "four_layer_pair", inner("In1.Cu"), pair,
                      layer="auto", allow_vias=True),
    ]


# --- real boards (optional, local) ------------------------------------------------------------------


_TOP_LEVEL_COPPER = re.compile(r"\(\s*(segment|arc|via)\b")


def _top_level_blocks(text: str):
    """Yield (start, end, head) for each top-level s-expression of a ``kicad_pcb`` file."""
    depth, start, in_string, escaped = 0, None, False, False
    for index, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
            if depth == 2:
                start = index
        elif ch == ")":
            if depth == 2 and start is not None:
                yield start, index + 1, text[start:start + 16]
                start = None
            depth -= 1


def _net_codes(text: str, nets: set[str]) -> set[str]:
    return {m.group(1) for m in re.finditer(r'\(net (\d+) "([^"]*)"\)', text) if m.group(2) in nets}


def _block_net(block: str, codes: set[str], nets: set[str]) -> bool:
    """Whether a copper block belongs to ``nets`` (``(net 5)`` by code or KiCad 10 ``(net "name")``)."""
    m = re.search(r'\(net (?:"([^"]*)"|(\d+))\)', block)
    return bool(m) and ((m.group(1) is not None and m.group(1) in nets) or m.group(2) in codes)


def _xy(block: str, key: str) -> tuple[float, float]:
    m = re.search(rf"\({key} (-?[\d.]+) (-?[\d.]+)", block)
    return float(m.group(1)), float(m.group(2))


def _via_cuts(text: str, nets: set[str], keep) -> tuple[set[tuple[int, int]], int]:
    """Spans of the vias of ``nets`` that ``keep(via_xy, radius, track_ends)`` rejects, plus the
    tracks of those nets that end on a removed via (its fan-out stub)."""
    codes = _net_codes(text, nets)
    vias, tracks = [], []
    for start, end, head in _top_level_blocks(text):
        block = text[start:end]
        if not _TOP_LEVEL_COPPER.match(head) or not _block_net(block, codes, nets):
            continue
        if head.lstrip("( \t\n").startswith("via"):
            size = float(re.search(r"\(size ([\d.]+)", block).group(1))
            vias.append(((start, end), _xy(block, "at"), size / 2))
        elif head.lstrip("( \t\n").startswith("segment"):
            tracks.append(((start, end), (_xy(block, "start"), _xy(block, "end"))))
    ends = [point for _, pair in tracks for point in pair]

    def near(point, centre, radius):
        return math.hypot(point[0] - centre[0], point[1] - centre[1]) <= radius + 1e-6

    gone = [(span, at, r) for span, at, r in vias if not keep(at, r, [e for e in ends if near(e, at, r)])]
    cuts = {span for span, _, _ in gone}
    cuts |= {span for span, pair in tracks if any(near(e, at, r) for _, at, r in gone for e in pair)}
    return cuts, len(cuts)


def strip_board(text: str, nets: set[str], vias_in: list[dict[str, Any]] = (),
                free_vias: set[str] = frozenset()) -> tuple[str, int]:
    """Remove top-level tracks/arcs/vias of ``nets`` and every zone's fill (zones stay, unfilled).

    ``vias_in`` (``{"nets", "bbox_mm"}``) also removes those nets' vias inside the box with the
    tracks that end on them (fan-out vias and stubs around a pair); ``free_vias`` removes the vias
    of those nets that no track of theirs ends on (stitching vias).
    """
    codes = _net_codes(text, nets)
    cuts, removed = set(), 0
    for region in vias_in:
        x0, y0, x1, y1 = region["bbox_mm"]
        spans, count = _via_cuts(text, set(region["nets"]),
                                 lambda at, r, ends: not (x0 <= at[0] <= x1 and y0 <= at[1] <= y1))
        cuts |= spans
        removed += count
    if free_vias:
        spans, count = _via_cuts(text, set(free_vias), lambda at, r, ends: bool(ends))
        cuts |= spans
        removed += count
    for start, end, head in _top_level_blocks(text):
        block = text[start:end]
        if _TOP_LEVEL_COPPER.match(head):
            if _block_net(block, codes, nets) and (start, end) not in cuts:
                cuts.add((start, end))
                removed += 1
        elif head.lstrip("( \t\n").startswith("zone"):
            for fill in _filled_polygons(block):
                cuts.add((start + fill[0], start + fill[1]))
    out, last = [], 0
    for start, end in sorted(cuts):
        out.append(text[last:start])
        last = end
    out.append(text[last:])
    return "".join(out), removed


def _filled_polygons(block: str) -> list[tuple[int, int]]:
    spans, depth, start = [], 0, None
    for index, ch in enumerate(block):
        if ch == "(":
            depth += 1
            if depth == 2 and block.startswith("(filled_polygon", index):
                start = index
        elif ch == ")":
            if depth == 2 and start is not None:
                spans.append((start, index + 1))
                start = None
            depth -= 1
    return spans


def _plan_artifact_profile(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    data = data.get("payload", data)
    return data["profile"]


def _plain(profile: dict[str, Any]) -> dict[str, Any]:
    """The same pair without hand topology: no waypoints, vias, regions or pair graph."""
    keep = {"profile_id", "kind", "coupling", "evidence_refs", "target_spacing_mm",
            "spacing_tolerance_mm", "skew", "minimum_track_width_mm", "escape_radius_mm", "trace_width_mm",
            "maximum_vias", "impedance_ohms"}
    out = {k: v for k, v in profile.items() if k in keep}
    out["schema_version"] = "special_routing_profile.v1"
    out["profile_id"] = f"{profile.get('profile_id', 'pair')}-plain"
    return out


#: Planning tools whose request is the case's pad groups.
GROUP_TOOLS = {"plan_pcb_special_routes", "plan_pcb_negotiated_routes"}


LOCAL_CASES_SCHEMA = "routing_benchmark_local_cases.v2"


def local_cases(manifest: Path, restore_root: Path) -> list[dict[str, Any]]:
    """Real-board cases from ``manifest``, each restored from the dataset store under
    ``restore_root``; a case whose dataset inputs are missing fails the corpus."""
    spec = json.loads(manifest.read_text(encoding="utf-8"))
    if spec.get("schema_version") != LOCAL_CASES_SCHEMA:
        raise ValueError(f"{manifest}: schema_version must be {LOCAL_CASES_SCHEMA}")
    cases = []
    for item in spec["cases"]:
        layout = restore_root / _safe(item["id"])
        if layout.exists():
            shutil.rmtree(layout)
        restore_dataset_case(item["dataset_case"], layout)
        case = {key: item[key] for key in ("id", "category", "tool", "nets", "groups", "whole_nets")}
        case.update(source_board=str(layout / item.get("board", "board.kicad_pcb")),
                    dataset_case=item["dataset_case"],
                    strip_nets=item.get("strip_nets", []),
                    strip_vias_in=item.get("strip_vias_in", []),
                    strip_free_vias=item.get("strip_free_vias", []),
                    refill_zones=bool(item.get("refill_zones")),
                    pilot_groups=item.get("pilot_groups"),
                    board="board.kicad_pcb", drc_rules=None)
        arguments = dict(item["arguments"])
        profile_spec = item.get("profile")
        if profile_spec:
            if "plan_artifact" in profile_spec:
                profile = _plan_artifact_profile(layout / profile_spec["plan_artifact"])
            elif "path" in profile_spec:
                profile = json.loads((layout / profile_spec["path"]).read_text(encoding="utf-8"))
            else:
                profile = profile_spec["inline"]
            if profile_spec.get("plain"):
                profile = _plain(profile)
            for key in profile_spec.get("drop", []):
                profile.pop(key, None)
            arguments["profile"] = profile
            case["pairs"] = [{"nets": item["nets"], "profile": profile}]
        else:
            case["pairs"] = []
        if case["tool"] in GROUP_TOOLS:
            arguments["net_pad_groups"] = item["groups"]
        case["arguments"] = arguments
        cases.append(case)
    return cases


# --- materialisation ------------------------------------------------------------------------------


def _safe(case_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.+-]+", "__", case_id)


def _refill(board: Path) -> None:
    """Fill the copy's zones with KiCad itself (a stitching plan needs a poured net)."""
    report = board.with_name("refill.drc.json")
    subprocess.run(["kicad-cli", "pcb", "drc", "--refill-zones", "--save-board", "--format", "json",
                    "-o", str(report), str(board)], capture_output=True, text=True, check=True,
                   timeout=600)
    report.unlink()
    if "(filled_polygon" not in board.read_text(encoding="utf-8"):
        raise RuntimeError(f"{board}: kicad-cli left the zones unfilled")


_UUID_RE = re.compile(r'\(uuid "([^"]*)"\)')
_VALID_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_ID_KINDS = ("pad", "footprint", "segment", "track", "via", "arc", "zone", "keepout")


def _real_uuids(board: Path, case: dict[str, Any]) -> dict[str, Any]:
    """Give every non-UUID ``(uuid ...)`` of ``board`` a deterministic real UUID and rewrite the
    case's object ids to match: KiCad's writer replaces an invalid UUID with a fresh one, so a
    fixture's ``pad-P`` would not survive the measuring workspace copy."""
    text = board.read_text(encoding="utf-8")
    renamed = {old: _uid(case["id"], old) for old in set(_UUID_RE.findall(text))
               if not _VALID_UUID.match(old)}
    if not renamed:
        return case
    board.write_text(_UUID_RE.sub(lambda m: f'(uuid "{renamed.get(m.group(1), m.group(1))}")', text),
                     encoding="utf-8")
    encoded = json.dumps(case)
    for old, new in renamed.items():
        for kind in _ID_KINDS:
            encoded = encoded.replace(f'"{kind}:{old}"', f'"{kind}:{new}"')
    return json.loads(encoded)


def write_corpus(out: Path, manifest: Path | None) -> dict[str, Any]:
    """Write every case to ``out/<case>/{case.json,board.kicad_pcb,...}`` and ``out/manifest.json``."""
    out.mkdir(parents=True, exist_ok=True)
    cases = synthetic_cases() + fixture_cases() + negotiated_cases() + ordinary_cases()
    if manifest is not None:
        cases += local_cases(manifest, out / ".restored")
    ids = [c["id"] for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case ids")
    for case in cases:
        directory = out / _safe(case["id"])
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)
        board = directory / case["board"]
        if "board_text" in case:
            board.write_text(case.pop("board_text"), encoding="utf-8")
        elif "fixture" in case:
            name = case.pop("fixture")
            for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
                src = FIXTURES / f"{name}{suffix}"
                if src.is_file():
                    shutil.copyfile(src, board.with_suffix(suffix))
        else:
            source = Path(case["source_board"])
            text, removed = strip_board(source.read_text(encoding="utf-8"), set(case["strip_nets"]),
                                        case["strip_vias_in"], set(case["strip_free_vias"]))
            case["stripped_copper_items"] = removed
            board.write_text(text, encoding="utf-8")
            for suffix in (".kicad_pro", ".kicad_dru"):
                sibling = source.with_suffix(suffix)
                if sibling.is_file():
                    shutil.copyfile(sibling, board.with_suffix(suffix))
            for name in ("fp-lib-table",):
                if (source.parent / name).is_file():
                    shutil.copyfile(source.parent / name, directory / name)
            if case["refill_zones"]:
                _refill(board)
        case = _real_uuids(board, case)
        (directory / "case.json").write_text(json.dumps(case, indent=1), encoding="utf-8")
    index = {"cases": [{"id": c["id"], "category": c["category"], "dir": _safe(c["id"])} for c in cases]}
    (out / "manifest.json").write_text(json.dumps(index, indent=1), encoding="utf-8")
    return index
