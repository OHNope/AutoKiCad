#!/usr/bin/env python3
"""Persist traceable schematic-generation sources."""

from __future__ import annotations
import argparse, datetime as dt, json, os, shutil, subprocess, sys, urllib.parse, uuid
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    global_library_root as library_root, materialize_component_sources,
    materialize_datasheet_resources, materialize_source, publish_source_directory,
    source_acquisition_preflight, source_cache_key,
    digest_hex, file_sha256 as sha, sha256_ref, write_json_atomic as atomic,
)


def now(): return dt.datetime.now(dt.timezone.utc).isoformat()


def _safe_name(value: str) -> str:
    name = Path(value).name
    cleaned = "".join(c if c.isalnum() or c in ".-_" else "_" for c in name)
    return cleaned[:180] or "private-source.bin"


def _private_root(project_root: Path) -> Path:
    return project_root / ".kicad-auto" / "sources" / "private"


def _load_private_registry(path: Path) -> dict:
    if not path.is_file():
        return {"schema_version": "project_private_source_registry.v1", "items": []}
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("project_private_source_registry_invalid") from exc
    if (registry.get("schema_version") != "project_private_source_registry.v1" or
            not isinstance(registry.get("items"), list)):
        raise ValueError("project_private_source_registry_invalid")
    if any(not isinstance(item, dict) or not isinstance(item.get("source_id"), str)
           or not item["source_id"] for item in registry["items"]):
        raise ValueError("project_private_source_registry_invalid")
    return registry


def _private_input(args) -> tuple[bytes | None, Path | None, str]:
    if bool(args.file) == bool(args.stdin):
        raise ValueError("provide exactly one of --file or --stdin")
    if args.stdin:
        payload = sys.stdin.buffer.read()
        if not payload:
            raise ValueError("private source stdin is empty")
        return payload, None, _safe_name(args.filename or "user-pasted-note.md")
    source = Path(args.file).expanduser().resolve()
    if not source.is_file():
        raise ValueError("source file not found")
    return None, source, _safe_name(args.filename or source.name)


def _ingest_private(args) -> dict:
    """Persist user-supplied evidence in machine-local ``.kicad-auto``, never the global library.

    It is never committed or exported to ``sources/``; the user keeps the original.
    """
    if not isinstance(args.kind, str) or not args.kind.strip():
        raise ValueError("provide --kind")
    if not isinstance(args.mpn, str):
        raise ValueError("mpn_must_be_string")
    project_root = Path(args.project_root).expanduser().resolve()
    payload, source, filename = _private_input(args)
    digest = sha256_ref(payload) if payload is not None else sha(source)
    digest_value = digest_hex(digest)
    source_id = f"source.private.{digest_value}"
    relative_directory = Path(".kicad-auto") / "sources" / "private" / "sha256" / digest_value[:2] / digest_value
    relative_path = relative_directory / filename
    directory = project_root / relative_directory
    metadata_path = directory / "source.json"
    target = directory / filename
    directory.mkdir(parents=True, exist_ok=True)
    existing = None
    if metadata_path.is_file():
        try:
            existing = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("project_private_source_metadata_invalid") from exc
        if (existing.get("source_id") != source_id or existing.get("sha256") != digest or
                existing.get("visibility") != "project_private"):
            raise ValueError("project_private_source_metadata_conflict")
        existing_mpn = str(existing.get("mpn") or "")
        if existing_mpn and args.mpn.strip() and existing_mpn != args.mpn:
            raise ValueError("project_private_source_mpn_conflict")
        if existing.get("kind") != args.kind:
            raise ValueError("project_private_source_kind_conflict")
        existing_path = Path(str(existing.get("local_path") or ""))
        if existing_path.is_absolute():
            raise ValueError("project_private_source_metadata_conflict")
        target = (project_root / existing_path).resolve()
        try:
            target.relative_to(_private_root(project_root).resolve())
        except ValueError as exc:
            raise ValueError("project_private_source_metadata_conflict") from exc
        if not target.is_file() or sha(target) != digest:
            raise ValueError("project_private_source_hash_mismatch")
        relative_path = existing_path
    else:
        if target.exists() and sha(target) != digest:
            raise ValueError("refusing_to_replace_project_private_source")
        if not target.exists():
            temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
            if payload is not None:
                temporary.write_bytes(payload)
            else:
                shutil.copy2(source, temporary)
            os.replace(temporary, target)
        if sha(target) != digest:
            raise ValueError("project_private_source_hash_mismatch")
    metadata = {
        "schema_version": "source_ref.v1",
        "source_id": source_id,
        "kind": args.kind,
        "mpn": args.mpn,
        "manufacturer": args.manufacturer,
        "revision": args.revision,
        "title": args.title or filename,
        "locator": args.locator or None,
        "local_path": str(relative_path),
        "cache_key": source_cache_key(args.mpn, args.kind, args.revision),
        "cache_status": "hit",
        "sha256": digest,
        "acquired_at": now(),
        "status": "persisted" if args.mpn.strip() else "unbound",
        "acquisition_mode": "project_private_ingest",
        "origin": "user_paste" if args.stdin else "user_file",
        "visibility": "project_private",
    }
    if existing is None:
        atomic(metadata_path, metadata)
    else:
        if not existing.get("mpn") and args.mpn.strip():
            metadata = {
                **existing,
                "mpn": args.mpn,
                "cache_key": source_cache_key(args.mpn, args.kind, existing.get("revision", "")),
                "cache_status": "hit",
                "status": "persisted",
            }
            atomic(metadata_path, metadata)
        else:
            metadata = existing
    registry_path = _private_root(project_root) / "registry.json"
    registry = _load_private_registry(registry_path)
    registry_entry = {
        "source_id": source_id,
        "mpn": metadata["mpn"],
        "kind": metadata["kind"],
        "local_path": metadata["local_path"],
        "sha256": digest,
        "visibility": "project_private",
    }
    previous_items = registry["items"]
    registry["items"] = [
        item for item in previous_items
        if not isinstance(item, dict) or item.get("source_id") != source_id
    ]
    registry["items"].append(registry_entry)
    if registry["items"] != previous_items:
        registry["items"].sort(key=lambda item: item["source_id"])
        atomic(registry_path, registry)
    return {
        "schema_version": "source_acquisition.v2",
        "status": "already_persisted" if existing is not None else "persisted",
        "acquisition_mode": "project_private_ingest",
        "network_accessed": False,
        "cache_key": metadata["cache_key"],
        "cache_status": "hit",
        "item": metadata,
    }


def _download_with_system_ca(url: str, target: Path) -> None:
    """Use the operating system curl/CA configuration; never disable TLS verification."""
    curl = shutil.which("curl")
    if not curl:
        raise ValueError("system curl is required for HTTPS source acquisition")
    completed = subprocess.run(
        [curl, "--fail", "--location", "--silent", "--show-error",
         "--output", str(target), url],
        text=True, capture_output=True, check=False,
    )
    if completed.returncode:
        raise ValueError(f"system_ca_download_failed: {completed.stderr.strip()}")


def _materialize_global_hit(args):
    if args.kind == "datasheet":
        resolved = materialize_datasheet_resources(args.mpn, args.project_root)
        status = resolved["materialization_status"]
        items = resolved.get("project_resources", [])
    else:
        records = materialize_component_sources(args.mpn, args.project_root, args.kind)
        statuses = [item.get("materialization_status") for item in records]
        status = ("partial_recovered" if "partial_recovered" in statuses else
                  "already_materialized" if statuses and
                  all(item == "already_materialized" for item in statuses) else "materialized")
        items = records
    return {
        "schema_version": "source_acquisition.v2", "status": status,
        "acquisition_mode": "global_hit", "network_accessed": False,
        "items": items,
    }


def _add(args):
    if not args.kind: raise ValueError("provide --kind")
    preflight = source_acquisition_preflight(
        args.mpn, args.kind, args.revision, args.force_refresh,
    )
    if preflight["status"] == "blocked":
        raise ValueError(preflight["reason"])
    if preflight["status"] == "global_hit":
        return {**_materialize_global_hit(args), "cache_key": preflight.get("cache_key"),
                "cache_status": preflight.get("cache_status"), "preflight": preflight}
    project_root = Path(args.project_root).expanduser().resolve()
    incoming_root = library_root() / ".incoming" / f"source-{uuid.uuid4().hex}"
    incoming_root.mkdir(parents=True, exist_ok=False)
    try:
        temp = incoming_root / "payload.download"
        if args.file:
            source = Path(args.file).expanduser().resolve()
            if not source.is_file(): raise ValueError("source file not found")
            shutil.copy2(source, temp); original_name = source.name
        elif args.url:
            _download_with_system_ca(args.url, temp)
            original_name = Path(urllib.parse.urlparse(args.url).path).name or "source.bin"
        else: raise ValueError("provide --file or --url")
        digest = sha(temp); source_id = args.source_id or f"source.{args.kind}.{digest[7:19]}"
        safe_name = "".join(c if c.isalnum() or c in ".-_" else "_" for c in original_name)
        directory = incoming_root / source_id; directory.mkdir(exist_ok=False)
        target = directory / safe_name; os.replace(temp, target)
        metadata = {"schema_version": "source_ref.v1", "source_id": source_id, "kind": args.kind, "mpn": args.mpn,
            "manufacturer": args.manufacturer, "revision": args.revision, "original_url": args.url,
            "local_path": str(Path(".kicad-auto/sources") / source_id / safe_name),
            "cache_key": source_cache_key(args.mpn, args.kind, args.revision),
            "cache_status": "miss",
            "sha256": digest, "acquired_at": now(), "profile_id": args.profile_id, "status": "persisted",
            "acquisition_mode": "downloaded" if args.url else "local_ingest",
            "acquisition_reason": preflight["reason"]}
        atomic(directory / "source.json", metadata)
        global_result = publish_source_directory(incoming_root)
        if not global_result.get("enabled"):
            raise ValueError("global library source publication is disabled")
        if args.kind == "datasheet":
            resolved = materialize_datasheet_resources(args.mpn, project_root)
            local_record = next(
                (item for item in resolved.get("project_resources", [])
                 if item.get("kind") == "original_pdf"),
                {"materialization_status": resolved.get("materialization_status")},
            )
        else:
            local_record = materialize_source(source_id, project_root)
        return {
            "schema_version": "source_acquisition.v2", "status": "materialized",
            "acquisition_mode": metadata["acquisition_mode"], "network_accessed": bool(args.url),
            "cache_key": local_record.get("cache_key") or metadata["cache_key"],
            "cache_status": local_record.get("cache_status", "unknown"),
            "preflight": preflight, "item": local_record, "global_library": global_result,
        }
    finally:
        shutil.rmtree(incoming_root, ignore_errors=True)


def add(args):
    result = _add(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def source_store_batch(project_root: str, items: list[dict]) -> dict:
    """Import/materialize multiple independent sources with retry-safe per-item results."""
    if not isinstance(items, list) or not items:
        raise ValueError("items must be a non-empty array")
    if len(items) > 500:
        raise ValueError("items must contain at most 500 entries")
    results = []
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            results.append({"index": position, "status": "blocked",
                            "error": "item_must_be_object"})
            continue
        args = SimpleNamespace(
            project_root=project_root, file=item.get("file"), url=item.get("url"),
            kind=item.get("kind"), mpn=item.get("mpn", ""),
            manufacturer=item.get("manufacturer", ""), revision=item.get("revision", ""),
            source_id=item.get("source_id"), profile_id=item.get("profile_id"),
            force_refresh=bool(item.get("force_refresh", False)),
            stdin=False, filename=item.get("filename"), title=item.get("title"),
            locator=item.get("locator"), visibility=item.get("visibility"),
        )
        try:
            action = _ingest_private if args.visibility == "project_private" else _add
            results.append({"index": position, "mpn": args.mpn, **action(args)})
        except Exception as exc:
            results.append({"index": position, "mpn": args.mpn, "status": "blocked",
                            "error": str(exc)})
    blockers = [item for item in results if item.get("status") == "blocked"]
    return {"schema_version": "source_store_batch.v1", "success": not blockers,
            "count": len(results), "blockers": blockers, "items": results}


def materialize(args):
    if args.source_id:
        metadata = materialize_source(args.source_id, args.project_root)
    elif args.mpn:
        metadata = {"items": materialize_component_sources(args.mpn, args.project_root, args.kind)}
    else:
        raise ValueError("provide --source-id or --mpn")
    print(json.dumps(metadata, ensure_ascii=False, indent=2)); return 0


def _print_private_result(args):
    result = _ingest_private(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main():
    p = argparse.ArgumentParser(); p.add_argument("command", choices=["add", "ingest-private", "materialize", "batch"]); p.add_argument("--project-root", required=True)
    p.add_argument("--file"); p.add_argument("--url"); p.add_argument("--kind"); p.add_argument("--mpn", default="")
    p.add_argument("--manufacturer", default=""); p.add_argument("--revision", default=""); p.add_argument("--source-id"); p.add_argument("--profile-id")
    p.add_argument("--stdin", action="store_true"); p.add_argument("--filename"); p.add_argument("--title"); p.add_argument("--locator")
    p.add_argument("--global-source-id", dest="source_id_for_materialize")
    p.add_argument("--force-refresh", action="store_true")
    p.add_argument("--items-file")
    args = p.parse_args()
    try:
        if args.command == "batch":
            if not args.items_file: raise ValueError("provide --items-file")
            items = json.loads(Path(args.items_file).read_text(encoding="utf-8"))
            result = source_store_batch(args.project_root, items)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["success"] else 2
        if args.command == "materialize":
            args.source_id = args.source_id_for_materialize or args.source_id
            return materialize(args)
        if args.command == "ingest-private":
            return _print_private_result(args)
        return add(args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr); return 2
if __name__ == "__main__": raise SystemExit(main())
