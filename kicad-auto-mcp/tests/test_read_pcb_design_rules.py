"""The ``read_pcb_design_rules`` tool: netclasses + board design rules from the sibling ``.kicad_pro``.

A routing agent that wants to confirm a netclass width used to grep/sed/``json.load``
the project file by hand.  The tool reads the same file the router resolves dimensions
from, so this module pins the shape an agent can rely on and the degrade paths (absent
and unreadable projects must never raise).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


from board_fixtures import project_document, with_project
from kicad_auto_mcp.tools.pcb_read_tools import read_pcb_design_rules


def _write_board(tmp_path: Path) -> Path:
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (generator pcbnew))", encoding="utf-8")
    return board


def test_read_pcb_design_rules_returns_netclasses_and_rules(tmp_path: Path) -> None:
    project = project_document(
        classes=[{"name": "Default", "track_width": 0.25, "clearance": 0.2},
                 {"name": "Power", "track_width": 0.5, "via_diameter": 0.9}],
        assignments={"+3V3": "Power"},
        patterns=[{"pattern": "USB*", "netclass": "Default"}],
    )
    project["board"] = {"design_settings": {"rules": {"min_hole_to_hole": 0.3}}}
    board = with_project(_write_board(tmp_path), project)
    result = read_pcb_design_rules(str(board))
    assert result["success"]
    assert result["schema_version"] == "pcb_design_rules.v1"
    assert result["netclass_status"] == "read"
    classes = result["netclasses"]["classes"]
    assert classes["Default"]["track_width"] == 0.25
    assert classes["Power"]["via_diameter"] == 0.9
    assert result["netclasses"]["assignments"] == {"+3V3": "Power"}
    assert result["netclasses"]["patterns"] == [{"pattern": "USB*", "netclass": "Default"}]
    # The Default class is what a board-wide routing parameter inherits from.
    assert result["default_netclass"]["name"] == "Default"
    assert result["design_rules"]["min_hole_to_hole"] == 0.3
    # The resolved defaults are the same tiered resolution a routing call uses.
    resolved = result["resolved_routing_defaults"]
    assert resolved["values"]["track_width_mm"] == 0.25
    assert resolved["sources"]["track_width_mm"] == "project_netclass"
    assert resolved["netclass_name"] == "Default"


def test_read_pcb_design_rules_resolves_builtin_when_netclass_says_nothing(tmp_path: Path) -> None:
    project = project_document(classes=[{"name": "Default", "clearance": 0.2}])
    board = with_project(_write_board(tmp_path), project)
    result = read_pcb_design_rules(str(board))
    resolved = result["resolved_routing_defaults"]
    # Default has no track_width/via size, so those fall back to the builtin constants.
    assert resolved["values"]["track_width_mm"] == 0.25
    assert resolved["sources"]["track_width_mm"] == "builtin_default"
    assert resolved["values"]["clearance_mm"] == 0.2


@pytest.mark.parametrize(("project_text", "status"), [(None, "absent"), ("{not json", "unreadable")])
def test_read_pcb_design_rules_missing_project_degrades_without_error(
        tmp_path: Path, project_text: str | None, status: str) -> None:
    board = _write_board(tmp_path)
    if project_text is not None:
        board.with_suffix(".kicad_pro").write_text(project_text, encoding="utf-8")
    result = read_pcb_design_rules(str(board))
    assert result["success"]
    assert result["netclass_status"] == status
    assert result["netclasses"]["classes"] == {}
    if project_text is None:
        assert result["default_netclass"] is None
        assert result["design_rules"] == {}
    # Builtin defaults still resolve, so a route on a project-less board is unchanged.
    assert result["resolved_routing_defaults"]["values"]["track_width_mm"] == 0.25


def test_only_the_project_kicad_pairs_with_the_board_supplies_rules(tmp_path: Path) -> None:
    """Routing once fell back to any lone .kicad_pro in the folder; kicad-cli DRC reads only the
    board's same-name project, so routing and DRC checked different rules."""
    board = _write_board(tmp_path)
    (tmp_path / "other-name.kicad_pro").write_text(json.dumps({"net_settings": {
        "classes": [{"name": "Default", "track_width": 0.6, "clearance": 0.4}]}}),
        encoding="utf-8")
    result = read_pcb_design_rules(str(board))
    assert result["netclass_status"] == "absent"
    assert result["resolved_routing_defaults"]["values"]["track_width_mm"] == 0.25


def test_read_pcb_design_rules_rejects_a_non_pcb_path(tmp_path: Path) -> None:
    bad = tmp_path / "board.kicad_sch"
    bad.write_text("(kicad_sch)", encoding="utf-8")
    result = read_pcb_design_rules(str(bad))
    assert result["success"] is False
    assert result["error_code"] == "invalid_request"


