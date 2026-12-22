"""Per-net track width: ``net_track_widths_mm`` given explicitly or resolved from netclasses.

Keys are board net codes and the scalar ``track_width_mm`` is the fallback for nets not named.
A caller who omits the map gets the project's netclass widths automatically: every board net
is resolved to its netclass and emitted whenever that class's width differs from the scalar.
Both the obstacle half-width and the emitted track width follow the resolved per-net width.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


from board_fixtures import power_board, project_document, routing_board, with_project
from kicad_auto_mcp.pcb.pcb_design_rules import resolve_net_track_widths


def _write(tmp_path: Path, body: str, name: str = "board.kicad_pcb") -> Path:
    board = tmp_path / name
    board.write_text(body, encoding="utf-8")
    return board


def _power_project(assignment: bool = True, power_width: float = 0.5) -> dict:
    return project_document(
        classes=[{"name": "Default", "track_width": 0.25},
                 {"name": "Power", "track_width": power_width}],
        assignments={"+3V3": "Power"} if assignment else None,
    )


# --- resolver behaviour ------------------------------------------------------


def test_explicit_assignment_applies_the_class_width(tmp_path: Path) -> None:
    board = with_project(_write(tmp_path, power_board()), _power_project())
    resolved = resolve_net_track_widths(board, 0.25, None)
    assert resolved["net_track_widths_mm"] == {"1": 0.5}
    assert resolved["source"] == "project_netclass_per_net"
    assert resolved["resolved_net_count"] == 1
    assert resolved["sample"] == {"+3V3": 0.5}


@pytest.mark.parametrize(("pattern", "matches"), [
    ("+3*", True),
    # '?' matches exactly one character: "+3V?" (4 chars) matches "+3V3" (4 chars)...
    ("+3V?", True),
    # ...while "+3V??" (5 chars) does not match a 4-character net.
    ("+3V??", False),
])
def test_pattern_wildcards_match_like_the_sidecar(
        tmp_path: Path, pattern: str, matches: bool) -> None:
    project = project_document(
        classes=[{"name": "Default", "track_width": 0.25},
                 {"name": "Power", "track_width": 0.5}],
        patterns=[{"pattern": pattern, "netclass": "Power"}],
    )
    board = with_project(_write(tmp_path, power_board()), project)
    resolved = resolve_net_track_widths(board, 0.25, None)
    assert resolved["net_track_widths_mm"] == ({"1": 0.5} if matches else None)


@pytest.mark.parametrize("project", [
    project_document(classes=[{"name": "Default", "track_width": 0.25}]),
    # The Power class exists but states the same 0.25 as the scalar: no entry.
    _power_project(power_width=0.25),
    # Width 0 is not a usable width.
    project_document(classes=[{"name": "Default", "track_width": 0.25},
                              {"name": "Power", "track_width": 0.0}],
                     assignments={"+3V3": "Power"}),
], ids=["unassigned", "same_as_scalar", "zero_width_class"])
def test_unassigned_net_stays_at_the_scalar_width(tmp_path: Path, project: dict) -> None:
    board = with_project(_write(tmp_path, power_board()), project)
    resolved = resolve_net_track_widths(board, 0.25, None)
    assert resolved["net_track_widths_mm"] is None


def test_caller_widths_take_names_and_leave_other_nets_at_their_class_width(
        tmp_path: Path) -> None:
    # 2026-10-31 runs: a name key failed in the sidecar as "not a net code", and a caller map
    # dropped every net it omitted from its netclass width to the scalar.
    board = with_project(_write(tmp_path, power_board()), _power_project())
    assert resolve_net_track_widths(board, 0.25, {"1": 0.8})["net_track_widths_mm"] == {"1": 0.8}
    resolved = resolve_net_track_widths(board, 0.25, {"USB_DN": 0.3})
    assert resolved["net_track_widths_mm"] == {"1": 0.5, "2": 0.3}
    assert resolved["source"] == "explicit+project_netclass"
    with pytest.raises(ValueError, match="no net on this board matches"):
        resolve_net_track_widths(board, 0.25, {"NOPE": 0.3})


@pytest.mark.parametrize("project_text", [None, "{not json"])
def test_missing_project_degrades_to_scalar_without_error(
        tmp_path: Path, project_text: str | None) -> None:
    board = _write(tmp_path, power_board())
    if project_text is not None:
        board.with_suffix(".kicad_pro").write_text(project_text, encoding="utf-8")
    resolved = resolve_net_track_widths(board, 0.25, None)
    assert resolved["net_track_widths_mm"] is None
    assert resolved["source"] == "none"


# --- cache ---------------------------------------------------------------


def test_cache_reuses_the_resolution_for_an_unchanged_pair(tmp_path: Path) -> None:
    board = with_project(_write(tmp_path, power_board()), _power_project())
    first = resolve_net_track_widths(board, 0.25, None)
    assert first["cache"] == "rebuilt"
    second = resolve_net_track_widths(board, 0.25, None)
    assert second["cache"] == "hit"
    assert second["net_track_widths_mm"] == first["net_track_widths_mm"] == {"1": 0.5}


def test_cache_rebuilds_when_the_board_changes(tmp_path: Path) -> None:
    board = with_project(_write(tmp_path, power_board()), _power_project())
    assert resolve_net_track_widths(board, 0.25, None)["cache"] == "rebuilt"
    # Rewrite the same file with net 1 as an ordinary signal: the SHA changes, so the
    # stale power-net entry must not be served and the resolution must come back empty.
    _write(tmp_path, routing_board())
    resolved = resolve_net_track_widths(board, 0.25, None)
    assert resolved["cache"] == "rebuilt"
    assert resolved["net_track_widths_mm"] is None


def test_cache_rebuilds_when_the_project_changes(tmp_path: Path) -> None:
    board = _write(tmp_path, power_board())
    project = _power_project()
    board = with_project(board, project)
    assert resolve_net_track_widths(board, 0.25, None)["net_track_widths_mm"] == {"1": 0.5}
    project["net_settings"]["classes"][1]["track_width"] = 0.6
    (board.parent / f"{board.stem}.kicad_pro").write_text(
        json.dumps(project), encoding="utf-8")
    resolved = resolve_net_track_widths(board, 0.25, None)
    assert resolved["cache"] == "rebuilt"
    assert resolved["net_track_widths_mm"] == {"1": 0.6}


# --- routing integration (Rust sidecar) -------------------------------------
