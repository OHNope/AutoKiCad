"""Primitives that drifted apart in private copies must stay single-sourced.

Copies of the same rule once disagreed about pad rotation, polygon boundaries, collinearity
tolerance, union-find joins and whether a JSON write was crash safe; each disagreement was a gate
that did not check what the router or KiCad does.  The owners are:

* ``core.hash_utils`` -- every digest and ``component_binding_key``;
* ``core.fileio`` -- atomic writes, JSON object reads and path containment;
* ``core.geometry`` -- planar predicates, pad world geometry and ``DisjointSet``;
* ``sch.schematic.point_key`` -- schematic coordinate keys;
* ``core.sexpr_lite`` -- S-expression reading, writing and node access.

A new private definition with one of these names, or a hand-rolled ``find``/``union`` pair, fails
here; import the owner instead.  The scan walks every subpackage; owners are excluded by path.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "kicad-auto-mcp" / "src" / "kicad_auto_mcp"
OWNERS = {"core/hash_utils.py", "core/fileio.py", "core/geometry.py", "sch/schematic.py",
          "core/sexpr_lite.py"}
# Run by KiCad's own Python, which cannot import this package.
STANDALONE = {"core/pcbnew_zone_fill.py", "pcb/pcb_render_extract.py"}
SUBPACKAGES = {"core", "sch", "pcb", "runtime", "tools"}
PRIMITIVE_NAME = re.compile(
    r"^_*(sha256|sha256_file|sha256_bytes|file_sha256|hash_file|hash_bytes|canonical_sha256|canonical_json|expected_hash|bare_digest|normalize_hash|hash_equal"
    r"|write_json|write_json_atomic|atomic_write|write_atomic|atomic_json|atomic_replace"
    r"|point_in_polygon|point_on_segment|on_segment|point_segment_distance|seg_distance"
    r"|segments?_intersect|segment_distance|segment_segment_distance|pad_rect|pad_world_size"
    r"|pad_world_half_extents|pad_board_bbox|point_key|union_find|component_binding_key"
    r"|inside|under|is_within|parse_sexpr|unescape_string|child|children|tag)$"
)


def _sources() -> dict[str, Path]:
    """Every scanned file by its path relative to the package (skill scripts: to the repository)."""
    package = {path.relative_to(PACKAGE).as_posix(): path for path in PACKAGE.rglob("*.py")
               if "__pycache__" not in path.parts}
    scripts = {path.relative_to(ROOT).as_posix(): path
               for path in (ROOT / "skills").glob("*/scripts/*.py")
               if "datasheets" not in path.parts}  # vendored, deliberately standalone
    return dict(sorted({**package, **scripts}.items()))


def test_the_scan_covers_every_subpackage() -> None:
    subpackages = {path.parent.name for path in PACKAGE.glob("*/__init__.py")}
    scanned = {name.split("/")[0] for name, path in _sources().items()
               if path.parent.parent == PACKAGE}
    assert SUBPACKAGES <= subpackages == scanned
    assert OWNERS | STANDALONE <= set(_sources())


def _violations() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for name, path in _sources().items():
        if name in OWNERS | STANDALONE:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if PRIMITIVE_NAME.match(node.name):
                found.add((name, node.name))
            nested = {child.name for child in ast.walk(node)
                      if isinstance(child, ast.FunctionDef) and child is not node}
            if {"find", "union"} <= nested:
                found.add((name, f"{node.name}:find/union"))
    return found


def test_shared_primitives_have_one_definition() -> None:
    assert _violations() == set()


def test_net_rail_names_are_spelled_only_in_net_names() -> None:
    """Fifteen private rail/ground name lists once classified the same net differently
    (VBUS power here, signal there); net_names is the one place a rail spelling lives."""
    offenders = []
    for name, path in _sources().items():
        if name == "core/net_names.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                      if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                                           ast.ClassDef))
                      and node.body and isinstance(node.body[0], ast.Expr)}
        offenders += [f"{name}:{node.lineno}" for node in ast.walk(tree)
                      if isinstance(node, ast.Constant) and isinstance(node.value, str)
                      and id(node) not in docstrings and re.search(r"\bA?GND\b|AGND", node.value)
                      and re.search(r"AGND|DGND|PGND", node.value)]
    assert offenders == []


def test_digests_have_one_spelling() -> None:
    """Digests were once stored bare in the PCB pipeline and prefixed everywhere else, and a
    dozen readers stripped or added ``sha256:`` to compare them.  Every stored or compared
    digest is now ``sha256:<hex>``; only hash_utils converts, and only to name files."""
    # Stripping the prefix, or adding it to a value that may already carry it, is how a bare
    # digest leaked back in and how a helper's output got prefixed twice.
    spelled = re.compile(r"""(removeprefix|startswith|split|replace)\(\s*["']sha256:"""
                         r"""|f["']sha256:\{(?!hashlib)|["']sha256:["'] *\+ *(?![ "']|hashlib|digest\.hex)""")
    offenders = [f"{name}:{number}" for name, path in _sources().items()
                 if name != "core/hash_utils.py" and name not in STANDALONE
                 for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if spelled.search(line)]
    assert offenders == []


def test_a_bare_digest_is_rejected_rather_than_normalized() -> None:
    from kicad_auto_mcp.core.hash_utils import file_sha256, require_digest
    from kicad_auto_mcp.core.snapshot_refs import snapshot_matches

    digest = file_sha256(Path(__file__))
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    bare = digest.split(":", 1)[1]
    with pytest.raises(ValueError):
        require_digest(bare)
    with pytest.raises(ValueError):
        snapshot_matches(digest, bare)
    assert snapshot_matches(digest, digest)
