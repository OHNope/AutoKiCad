"""The git provider: every git subprocess the package runs goes through here."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from .errors import ProviderUnavailable


def git(root: Path, *args: str, timeout_s: float = 60,
        text: bool = True) -> subprocess.CompletedProcess:
    """Run ``git -C root args`` and return the completed process, whatever its exit code."""
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=text,
                              timeout=timeout_s, check=False)
    except FileNotFoundError as exc:
        raise ProviderUnavailable("git", "git executable was not found on PATH",
                                  reason_code="provider_missing") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProviderUnavailable("git", f"git {' '.join(args)} could not run: {exc}",
                                  reason_code="provider_failed") from exc


def git_output(root: Path, *args: str) -> str:
    """The trimmed stdout of a git command that must succeed."""
    result = git(root, *args)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown Git error"
        raise ProviderUnavailable("git", f"git {' '.join(args)} failed: {detail}",
                                  reason_code="provider_failed", returncode=result.returncode)
    return result.stdout.strip()


def git_show(root: Path, ref: str, relative: str) -> bytes | None:
    """``relative`` (to ``root``) as committed at ``ref``, or None when it is not there."""
    shown = git(root, "show", f"{ref}:./{relative}", text=False)
    return shown.stdout if shown.returncode == 0 else None


def git_location(root: Path) -> dict[str, Any]:
    """The project's absolute path, branch and worktree root (None outside a repository)."""
    root = Path(root).resolve()
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    top = git(root, "rev-parse", "--show-toplevel")
    return {"project_root": str(root),
            "git_branch": branch.stdout.strip() if branch.returncode == 0 else None,
            "git_worktree": top.stdout.strip() if top.returncode == 0 else None}


def git_paths_changed(root: Path, paths: list[Path]) -> bool:
    """Whether any of ``paths`` differs from the index or is untracked."""
    return bool(git_output(root, "status", "--porcelain", "--", *(str(path) for path in paths)))
