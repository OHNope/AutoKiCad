"""The package import graph: acyclic, layered by subpackage, and every intra-package import at
module top level.

A function-local import is how a layering inversion hides: the module that "cannot" import its
dependency at top level is the one sitting at the wrong layer.  This walks every module's AST,
nested imports included, so a new cycle, an upward import or a new deferred import fails here
instead of at server startup.
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "kicad_auto_mcp"

#: Subpackages from the bottom layer up; a module may import only its own layer or a lower one.
LAYERS = ("core", "sch", "pcb", "app", "runtime", "tools")

#: The only modules outside a subpackage: the entry points and the assembly that imports them all.
TOP_LEVEL = {"_skill_runtime", "api", "server", "tool_cli", "tool_registry"}

#: ``(importer, imported)`` pairs allowed to import below module top level, with the reason.
NESTED_IMPORT_ALLOWLIST: dict[tuple[str, str], str] = {}


def _modules() -> dict[str, Path]:
    return {".".join(path.relative_to(PACKAGE).with_suffix("").parts): path
            for path in PACKAGE.rglob("*.py") if path.name != "__init__.py"}


def _targets(importer: str, node: ast.AST, modules: set[str]) -> list[str]:
    if isinstance(node, ast.ImportFrom):
        if node.level:
            base = importer.split(".")[:-1]
            base = base[:len(base) - (node.level - 1)]
        elif (node.module or "").split(".")[0] == "kicad_auto_mcp":
            base = []
        else:
            return []
        module = (node.module or "").split(".")
        if not node.level:
            module = module[1:]
        prefix = ".".join(base + [part for part in module if part])
        names = [prefix] + [f"{prefix}.{a.name}" if prefix else a.name for a in node.names]
    elif isinstance(node, ast.Import):
        names = [a.name.removeprefix("kicad_auto_mcp.") for a in node.names
                 if a.name.startswith("kicad_auto_mcp.")]
    else:
        return []
    return [name for name in names if name in modules]


def _import_graph() -> tuple[dict[str, set[str]], list[tuple[str, str, int]]]:
    paths = _modules()
    graph: dict[str, set[str]] = {name: set() for name in paths}
    nested: list[tuple[str, str, int]] = []
    for name, path in paths.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        top_level = {id(node) for node in tree.body}
        for node in ast.walk(tree):
            for target in _targets(name, node, set(paths)):
                graph[name].add(target)
                if id(node) not in top_level:
                    nested.append((name, target, node.lineno))
    return graph, nested


def _find_cycle(graph: dict[str, set[str]]) -> list[str] | None:
    state: dict[str, int] = {}  # 1 = on the DFS stack, 2 = finished
    for root in sorted(graph):
        if root in state:
            continue
        stack = [(root, iter(sorted(graph[root])))]
        path = [root]
        state[root] = 1
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                state[node] = 2
                stack.pop()
                path.pop()
            elif state.get(child) == 1:
                return path[path.index(child):] + [child]
            elif child not in state:
                state[child] = 1
                stack.append((child, iter(sorted(graph[child]))))
                path.append(child)
    return None


def _layer(module: str) -> int:
    return LAYERS.index(module.split(".")[0]) if "." in module else len(LAYERS)


def test_package_import_graph_is_acyclic() -> None:
    graph, _ = _import_graph()
    assert len(graph) > 100, f"package not found at {PACKAGE}"
    cycle = _find_cycle(graph)
    assert cycle is None, "import cycle: " + " -> ".join(cycle or [])


def test_modules_live_in_a_layer_and_import_only_downwards() -> None:
    graph, _ = _import_graph()
    stray = sorted(name for name in graph
                   if ("." in name and name.split(".")[0] not in LAYERS)
                   or ("." not in name and name not in TOP_LEVEL))
    assert not stray, "put the module in one of the subpackages " + ", ".join(LAYERS) + ": " + ", ".join(stray)
    upward = sorted(f"{importer} imports {imported}" for importer, targets in graph.items()
                    for imported in targets if _layer(imported) > _layer(importer))
    assert not upward, "move the shared piece down a layer instead: " + "; ".join(upward)


def test_intra_package_imports_are_module_top_level() -> None:
    _, nested = _import_graph()
    offenders = [f"{importer}.py:{line} imports {imported}"
                 for importer, imported, line in nested
                 if (importer, imported) not in NESTED_IMPORT_ALLOWLIST]
    assert not offenders, "move the dependency to the right layer instead: " + "; ".join(offenders)


def test_intra_package_imports_name_existing_modules() -> None:
    """2026-11-02: a nested import of a module moved by the layer split pointed nowhere and only
    failed when the code path ran; the graph above drops such imports silently."""
    paths = _modules()
    packages = {".".join(path.parent.relative_to(PACKAGE).parts)
                for path in PACKAGE.rglob("__init__.py")}
    dangling = []
    for name, path in paths.items():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level:
                base = name.split(".")[:-1]
                base = base[:len(base) - (node.level - 1)]
            elif (node.module or "").split(".")[0] == "kicad_auto_mcp":
                base = []
            else:
                continue
            module = [part for part in (node.module or "").split(".") if part]
            prefix = ".".join(base + (module if node.level else module[1:]))
            if prefix not in paths and prefix not in packages:
                dangling.append(f"{name}.py:{node.lineno} imports {prefix}")
    assert not dangling, "; ".join(dangling)
