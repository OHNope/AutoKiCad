"""Workspace lifecycle writes that are not board patches: checkpoints and active publication.

Both run under the project's writer lock after recovery, like every apply.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..pcb.pcb_lifecycle import (checkpoint_workspace, publish_candidate_to_active,
                                 publish_generation_bundle)
from .context import RequestContext, bind_target, mutation
from .pcb_apply import workspace_project


def _locked_root(ctx: RequestContext, workspace: Path) -> tuple[Path, Path]:
    root = Path(workspace).expanduser().resolve()
    identity = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    return root, bind_target(ctx, workspace_project(identity))


def checkpoint(ctx: RequestContext, workspace: Path, checkpoint_id: str | None,
               review_vector: dict[str, Any] | None, dry_run: bool) -> dict[str, Any]:
    root, project = _locked_root(ctx, workspace)
    with mutation(ctx, project, root):
        return checkpoint_workspace(root, checkpoint_id, review_vector, dry_run,
                                    operation_id=ctx.operation_id)


def publish_to_active(ctx: RequestContext, workspace: Path, review_manifest: Path, *,
                      expected_candidate_sha256: str | None,
                      expected_active_sha256: str | None, confirmation_id: str | None,
                      dry_run: bool, include_project_rules: bool) -> dict[str, Any]:
    root, project = _locked_root(ctx, workspace)
    with mutation(ctx, project, root, project):
        return publish_candidate_to_active(
            root, review_manifest, expected_candidate_sha256, expected_active_sha256,
            confirmation_id, dry_run, include_project_rules=include_project_rules)


def publish_bundle(ctx: RequestContext, workspace: Path, review_manifest: Path, *,
                   expected_candidate_sha256: str | None, dry_run: bool) -> dict[str, Any]:
    """Publish a generation bundle under the lock; the result carries the ``release`` verdict."""
    root, project = _locked_root(ctx, workspace)
    with mutation(ctx, project, root):
        return publish_generation_bundle(root, review_manifest, expected_candidate_sha256,
                                         dry_run, operation_id=ctx.operation_id)
