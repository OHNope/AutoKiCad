"""Locating and opening a PCB generation workspace from its ``workspace.json`` manifest."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.hash_utils import file_sha256

MANIFEST_SCHEMA = "pcb_generation_workspace.v2"


def workspace_root(workspace: Path | str) -> Path:
    """The resolved root of an existing workspace; a path without ``workspace.json`` is refused
    with ``workspace_not_found`` (a relative path resolves against the server's directory)."""
    raw = Path(workspace).expanduser()
    root = raw.resolve()
    if not (root / "workspace.json").is_file():
        raise KicadAutoError(
            "workspace_not_found", f"{root} holds no workspace.json" + (
                f"; the relative path {raw} resolved against the server's working directory, "
                "pass an absolute workspace_path" if not raw.is_absolute() else ""),
            workspace_path=str(workspace))
    return root


def open_workspace(workspace: Path) -> tuple[Path, dict[str, Any], Path]:
    """A workspace's root, manifest and candidate board, for a transaction on the candidate.

    Refuses an unsupported manifest and a candidate that changed outside the workspace's own
    writes; every mutation starts here.
    """
    root = workspace_root(workspace)
    manifest = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != MANIFEST_SCHEMA:
        raise ValueError("unsupported workspace manifest")
    candidate = root / manifest["candidate_board"]["path"]
    if file_sha256(candidate) != manifest["candidate_board"]["sha256"]:
        raise ValueError("candidate board is stale relative to workspace manifest")
    return root, manifest, candidate


def workspace_of(board: Path) -> tuple[Path, dict[str, Any]] | None:
    """The workspace whose candidate ``board`` is, or ``None`` for any other board.

    A candidate edited outside the workspace's own writes is refused here, exactly as the apply
    would refuse it, so a plan is never solved against a board the workspace no longer vouches for.
    """
    manifest_path = board.parent / "workspace.json"
    if not manifest_path.is_file():
        return None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    reference = manifest.get("candidate_board") if isinstance(manifest, dict) else None
    if not isinstance(reference, dict) or \
            (board.parent / str(reference.get("path", ""))).resolve() != board:
        return None
    root, manifest, _candidate = open_workspace(board.parent)
    return root, manifest
