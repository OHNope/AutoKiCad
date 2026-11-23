#!/usr/bin/env python3
"""Validate a dataset extraction worker's packet (``dataset_extraction_packet.v1``).

The extraction worker reads the finished run's design files and artifacts, writes case drafts
(``dataset_case.v1`` without ``case_id``/``split``/dependency hashes; each dependency names the
file it comes from as ``source_path``) to scratch, and returns only this packet: per draft its
scratch path and sha256, so the packet's size does not grow with a case's dependencies.  The
worker runs this validator on its packet before returning; the orchestrator validates it again
at ``settle``, then stores each draft with ``dataset_store.py ingest``; the worker never writes
the dataset.

Usage: ``dataset_extraction_packet.py <packet.json> [<artifact-root>]``.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import dataset_draft_files, file_sha256, validate_dataset_case  # noqa: E402

SCHEMA_VERSION = "dataset_extraction_packet.v1"
STATUS = {"complete", "partial", "blocked", "failed"}
HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_DRAFTS = 24
MAX_BLOCKERS = 24


def validate_packet(packet: object, root: Path | None = None) -> list[str]:
    """Every problem with the packet and the drafts it points to (relative to ``root``)."""
    if not isinstance(packet, dict):
        return ["packet must be an object"]
    errors: list[str] = []
    if packet.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    if packet.get("status") not in STATUS:
        errors.append(f"status must be one of {sorted(STATUS)}")
    drafts = packet.get("case_drafts")
    if not isinstance(drafts, list) or len(drafts) > MAX_DRAFTS:
        return [*errors, f"case_drafts must be a list of at most {MAX_DRAFTS}"]
    blockers = packet.get("blockers", [])
    if not isinstance(blockers, list) or len(blockers) > MAX_BLOCKERS:
        errors.append(f"blockers must be a list of at most {MAX_BLOCKERS}")
    base = root or Path.cwd()
    for index, item in enumerate(drafts):
        where = f"case_drafts[{index}]"
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            errors.append(f"{where} has exactly path and sha256")
            continue
        path = base / str(item["path"])
        if not HASH.fullmatch(str(item["sha256"])) or not path.is_file() or file_sha256(path) != item["sha256"]:
            errors.append(f"{where}: draft missing or its sha256 does not match")
            continue
        try:
            case, files = dataset_draft_files(json.loads(path.read_text(encoding="utf-8")),
                                              path.resolve().parent)
            missing = sorted(layout for layout, source in files.items() if not source.is_file())
            if missing:
                errors.append(f"{where}: no file at the source_path of {missing}")
            # The store fills these in; validate the rest of the contract now.
            validate_dataset_case({**case, "case_id": "case-probe", "split": "calibration",
                                   "dependencies": [{**dep, "sha256": "sha256:" + "0" * 64}
                                                    for dep in case.get("dependencies") or []]})
        except ValueError as exc:
            errors.append(f"{where}: {exc}")
    return errors


def result_counts(packet: dict[str, Any]) -> tuple[int, int]:
    blockers = len(packet.get("blockers", []))
    return len(packet.get("case_drafts", [])) + blockers, blockers


if __name__ == "__main__":
    problems = validate_packet(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")),
                               Path(sys.argv[2]) if len(sys.argv) > 2 else None)
    print(json.dumps({"valid": not problems, "errors": problems}, indent=2))
    raise SystemExit(1 if problems else 0)
