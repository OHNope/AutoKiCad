"""Physical KiCad schematic files shared by hierarchy reads and provider snapshots."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .errors import KicadAutoError
from .hash_utils import canonical_json_sha256, sha256_ref
from .profiling import stage
from .sexpr_lite import children, loads


def parse_schematic(data: bytes) -> list[Any]:
    with stage("parse"):
        root = loads(data.decode("utf-8"))
    if not isinstance(root, list) or not root or str(root[0]) != "kicad_sch":
        raise ValueError("not a KiCad schematic")
    return root


def sheet_property(sheet: list, name: str) -> str:
    for prop in children(sheet, "property"):
        if str(prop[1]).replace(" ", "").casefold() == name:
            return str(prop[2])
    raise ValueError(f"sheet lacks {name}")


def sheet_file(parent: Path, filename: str, project_dir: Path) -> Path:
    # KIPRJMOD points at the root project even in a nested subdirectory.
    filename = filename.replace("${KIPRJMOD}", str(project_dir))
    return (parent / os.path.expandvars(filename)).resolve()


def referenced_sheet_names(data: bytes) -> list[str]:
    # Most files are leaves. Avoid parsing their embedded symbol libraries just to hash them.
    if not re.search(rb"\(\s*sheet[\s)]", data):
        return []
    return [sheet_property(item, "sheetfile") for item in children(parse_schematic(data), "sheet")]


def schematic_sources(root: Path, root_bytes: bytes | None = None) -> dict[Path, bytes]:
    root = root.resolve()
    sources: dict[Path, bytes] = {}

    def visit(path: Path, ancestors: tuple[Path, ...]) -> None:
        if path in ancestors:
            raise KicadAutoError("recursive_sheet", "recursive schematic sheet reference",
                                 files=[str(p) for p in (*ancestors, path)])
        if path in sources:
            return
        try:
            data = root_bytes if path == root and root_bytes is not None else path.read_bytes()
        except FileNotFoundError as exc:
            if not ancestors:
                raise
            raise KicadAutoError("sheet_file_missing", "referenced schematic sheet does not exist",
                                 schematic_path=str(path), parent=str(ancestors[-1])) from exc
        sources[path] = data
        for name in referenced_sheet_names(data):
            visit(sheet_file(path.parent, name, root.parent), (*ancestors, path))

    visit(root, ())
    return sources


def hierarchy_digest(root: Path, file_hashes: dict[Path, str]) -> str:
    if len(file_hashes) == 1:
        return file_hashes[root]
    return canonical_json_sha256({os.path.relpath(path, root.parent): digest
                                  for path, digest in file_hashes.items()})


def schematic_snapshot_sha256(path: Path) -> str:
    """Content identity of the root and every reachable sheet, independent of checkout location."""
    root = Path(path).resolve()
    return hierarchy_digest(root, {p: sha256_ref(data) for p, data in schematic_sources(root).items()})
