"""The generation dataset store: content-addressed files, cases and one index.

Layout under ``$KICAD_AUTO_DATASET_ROOT`` (default ``~/.kicad-auto/datasets``), apart from the
global component library so cleaning one never touches the other::

    blobs/sha256/<first two hex>/<hex>     every file a case consumed, stored once
    cases/<case id>/case.json              one ``dataset_case.v1``
    index.jsonl                            one row per case

A case is a reproducible input plus what was measured on it.  Its ``dependencies`` manifest is
the case's dependency fingerprint: every planning, semantic, config and library artifact the
case actually consumed, each as ``{layout_path, role, sha256}``, plus the tool, KiCad, engine
and evaluator versions.  Restoring rebuilds that file layout in a fresh directory and fails on
the first missing blob; nothing is skipped.

What a case records is kept apart by kind of truth (audit F10):

* ``observed_metrics`` -- evaluator outputs by evaluator version: observations that detect a
  behaviour change, never the right answer;
* ``expected_constraints`` -- constraints from the prompt, a datasheet or the user, each with its
  source; compiled to ``{check, ref, op, value...}`` when possible, else kept as text;
* ``adjudicated_labels`` -- judgements backed by independent evidence; the slot stays empty for
  now (no human labels yet);
* ``failure_reason`` -- why a rejected bundle was rejected (``api``, ``schema``,
  ``confirmation`` or ``electrical``).  A rejected bundle never becomes a quality label.

Calibration and validation are split by project family, fixed at the family's first case, so
regions of one board never straddle the two sets and tuning a threshold never moves a frozen
validation case.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from .errors import KicadAutoError
from .fileio import write_bytes_atomic, write_text_atomic
from .hash_utils import SHA256_PATTERN, canonical_json_bytes, canonical_json_sha256, digest_hex, file_sha256

CASE_SCHEMA = "dataset_case.v1"
#: The case document ``restore`` writes at the restore root, so tools run on the restored layout
#: can bind what the case declares (the semantic handoff, the schematic) without the store.
RESTORED_CASE_FILE = "dataset-case.json"
ROOT_ENV = "KICAD_AUTO_DATASET_ROOT"
CASE_TYPES = ("whole_board", "local", "decision", "failure")
#: ``manual_copper``: a ``pcb_manual_copper_justification.v2`` record; a case carrying one holds
#: hand-drawn copper, so it marks the case.
DEPENDENCY_ROLES = ("board", "project", "design_rules", "schematic", "planning", "semantic",
                    "config", "library", "evidence", "manual_copper")
FAILURE_CATEGORIES = ("api", "schema", "confirmation", "electrical")
SPLITS = ("calibration", "validation")
#: One family in this many goes to validation, chosen by the family's hash.
VALIDATION_EVERY = 5
_CASE_FIELDS = {"schema_version", "case_id", "case_type", "source", "dependencies", "versions",
                "request", "observed_metrics", "expected_constraints", "adjudicated_labels",
                "failure_reason", "split"}


class DatasetError(KicadAutoError, ValueError):
    """A case the store refuses, or a restore that cannot rebuild its inputs."""

    def __init__(self, code: str, message: str, **reason: Any) -> None:
        super().__init__(code, message, **reason)


def dataset_root() -> Path:
    return Path(os.environ.get(ROOT_ENV) or Path.home() / ".kicad-auto" / "datasets").expanduser()


def _blob_path(root: Path, digest: str) -> Path:
    hexa = digest_hex(digest)
    return root / "blobs" / "sha256" / hexa[:2] / hexa


def put_blob(root: Path, source: Path) -> str:
    """Store ``source`` once by content; returns its ``sha256:`` digest."""
    digest = file_sha256(source)
    target = _blob_path(root, digest)
    if not target.is_file():
        write_bytes_atomic(target, source.read_bytes())
    return digest


def _require(condition: bool, message: str, **reason: Any) -> None:
    if not condition:
        raise DatasetError("invalid_dataset_case", message, **reason)


def validate_case(case: dict[str, Any]) -> None:
    """Refuse a case that breaks the ``dataset_case.v1`` contract; every rule at the boundary."""
    _require(case.get("schema_version") == CASE_SCHEMA, f"schema_version must be {CASE_SCHEMA}")
    _require(set(case) <= _CASE_FIELDS, "unknown case fields", fields=sorted(set(case) - _CASE_FIELDS))
    _require(case.get("case_type") in CASE_TYPES, f"case_type must be one of {CASE_TYPES}")
    source = case.get("source") or {}
    for key in ("project", "family", "run_id"):
        _require(isinstance(source.get(key), str) and bool(source[key]), f"source.{key} is required")
    dependencies = case.get("dependencies")
    _require(isinstance(dependencies, list) and bool(dependencies), "dependencies must list the inputs")
    layouts = [item.get("layout_path") for item in dependencies]
    _require(len(layouts) == len(set(layouts)), "dependency layout paths must be unique")
    for item in dependencies:
        _require(set(item) == {"layout_path", "role", "sha256"},
                 "a stored dependency is exactly layout_path, role and sha256",
                 layout_path=item.get("layout_path"))
        path = str(item.get("layout_path") or "")
        _require(bool(path) and not Path(path).is_absolute() and ".." not in Path(path).parts,
                 "layout_path must be a relative path inside the case", layout_path=path)
        _require(item.get("role") in DEPENDENCY_ROLES, f"dependency role must be one of {DEPENDENCY_ROLES}")
        _require(isinstance(item.get("sha256"), str) and SHA256_PATTERN.fullmatch(item["sha256"]) is not None,
                 "dependency sha256 must be sha256:<hex>")
    versions = case.get("versions") or {}
    for key in ("tool_build", "kicad", "engine"):
        _require(key in versions, f"versions.{key} is required (null when not used)")
    _require(isinstance(versions.get("evaluators"), dict), "versions.evaluators is required")
    for name, metric in (case.get("observed_metrics") or {}).items():
        _require(isinstance(metric, dict) and metric.get("evaluator_version") == versions["evaluators"].get(name),
                 "every observed metric names its evaluator's version", evaluator=name)
    for item in case.get("expected_constraints") or []:
        _require(isinstance(item.get("source"), dict) and bool(item["source"].get("kind")),
                 "every expected constraint names its source")
        _require(("compiled" in item) != ("text" in item),
                 "an expected constraint is compiled or text, not both")
    _require(case.get("adjudicated_labels") == [],
             "adjudicated_labels stays empty: no human or independent labels are recorded yet")
    failure = case.get("failure_reason")
    if case["case_type"] == "failure":
        _require(isinstance(failure, dict) and failure.get("category") in FAILURE_CATEGORIES,
                 f"a failure case needs failure_reason.category in {FAILURE_CATEGORIES}")
    else:
        _require(failure is None, "only a failure case carries failure_reason")


def _split_for(root: Path, family: str) -> str:
    """The family's fixed split: the one its first case got, else chosen by its hash."""
    index = root / "index.jsonl"
    if index.is_file():
        for line in index.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row["family"] == family:
                return row["split"]
    return "validation" if int(digest_hex(canonical_json_sha256(family))[:8], 16) % VALIDATION_EVERY == 0 \
        else "calibration"


def draft_files(draft: dict[str, Any], base: Path) -> tuple[dict[str, Any], dict[str, Path]]:
    """Split a draft into the case it stores and the files its dependencies come from.

    Each draft dependency names its file as ``source_path`` (absolute, or relative to ``base``,
    the draft's directory); the stored case keeps only ``layout_path`` and ``role``.
    """
    case = json.loads(json.dumps(draft))
    files: dict[str, Path] = {}
    for item in case.get("dependencies") or []:
        source = item.pop("source_path", None)
        _require(isinstance(source, str) and bool(source), "every draft dependency names its source_path",
                 layout_path=item.get("layout_path"))
        files[str(item.get("layout_path"))] = (base / Path(source).expanduser()).resolve()
    return case, files


def write_case(draft: dict[str, Any], files: dict[str, Path], root: Path | None = None) -> dict[str, Any]:
    """Store ``draft`` (a case without ``case_id``/``split``/dependency hashes) and its files.

    ``files`` maps every ``dependencies[].layout_path`` to the file on disk; the blob digests
    are computed here, so a case can only cite content the store holds.  Returns the index row.
    """
    root = root or dataset_root()
    case = json.loads(json.dumps(draft))
    declared = {item["layout_path"] for item in case.get("dependencies") or []}
    if declared != set(files):
        raise DatasetError("invalid_dataset_case", "files must cover exactly the declared layout paths",
                           missing=sorted(declared - set(files)), extra=sorted(set(files) - declared))
    for item in case["dependencies"]:
        item["sha256"] = put_blob(root, Path(files[item["layout_path"]]))
    case["split"] = _split_for(root, str((case.get("source") or {}).get("family") or ""))
    case["case_id"] = "case-" + digest_hex(canonical_json_sha256(
        {key: value for key, value in case.items() if key not in {"case_id", "split"}}))[:20]
    validate_case(case)
    _require(case["split"] in SPLITS, "split must be calibration or validation")
    target = root / "cases" / case["case_id"] / "case.json"
    if target.is_file():
        return _index_row(case)
    write_text_atomic(target, json.dumps(case, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    row = _index_row(case)
    with (root / "index.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(canonical_json_bytes(row).decode("utf-8") + "\n")
    return row


def _index_row(case: dict[str, Any]) -> dict[str, Any]:
    source = case["source"]
    tags = [f"failure:{case['failure_reason']['category']}"] if case.get("failure_reason") else []
    return {"case_id": case["case_id"], "case_type": case["case_type"], "project": source["project"],
            "family": source["family"], "run_id": source["run_id"], "split": case["split"],
            "build": case["versions"]["tool_build"], "tags": tags}


def read_case(case_id: str, root: Path | None = None) -> dict[str, Any]:
    path = (root or dataset_root()) / "cases" / case_id / "case.json"
    if not path.is_file():
        raise DatasetError("dataset_case_not_found", f"no dataset case {case_id}", case_id=case_id)
    case = json.loads(path.read_text(encoding="utf-8"))
    validate_case(case)
    return case


def restore_case(case_id: str, target: Path, root: Path | None = None) -> dict[str, Path]:
    """Rebuild a case's file layout under ``target`` (which must not exist yet).

    Every dependency must be in the store with its recorded digest; the first missing or
    altered one fails the restore, so a case never runs on a partial input.  The case document
    itself is written as ``RESTORED_CASE_FILE`` at ``target``.
    """
    root = root or dataset_root()
    case = read_case(case_id, root)
    missing = [item["layout_path"] for item in case["dependencies"]
               if not _blob_path(root, item["sha256"]).is_file()]
    if missing:
        raise DatasetError("dataset_dependency_missing", f"{case_id} cannot be restored",
                           case_id=case_id, missing=missing)
    if target.exists():
        raise DatasetError("invalid_dataset_case", f"restore target {target} already exists")
    restored: dict[str, Path] = {}
    for item in case["dependencies"]:
        blob = _blob_path(root, item["sha256"])
        if file_sha256(blob) != item["sha256"]:
            raise DatasetError("dataset_dependency_missing", f"blob of {item['layout_path']} is altered",
                               case_id=case_id, missing=[item["layout_path"]])
        path = target / item["layout_path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(blob, path)
        restored[item["layout_path"]] = path
    write_text_atomic(target / RESTORED_CASE_FILE,
                      json.dumps(case, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return restored


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dataset_store", description=(
        "The generation dataset store (~/.kicad-auto/datasets): ingest a validated case draft, "
        "restore a case's inputs, show a case."))
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest", help="store a dataset_case.v1 draft and the files its "
                                           "dependencies' source_path name")
    ingest.add_argument("--draft", required=True, help="case draft JSON (no case_id/split/sha256)")
    restore = sub.add_parser("restore", help="rebuild a case's file layout; fails on a missing input")
    restore.add_argument("--case", required=True)
    restore.add_argument("--out", required=True)
    show = sub.add_parser("show", help="print one case")
    show.add_argument("--case", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "ingest":
            draft_path = Path(args.draft).expanduser().resolve()
            case, files = draft_files(json.loads(draft_path.read_text(encoding="utf-8")),
                                      draft_path.parent)
            result: Any = write_case(case, files)
        elif args.command == "restore":
            result = {key: str(value) for key, value in restore_case(args.case, Path(args.out)).items()}
        else:
            result = read_case(args.case)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (KicadAutoError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


__all__ = [
    "CASE_SCHEMA", "CASE_TYPES", "DEPENDENCY_ROLES", "DatasetError", "FAILURE_CATEGORIES", "SPLITS",
    "dataset_root", "draft_files", "main", "put_blob", "read_case", "restore_case", "validate_case", "write_case",
]
