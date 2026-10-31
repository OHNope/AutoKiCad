"""Which source build this process executes, and whether the checkout still matches it.

The package is installed editable, so every process imports the live working tree.  A
``git rev-parse HEAD`` taken when a tool runs therefore names whatever the checkout points at
*now*, not the code the process loaded: a long-lived MCP server keeps running the build it
started with while HEAD moves on, and an in-process caller may import a tree with uncommitted
edits from a concurrent session.  :func:`capture_build` pins the identity once, as early as the
entry points can call it, and :func:`compare_to_expected` tells a caller whether the executing
sources differ from a build it recorded earlier.
"""

from __future__ import annotations

import os
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

from .. import __version__


SOURCE_ROOT = Path(__file__).resolve().parents[4]
# Paths whose contents decide what a tool call executes.  Docs, skills and tests can change
# freely without making a build "dirty".
EXECUTED_PATHS = (
    "kicad-auto-mcp/src",
    "kicad-auto-mcp/pyproject.toml",
    "kicad-auto-mcp/uv.lock",
    "Cargo.toml",
    "Cargo.lock",
    "routing-engine/src",
    "routing-engine/Cargo.toml",
    "routing-review/src",
    "routing-review/Cargo.toml",
)
_GIT_TIMEOUT_S = 10

_captured: dict[str, Any] | None = None


def _git(*args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(SOURCE_ROOT), *args], capture_output=True,
                                text=True, timeout=_GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _changed_paths(lines: str | None) -> list[str] | None:
    if lines is None:
        return None
    return sorted({line.strip() for line in lines.splitlines() if line.strip()})


def _untracked_paths() -> list[str] | None:
    return _changed_paths(_git("ls-files", "--others", "--exclude-standard", "--",
                               *EXECUTED_PATHS))


def probe_build() -> dict[str, Any]:
    """Read the checkout as it is right now."""
    configured = os.environ.get("KICAD_AUTO_MCP_GIT_SHA")
    head = _git("rev-parse", "HEAD")
    modified = _changed_paths(_git("diff", "HEAD", "--name-only", "--", *EXECUTED_PATHS))
    untracked = _untracked_paths()
    dirty_paths = (None if modified is None or untracked is None
                   else sorted(set(modified) | set(untracked)))
    return {
        "version": __version__,
        "git_sha": configured or (head.strip() if head else None),
        "git_sha_source": "env:KICAD_AUTO_MCP_GIT_SHA" if configured else "git",
        "dirty": None if dirty_paths is None else bool(dirty_paths),
        "dirty_paths": dirty_paths,
        "source_root": str(SOURCE_ROOT),
    }


def capture_build() -> dict[str, Any]:
    """Pin and return this process's build identity; later calls return the same pin."""
    global _captured
    if _captured is None:
        _captured = probe_build()
    return dict(_captured)


def compare_to_expected(expected: str) -> dict[str, Any]:
    """Compare the executing sources with commit ``expected`` (a full or abbreviated SHA).

    Differences outside :data:`EXECUTED_PATHS` are ignored, so a HEAD that only moved docs or
    skills since ``expected`` still counts as the same build.
    """
    resolved = _git("rev-parse", "--verify", "--quiet", f"{expected}^{{commit}}")
    if not resolved:
        return {"expected_build": expected, "expected_build_resolved": None,
                "matches_expected": False, "differing_paths": None,
                "reason": "expected build is not a commit in this checkout"}
    resolved = resolved.strip()
    changed = _changed_paths(_git("diff", resolved, "--name-only", "--", *EXECUTED_PATHS))
    untracked = _untracked_paths()
    if changed is None or untracked is None:
        return {"expected_build": expected, "expected_build_resolved": resolved,
                "matches_expected": False, "differing_paths": None,
                "reason": "git could not compare the checkout with the expected build"}
    differing = sorted(set(changed) | set(untracked))
    return {"expected_build": expected, "expected_build_resolved": resolved,
            "matches_expected": not differing, "differing_paths": differing}


@lru_cache(maxsize=32)
def executed_code_differs(recorded: str, current: str) -> bool:
    """Whether commits ``recorded`` and ``current`` differ in :data:`EXECUTED_PATHS`.

    A commit that only moved docs, skills or tests is the same build.  When git cannot compare
    the two (a commit is missing from this checkout, say) the builds count as different.
    """
    if recorded == current:
        return False
    changed = _git("diff", "--name-only", recorded, current, "--", *EXECUTED_PATHS)
    return changed is None or bool(changed.strip())
