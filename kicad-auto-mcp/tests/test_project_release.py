import json
import subprocess
from pathlib import Path

import pytest

from kicad_auto_mcp.app.project_release import TRACE, export_project_release
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.sexpr_lite import loads


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _commit(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "c")


SCHEMATIC = """(kicad_sch
\t(version 20250114)
\t(generator "kicad-auto-mcp")
\t(generator_version "0.9.0")
\t(symbol
\t\t(lib_id "Board:U")
\t\t(property "Reference" "U1"
\t\t\t(at 0 0 0)
\t\t)
\t\t(property "kicad_auto_layout_block_id" "block.u1"
\t\t\t(at 0 0 0)
\t\t\t(effects (font (size 1.27 1.27)) (hide yes))
\t\t)
\t)
\t(sheet
\t\t(property "Sheetfile" "power.kicad_sch"
\t\t\t(at 0 0 0)
\t\t)
\t)
)
"""


# KiCad 10.99 nightly: footprints placed by (transform), footprint zones in footprint frame.
BOARD = """(kicad_pcb
\t(version 20261031)
\t(generator "pcbnew")
\t(generator_version "10.99")
\t(footprint "Board:J"
\t\t(layer "F.Cu")
\t\t(transform
\t\t\t(translate 100 50)
\t\t\t(rotate 90)
\t\t\t(scale 1 1)
\t\t)
\t\t(pad "1" smd rect
\t\t\t(at 1 0 90)
\t\t)
\t\t(zone
\t\t\t(polygon
\t\t\t\t(pts
\t\t\t\t\t(xy 1 0) (xy 0 2)
\t\t\t\t)
\t\t\t)
\t\t)
\t)
)
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "board"
    root.mkdir()
    _commit(root, {
        "board.kicad_pro": json.dumps({"meta": {"filename": "board.kicad_pro", "version": 4},
                                       "kicad_auto": {"via_tiers": {}}}, indent=2),
        "board.kicad_sch": SCHEMATIC,
        "power.kicad_sch": '(kicad_sch\n\t(version 20260306)\n\t(generator "eeschema")\n)\n',
        "board.kicad_pcb": BOARD,
        "board.kicad_dru": '(version 1)\n# kicad_auto_fine_via {"x": 1}\n'
                           '(rule "kicad_auto_fine_via"\n\t(constraint via_diameter (min 0.3mm)))\n',
        "sym-lib-table": '(sym_lib_table\n\t(lib (name "Board")(type "KiCad")'
                         '(uri "${KIPRJMOD}/libraries/Board.kicad_sym"))\n)\n',
        "libraries/Board.kicad_sym": '(kicad_symbol_lib\n\t(version 20251024)\n\t(generator "kicad_auto_mcp")\n'
                                     '\t(generator_version "10.0")\n)\n',
        "sources/datasheet.pdf": "%PDF-1.4 public",
        "sources/notes.txt": "hand-added",
        "sources/team-spec.txt": "internal",
        "PROMPT.md": "built with kicad-auto",
        "README.md": "# Board\n",
    })
    exports = root / ".kicad-auto" / "exports"
    exports.mkdir(parents=True)
    (exports / "project-sources.json").write_text(json.dumps({
        "schema_version": "project_source_export_manifest.v1",
        "items": {"source.datasheet.1": {"path": "sources/datasheet.pdf", "sha256": "sha256:0"},
                  "source.spec.1": {"path": "sources/team-spec.txt", "sha256": "sha256:1"}}}))
    return root


@pytest.fixture
def target(tmp_path: Path) -> Path:
    root = tmp_path / "public"
    root.mkdir()
    _commit(root, {".github/workflows/release.yml": "on: push\n", ".gitignore": "*.lck\n",
                   "LICENSE": "MIT\n", "old/board.kicad_pcb": "(kicad_pcb)\n"})
    return root


def test_stealth_export_publishes_the_allowlist_without_kicad_auto_traces(
        project: Path, target: Path) -> None:
    preview = export_project_release(str(project), str(target), mode="stealth")
    assert preview["traces"] == []
    assert (target / "old" / "board.kicad_pcb").exists()

    result = export_project_release(str(project), str(target), mode="stealth",
                                    exclude=["sources/team-spec.txt"], dry_run=False)

    board = (target / "board.kicad_pcb").read_text()
    loads(board)
    assert "(version 20260206)" in board and "(transform" not in board
    assert "(at 100 50 90)" in board and "(at 1 0 90)" in board
    # KiCad's RotatePoint by 90 degrees maps (x, y) to (y, -x); then the footprint origin.
    assert "(xy 100 49) (xy 102 50)" in board
    published = sorted(path.relative_to(target).as_posix() for path in target.rglob("*")
                       if path.is_file() and ".git" not in path.relative_to(target).parts[:1])
    assert published == sorted(["board.kicad_pro", "board.kicad_pcb", "board.kicad_sch", "power.kicad_sch",
                                "board.kicad_dru", "sym-lib-table", "libraries/Board.kicad_sym",
                                "sources/datasheet.pdf", "README.md", "LICENSE",
                                ".github/workflows/release.yml", ".gitignore"])
    assert {"PROMPT.md", "sources/notes.txt", "sources/team-spec.txt"} <= set(result["excluded"])
    for path in target.rglob("*"):
        if path.is_file() and ".git" not in path.relative_to(target).parts[:1]:
            assert not TRACE.search(path.read_bytes()), path
    schematic = (target / "board.kicad_sch").read_text()
    loads(schematic)
    assert '(generator "eeschema")' in schematic and '(generator_version "10.0")' in schematic
    assert '"Reference" "U1"' in schematic
    assert json.loads((target / "board.kicad_pro").read_text()) == {
        "meta": {"filename": "board.kicad_pro", "version": 3}}
    assert '(rule "fine_via"' in (target / "board.kicad_dru").read_text()


def test_refuses_uncommitted_published_files_and_leftover_traces(
        project: Path, target: Path) -> None:
    (project / "board.kicad_sch").write_text(SCHEMATIC + "\n")
    with pytest.raises(KicadAutoError) as dirty:
        export_project_release(str(project), str(target), mode="plain", dry_run=False)
    assert dirty.value.code == "release_source_dirty"
    _git(project, "checkout", "--", "board.kicad_sch")

    (target / ".gitignore").write_text(".kicad-auto/\n")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "c")
    with pytest.raises(KicadAutoError) as traced:
        export_project_release(str(project), str(target), mode="stealth", dry_run=False)
    assert traced.value.code == "release_trace_remaining"
    assert (target / "old" / "board.kicad_pcb").exists()
