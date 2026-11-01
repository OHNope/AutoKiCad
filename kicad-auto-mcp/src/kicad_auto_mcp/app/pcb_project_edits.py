"""Writes to a board and its project files outside any workspace (rules, stackup, layer count).

The caller computes the new bytes from the files it read; this commits them under the project's
writer lock as one journaled file set, refusing when a file moved since it was read.  The receipt
is the commit file, so a crash leaves either every file or none.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.fileio import json_text
from ..core.hash_utils import file_sha256, sha256_ref
from ..core.outcome import (ApplyOutcome, ArtifactRef, Effects, SubjectRef, ValidationReport,
                            WrittenState)
from ..core.transaction import commit_files
from .context import RequestContext, bind_target, mutation

#: Where the receipt of a project-file write lives, relative to the project.
RECEIPTS = Path(".kicad-auto") / "apply-receipts"


def commit_project_files(ctx: RequestContext, operation: str, board: Path,
                         files: dict[str, tuple[Path, bytes, bytes]], *, dry_run: bool,
                         detail: dict[str, Any]) -> ApplyOutcome:
    """Commit ``files`` (state name -> (path, bytes read, new bytes)) for ``board``'s project."""
    project = bind_target(ctx, board.parent)
    subject = SubjectRef(kind="pcb_board", identity={"board": str(board)},
                         state={name: sha256_ref(before) for name, (_p, before, _a) in files.items()})
    effects = Effects(written=[WrittenState(name=name, before=sha256_ref(before),
                                            after=sha256_ref(after))
                               for name, (_path, before, after) in files.items()],
                      operations={operation: 1})
    changed = {name: entry for name, entry in files.items() if entry[1] != entry[2]}
    empty = ValidationReport(policy_id=f"pcb.project.{operation}")
    if not changed:
        return ApplyOutcome(operation=operation, operation_id=ctx.operation_id, subject=subject,
                            status="no_change", complete=True, validation=empty,
                            effects=effects, detail=detail)
    if dry_run:
        return ApplyOutcome(operation=operation, operation_id=ctx.operation_id, subject=subject,
                            status="previewed", complete=True, validation=empty,
                            effects=effects, detail=detail)
    with mutation(ctx, project, project):
        for name, (path, before, _after) in files.items():
            if not path.is_file() or file_sha256(path) != sha256_ref(before):
                raise KicadAutoError("stale_snapshot", f"the {name} changed while the write was "
                                     "prepared; nothing was written", file=name)
        receipt_path = project / RECEIPTS / f"{ctx.operation_id}.json"
        receipt = {"schema_version": "project_apply_receipt.v1", "operation": operation,
                   "operation_id": ctx.operation_id, "board": str(board),
                   "effects": effects.model_dump(mode="json")}
        receipt_bytes = json_text(receipt).encode("utf-8")
        commit_files(project, ctx.operation_id,
                     [(path, after) for path, _before, after in changed.values()],
                     (receipt_path, receipt_bytes))
    relative = receipt_path.relative_to(project).as_posix()
    return ApplyOutcome(
        operation=operation, operation_id=ctx.operation_id, subject=subject,
        after=SubjectRef(kind="pcb_board", identity=subject.identity,
                         state={name: sha256_ref(after) for name, (_p, _b, after) in files.items()}),
        status="committed", complete=True, validation=empty, effects=effects,
        receipt=ArtifactRef(artifact_id=f"artifact:{relative}", path=relative,
                            sha256=sha256_ref(receipt_bytes),
                            schema_version="project_apply_receipt.v1"),
        detail=detail)
