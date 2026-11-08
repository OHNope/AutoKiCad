"""Regression coverage for ``report_pcb_congestion_region``.

The negotiated-routing failure path returns a lean digest (blocker identities, no
geometry), and full geometry is only per-connection via
``explain_pcb_connection_spatial_context`` / ``explain_pcb_obstacle``.  The
congestion-region tool bundles the region: it clusters the still-open required
connections, runs the corridor/window analysis on each, names the top blockers
with the router's shape/clearance, and reports the corridor-overlap crossing
points.  These tests cover the sealed fine-pitch cluster (the post-grid-
refinement failure), the crossing/competition points, nets/region scoping, and
that no raw UUID ever reaches the model-facing envelope.
"""

from __future__ import annotations

import json
from pathlib import Path

from kicad_auto_mcp.tools.pcb_connectivity_tools import report_pcb_congestion_region

_EDGE_CUTS = (
    "(gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e1"))\n'
    "(gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e2"))\n'
    "(gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e3"))\n'
    "(gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e4"))'
)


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


def _sealed_fine_pitch_board(tmp_path: Path) -> Path:
    """A 0.5 mm-pitch connector pad pair whose channel a foreign pad seals.

    J1's two SIG pads sit 0.5 mm apart (finer than the 0.75 mm required band at
    0.25 mm track + 0.25 mm clearance); a 1.2 mm BLOCK pad owned by U1 is centered
    exactly between them, so the corridor's available window is zero and the
    connection verdict must be ``sealed``.
    """
    body = (
        '(footprint "Test:P1" (layer "F.Cu") (uuid "fp-j1") (at 5 5)\n'
        '  (property "Reference" "J1") (property "Value" "P1")\n'
        '  (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"))\n'
        '  (pad "2" smd rect (at 0.5 0) (size 0.4 0.4) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))\n'
        '(footprint "Test:Obstacle" (layer "F.Cu") (uuid "fp-u1") (at 5.25 5)\n'
        '  (property "Reference" "U1") (property "Value" "Obstacle")\n'
        '  (pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") '
        '(net 2 "BLOCK") (uuid "8b229e20-fdc9-5d93-be89-d97fede7b391")))'
    )
    return _board(tmp_path, "sealed.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "BLOCK")', body)


def _crossing_board(tmp_path: Path) -> Path:
    """Two open connections whose corridors cross: horizontal SIG, vertical OTHER."""
    body = (
        '(footprint "Test:P1" (layer "F.Cu") (uuid "f0e385e5-5c19-58c1-8556-108ef67956ce") (at 2 2)\n'
        '  (property "Reference" "J1") (property "Value" "P1")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))\n'
        '(footprint "Test:P2" (layer "F.Cu") (uuid "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e") (at 18 2)\n'
        '  (property "Reference" "J2") (property "Value" "P2")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea")))\n'
        '(footprint "Test:P3" (layer "F.Cu") (uuid "74a093ab-9824-58ea-ad0d-7511ead7b406") (at 10 1)\n'
        '  (property "Reference" "J3") (property "Value" "P3")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "OTHER") (uuid "f8c5a365-9d24-5137-9e3b-fb791001604a")))\n'
        '(footprint "Test:P4" (layer "F.Cu") (uuid "ac52da82-574a-56ea-a7ba-a86b71d708d4") (at 10 9)\n'
        '  (property "Reference" "J4") (property "Value" "P4")\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "OTHER") (uuid "50a27729-7097-5fff-8cfe-875f4daa6f5f")))'
    )
    return _board(tmp_path, "cross.kicad_pcb",
                  '(net 0 "") (net 1 "SIG") (net 2 "OTHER")', body)


def test_report_pcb_congestion_region_sealed_fine_pitch_cluster(tmp_path: Path) -> None:
    board = _sealed_fine_pitch_board(tmp_path)
    result = report_pcb_congestion_region(str(board))
    assert result["success"] is True

    # One congested region over the one open connection, sealed.
    cluster, = result["congested_regions"]
    assert cluster["verdict"] == "sealed"

    # The single open connection carries the corridor/window verdict and the
    # blocker, by human alias.
    connection, = result["open_connections"]
    assert connection["verdict"] == "sealed"
    assert connection["placement_variable_hint"] is True
    # required-vs-available is the whole point: the corridor needs more than is free.
    assert connection["required_width_mm"] > connection["available_window_mm"]
    blocker, = connection["primary_blockers"]
    assert blocker["alias"] == "U1.1"


def test_report_pcb_congestion_region_crossing_points(tmp_path: Path) -> None:
    board = _crossing_board(tmp_path)
    result = report_pcb_congestion_region(str(board))
    assert result["success"] is True

    # Both open connections land in one region whose corridors cross.
    assert len(result["open_connections"]) == 2
    assert len(result["congested_regions"]) == 1
    assert result["congested_regions"][0]["open_connection_count"] == 2

    # The corridor-overlap point is a true centerline crossing at (10, 2).
    points = result["congestion_points"]
    assert len(points) >= 1
    crossing = next(item for item in points if item["severity"] == "crossing")
    assert crossing["connection_ids"] == ["OTHER:J3.1<->J4.1", "SIG:J1.1<->J2.1"]
    assert crossing["nets"] == ["OTHER", "SIG"]
    assert crossing["point_mm"] == [10.0, 2.0]


def test_report_pcb_congestion_region_nets_filter(tmp_path: Path) -> None:
    board = _crossing_board(tmp_path)
    result = report_pcb_congestion_region(str(board), nets=["SIG"])
    assert result["success"] is True
    assert result["scope"]["resolved_net_codes"] == [1]
    assert len(result["open_connections"]) == 1
    assert result["open_connections"][0]["net_name"] == "SIG"
    # The cluster only involves SIG footprints.
    assert result["congested_regions"][0]["footprints"] == ["J1", "J2"]
    assert "J3" not in result["congested_regions"][0]["footprints"]


def test_report_pcb_congestion_region_region_filter(tmp_path: Path) -> None:
    board = _sealed_fine_pitch_board(tmp_path)
    # A rectangle around the cluster keeps the fine-pitch connection in scope.
    in_scope = report_pcb_congestion_region(
        str(board), region={"min_x": 4.0, "min_y": 4.0, "max_x": 6.0, "max_y": 6.0})
    assert in_scope["scope"]["open_connection_count_in_scope"] == 1
    assert len(in_scope["open_connections"]) == 1

    # A circle around the cluster also keeps it in scope.
    circle = report_pcb_congestion_region(
        str(board), region={"cx": 5.25, "cy": 5.0, "radius_mm": 1.0})
    assert circle["scope"]["open_connection_count_in_scope"] == 1

    # A region far from any open connection yields an empty (but successful) report.
    far = report_pcb_congestion_region(
        str(board), region={"min_x": 100.0, "min_y": 100.0,
                            "max_x": 101.0, "max_y": 101.0})
    assert far["success"] is True
    assert far["scope"]["open_connection_count_in_scope"] == 0
    assert far["open_connections"] == []
    assert far["congested_regions"] == []
    assert far["congestion_points"] == []


def test_report_pcb_congestion_region_never_leaks_raw_object_ids(tmp_path: Path) -> None:
    board = _sealed_fine_pitch_board(tmp_path)
    result = report_pcb_congestion_region(str(board))
    serialized = json.dumps(result)
    # Human aliases are present...
    assert '"from": "J1.1"' in serialized
    assert '"alias": "U1.1"' in serialized
    # ...and no raw object-id scheme / uuid survives in the model-facing envelope.
    assert "pad:" not in serialized
    assert "segment:" not in serialized
    assert "footprint:" not in serialized
    assert "kicad_uuid" not in serialized
    for uuid in ("f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "8b229e20-fdc9-5d93-be89-d97fede7b391", "fp-j1", "fp-u1"):
        assert uuid not in serialized
