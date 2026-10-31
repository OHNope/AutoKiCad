"""Safe initialization of blank KiCad projects from KiCad's shipped template."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable

from .pcb_layer_roles import DEFAULT_FOUR_LAYER_ROLES, default_four_layer_board_text
from ..core.hash_utils import file_sha256
from ..core.fileio import write_bytes_atomic
from ..core.kicad_install import shared_support_dirs


_REQUIRED_TOP_LEVEL_KEYS = {
    "board", "boards", "libraries", "meta", "net_settings", "pcbnew", "sheets", "text_variables",
}
_REQUIRED_MAPPING_KEYS = {"board", "libraries", "meta", "net_settings", "pcbnew", "text_variables"}
_REQUIRED_LIST_KEYS = {"boards", "sheets"}
_GIT_AUTHOR_NAME = "kicad-auto"
_GIT_AUTHOR_EMAIL = "kicad-auto@local"
LOCAL_STATE_PATTERN = ".kicad-auto/"


def _default_four_layer_board() -> bytes:
    """Return the blank four-layer board; its stackup is provisional (see pcb_layer_roles)."""
    return default_four_layer_board_text().encode("utf-8")


def _write_new_file_atomically(path: Path, payload: bytes) -> None:
    """Create one previously absent file without exposing a partial write."""
    if path.exists():
        raise FileExistsError(f"refusing to overwrite existing file: {path}")
    write_bytes_atomic(path, payload)


def _run_git(project_root: Path, *args: str) -> str:
    """Run one Git command in a project-local repository."""
    result = subprocess.run(
        ["git", *args], cwd=project_root, capture_output=True, text=True, check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown Git error"
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def _git_worktree_root(project_root: Path) -> Path:
    """Return the enclosing Git worktree root, including a parent monorepo."""
    return Path(_run_git(project_root, "rev-parse", "--show-toplevel")).resolve()


def _scope_pathspec(project_root: Path, repository_root: Path) -> str:
    """Return the repository-relative pathspec for one isolated KiCad project."""
    try:
        relative = project_root.relative_to(repository_root)
    except ValueError as exc:
        raise RuntimeError(
            f"project path is outside its resolved Git worktree: {project_root}"
        ) from exc
    return "." if relative == Path(".") else relative.as_posix()


def ensure_local_state_excluded(project_root: str | Path) -> dict[str, Any]:
    """Keep machine-local ``.kicad-auto/`` out of Git without committing an ignore rule.

    The rule goes in the repository's ``info/exclude``, which is never pushed.  Files
    already tracked stay tracked (Git ignores exclude rules for them); untracking them is
    left to the user because checking out an older commit that still tracks them deletes
    the local copies.
    """
    root = Path(project_root).expanduser().resolve()
    try:
        repository_root = _git_worktree_root(root)
    except RuntimeError:
        return {"status": "no_repository"}
    exclude = Path(_run_git(root, "rev-parse", "--git-path", "info/exclude"))
    if not exclude.is_absolute():
        exclude = (root / exclude).resolve()
    text = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    if LOCAL_STATE_PATTERN in (line.strip() for line in text.splitlines()):
        status = "present"
    else:
        prefix = text if not text or text.endswith("\n") else text + "\n"
        write_bytes_atomic(exclude, (prefix + LOCAL_STATE_PATTERN + "\n").encode("utf-8"))
        status = "added"
    scope = _scope_pathspec(root, repository_root)
    local_state = ".kicad-auto" if scope == "." else f"{scope}/.kicad-auto"
    tracked = _run_git(repository_root, "ls-files", "--", local_state).splitlines()
    result: dict[str, Any] = {"status": status, "exclude_path": str(exclude),
                              "pattern": LOCAL_STATE_PATTERN,
                              "tracked_local_state_files": len(tracked)}
    if tracked:
        result["remediation"] = (
            f"back up {local_state}, then `git rm -r --cached -- {local_state}` and drop it from "
            "unpublished history; checking out a commit that still tracks it deletes the local copy")
    return result


def _has_unrelated_staged_changes(repository_root: Path, scope: str) -> bool:
    """Fail closed rather than committing another subproject's staged work."""
    paths = _run_git(repository_root, "diff", "--cached", "--name-only").splitlines()
    if scope == ".":
        return False
    prefix = scope.rstrip("/") + "/"
    return any(path != scope and not path.startswith(prefix) for path in paths)


def create_git_checkpoint(project_root: str | Path, message: str) -> dict[str, Any]:
    """Commit only one project's changes, even when it lives in a parent monorepo."""
    root = Path(project_root).expanduser().resolve()
    if not message.strip():
        raise ValueError("Git checkpoint message is required")
    repository_root = _git_worktree_root(root)
    scope = _scope_pathspec(root, repository_root)
    if _has_unrelated_staged_changes(repository_root, scope):
        raise RuntimeError(
            "refusing to checkpoint while unrelated staged changes exist in the parent repository"
        )
    local_state = ensure_local_state_excluded(root)
    _run_git(repository_root, "add", "--all", "--", scope)
    if _has_unrelated_staged_changes(repository_root, scope):
        raise RuntimeError(
            "refusing to checkpoint because staging includes another subproject"
        )
    staged = subprocess.run(
        ["git", "diff", "--cached", "--quiet", "--", scope],
        cwd=repository_root, capture_output=True, text=True,
        check=False,
    )
    if staged.returncode == 0:
        return {"success": True, "committed": False, "reason": "no_changes",
                "local_state": local_state}
    if staged.returncode != 1:
        detail = staged.stderr.strip() or staged.stdout.strip() or "unknown Git error"
        raise RuntimeError(f"git diff --cached --quiet failed: {detail}")
    _run_git(
        repository_root, "-c", "user.name=" + _GIT_AUTHOR_NAME,
        "-c", "user.email=" + _GIT_AUTHOR_EMAIL,
        "-c", "commit.gpgSign=false", "commit", "--quiet", "-m", message,
    )
    return {"success": True, "committed": True,
            "commit": _run_git(repository_root, "rev-parse", "HEAD"),
            "repository_root": str(repository_root), "scope": scope, "local_state": local_state}


def commit_project_paths(project_root: Path, paths: list[Path], message: str) -> dict[str, Any]:
    """Commit only ``paths`` (``git commit --only``), whatever else is modified or staged."""
    repository_root = _git_worktree_root(project_root)
    relative = [path.resolve().relative_to(repository_root).as_posix() for path in paths]
    local_state = ensure_local_state_excluded(project_root)
    _run_git(repository_root, "add", "--", *relative)
    _run_git(
        repository_root, "-c", "user.name=" + _GIT_AUTHOR_NAME,
        "-c", "user.email=" + _GIT_AUTHOR_EMAIL, "-c", "commit.gpgSign=false",
        "commit", "--quiet", "--only", "-m", message, "--", *relative,
    )
    return {"success": True, "committed": True,
            "commit": _run_git(repository_root, "rev-parse", "HEAD"),
            "repository_root": str(repository_root),
            "scope": _scope_pathspec(project_root, repository_root),
            "paths": relative, "local_state": local_state}


def initialize_project_git_repository(project_root: str | Path) -> dict[str, Any]:
    """Create the project-local Git repository and its initial rollback point."""
    root = Path(project_root).expanduser().resolve()
    try:
        repository_root = _git_worktree_root(root)
    except RuntimeError:
        repository_root = None
    if repository_root is not None:
        return {"success": True, "initialized": False,
                "checkpoint": {"success": True, "committed": False,
                               "reason": "repository_already_exists",
                               "commit": _run_git(repository_root, "rev-parse", "HEAD")},
                "repository_root": str(repository_root),
                "scope": _scope_pathspec(root, repository_root),
                "local_state": ensure_local_state_excluded(root)}
    _run_git(root, "init", "--quiet")
    checkpoint = create_git_checkpoint(root, "chore: initialize KiCad project")
    return {"success": True, "initialized": True, "checkpoint": checkpoint}


def validate_kicad_project(project_path: str | Path) -> dict[str, Any]:
    """Validate the portable structural minimum of a KiCad project JSON file."""
    project = Path(project_path).expanduser().resolve()
    if project.suffix != ".kicad_pro":
        return {"valid": False, "reason": "project_path_must_end_in_kicad_pro", "path": str(project)}
    if not project.is_file():
        return {"valid": False, "reason": "project_file_not_found", "path": str(project)}
    try:
        value = json.loads(project.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"valid": False, "reason": "invalid_kicad_project_json", "path": str(project), "detail": str(exc)}
    if not isinstance(value, dict):
        return {"valid": False, "reason": "kicad_project_root_must_be_object", "path": str(project)}
    missing = sorted(_REQUIRED_TOP_LEVEL_KEYS - set(value))
    if missing:
        return {"valid": False, "reason": "kicad_project_required_sections_missing", "path": str(project),
                "missing_sections": missing}
    wrong_mappings = sorted(key for key in _REQUIRED_MAPPING_KEYS if not isinstance(value.get(key), dict))
    wrong_lists = sorted(key for key in _REQUIRED_LIST_KEYS if not isinstance(value.get(key), list))
    if wrong_mappings or wrong_lists:
        return {"valid": False, "reason": "kicad_project_required_sections_invalid", "path": str(project),
                "mapping_sections": wrong_mappings, "list_sections": wrong_lists}
    meta = value["meta"]
    if not isinstance(meta.get("filename"), str) or not isinstance(meta.get("version"), int):
        return {"valid": False, "reason": "kicad_project_meta_is_missing_or_invalid", "path": str(project)}
    if meta["filename"] != project.name:
        return {"valid": False, "reason": "kicad_project_meta_filename_mismatch", "path": str(project),
                "expected": project.name, "actual": meta["filename"]}
    return {"valid": True, "path": str(project), "project_format_version": meta["version"],
            "filename": meta["filename"], "sections": sorted(_REQUIRED_TOP_LEVEL_KEYS)}


def _template_candidates() -> Iterable[Path]:
    configured = os.environ.get("KICAD_TEMPLATE_DIR")
    if configured:
        yield Path(configured).expanduser() / "kicad.kicad_pro"
    for support in shared_support_dirs():
        yield support / "template/kicad.kicad_pro"


def _default_template(template_paths: Iterable[Path] | None = None) -> Path:
    paths = tuple(template_paths) if template_paths is not None else tuple(_template_candidates())
    for candidate in paths:
        if candidate.is_file() and validate_kicad_project(candidate).get("valid"):
            return candidate.resolve()
    searched = [str(path) for path in paths]
    raise FileNotFoundError(f"no valid KiCad blank-project template found; searched: {searched}")


def initialize_kicad_project(project_path: str | Path, *, template_paths: Iterable[Path] | None = None) -> dict[str, Any]:
    """Create a new KiCad project and its default four-layer blank PCB.

    The board's role assignment is ``F.Cu`` signal, ``In1.Cu`` power plane,
    ``In2.Cu`` ground plane, and ``B.Cu`` signal.  Existing boards are never
    touched by this initializer.
    """
    project = Path(project_path).expanduser().resolve()
    if project.suffix != ".kicad_pro":
        raise ValueError("project_path must end in .kicad_pro")
    if project.exists():
        raise FileExistsError(f"refusing to overwrite existing project: {project}")
    if not project.parent.is_dir():
        raise FileNotFoundError(f"project parent directory does not exist: {project.parent}")
    board = project.with_suffix(".kicad_pcb")
    if board.exists():
        raise FileExistsError(f"refusing to overwrite existing board: {board}")
    template = _default_template(template_paths)
    payload = json.loads(template.read_text(encoding="utf-8"))
    payload["meta"]["filename"] = project.name
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        _write_new_file_atomically(project, encoded)
        validation = validate_kicad_project(project)
        if not validation["valid"]:
            raise RuntimeError(f"initialized project failed validation: {validation['reason']}")
        _write_new_file_atomically(board, _default_four_layer_board())
    except Exception:
        # Both files were absent when this operation began.  Roll back only the
        # files this initializer created; an existing user board is rejected
        # before either write starts.
        project.unlink(missing_ok=True)
        board.unlink(missing_ok=True)
        raise
    git = initialize_project_git_repository(project.parent)
    if not git.get("initialized"):
        # Inside an existing repository the generic initializer commits nothing, which left the
        # first phase checkpoint as the new subproject's baseline.  Commit exactly the two files
        # created here; other work in the directory or index is left alone.
        try:
            git["checkpoint"] = commit_project_paths(
                project.parent, [project, board], "chore: initialize KiCad project")
        except Exception as exc:
            git["checkpoint"] = {"success": False, "committed": False,
                                 "error": type(exc).__name__, "message": str(exc)}
    return {"success": True, "changed": True, "project_path": str(project), "template_path": str(template),
            "template_sha256": file_sha256(template),
            "project_sha256": file_sha256(project), "validation": validation,
            "board_path": str(board), "board_sha256": file_sha256(board),
            "stackup": {"kind": "prototype_4layer", "roles": DEFAULT_FOUR_LAYER_ROLES,
                        "manufacturer_profile_required_before_fabrication": True},
            "git": git}
