"""Acid-angle (酸角) detector tests.

The user's junction rule: the angle between two tracks leaving the same pad
must be 45 degrees (or 135), never 90, and never an acute V.  The default
detector flags only an acute pair (``[5, 43]``, severity ``high``); the separate
right-angle house rule (``[75, 105]``, severity ``medium``) is opt-in, and each
violation is classified by repair lever:
``routing`` (a 45-degree re-escape fits) vs ``displacement`` (only a 90-degree
exit fits).  Each violating pair names its two tracks (``track_a`` / ``track_b``
compact aliases) so a caller can rip exactly one.  Mid-run 45/135-degree
branches are never examined -- detection is strictly per-pad.

Synthetic boards run in the default gated subset.  The manual-reference board
test is marked ``real_board`` (skipped unless ``KICAD_AUTO_TEST_FULL=1``); run
the detector directly on ``preview/manual-reference.kicad_pcb`` to see it.

Expected on the manual reference (verified by direct run):
- C3.1 ``/USB_5V``: exit directions ``[0, 90]``, stitch directions ``[45, 135]``,
  junction 90 degrees, lever ``displacement`` (the off-lattice pad stitches make
  an equal-depth octilinear diagonal impossible).
- U2.3 ``/USB_5V``: flagged via its ``[45, 135]`` pair, lever ``displacement``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_acid_angle import _junction_angle, detect_acid_angles

# Local-only board from the routing-test-template-v2 template; tests that need it skip when absent.
_MANUAL_REFERENCE_BOARD = Path(os.environ.get(
    "KICAD_AUTO_MANUAL_REFERENCE_BOARD",
    Path.home() / "Documents/routing-test-template-v2/preview/manual-reference.kicad_pcb",
))

_EDGE_CUTS = (
    "(gr_line (start 0 0) (end 40 0) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e1"))\n'
    "(gr_line (start 40 0) (end 40 40) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e2"))\n'
    "(gr_line (start 40 40) (end 0 40) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e3"))\n'
    "(gr_line (start 0 40) (end 0 0) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e4"))'
)

_FULL_JUNCTION_WINDOWS = ((5.0, 43.0), (75.0, 105.0))


def _board(tmp_path: Path, name: str, nets: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        "  (general (thickness 1.6))\n"
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        "  (setup (pad_to_mask_clearance 0))\n"
        f"  {nets}\n"
        f"  {body}\n"
        f"  {_EDGE_CUTS}"
        ")",
        encoding="utf-8",
    )
    return path


def _open_space_90_board(tmp_path: Path) -> Path:
    """Pad R1.1 with tracks at 0 and 90 degrees in open space -> routing lever."""
    body = (
        '(footprint "Test:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 10 10)\n'
        '  (property "Reference" "R1") (property "Value" "R")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "p1"))\n'
        '  (pad "2" smd rect (at 10 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "SIG2") (uuid "p2")))\n'
        "(segment (start 10 10) (end 16 10) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t1\"))\n"
        "(segment (start 10 10) (end 10 16) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t2\"))"
    )
    return _board(tmp_path, "open90.kicad_pcb", '(net 0 "") (net 1 "SIG") (net 2 "SIG2")', body)


def _fine_pitch_90_board(tmp_path: Path) -> Path:
    """Fine-pitch pad whose 45-degree bisector is sealed by a neighbour -> displacement."""
    body = (
        '(footprint "Test:U" (layer "F.Cu") (uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 15 15)\n'
        '  (property "Reference" "U1") (property "Value" "U")\n'
        '  (pad "1" smd rect (at 0 0) (size 0.3 1.15) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "pu1"))\n'
        '  (pad "2" smd rect (at 0.5 0) (size 0.3 1.15) (layers "F.Cu") '
        '(net 2 "SIG2") (uuid "pu2"))\n'
        '  (pad "3" smd rect (at 1.0 0) (size 0.3 1.15) (layers "F.Cu") '
        '(net 3 "SIG3") (uuid "pu3")))\n'
        "(segment (start 15 15) (end 17 15) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t1\"))\n"
        "(segment (start 15 15) (end 15 13) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t2\"))"
    )
    return _board(tmp_path, "finepitch.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "SIG2") (net 3 "SIG3")', body)


def _diagonal_pair_board(tmp_path: Path) -> Path:
    """Tracks at 45 and 135 degrees form a 90-degree junction (C3-style)."""
    body = (
        '(footprint "Test:C" (layer "F.Cu") (uuid "74a093ab-9824-58ea-ad0d-7511ead7b406") (at 20 20)\n'
        '  (property "Reference" "C1") (property "Value" "C")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "pc1"))\n'
        '  (pad "2" smd rect (at 10 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "SIG2") (uuid "pc2")))\n'
        "(segment (start 20 20) (end 22 22) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t1\"))\n"
        "(segment (start 20 20) (end 18 22) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t2\"))"
    )
    return _board(tmp_path, "diag.kicad_pcb", '(net 0 "") (net 1 "SIG") (net 2 "SIG2")', body)


def _clean_pad_board(tmp_path: Path) -> Path:
    """Pad with tracks at 0 and 45 degrees and a straight-through 0/180 -> no violation."""
    body = (
        '(footprint "Test:J" (layer "F.Cu") (uuid "b7ad895a-fdc3-5335-9476-fe07373a1a8b") (at 5 5)\n'
        '  (property "Reference" "J1") (property "Value" "J")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "pj1"))\n'
        '  (pad "2" smd rect (at 10 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "SIG2") (uuid "pj2")))\n'
        "(segment (start 5 5) (end 9 9) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t1\"))\n"
        "(segment (start 5 5) (end 1 5) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t2\"))\n"
        "(segment (start 1 5) (end 1 2) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t3\"))"
    )
    return _board(tmp_path, "clean.kicad_pcb", '(net 0 "") (net 1 "SIG") (net 2 "SIG2")', body)


def _acute_fork_board(tmp_path: Path) -> Path:
    """Pad with tracks at 0 and ~20 degrees -> acute acid angle (severity high)."""
    import math
    ax = 10 + 6 * math.cos(math.radians(20.0))
    ay = 10 + 6 * math.sin(math.radians(20.0))
    body = (
        '(footprint "Test:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 10 10)\n'
        '  (property "Reference" "R1") (property "Value" "R")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "p1"))\n'
        '  (pad "2" smd rect (at 10 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "SIG2") (uuid "p2")))\n'
        "(segment (start 10 10) (end 16 10) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t1\"))\n"
        f"(segment (start 10 10) (end {ax:.3f} {ay:.3f}) (width 0.4) "
        f"(layer \"F.Cu\") (net 1) (uuid \"t2\"))"
    )
    return _board(tmp_path, "acute.kicad_pcb", '(net 0 "") (net 1 "SIG") (net 2 "SIG2")', body)


def _mid_run_45_branch_board(tmp_path: Path) -> Path:
    """A mid-run 45-degree branch off a track (not at a pad) -> not an acid angle."""
    body = (
        '(footprint "Test:J" (layer "F.Cu") (uuid "b7ad895a-fdc3-5335-9476-fe07373a1a8b") (at 5 5)\n'
        '  (property "Reference" "J1") (property "Value" "J")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "pj1"))\n'
        '  (pad "2" smd rect (at 15 5) (size 1 1) (layers "F.Cu") '
        '(net 2 "SIG2") (uuid "pj2")))\n'
        # pad 1 -> (12,5) horizontal trunk
        "(segment (start 5 5) (end 12 5) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t1\"))\n"
        # 45-degree branch off the trunk's midpoint (8,5), NOT at a pad
        "(segment (start 8 5) (end 13 10) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t2\"))"
    )
    return _board(tmp_path, "midrun.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "SIG2")', body)


def _render_available() -> bool:
    """True when the screenshot prerequisites (kicad-cli and inkscape) exist."""
    try:
        from kicad_auto_mcp.core.cli import executable
        executable()
    except Exception:
        return False
    if shutil.which("inkscape") is None:
        return False
    return True


RENDER_AVAILABLE = _render_available()


def test_junction_angle_helper() -> None:
    assert _junction_angle(45.0, 135.0) == 90.0
    assert _junction_angle(0.0, 90.0) == 90.0
    assert _junction_angle(0.0, 45.0) == 45.0
    assert _junction_angle(0.0, 180.0) == 180.0
    assert _junction_angle(45.0, 270.0) == 135.0
    assert _junction_angle(350.0, 10.0) == 20.0


def test_open_space_90_junction_is_routing(tmp_path: Path) -> None:
    report = detect_acid_angles(_open_space_90_board(tmp_path),
                                track_width_mm=0.4, clearance_mm=0.2,
                                angle_window_deg=_FULL_JUNCTION_WINDOWS)
    assert report["success"] is True
    assert report["total_violations"] == 1
    row = report["violations"][0]
    assert row["alias"] == "R1.1"
    assert row["junction_angle_deg"] == 90.0
    assert row["lever"] == "routing"
    assert row["severity"] == "medium"  # right-angle house rule, not an acute V
    pair = row["violating_pairs"][0]
    assert pair["acute"] is False
    assert pair["severity"] == "medium"
    assert pair["track_a"]["alias"].startswith("track:SIG:F.Cu:")
    assert pair["track_b"]["alias"].startswith("track:SIG:F.Cu:")
    assert pair["track_a"]["net_name"] == "SIG"
    assert pair["track_a"]["width_mm"] == 0.4
    assert pair["track_a"]["start_mm"] == [10.0, 10.0]
    # The report never leaks raw object ids.
    assert json.dumps(report).find("pad:") == -1
    assert json.dumps(report).find("segment:") == -1
    assert json.dumps(report).find("kicad_uuid") == -1

    # Aggregates per net and per footprint.
    assert report["violating_pad_count"] == 1
    assert report["violating_net_count"] == 1
    assert report["violating_footprint_count"] == 1
    assert report["per_net"][0]["net_name"] == "SIG"
    assert report["per_footprint"][0]["count"] == 1
    assert report["lever_counts"] == {"routing": 1, "displacement": 0}


def test_fine_pitch_90_junction_is_displacement(tmp_path: Path) -> None:
    report = detect_acid_angles(_fine_pitch_90_board(tmp_path),
                                track_width_mm=0.4, clearance_mm=0.2,
                                angle_window_deg=_FULL_JUNCTION_WINDOWS)
    assert report["total_violations"] == 1
    row = report["violations"][0]
    assert row["alias"] == "U1.1"
    assert row["junction_angle_deg"] == 90.0
    assert row["lever"] == "displacement"
    # The fine-pitch neighbour (U1.2 at 0.5 mm pitch) seals the 45-degree bisector.
    assert all(probe["clear"] is False for probe in row["lever_evidence"])


def test_diagonal_45_135_pair_is_a_90_degree_junction(tmp_path: Path) -> None:
    report = detect_acid_angles(_diagonal_pair_board(tmp_path),
                                track_width_mm=0.4, clearance_mm=0.2,
                                angle_window_deg=_FULL_JUNCTION_WINDOWS)
    assert report["total_violations"] == 1
    row = report["violations"][0]
    assert row["alias"] == "C1.1"
    assert row["junction_angle_deg"] == 90.0
    # The 45/135 diagonal pair is reported as a violating pair.
    pairs = {(pair["track_a_deg"], pair["track_b_deg"]) for pair in row["violating_pairs"]}
    assert (45.0, 135.0) in pairs


def test_45_and_straight_through_junctions_are_not_violations(tmp_path: Path) -> None:
    report = detect_acid_angles(_clean_pad_board(tmp_path),
                                track_width_mm=0.4, clearance_mm=0.2)
    # J1.1's tracks leave at 45 and 0 (junction 45) plus a straight-through 0/180
    # run; none of the pairs is in the violation windows (45/135/180 are legal).
    assert report["total_violations"] == 0


def test_acute_fork_is_high_severity_acid_angle(tmp_path: Path) -> None:
    report = detect_acid_angles(_acute_fork_board(tmp_path),
                                track_width_mm=0.4, clearance_mm=0.2)
    assert report["total_violations"] == 1
    row = report["violations"][0]
    assert row["alias"] == "R1.1"
    assert row["lever"] == "routing"  # open-space 45-degree bisector is clear
    assert row["severity"] == "high"  # an acute V is the fabrication acid angle
    pair = row["violating_pairs"][0]
    assert pair["acute"] is True
    assert pair["severity"] == "high"
    assert abs(pair["junction_angle_deg"] - 20.0) < 1.0
    assert pair["track_a"]["alias"].startswith("track:SIG:F.Cu:")
    assert pair["track_b"]["alias"].startswith("track:SIG:F.Cu:")
    assert json.dumps(report).find("pad:") == -1
    assert json.dumps(report).find("segment:") == -1
    assert json.dumps(report).find("kicad_uuid") == -1

    # The default window reports only true acute angles: a 90-degree junction is not one.
    right_angle = detect_acid_angles(_open_space_90_board(tmp_path),
                                     track_width_mm=0.4, clearance_mm=0.2)
    assert right_angle["total_violations"] == 0


def test_mid_run_45_branch_is_not_an_acid_angle(tmp_path: Path) -> None:
    report = detect_acid_angles(_mid_run_45_branch_board(tmp_path),
                                track_width_mm=0.4, clearance_mm=0.2)
    # J1.1 has only ONE incident track (the trunk); the 45-degree branch happens
    # mid-run off the trunk, which the per-pad detector never examines.
    assert report["total_violations"] == 0


@pytest.mark.real_board
def test_manual_reference_reports_the_known_acid_angles(tmp_path: Path) -> None:
    """The manual reference reports the earlier analysis's acid angles.

    C3.1 ``/USB_5V`` has escape directions ``[0, 90]`` and stitch directions
    ``[45, 135]`` (junction 90), and the C3.1 / U2.3 exits classify as
    ``displacement``.  The manual is NOT zero-violation.
    """
    board = _MANUAL_REFERENCE_BOARD
    if not board.is_file():
        pytest.skip("manual-reference board not present")
    report = detect_acid_angles(board, angle_window_deg=_FULL_JUNCTION_WINDOWS)
    by_alias = {row["alias"]: row for row in report["violations"]}
    assert "C3.1" in by_alias
    c3 = by_alias["C3.1"]
    assert round(c3["junction_angle_deg"]) == 90.0
    assert c3["exit_directions_deg"] == [0.0, 90.0]
    assert 45.0 in c3["stitch_directions_deg"]
    assert 135.0 in c3["stitch_directions_deg"]
    assert c3["lever"] == "displacement"
    # U2.3 is a displacement lever too.
    assert "U2.3" in by_alias
    assert by_alias["U2.3"]["lever"] == "displacement"
    # The manual is not zero-violation: at least the C3 and U2 pads flag.
    assert report["total_violations"] >= 2


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_violations_carry_local_geometry_screenshots(tmp_path: Path) -> None:
    """One screenshot per violating pad, labelled without track text.

    The local-geometry screenshot shows the junction with component / pad / net
    labels but no ``track:`` alias text: the copper is drawn by the SVG export
    and tracks are the router's concern, not labels the AI needs to read.
    """
    from kicad_auto_mcp.tools.pcb_routing_review_tools import evaluate_pcb_acid_angles
    result = evaluate_pcb_acid_angles(
        str(_open_space_90_board(tmp_path)),
        track_width_mm=0.4, clearance_mm=0.2, response_profile="full",
        angle_window_deg=[[5.0, 43.0], [75.0, 105.0]],
    )
    assert result["success"] is True
    assert result["total_violations"] == 1
    assert result["screenshot_status"] == {"rendered": 1, "failed": 0, "errors": []}
    shot = result["violations"][0]["local_geometry_screenshot"]
    assert shot["layers"] == ["F.Cu"]
    svg_path, png_path = Path(shot["output"]["svg"]), Path(shot["output"]["png"])
    assert svg_path.is_file() and png_path.is_file()
    text = svg_path.read_text(encoding="utf-8")
    # Component + pad labels are injected as SVG <text> elements...
    assert "</text>" in text and "R1" in text and "R1.1" in text and "SIG" in text
    # ...but no track alias text: the copper is visible without a label.
    assert "track:" not in text

    # A two-violation board renders two screenshots, one per pad.
    # R1.1 at (10,10) and R2.1 at (30,10), each with a 0/90 junction.
    body = (
        '(footprint "Test:R" (layer "F.Cu") (uuid "fp-r1") (at 10 10)\n'
        '  (property "Reference" "R1") (property "Value" "R")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "p11"))\n'
        '  (pad "2" smd rect (at 10 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "SIG2") (uuid "p12")))\n'
        '(footprint "Test:R" (layer "F.Cu") (uuid "fp-r2") (at 30 10)\n'
        '  (property "Reference" "R2") (property "Value" "R")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "p21"))\n'
        '  (pad "2" smd rect (at 10 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "SIG2") (uuid "p22")))\n'
        "(segment (start 10 10) (end 16 10) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t1\"))\n"
        "(segment (start 10 10) (end 10 16) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t2\"))\n"
        "(segment (start 30 10) (end 36 10) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t3\"))\n"
        "(segment (start 30 10) (end 30 16) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t4\"))"
    )
    board = _board(tmp_path, "two.kicad_pcb",
                   '(net 0 "") (net 1 "SIG") (net 2 "SIG2")', body)
    two = evaluate_pcb_acid_angles(
        str(board), track_width_mm=0.4, clearance_mm=0.2, response_profile="full",
        angle_window_deg=[[5.0, 43.0], [75.0, 105.0]],
    )
    assert two["total_violations"] == 2
    assert two["screenshot_status"]["rendered"] == 2
    assert two["screenshot_status"]["failed"] == 0
    aliases = {v["alias"]: v["local_geometry_screenshot"] for v in two["violations"]}
    assert set(aliases) == {"R1.1", "R2.1"}
    assert aliases["R1.1"]["output"]["svg"] != aliases["R2.1"]["output"]["svg"]


def test_standalone_script_runs() -> None:
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "acid_angle_report.py"
    assert script.is_file()
    board = _MANUAL_REFERENCE_BOARD
    if not board.is_file():
        pytest.skip("manual-reference board not present")
    result = subprocess.run(
        [sys.executable, str(script), str(board), "--include-right-angle-house-rule"],
        capture_output=True, text=True, cwd=str(root),
    )
    assert result.returncode == 0, result.stderr
    assert "C3.1" in result.stdout
    assert "displacement" in result.stdout


def test_evaluation_dimensions_resolve_like_the_routing_tools(tmp_path: Path) -> None:
    """The acid-angle tool and report script size their corridor probe from the project netclass
    unless told otherwise; this once always fell back to constants."""
    from board_fixtures import project_document, routing_board, with_project
    from kicad_auto_mcp.pcb.pcb_acid_angle import resolve_dimensions

    board = tmp_path / "board.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    with_project(board, project_document([{"name": "Default", "track_width": 0.3, "clearance": 0.15}]))

    assert resolve_dimensions(board, None, None) == (0.3, 0.15)
    assert resolve_dimensions(board, 0.4, None) == (0.4, 0.15)
