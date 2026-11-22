"""The schematic write protocol: stage a copy with its project files, commit it under the journal.

The staged copy sits under ``<project>/.txn/<operation_id>/stage`` beside the project's
``.kicad_pro`` and library tables, so netlist, ERC and library resolution see what they would see
in place.  The schematic itself is the commit file: replacing it is the commit point.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from ..core.library_tables import rebase_project_library_tables
from ..core.transaction import commit_files, staging_dir
from .footprint_pad_roles import MANIFEST_RELATIVE_PATH


def stage_schematic(project: Path, schematic: Path, operation_id: str) -> Path:
    stage = staging_dir(project, operation_id)
    staged = stage / schematic.name
    shutil.copy2(schematic, staged)
    for sibling in schematic.parent.glob("*.kicad_pro"):
        shutil.copy2(sibling, stage / sibling.name)
    rebase_project_library_tables(schematic.parent, stage)
    manifest = schematic.parent / MANIFEST_RELATIVE_PATH
    if manifest.is_file():
        staged_manifest = stage / MANIFEST_RELATIVE_PATH
        staged_manifest.parent.mkdir()
        shutil.copy2(manifest, staged_manifest)
    return staged


def commit_schematic(project: Path, schematic: Path, staged: Path, operation_id: str,
                     records: list[tuple[Path, bytes]]) -> None:
    """Write ``records`` (write receipts) then the schematic, which is the commit point."""
    commit_files(project, operation_id, records, (schematic, staged.read_bytes()))
