"""One-way export of public sources into the project's committed ``sources/`` directory.

``.kicad-auto/`` is machine-local state: it is never committed, and its payloads may be
symlinks into the global library.  What a project publishes is ``sources/``: one flat
directory of real files, one per source that has a public download URL.

Export only flows from ``.kicad-auto/sources`` to ``sources/``.  A file someone adds to
``sources/`` by hand is reported as unmanaged and is never imported, replaced or deleted;
an exported file edited in place is reported as a conflict rather than overwritten.  User
uploads (``local_ingest`` into the global library, ``project_private`` ingests) have no
public URL and are never exported.

Standard library only, so the skill scripts that materialize sources can call it.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

from .fileio import read_json_object, write_json_atomic
from .hash_utils import digest_hex, file_sha256

SCHEMA_VERSION = "project_source_export.v1"
MANIFEST_SCHEMA_VERSION = "project_source_export_manifest.v1"
EXPORT_DIR = "sources"
INTERNAL_SOURCES = Path(".kicad-auto") / "sources"
EXPORT_MANIFEST = Path(".kicad-auto") / "exports" / "project-sources.json"
EXTRACTION_CACHE = Path(".kicad-auto") / "datasheets" / "extracted"
_IGNORED_NAMES = {".DS_Store"}


def is_public_source(record: dict[str, Any]) -> bool:
    """A source is public when anyone can fetch it again from its recorded URL."""
    if record.get("visibility") == "project_private":
        return False
    return urllib.parse.urlparse(str(record.get("original_url") or "")).scheme in {"http", "https"}


def _export_name(record: dict[str, Any], payload: Path) -> str:
    name = Path(str(record.get("local_path") or payload.name)).name
    cleaned = "".join(c if c.isalnum() or c in ".-_" else "_" for c in name)[:180] or "source.bin"
    with payload.open("rb") as stream:
        head = stream.read(512)
    if head.startswith(b"%PDF-"):
        suffixes = (".pdf",)
    elif head.lstrip(b"\xef\xbb\xbf \t\r\n").lower().startswith((b"<!doctype html", b"<html")):
        suffixes = (".html", ".htm")
    else:
        return cleaned
    return cleaned if cleaned.lower().endswith(suffixes) else cleaned + suffixes[0]


def _disambiguated(name: str, digest: str) -> str:
    stem, dot, suffix = name.rpartition(".")
    if not dot or not stem:
        return f"{name}-{digest_hex(digest)[:8]}"
    return f"{stem}-{digest_hex(digest)[:8]}.{suffix}"


def load_export_manifest(root: Path) -> dict[str, dict[str, Any]]:
    """The export manifest's ``items`` (source id -> ``{path, sha256}``); empty before any export."""
    path = root / EXPORT_MANIFEST
    if not path.is_file():
        return {}
    manifest = read_json_object(path)
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION or not isinstance(
            manifest.get("items"), dict):
        raise ValueError(f"{EXPORT_MANIFEST}: unsupported export manifest")
    return manifest["items"]


def _internal_records(root: Path) -> tuple[list[tuple[dict[str, Any], Path]], list[dict[str, Any]]]:
    """Return ``(record, payload)`` pairs and blockers for every materialized source."""
    found: list[tuple[dict[str, Any], Path]] = []
    blockers: list[dict[str, Any]] = []
    base = root / INTERNAL_SOURCES
    if not base.is_dir():
        return found, blockers
    for metadata_path in sorted(base.glob("*/source.json")):
        label = str(metadata_path.relative_to(root))
        try:
            record = read_json_object(metadata_path)
        except (OSError, ValueError) as exc:
            blockers.append({"path": label, "reason": "source_record_invalid", "detail": str(exc)})
            continue
        source_id = record.get("source_id")
        local_path = Path(str(record.get("local_path") or ""))
        if not isinstance(source_id, str) or not source_id or local_path.is_absolute() or \
                not local_path.parts[:2] == INTERNAL_SOURCES.parts:
            blockers.append({"path": label, "reason": "source_record_invalid"})
            continue
        found.append((record, root / local_path))
    return found, blockers


def plan_project_source_export(project_root: str | Path,
                               source_ids: set[str] | None = None) -> dict[str, Any]:
    """Compute what an export would do without touching the disk."""
    root = Path(project_root).expanduser().resolve()
    manifest = load_export_manifest(root)
    records, blockers = _internal_records(root)
    export_dir = root / EXPORT_DIR
    # Names compare case-insensitively so the export survives a clone onto macOS or Windows.
    on_disk = ({entry.name.casefold(): entry for entry in export_dir.iterdir()}
               if export_dir.is_dir() else {})
    owners: dict[str, str] = {}
    by_digest: dict[str, str] = {}
    for owner_id, entry in manifest.items():
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            owners.setdefault(Path(entry["path"]).name.casefold(), owner_id)
            if isinstance(entry.get("sha256"), str):
                by_digest.setdefault(entry["sha256"], Path(entry["path"]).name)
    planned: set[str] = set()
    items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    public_ids: set[str] = set()
    for record, payload in records:
        source_id = record["source_id"]
        if not is_public_source(record):
            skipped.append({"source_id": source_id, "reason": "no_public_url"})
            continue
        public_ids.add(source_id)
        if source_ids is not None and source_id not in source_ids:
            continue
        if not payload.is_file():
            blockers.append({"source_id": source_id, "reason": "payload_missing",
                             "path": str(payload.relative_to(root))})
            continue
        digest = file_sha256(payload)
        if digest != record.get("sha256"):
            blockers.append({"source_id": source_id, "reason": "payload_hash_mismatch",
                             "expected": record.get("sha256"), "actual": digest})
            continue
        previous = manifest.get(source_id)
        if isinstance(previous, dict) and isinstance(previous.get("path"), str):
            name = Path(previous["path"]).name
        elif digest in by_digest:
            name = by_digest[digest]  # identical bytes under another source id share one file
        else:
            name = _export_name(record, payload)
            owner = owners.get(name.casefold())
            existing = on_disk.get(name.casefold())
            if owner is None and existing is not None and not existing.is_symlink() and \
                    existing.is_file() and file_sha256(existing) == digest:
                name = existing.name  # adopt an identical file under its current spelling
            elif owner not in (None, source_id) or (
                    owner is None and existing is not None and not existing.is_symlink()):
                name = _disambiguated(name, digest)
        owners.setdefault(name.casefold(), source_id)
        by_digest.setdefault(digest, name)
        existing = on_disk.get(name.casefold())
        replaces = None
        if digest in planned:
            action = "shared"
        elif existing is None:
            action = "create"
        elif existing.is_symlink():
            action, replaces = "replace_symlink", existing
        elif existing.is_file() and existing.name == name and file_sha256(existing) == digest:
            action = "unchanged"
        else:
            conflicts.append({"source_id": source_id, "path": f"{EXPORT_DIR}/{name}",
                              "reason": "modified_in_project"})
            continue
        planned.add(digest)
        items.append({"source_id": source_id, "kind": record.get("kind"),
                      "mpn": record.get("mpn"), "path": f"{EXPORT_DIR}/{name}",
                      "sha256": digest, "action": action, "payload": payload,
                      "replaces": replaces})
    assigned = {Path(item["path"]).name.casefold() for item in items + conflicts}
    unmanaged = sorted(
        f"{EXPORT_DIR}/{entry.name}" for key, entry in on_disk.items()
        if key not in assigned and key not in owners and entry.name not in _IGNORED_NAMES)
    stale = sorted(
        ({"source_id": source_id, "path": entry["path"],
          "present": (root / entry["path"]).exists()}
         for source_id, entry in manifest.items()
         if source_id not in public_ids and isinstance(entry, dict) and "path" in entry),
        key=lambda item: item["path"])
    return {"root": root, "manifest": manifest, "items": items, "skipped": skipped,
            "conflicts": conflicts, "blockers": blockers, "unmanaged": unmanaged, "stale": stale}


def _copy_verified(payload: Path, target: Path, digest: str) -> None:
    """Replace ``target`` (file or symlink) with a real copy of ``payload``, atomically."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    os.close(fd)
    try:
        shutil.copyfile(payload, temporary)
        os.chmod(temporary, 0o644)  # mkstemp creates 0600; exports are ordinary project files
        if file_sha256(Path(temporary)) != digest:
            raise ValueError(f"copied payload hash mismatch: {payload}")
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def export_project_sources(project_root: str | Path, dry_run: bool = True,
                           source_ids: set[str] | None = None) -> dict[str, Any]:
    """Export public sources to ``sources/``.

    ``source_ids`` limits the copy to those sources (materialization exports one at a
    time); unmanaged and stale reporting always covers the whole directory.
    """
    plan = plan_project_source_export(project_root, source_ids)
    root: Path = plan["root"]
    writes = [item for item in plan["items"] if item["action"] in {"create", "replace_symlink"}]
    manifest_changes = {item["source_id"] for item in plan["items"]
                        if plan["manifest"].get(item["source_id"]) !=
                        {"path": item["path"], "sha256": item["sha256"]}}
    changed = bool(writes or manifest_changes)
    result: dict[str, Any] = {
        "success": not plan["blockers"] and not plan["conflicts"],
        "schema_version": SCHEMA_VERSION,
        "project_root": str(root),
        "dry_run": dry_run,
        "changed": changed,
        "export_dir": EXPORT_DIR,
        "items": [{key: value for key, value in item.items() if key not in {"payload", "replaces"}}
                  for item in plan["items"]],
        "skipped": plan["skipped"],
        "conflicts": plan["conflicts"],
        "blockers": plan["blockers"],
        "unmanaged": plan["unmanaged"],
        "stale": plan["stale"],
    }
    if dry_run or not result["success"]:
        # Fail closed: a blocker or an edited export leaves every file as it was.
        return result
    for item in writes:
        if item["replaces"] is not None:
            item["replaces"].unlink()
        _copy_verified(item["payload"], root / item["path"], item["sha256"])
    if manifest_changes:
        manifest = dict(plan["manifest"])
        for item in plan["items"]:
            manifest[item["source_id"]] = {"path": item["path"], "sha256": item["sha256"]}
        write_json_atomic(root / EXPORT_MANIFEST,
                          {"schema_version": MANIFEST_SCHEMA_VERSION, "items": manifest})
    return result
