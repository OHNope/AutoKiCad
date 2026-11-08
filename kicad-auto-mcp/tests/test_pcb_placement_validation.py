from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement
from board_fixtures import PLACEMENT_BOARD


def _board(tmp_path: Path, text: str = PLACEMENT_BOARD, name: str = "active.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_separated_placement_passes_the_gate(tmp_path: Path) -> None:
    result = validate_placement(_board(tmp_path), clearance_mm=0.25)

    assert result["gate"]["passed"] is True
    assert result["gate"]["blocking_finding_count"] == 0
    assert result["envelope_collisions"] == []
    assert result["scope"]["containment_checked"] is True

    # The sparse wide-pitch fixture must not have fan-out closures invented on it.
    assert result["fanout_feasibility"]["sealed_pad_count"] == 0


def test_overlapping_courtyards_are_reported_as_a_pair(tmp_path: Path) -> None:
    # U1's 4x4 courtyard is moved onto J1's 6x8 courtyard.  KiCad DRC does not check this.
    overlapped = PLACEMENT_BOARD.replace('(uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 70 20)', '(uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 6 20)')

    result = validate_placement(_board(tmp_path, overlapped), clearance_mm=0.25)

    assert result["gate"]["passed"] is False
    assert result["gate"]["envelope_collision_count"] == 1
    collision = result["envelope_collisions"][0]
    assert collision["kind"] == "envelope_overlap"
    assert {collision["first"]["reference"], collision["second"]["reference"]} == {"J1", "U1"}

    # Overlap is a negative separation with a shortfall of at least the required gap.
    assert collision["exact_separation_mm"] <= 0.0
    assert collision["shortfall_mm"] >= 0.5


def test_clearance_violation_without_overlap_is_distinguished(tmp_path: Path) -> None:
    # J1's courtyard ends at x=9, U1's starts at x=9.4: a 0.4mm gap, under the 2*0.25 required.
    near = PLACEMENT_BOARD.replace('(uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 70 20)', '(uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 11.4 20)')

    result = validate_placement(_board(tmp_path, near), clearance_mm=0.25)

    assert result["gate"]["passed"] is False
    assert result["envelope_collisions"][0]["kind"] == "envelope_clearance"
    assert result["envelope_collisions"][0]["required_gap_mm"] == 0.5

    assert validate_placement(_board(tmp_path, near), clearance_mm=0.1)["gate"]["passed"] is True

    # The finding carries the exact separation and a witness pair locating it.
    finding = validate_placement(_board(tmp_path, near), clearance_mm=0.25)["envelope_collisions"][0]
    assert finding["exact_separation_mm"] == pytest.approx(0.4)
    assert finding["shortfall_mm"] == pytest.approx(0.1)
    witness = finding["witness"]
    assert witness["first_point_mm"][0] == pytest.approx(9.0)
    assert witness["second_point_mm"][0] == pytest.approx(9.4)


def test_footprint_scope_only_reports_pairs_touching_the_scope(tmp_path: Path) -> None:
    overlapped = PLACEMENT_BOARD.replace('(uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 70 20)', '(uuid "d1cced84-70ae-538d-b309-025ef509282c") (at 6 20)')

    scoped = validate_placement(_board(tmp_path, overlapped), clearance_mm=0.25,
                                footprint_ids=["footprint:19127d30-25b8-5827-a058-4a6c21a37943"])

    assert scoped["scope"]["validated_footprint_count"] == 1
    assert scoped["gate"]["passed"] is True


def test_containment_failure_is_reported_against_the_outline(tmp_path: Path) -> None:
    outside = PLACEMENT_BOARD.replace('(uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 40 40)', '(uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 40 61)')

    result = validate_placement(_board(tmp_path, outside), clearance_mm=0.25)

    assert result["gate"]["containment_failure_count"] == 1
    assert result["containment_failures"][0]["reference"] == "R1"


def test_user_locked_part_past_the_outline_is_reported_but_never_blocks(tmp_path: Path) -> None:
    # 2026-10-31 runs: 16 user-locked connectors and holes past the outline kept the gate shut.
    outside = PLACEMENT_BOARD.replace('(uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 40 40)', '(uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 40 61)')
    locked = outside.replace('(uuid "19127d30-25b8-5827-a058-4a6c21a37943")', 'locked (uuid "19127d30-25b8-5827-a058-4a6c21a37943")', 1)

    result = validate_placement(_board(tmp_path, locked), clearance_mm=0.25)

    assert result["gate"]["containment_failure_count"] == 0
    assert result["gate"]["locked_outside_outline_count"] == 1
    assert result["containment_failures"][0]["informative_reason"] == "user_locked"


def test_preboard_scope_never_fails_on_containment(tmp_path: Path) -> None:
    outside = PLACEMENT_BOARD.replace('(uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 40 40)', '(uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 40 61)')

    result = validate_placement(_board(tmp_path, outside), clearance_mm=0.25, scope="preboard")

    assert result["gate"]["passed"] is True
    assert result["scope"]["containment_checked"] is False
    assert result["scope"]["containment_skip_reason"] == "preboard_scope_requested"


def test_board_scope_refuses_a_board_without_an_outline(tmp_path: Path) -> None:
    without_edges = "\n".join(line for line in PLACEMENT_BOARD.splitlines()
                              if "Edge.Cuts" not in line).rstrip() + ")"

    with pytest.raises(ValueError, match="requires a closed Edge.Cuts outline"):
        validate_placement(_board(tmp_path, without_edges), clearance_mm=0.25, scope="board")


def test_hard_constraint_violation_blocks_the_gate(tmp_path: Path) -> None:
    constraints = [{"kind": "relative_placement", "relation": "left_of",
                    "constraint_id": "c-1", "strength": "hard",
                    "source_object_id": "footprint:d1cced84-70ae-538d-b309-025ef509282c", "target_object_id": "footprint:b7ad895a-fdc3-5335-9476-fe07373a1a8b",
                    "evidence_refs": ["test"]}]

    result = validate_placement(_board(tmp_path), clearance_mm=0.25,
                                placement_constraints=constraints)

    assert result["gate"]["passed"] is False
    assert result["gate"]["hard_constraint_violation_count"] == 1
    assert result["hard_constraint_violations"][0]["constraint_id"] == "c-1"


def test_invalid_clearance_and_scope_are_rejected(tmp_path: Path) -> None:
    board = _board(tmp_path)
    with pytest.raises(ValueError, match="scope must be"):
        validate_placement(board, clearance_mm=0.25, scope="everything")
    with pytest.raises(ValueError, match="clearance_mm"):
        validate_placement(board, clearance_mm=-1.0)
    with pytest.raises(ValueError, match="targets are missing"):
        validate_placement(board, clearance_mm=0.25, footprint_ids=["footprint:nope"])
