"""The request context every application service takes first, and the mutation boundary.

A context names the operation and, when the caller is bound to one project (a tracked workflow,
an explicit CLI project), that project.  ``mutation`` takes the project's writer lock and
finishes any interrupted commit under the roots it will write before anything else runs.  It also
reports the project and roots to the demo recorder, which records the call's frame on return.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from ..core.demo_recording import note_write_roots
from ..core.errors import KicadAutoError
from ..core.transaction import recover
from ..core.writer_lock import writer_lock


@dataclass(frozen=True)
class RequestContext:
    operation_id: str
    project_root: Path | None = None


def new_context(project_root: Path | str | None = None,
                operation_id: str | None = None) -> RequestContext:
    return RequestContext(operation_id=operation_id or f"op-{uuid.uuid4().hex[:16]}",
                          project_root=Path(project_root).expanduser().resolve()
                          if project_root is not None else None)


def bind_target(ctx: RequestContext, target_project: Path) -> Path:
    """The project a request writes; refused when the context is bound to another one."""
    target = Path(target_project).expanduser().resolve()
    if ctx.project_root is not None and ctx.project_root != target:
        raise KicadAutoError("target_outside_project",
                             "the target belongs to a different project than this request",
                             bound_project=str(ctx.project_root), target_project=str(target))
    return target


@contextmanager
def mutation(ctx: RequestContext, project_root: Path, *roots: Path) -> Iterator[None]:
    note_write_roots(project_root, *roots)
    with writer_lock(project_root, ctx.operation_id):
        for root in roots:
            recover(root)
        yield
