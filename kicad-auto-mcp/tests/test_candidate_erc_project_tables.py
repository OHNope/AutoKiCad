"""A same-directory candidate copy is checked with its project's library tables."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kicad_auto_mcp.core import cli
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.core.sexpr_lite import top_level_symbol_spans
from kicad_auto_mcp.core.library_tables import exact_library_item, resolve_effective_library_tables
from kicad_auto_mcp.core.kicad_install import kicad_available

_LIBRARY_ISSUES = {"lib_symbol_issues", "footprint_link_issues"}


def _issue_types(report: dict) -> set[str]:
    return {item["type"] for sheet in report["report"]["sheets"] for item in sheet["violations"]}


def _project_library_board(root: Path) -> Path:
    """A project whose only symbol library is a ${KIPRJMOD} project library."""
    tables = resolve_effective_library_tables(root)["tables"]
    device = exact_library_item("symbol", "Device:R", tables["symbol"])
    assert device, "test requires the stock KiCad Device:R symbol"
    text = Path(device["path"]).read_text(encoding="utf-8")
    start, end = top_level_symbol_spans(text)["R"]
    (root / "proj.kicad_sym").write_text(
        f'(kicad_symbol_lib (version 20241209) (generator "test")\n{text[start:end]}\n)\n',
        encoding="utf-8")
    (root / "sym-lib-table").write_text(
        '(sym_lib_table (version 7) (lib (name "Proj") (type "KiCad") '
        '(uri "${KIPRJMOD}/proj.kicad_sym") (options "") (descr "")))\n', encoding="utf-8")
    (root / "board.kicad_pro").write_text('{"meta": {"filename": "board.kicad_pro", "version": 3}}\n',
                                          encoding="utf-8")
    path = root / "board.kicad_sch"
    create_schematic_file(path, "candidate erc")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Proj:R", "reference": "R1", "position": [63.5, 50.8], "value": "10k",
        "footprint": "", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    return path


@pytest.fixture
def board(tmp_path: Path) -> Path:
    if not kicad_available():
        pytest.skip("needs KiCad")
    return _project_library_board(tmp_path)


def test_candidate_erc_loads_the_project_library_tables(board: Path) -> None:
    assert not _issue_types(cli.run_erc(board)) & _LIBRARY_ISSUES
    candidate = board.parent / ".board.candidate-abc123.kicad_sch"
    shutil.copy2(board, candidate)

    report = cli.run_erc(candidate)

    assert not _issue_types(report) & _LIBRARY_ISSUES
    # The borrowed project file and the .kicad_prl KiCad writes beside it are both gone.
    assert sorted(item.name for item in board.parent.iterdir() if "candidate" in item.name) == [
        candidate.name]

