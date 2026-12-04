"""Resolve symbols in unpacked KiCad libraries, including multi-symbol members and inheritance."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from .fileio import write_text_atomic
from .hash_utils import file_revision, sha256_hex
from .sexpr_lite import loads, text, top_level_symbol_spans


_VERSION = re.compile(r"\(version\s+(\d+)\)")
_EXTENDS = re.compile(r"\(extends\s")


@lru_cache(maxsize=256)
def _member(path: Path, revision: tuple[int, ...]) -> tuple[int, dict[str, tuple[str, str | None]]]:
    content = path.read_text(encoding="utf-8")
    version = _VERSION.search(content)
    if version is None:
        raise ValueError(f"missing symbol library version: {path}")
    symbols = {}
    for name, (start, end) in top_level_symbol_spans(content).items():
        block = content[start:end]
        parent = text(loads(block), "extends", None) if _EXTENDS.search(block) else None
        symbols[name] = (block, parent)
    return int(version[1]), symbols


def _source(directory: Path, name: str) -> Path | None:
    # KiCad writes new symbols to a same-named file, but also reads existing
    # libraries with several symbols per file or a different filename.
    candidate = directory / f"{name}.kicad_sym"
    if candidate.parent == directory and candidate.is_file():
        if name in _member(candidate, file_revision(candidate))[1]:
            return candidate
    for path in directory.glob("*.kicad_sym"):
        if name in _member(path, file_revision(path))[1]:
            return path
    return None


def unpacked_symbol_resource(directory: Path, name: str, source: Path | None = None) -> Path | None:
    """Return a self-contained library file suitable for hashing, reading and publishing."""
    source = source or _source(directory, name)
    if source is None:
        return None
    path = source
    chain = {}
    versions = []
    paths = set()
    while name:
        if name in chain:
            raise ValueError(f"cyclic symbol inheritance in {directory}: {name}")
        version, symbols = _member(path, file_revision(path))
        block, parent = symbols[name]
        chain[name] = block
        versions.append(version)
        paths.add(path)
        name = parent
        if name and name not in symbols:
            path = _source(directory, name)
            if path is None:
                return None
    if len(paths) == 1:
        return source

    # Existing callers publish and rebind a single file. Pack just the referenced
    # lineage, parent first, when KiCad stores its definitions in separate files.
    definitions = "\n".join(reversed(chain.values()))
    content = f'(kicad_symbol_lib (version {max(versions)}) (generator kicad_auto)\n{definitions}\n)\n'
    packed = Path.home() / ".kicad-auto/cache/symbol-lineages" / f"{sha256_hex(content)}.kicad_sym"
    if not packed.is_file():
        write_text_atomic(packed, content)
    return packed
