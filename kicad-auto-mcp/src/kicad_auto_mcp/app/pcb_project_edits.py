"""Journaled writes to a board and its project files (rules, stackup, layer count).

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
from ..pcb.pcb_via_tier_settlement import settle_via_tiers
from ..pcb.pcb_user_confirmations import confirmation_project
from ..pcb.pcb_fine_via_confirmations import record_fine_via_confirmation
from ..pcb.pcb_routing_gates import fine_via_apply_operation
from .context import RequestContext, bind_target, mutation

#: Where the receipt of a project-file write lives, relative to the project.
RECEIPTS = Path(".kicad-auto") / "apply-receipts"


def commit_project_files(ctx: RequestContext, operation: str, board: Path,
                         files: dict[str, tuple[Path, bytes, bytes]], *, dry_run: bool,
                         detail: dict[str, Any], settle_for_board_sha256: str | None = None) -> ApplyOutcome:
    """Commit ``files`` (state name -> (path, bytes read, new bytes)) for ``board``'s project."""
    root = board.parent
    project = bind_target(ctx, confirmation_project(board))
    unchanged = all(before == after for _, before, after in files.values())
    if settle_for_board_sha256 is None and (dry_run or unchanged):
        return _project_outcome(ctx, operation, board, files, dry_run, detail)
    with mutation(ctx, project, root):
        for name, (path, before, _after) in files.items():
            if not path.is_file() or file_sha256(path) != sha256_ref(before):
                raise KicadAutoError("stale_snapshot", f"The {name} changed while preparing the write.", file=name)
        if settle_for_board_sha256 is not None:
            if file_sha256(board) != settle_for_board_sha256:
                raise KicadAutoError("stale_snapshot", "The board changed while preparing the write.", file="board")
            settlement = settle_via_tiers(board, {".kicad_pro": files["project_rules"][2]}, None,
                                          requested=False)
            if settlement:
                files = dict(files)
                dru = board.with_suffix(".kicad_dru")
                before = dru.read_bytes() if dru.exists() else None
                if settlement.dru != (before or b""):
                    files["custom_rules"] = (dru, before, settlement.dru)
                path, data = settlement.ledger
                files["artifact"] = (path, path.read_bytes() if path.exists() else None, data)
                detail = {**detail, "via_tier_settlement": settlement.receipt}
        return _project_outcome(ctx, operation, board, files, dry_run, detail)


def _project_outcome(ctx: RequestContext, operation: str, board: Path,
                     files: dict[str, tuple[Path, bytes | None, bytes]], dry_run: bool,
                     detail: dict[str, Any]) -> ApplyOutcome:
    project = board.parent
    subject = SubjectRef(kind="pcb_board", identity={"board": str(board)},
                         state={name: sha256_ref(before) for name, (_, before, _) in files.items()
                                if before is not None})
    effects = Effects(written=[WrittenState(name=name,
                                            before=sha256_ref(before) if before is not None else None,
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


def confirm_fine_via_use(ctx: RequestContext, board: Path, reason: str,
                         reference: str | None, nets: list[str] | None) -> dict[str, Any]:
    project = bind_target(ctx, confirmation_project(board))
    with mutation(ctx, project, board.parent):
        op = fine_via_apply_operation(board)
        return {**record_fine_via_confirmation(board, reason, reference, nets), "apply_operation": op}
