import pytest
from pathlib import Path

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.tools.presentation_tools import _paper_operation_for_extent
from kicad_auto_mcp.sch.schematic import load
from kicad_auto_mcp.core.sexpr_lite import child


def _paper(path: Path) -> str:
    return str(child(load(path), "paper")[1])


@pytest.mark.kicad
def test_set_paper_rewrites_the_page_size(tmp_path: Path) -> None:
    path = tmp_path / "page.kicad_sch"
    create_schematic_file(path, "page")
    assert _paper(path) == "A4"

    apply_operations(path, [{"op": "set_paper", "arguments": {"size": "A2"}}], dry_run=False)

    assert _paper(path) == "A2"


@pytest.mark.kicad
def test_presentation_grows_the_page_to_contain_drawing_and_frames(tmp_path: Path) -> None:
    path = tmp_path / "page.kicad_sch"
    create_schematic_file(path, "page")
    graph = {"symbols": [], "wires": [{"start": [20.0, 20.0], "end": [250.0, 20.0]}],
             "labels": [], "texts": [], "rectangles": []}
    frame = {"op": "add_rectangle", "arguments": {"start": [50.0, 50.0], "end": [565.0, 380.0]}}

    assert _paper_operation_for_extent(path, graph, []) is None
    assert _paper_operation_for_extent(path, graph, [frame]) == {
        "op": "set_paper", "arguments": {"size": "A2"},
    }
