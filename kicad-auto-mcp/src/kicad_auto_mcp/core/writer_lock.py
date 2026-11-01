"""One writer per project: a cross-process exclusive lock on ``<project>/.kicad-auto/writer.lock``.

A second writer fails at once with ``writer_busy`` naming the owner; nothing waits.  A nested
mutation in the same context reuses the lock it already holds.  The lock keeps kicad-auto
writers apart only: KiCad and editors do not take it, so the hash preconditions stay.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

from .errors import KicadAutoError

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_HELD: ContextVar[frozenset[Path]] = ContextVar("writer_locks_held", default=frozenset())


def lock_path(project_root: Path) -> Path:
    return Path(project_root).expanduser().resolve() / ".kicad-auto" / "writer.lock"


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _owner(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}


@contextmanager
def writer_lock(project_root: Path, operation_id: str) -> Iterator[None]:
    """Hold the project's writer lock for one operation (re-entrant within one context)."""
    path = lock_path(project_root)
    held = _HELD.get()
    if path in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if not _try_lock(fd):
            owner = _owner(path)
            raise KicadAutoError("writer_busy", "another kicad-auto writer holds this project",
                                 project_root=str(path.parent.parent),
                                 owner_operation_id=owner.get("operation_id"),
                                 owner_pid=owner.get("pid"))
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, json.dumps({"operation_id": operation_id, "pid": os.getpid()}).encode())
        token = _HELD.set(held | {path})
        try:
            yield
        finally:
            _HELD.reset(token)
            _unlock(fd)
    finally:
        os.close(fd)
