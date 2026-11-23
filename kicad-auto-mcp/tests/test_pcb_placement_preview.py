"""The pre-commit placement probe, and the dry-run gate it replaces a false pass in."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_displacement import build_pad_distance_report
from kicad_auto_mcp.tools.pcb_displacement_tools import apply_pcb_placement_patch
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_placement_preview import preview_placement
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement
from board_fixtures import apply_patch, PLACEMENT_BOARD, skew_window


def _board(tmp_path: Path, name: str = "active.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(PLACEMENT_BOARD, encoding="utf-8")
    return path


#: U1's 4x4 courtyard centred on J1's origin: the collision the gate exists to catch.
ONTO_J1 = [{"op": "move_footprint", "target": {"kicad_uuid": "d1cced84-70ae-538d-b309-025ef509282c"},
            "arguments": {"position": [6, 20]}}]


# --- A1: a dry run must not return a verdict for a board it never evaluated ---


def test_dry_run_gate_evaluates_the_board_the_patch_would_produce(tmp_path: Path) -> None:
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "preview")["workspace"])

    result = apply_pcb_placement_patch(str(workspace), ONTO_J1, dry_run=True, run_drc=False,
                                       validate_placement_clearance_mm=0.25)

    validation = result["detail"]["placement_validation"]
    # Before this was projected, the gate read the untouched candidate and passed U1 onto J1.
    assert validation["gate"]["passed"] is False
    assert validation["gate"]["envelope_collision_count"] == 1
    assert active.read_text(encoding="utf-8") == PLACEMENT_BOARD


def test_dry_run_counts_describe_the_projection_not_the_file_on_disk(tmp_path: Path) -> None:
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "preview")["workspace"])
    add_track = [{"op": "add_track", "arguments": {"start": [10, 10], "end": [20, 10],
                                                   "width_mm": 0.25, "layer": "F.Cu",
                                                   "net_name": "SIG"}}]

    result = apply_patch(workspace, add_track, dry_run=True, run_drc=False)

    assert result.status == "previewed"
    assert result.detail["projected_counts"]["tracks"] == 1


def test_a_patch_without_a_clearance_gets_an_explicit_non_verdict(tmp_path: Path) -> None:
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "preview")["workspace"])

    result = apply_pcb_placement_patch(str(workspace), ONTO_J1, dry_run=True, run_drc=False)

    assert result["detail"]["placement_validation"] == {
        "status": "not_requested",
        "reason": "validate_placement_clearance_mm_not_supplied",
    }


# --- A2/A5: the pre-commit probe ---------------------------------------------


def test_preview_reports_the_gate_without_touching_the_board(tmp_path: Path) -> None:
    board = _board(tmp_path)
    before = board.read_bytes()

    result = preview_placement(board, ONTO_J1, clearance_mm=0.25)

    assert result["mutated"] is False
    assert result["evaluated_on"] == "projected_post_operations"
    assert result["verdict"]["placement_gate_passed"] is False
    assert result["placement_validation"]["gate"]["envelope_collision_count"] == 1
    # The projection ran against a projected board state, not the file on disk; the
    # board hashes are no longer shipped, so the in-memory projection is evidenced by
    # the verdict delta and by the untouched file.
    assert "signal_distance_delta_mm" in result["verdict"]
    assert board.read_bytes() == before
    # No projection file survives next to the board it was projected from.
    assert [path.name for path in tmp_path.iterdir()] == ["active.kicad_pcb"]


def test_preview_reports_the_distance_a_legal_move_buys(tmp_path: Path) -> None:
    board = _board(tmp_path)
    # U1 sits at x=70 on SIG with J1 at x=6.  Pulling it to x=20 is legal and much shorter.
    closer = [{"op": "move_footprint", "target": {"kicad_uuid": "d1cced84-70ae-538d-b309-025ef509282c"},
               "arguments": {"position": [20, 20]}}]

    result = preview_placement(board, closer, clearance_mm=0.25)

    assert result["verdict"]["placement_gate_passed"] is True
    assert result["verdict"]["signal_distance_delta_mm"] < 0
    assert result["verdict"]["signal_distance_after_mm"] == \
        result["distance_summary"]["summary"]["total_signal_distance_mm"]


def test_preview_pads_after_make_the_rotation_sign_checkable(tmp_path: Path) -> None:
    board = _board(tmp_path)
    # U1's pads sit at local (-1, 0) and (+1, 0).  At 90 degrees they must land on the y axis;
    # a sign error is invisible in the angle and obvious here.
    rotate = [{"op": "rotate_footprint", "target": {"kicad_uuid": "d1cced84-70ae-538d-b309-025ef509282c"},
               "arguments": {"rotation_deg": 90}}]

    moved = preview_placement(board, rotate, clearance_mm=0.25)["moved_footprints"][0]

    assert moved["reference"] == "U1"
    assert moved["before"]["rotation_deg"] == 0.0
    assert moved["after"]["rotation_deg"] == 90.0
    assert [pad["position_mm"] for pad in moved["pads_before"]] == [[69.0, 20.0], [71.0, 20.0]]
    after = {pad["pad"]: pad["position_mm"] for pad in moved["pads_after"]}
    assert after["1"][0] == pytest.approx(70.0) and after["2"][0] == pytest.approx(70.0)
    assert after["1"][1] != after["2"][1]


def test_preview_refuses_operations_the_applier_would_refuse(tmp_path: Path) -> None:
    board = _board(tmp_path)
    track = [{"op": "add_track", "arguments": {"start": [0, 0], "end": [1, 0],
                                               "width_mm": 0.25, "layer": "F.Cu"}}]

    with pytest.raises(ValueError, match="accepts only"):
        preview_placement(board, track, clearance_mm=0.25)

    missing = [{"op": "move_footprint", "target": {"kicad_uuid": "fp-nope"},
                "arguments": {"position": [1, 1]}}]
    with pytest.raises(ValueError, match="not footprints on this board"):
        preview_placement(board, missing, clearance_mm=0.25)


# --- A3: exact separation instead of a bbox number ---------------------------


# --- A4: per-net rollup ------------------------------------------------------


def test_distance_report_rolls_connections_up_per_net(tmp_path: Path) -> None:
    report = build_pad_distance_report(read_pcb_graph(_board(tmp_path)))

    by_net = {entry["net"]: entry for entry in report["by_net"]}
    assert by_net["SIG"]["edge_count"] == 1
    assert by_net["SIG"]["role"] == "signal"
    for entry in report["by_net"]:
        edges = [item for item in report["connections"] if item["net"] == entry["net"]]
        assert entry["edge_count"] == len(edges)
        assert entry["total_mm"] == pytest.approx(sum(item["distance_mm"] for item in edges))
        assert entry["max_mm"] == pytest.approx(max(item["distance_mm"] for item in edges))
    # Signal nets first, then descending total: the order attention should be spent in.
    roles = [entry["role"] for entry in report["by_net"]]
    assert roles == sorted(roles, key=lambda role: role != "signal")


def test_by_net_totals_survive_a_truncated_connection_list(tmp_path: Path) -> None:
    graph = read_pcb_graph(_board(tmp_path))
    full = build_pad_distance_report(graph)
    truncated = build_pad_distance_report(graph, max_connections=1)

    assert truncated["truncated"] is True
    assert len(truncated["connections"]) == 1
    assert truncated["by_net"] == full["by_net"]


# --- A6: the report states which convention it used --------------------------




def test_apply_gate_judges_the_staged_board_against_its_workspace(tmp_path: Path) -> None:
    # rec9: the staged copy sits outside the workspace, so the apply gate lost what only the
    # workspace holds (the handoff's signal paths and pairs, the declared pairs).
    active = _board(tmp_path)
    workspace = Path(create_workspace(active, tmp_path / "runs", "preview")["workspace"])
    validate_placement(workspace / "candidate.kicad_pcb", clearance_mm=0.25,
                       declared_pairs=[{"nets": ["SIG1", "SIG2"],
                                        "profile": {"skew": skew_window(0.5)}}])

    result = apply_pcb_placement_patch(str(workspace), ONTO_J1, dry_run=True, run_drc=False,
                                       validate_placement_clearance_mm=0.25)

    stored = json.loads((workspace / result["detail_artifact"].removeprefix("artifact:")).read_text())
    declared = stored["detail"]["placement_validation"]["corridors_reserved"]["declared_pairs"]
    assert (declared["status"], declared["pair_count"]) == ("workspace", 1)


def test_preview_moves_a_footprint_that_carries_a_keepout_on_a_workspace_candidate(
        tmp_path: Path) -> None:
    # rec12: moving the DM3D-SF socket moves its rule areas, so the projected board's routing
    # constraints differ from the workspace binding; the gate's rules lookup refused every
    # preview of it with "board routing constraints changed".
    keepout = ('(net 0 "") (uuid "9b01995c-5f74-57e8-8de5-21ee82b91ee4"))\n'
               '    (zone (layer "F.Cu") (uuid "ko-r1") (hatch full 0.508) (connect_pads (clearance 0))\n'
               '      (min_thickness 0.254) (keepout (tracks not_allowed) (vias not_allowed)\n'
               '        (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
               '      (polygon (pts (xy 39 41) (xy 41 41) (xy 41 42) (xy 39 42)))))')
    board = PLACEMENT_BOARD.replace('(net 0 "") (uuid "9b01995c-5f74-57e8-8de5-21ee82b91ee4")))',
                                    keepout)
    assert board != PLACEMENT_BOARD
    active = tmp_path / "active.kicad_pcb"
    active.write_text(board, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "preview")["workspace"])
    move_r1 = [{"op": "move_footprint",
                "target": {"kicad_uuid": "19127d30-25b8-5827-a058-4a6c21a37943"},
                "arguments": {"position": [50, 40]}}]

    result = preview_placement(workspace / "candidate.kicad_pcb", move_r1, clearance_mm=0.25)

    assert result["verdict"]["placement_gate_passed"] is True
