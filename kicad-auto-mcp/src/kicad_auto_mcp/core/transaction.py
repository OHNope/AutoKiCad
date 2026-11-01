"""Journaled commit of a file set under one root, and recovery after a killed process.

The order is fixed: copy what will be replaced into ``.txn/<operation_id>/before``, write the
journal, write every file, and write the commit file last.  Replacing the commit file is the
commit point.  Recovery reads the journal: when the commit file already holds what the journal
expected, the operation committed and only the journal goes; otherwise every file is put back.

What this guarantees: an exception leaves the root as it was, and a killed process leaves it
recoverable to before or after the commit.  It does not order fsyncs, so it promises nothing
across a power loss.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from .errors import KicadAutoError
from .fileio import write_bytes_atomic, write_json_atomic
from .hash_utils import file_sha256, sha256_ref

TXN_DIR = ".txn"
JOURNAL = "journal.json"
RECOVERY_REQUIRED = "recovery_required.json"
JOURNAL_SCHEMA = "file_set_journal.v1"


def staging_dir(root: Path, operation_id: str) -> Path:
    """Scratch space for one operation; never part of the committed file set."""
    path = root / TXN_DIR / operation_id / "stage"
    path.mkdir(parents=True, exist_ok=True)
    return path


def discard(root: Path, operation_id: str) -> None:
    shutil.rmtree(root / TXN_DIR / operation_id, ignore_errors=True)


def _relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def commit_files(root: Path, operation_id: str, writes: list[tuple[Path, bytes]],
                 commit: tuple[Path, bytes]) -> None:
    """Write ``writes`` then ``commit`` under ``root`` as one recoverable unit."""
    root = root.resolve()
    before = root / TXN_DIR / operation_id / "before"
    before.mkdir(parents=True, exist_ok=True)
    entries = []
    for index, (path, _data) in enumerate([*writes, commit]):
        relative = _relative(root, path)
        backup = None
        if path.is_file():
            backup = f"{index:04d}"
            shutil.copy2(path, before / backup)
        entries.append({"path": relative, "backup": backup})
    journal = {"schema_version": JOURNAL_SCHEMA, "operation_id": operation_id,
               "entries": entries, "commit_path": _relative(root, commit[0]),
               "commit_sha256": sha256_ref(commit[1])}
    write_json_atomic(root / TXN_DIR / JOURNAL, journal)
    try:
        for path, data in writes:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(path, data)
        write_bytes_atomic(commit[0], commit[1])
    except BaseException as exc:
        _roll_back(root, journal)
        raise KicadAutoError("commit_failed", f"the commit could not be written: {exc}",
                             operation_id=operation_id) from exc
    (root / TXN_DIR / JOURNAL).unlink()
    discard(root, operation_id)


def _roll_back(root: Path, journal: dict) -> None:
    before = root / TXN_DIR / str(journal["operation_id"]) / "before"
    for entry in journal["entries"]:
        target = root / entry["path"]
        if entry["backup"] is None:
            target.unlink(missing_ok=True)
        else:
            write_bytes_atomic(target, (before / entry["backup"]).read_bytes())
    (root / TXN_DIR / JOURNAL).unlink(missing_ok=True)
    discard(root, str(journal["operation_id"]))


def recover(root: Path) -> str | None:
    """Finish or undo an interrupted commit; returns ``committed``, ``rolled_back`` or None.

    A root whose recovery failed once stays refused until it is repaired by hand.
    """
    root = root.resolve()
    marker = root / TXN_DIR / RECOVERY_REQUIRED
    if marker.is_file():
        raise KicadAutoError("workspace_recovery_required",
                             "an interrupted commit could not be recovered; repair by hand",
                             root=str(root), marker=str(marker))
    path = root / TXN_DIR / JOURNAL
    if not path.is_file():
        return None
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
        if journal.get("schema_version") != JOURNAL_SCHEMA:
            raise ValueError(f"unknown journal schema {journal.get('schema_version')!r}")
        commit = root / journal["commit_path"]
        if commit.is_file() and file_sha256(commit) == journal["commit_sha256"]:
            path.unlink()
            discard(root, str(journal["operation_id"]))
            return "committed"
        _roll_back(root, journal)
        return "rolled_back"
    except Exception as exc:
        write_json_atomic(marker, {"error": str(exc)[:500]})
        raise KicadAutoError("workspace_recovery_required",
                             f"an interrupted commit could not be recovered: {exc}",
                             root=str(root)) from exc
