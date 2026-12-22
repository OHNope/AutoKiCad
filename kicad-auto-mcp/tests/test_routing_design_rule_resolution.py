"""Routing dimensions resolve from the project netclass unless the caller states them, and every
ordinary routing tool shares the same via and layer defaults."""

from __future__ import annotations

import json
from pathlib import Path
from kicad_auto_mcp.pcb.pcb_design_rules import ROUTING_BUILTIN_DEFAULTS, resolve_design_rules
from board_fixtures import routing_board


PROJECT = {
    "board": {"design_settings": {"rules": {"min_via_diameter": 0.5}}},
    "net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2,
                                  "via_diameter": 0.6, "via_drill": 0.3}]},
}


def _board_with_project(root: Path, name: str = "board") -> Path:
    board = root / f"{name}.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    (root / f"{name}.kicad_pro").write_text(json.dumps(PROJECT), encoding="utf-8")
    return board


def test_unpassed_dimensions_come_from_the_project_netclass(tmp_path: Path) -> None:
    """An omitted via_size must resolve to the project's 0.6/0.3, not the constant 0.8/0.4.

    The board's ``min_via_diameter`` is 0.5, so a 0.8 via is *larger* than the floor and
    trips no DRC rule at all -- the wrong number ships silently.
    """
    board = _board_with_project(tmp_path)
    resolved = resolve_design_rules(board, {"track_width_mm": None, "clearance_mm": None,
                                            "via_size_mm": None, "via_drill_mm": None})
    assert resolved["values"] == {"track_width_mm": 0.2, "clearance_mm": 0.2,
                                  "via_size_mm": 0.6, "via_drill_mm": 0.3}
    assert set(resolved["sources"].values()) == {"project_netclass"}
    assert resolved["netclass_name"] == "Default"


def test_explicit_dimensions_are_never_overridden_by_the_netclass(tmp_path: Path) -> None:
    board = _board_with_project(tmp_path)
    resolved = resolve_design_rules(board, {"via_size_mm": 0.8, "via_drill_mm": None,
                                            "clearance_mm": 0.35, "track_width_mm": None})
    assert resolved["values"]["via_size_mm"] == 0.8
    assert resolved["values"]["clearance_mm"] == 0.35
    assert resolved["sources"]["via_size_mm"] == "explicit"
    assert resolved["sources"]["clearance_mm"] == "explicit"
    # The ones the caller left out still come from the project.
    assert resolved["sources"]["via_drill_mm"] == "project_netclass"
    assert resolved["values"]["via_drill_mm"] == 0.3


def test_a_board_without_a_project_falls_back_to_the_builtin_constants(tmp_path: Path) -> None:
    board = tmp_path / "lonely.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    resolved = resolve_design_rules(board, dict.fromkeys(ROUTING_BUILTIN_DEFAULTS))
    assert resolved["values"] == ROUTING_BUILTIN_DEFAULTS
    assert set(resolved["sources"].values()) == {"builtin_default"}
