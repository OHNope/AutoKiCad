from pathlib import Path

import pytest

from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.tools.schematic_label_tools import delete_schematic_objects


_TEXT = """  (text "DMN63DLDW-7"
    (exclude_from_sim no)
    (at 81.28 92.0876 0)
    (effects (font (size 1.27 1.27)))
    (uuid "2fced0a9-740c-5c38-9530-1ee1f31b047b")
  )
"""


def _schematic_with_text(tmp_path: Path) -> Path:
    schematic = tmp_path / "note.kicad_sch"
    create_schematic_file(schematic, "Note")
    content = schematic.read_text(encoding="utf-8").rstrip()
    assert content.endswith(")")
    schematic.write_text(content[:-1] + _TEXT + ")\n", encoding="utf-8")
    return schematic


@pytest.mark.slow
def test_delete_schematic_objects_removes_a_free_text_note(tmp_path: Path) -> None:
    schematic = _schematic_with_text(tmp_path)
    target = {"kind": "text", "locator": {"text": "DMN63DLDW-7", "position": [81.28, 92.0876]}}

    result = delete_schematic_objects(str(schematic), [target], preserve_topology=True,
                                      dry_run=False)

    assert result["success"] is True, result.get("message")
    assert "DMN63DLDW-7" not in schematic.read_text(encoding="utf-8")


@pytest.mark.kicad
def test_delete_schematic_objects_names_the_supported_kinds(tmp_path: Path) -> None:
    schematic = _schematic_with_text(tmp_path)

    with pytest.raises(KicadAutoError) as refused:
        delete_schematic_objects(str(schematic), [{"kind": "image", "locator": {}}])

    assert refused.value.code == "unsupported_target"
    assert "text" in refused.value.message and "rectangle" in refused.value.message
    assert "DMN63DLDW-7" in schematic.read_text(encoding="utf-8")
