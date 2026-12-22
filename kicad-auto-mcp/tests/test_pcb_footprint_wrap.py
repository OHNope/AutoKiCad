"""Footprint-wrap detector: a net's track hugging a footprint around a corner.

The two R24 boards reproduce the SC035HGS camera-adapter case (y shifted by +20 mm): the
router left R24 (0402, pad 1 = XSHUTDN, pad 2 = 3V3) the wrong way round, so the XSHUTDN
branch to J3 ran up R24's left side and over its top while 3V3 climbed the right side.  The
user's fix rotated R24 by 180 degrees.  The detector must flag the first and not the second,
and a straight run along one side of a long part must not count (the corner rule).
"""

from __future__ import annotations

import json
from pathlib import Path

from kicad_auto_mcp.tools import pcb_routing_review_tools
from kicad_auto_mcp.pcb.pcb_footprint_wrap import detect_footprint_wraps
from kicad_auto_mcp.pcb.pcb_route_responses import evaluator_response

_NETS = '(net 0 "") (net 1 "XSHUTDN") (net 2 "3V3") (net 3 "SIG")'


def _pad(number: str, x: float, y: float, angle: float, net: int, name: str,
         size: float = 0.508) -> str:
    return (f'(pad "{number}" smd rect (at {x} {y} {angle}) (size {size} {size}) '
            f'(layers "F.Cu") (net {net} "{name}") (uuid "p-{name}-{number}-{x}-{y}"))')


def _footprint(ref: str, x: float, y: float, angle: float, pads: list[str]) -> str:
    return (f'(footprint "T:{ref}" (layer "F.Cu") (uuid "fp-{ref}") (at {x} {y} {angle})\n'
            f'  (property "Reference" "{ref}") (property "Value" "X")\n  '
            + "\n  ".join(pads) + ")")


def _tracks(net: int, width: float, points: list[tuple[float, float]], tag: str) -> str:
    return "\n".join(
        f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) (layer "F.Cu") '
        f'(net {net}) (uuid "t-{tag}-{index}"))'
        for index, (a, b) in enumerate(zip(points, points[1:])))


def _board(tmp_path: Path, name: str, body: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    (folder / "b.kicad_pro").write_text(json.dumps({"net_settings": {"classes": [
        {"name": "Default", "clearance": 0.127, "track_width": 0.127}]}}), encoding="utf-8")
    path = folder / "b.kicad_pcb"
    path.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        "  (general (thickness 1.6))\n"
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        "  (setup (pad_to_mask_clearance 0))\n"
        f"  {_NETS}\n  {body}\n"
        '  (gr_rect (start 20 0) (end 40 14) (stroke (width 0.05) (type default)) '
        '(fill none) (layer "Edge.Cuts") (uuid "edge")))',
        encoding="utf-8")
    return path


def _neighbours() -> str:
    return "\n".join([
        _footprint("U4", 27.5751, 4.2, 0, [_pad("2", 0, 0, 0, 1, "XSHUTDN"),
                                            _pad("3", 0, -0.95, 0, 0, "")]),
        _footprint("J3", 32.1, 6.25, 0, [_pad("3", 0, 0, 0, 1, "XSHUTDN"),
                                          _pad("4", 0, -2.5, 0, 0, "")]),
        _footprint("R28", 28.8, 9.6, 90, [_pad("2", 0.508, 0, 90, 2, "3V3"),
                                           _pad("1", -0.508, 0, 90, 0, "")]),
    ])


def _router_board(tmp_path: Path) -> Path:
    """R24 at 90 degrees: pad 1 (XSHUTDN) at the bottom, the XSHUTDN branch wraps it."""
    body = "\n".join([
        _footprint("R24", 28.8, 4.6, 90, [_pad("1", -0.508, 0, 90, 1, "XSHUTDN"),
                                           _pad("2", 0.508, 0, 90, 2, "3V3")]),
        _neighbours(),
        _tracks(1, 0.127, [(27.5751, 4.2), (27.892, 4.2), (28.8, 5.108)], "x-entry"),
        _tracks(1, 0.127, [(28.3, 4.608), (28.3, 3.65), (28.4, 3.55), (29.2, 3.55),
                           (31.9, 6.25), (32.1, 6.25)], "x-wrap"),
        _tracks(2, 0.3, [(28.8, 9.092), (30.0, 7.892), (30.0, 6.908), (29.4, 6.308),
                         (29.4, 4.608), (28.884, 4.092), (28.8, 4.092)], "p"),
    ])
    return _board(tmp_path, "router", body)


def _manual_board(tmp_path: Path) -> Path:
    """The user's fix: R24 turned to -90, both nets run straight to their pads."""
    body = "\n".join([
        _footprint("R24", 28.8, 4.6, -90, [_pad("1", -0.508, 0, -90, 1, "XSHUTDN"),
                                            _pad("2", 0.508, 0, -90, 2, "3V3")]),
        _neighbours(),
        _tracks(1, 0.127, [(27.5751, 4.2), (28.692, 4.2), (28.8, 4.092), (30.958, 6.25),
                           (32.1, 6.25)], "x"),
        _tracks(2, 0.3, [(28.8, 9.092), (30.0, 7.892), (30.0, 6.308), (28.8, 5.108)], "p"),
    ])
    return _board(tmp_path, "manual", body)


def test_router_wrap_is_flagged_with_rotation_evidence(tmp_path: Path) -> None:
    report = detect_footprint_wraps(_router_board(tmp_path))

    assert report["schema_version"] == "pcb_footprint_wrap.v1"
    assert report["participates_in_gate"] is False
    assert [(item["reference"], item["net_name"]) for item in report["wraps"]] == \
        [("R24", "XSHUTDN")]
    wrap = report["wraps"][0]
    assert wrap["coverage"] >= 1 / 3 and wrap["normal_span_deg"] >= 90
    assert wrap["connected_pads"] == ["R24.1"]
    assert "track:XSHUTDN:F.Cu:28.300,4.608->28.300,3.650" in wrap["hugging_tracks"]
    # The pad entry from U4 ends on R24.1, so it never counts as hugging.
    assert not any("27.892" in alias for alias in wrap["hugging_tracks"])
    rotation = wrap["rotation_evidence"]
    assert rotation["airwire_conflicts"] == {"current": 1, "rotated_180": 0}
    assert rotation["rotate_180_helps"] is True
    assert wrap["suggested_levers"][0] == "rotate_footprint"
    assert wrap["requires_agent_decision"] is True and report["requires_agent_decision"]


def test_rip_set_walks_both_nets_to_the_neighbour_pads(tmp_path: Path) -> None:
    wrap = detect_footprint_wraps(_router_board(tmp_path))["wraps"][0]

    # Every XSHUTDN and 3V3 segment between R24 and U4/J3/R28 goes, including the J3 in-pad
    # remnant; the walk stops on the neighbour pads.
    assert len(wrap["rip_tracks"]) == 13
    assert "track:XSHUTDN:F.Cu:31.900,6.250->32.100,6.250" in wrap["rip_tracks"]
    assert "track:3V3:F.Cu:28.800,9.092->30.000,7.892" in wrap["rip_tracks"]
    assert wrap["reconnect"] == [
        {"net_name": "XSHUTDN", "pads": ["R24.1", "J3.3", "U4.2"], "vias": []},
        {"net_name": "3V3", "pads": ["R24.2", "R28.2"], "vias": []}]


def test_manual_fix_has_no_wrap(tmp_path: Path) -> None:
    report = detect_footprint_wraps(_manual_board(tmp_path))
    assert report["wrap_count"] == 0 and report["requires_agent_decision"] is False


def test_straight_run_along_one_side_is_not_a_wrap(tmp_path: Path) -> None:
    body = "\n".join([
        _footprint("J9", 30.0, 7.0, 0, [_pad("1", -2.0, 0, 0, 3, "SIG", size=1.0),
                                         _pad("2", 2.0, 0, 0, 3, "SIG", size=1.0)]),
        _tracks(1, 0.127, [(26.0, 7.75), (34.0, 7.75)], "side"),
    ])
    board = _board(tmp_path, "side", body)

    assert detect_footprint_wraps(board)["wrap_count"] == 0
    relaxed = detect_footprint_wraps(board, min_normal_span_deg=0.0)["wraps"]
    assert [(item["reference"], item["normal_span_deg"] < 85) for item in relaxed] == \
        [("J9", True)]


def test_route_quality_tool_appends_wraps_by_default(tmp_path: Path, monkeypatch) -> None:
    board = _router_board(tmp_path)
    monkeypatch.setattr(pcb_routing_review_tools, "evaluate_route_quality",
                        lambda *args, **kwargs: {"success": True, "schema_version": "stub"})

    full = pcb_routing_review_tools.evaluate_pcb_route_quality(
        str(board), response_profile="full", artifact_backed=False)
    assert full["footprint_wraps"]["wrap_count"] == 1
    off = pcb_routing_review_tools.evaluate_pcb_route_quality(
        str(board), include_footprint_wraps=False, artifact_backed=False)
    assert "footprint_wraps" not in off

    compact = evaluator_response(board, full, "compact", False,
                                  kind="pcb-route-quality-evaluation")
    assert compact["footprint_wraps"]["wraps"][0]["reference"] == "R24"
    assert compact["footprint_wraps"]["requires_agent_decision"] is True
