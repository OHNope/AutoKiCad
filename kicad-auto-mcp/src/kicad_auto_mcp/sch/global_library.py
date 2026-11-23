"""Content-addressed global source, extraction, symbol, and footprint library.

Skill scripts reach it through ``kicad_auto_mcp.api``; ``skills/sch-generation/scripts/
global_library.py`` is its command line.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import sys
import uuid
from importlib.resources import files
from pathlib import Path
from typing import Any

from ..core.pdf_tools import pdf_page_count, run_pdf_tool
from ..core.errors import KicadAutoError
from ..core.fileio import json_text, write_bytes_atomic, write_json_atomic as _atomic_json
from ..core.library_tables import (exact_library_item, resolve_effective_library_tables,
                                   table_with_library)
from ..core.sexpr_lite import top_level_symbol_spans
from ..core.writer_lock import writer_lock
from ..core.hash_utils import (component_binding_key, digest_hex, file_sha256 as _sha256,
                               non_mpn_reason)
from ..core.project_sources import EXTRACTION_CACHE, export_project_sources, is_public_source
from .footprint_pad_roles import MANIFEST_RELATIVE_PATH, MANIFEST_SCHEMA
from .generation_artifact_schemas import load_public_schema, schema_errors


CONFIG_ENV = "KICAD_AUTO_GLOBAL_LIBRARY_CONFIG"
ROOT_ENV = "KICAD_AUTO_GLOBAL_LIBRARY_ROOT"
DEFAULT_CONFIG = Path(str(files("kicad_auto_mcp") / "resources" / "global-library.json"))
ARTIFACT_NAMES = {
    "source_refs.json", "footprint_assignment.json", "placement_analysis_evidence.json",
    "object_refs.json", "project_spec.json", "parameter_results.json",
}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    path = Path(config_path or os.environ.get(CONFIG_ENV, DEFAULT_CONFIG)).expanduser().resolve()
    config = json.loads(path.read_text(encoding="utf-8"))
    root = Path(os.environ.get(ROOT_ENV, config.get("root", "~/.kicad-auto/library"))).expanduser().resolve()
    return {**config, "config_path": str(path), "root": str(root)}


def library_root(config_path: str | Path | None = None) -> Path:
    return Path(load_config(config_path)["root"])


def _empty_manifest() -> dict[str, Any]:
    return {
        "schema_version": "kicad_auto_global_library.v1",
        "updated_at": "",
        "sources": {},
        "extractions": {},
        "artifacts": {},
        "components": {},
        "pdf_assets": {},
        "symbols": {},
        "footprints": {},
        "semantic_profiles": {},
        "component_facts": {},
        "bindings": {},
        "assembly_placement": {},
        # One summary of records/component_preferences/global.json, not a collection.
        "component_preferences": {},
    }


def _load_manifest(root: Path) -> dict[str, Any]:
    path = root / "manifest.json"
    if not path.exists():
        return _empty_manifest()
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise ValueError(f"invalid global library manifest: {path}")
    empty = _empty_manifest()
    for key, value in empty.items():
        manifest.setdefault(key, value)
    return manifest


def _save_manifest(root: Path, manifest: dict[str, Any]) -> None:
    manifest["updated_at"] = _now()
    _atomic_json(root / "manifest.json", manifest)


def _store_blob(root: Path, source: Path) -> tuple[str, Path]:
    digest = _sha256(source)
    name = digest_hex(digest)
    suffix = "".join(source.suffixes)[-24:]
    target = root / "blobs" / "sha256" / name[:2] / f"{name}{suffix}"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        shutil.copy2(source, temp)
        os.replace(temp, target)
    return digest, target


def _component_key(mpn: str) -> str:
    return mpn.strip().casefold()


_BINDING_EVIDENCE_FIELDS = ("binding_id", "binding_key", "exact_mpn", "symbol_lib_id",
                            "footprint_lib_id", "symbol_resource_sha256",
                            "footprint_resource_sha256")


def _binding_evidence(binding: dict[str, Any]) -> dict[str, Any]:
    """The identity of one active binding as profiles and project references cite it."""
    return {field: binding[field] for field in _BINDING_EVIDENCE_FIELDS}


def _require_real_mpn(mpn: str, symbol_lib_id: str | None = None,
                      footprint_lib_id: str | None = None) -> None:
    """The global library is keyed by manufacturer part number; refuse anything else."""
    reason = non_mpn_reason(mpn, symbol_lib_id, footprint_lib_id)
    if reason:
        raise ValueError(f"not_an_exact_mpn: {reason}; generic parts bind with exact_mpn=null "
                         "and are never published to the global library")


SOURCE_CACHE_STATUSES = {"hit", "miss", "stale", "invalid", "unknown"}


def _canonical_digest(value: Any) -> str:
    """Return a stable SHA-256 reference for cache/binding identity payloads."""
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def source_cache_key(mpn: str | None, kind: str | None, revision: str = "") -> str | None:
    """Build the stable lookup key for one exact-MPN source cache slot.

    The content hash remains the source record's ``sha256``.  Keeping it out of the
    lookup key lets a preflight miss still carry a deterministic key, while a changed
    payload is detected by ``cache_status`` and the content hash.
    """
    if not isinstance(mpn, str) or not mpn.strip() or not isinstance(kind, str) or not kind.strip():
        return None
    return "source-cache.v1:" + digest_hex(_canonical_digest({
        "mpn": _component_key(mpn),
        "kind": str(kind).strip().casefold(),
        "revision": str(revision or "").strip(),
    }))


def _source_cache_status(root: Path, record: dict[str, Any]) -> str:
    """Evaluate whether a source record points at a valid immutable global blob."""
    if not record.get("cache_key") or not record.get("mpn") or not record.get("kind"):
        return "invalid"
    expected_key = source_cache_key(
        str(record.get("mpn") or ""), str(record.get("kind") or ""),
        str(record.get("revision") or ""),
    )
    if record.get("cache_key") != expected_key:
        return "invalid"
    expected = str(record.get("sha256") or "")
    blob_value = record.get("global_blob")
    if not expected or not isinstance(blob_value, str) or not blob_value:
        return "invalid"
    blob = root / blob_value
    if not blob.is_file():
        return "stale"
    try:
        actual = _sha256(blob)
    except OSError:
        return "invalid"
    return "hit" if actual == expected else "invalid"


def _source_record_with_cache(root: Path, record: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(record)
    normalized["cache_key"] = normalized.get("cache_key") or source_cache_key(
        str(normalized.get("mpn") or ""), str(normalized.get("kind") or ""),
        str(normalized.get("revision") or ""),
    )
    normalized["cache_status"] = _source_cache_status(root, normalized)
    return normalized


def _component_record_path(root: Path, collection: str, key: str) -> Path:
    return root / "records" / collection / f"{hashlib.sha256(key.encode()).hexdigest()}.json"


def _safe_segment(value: str) -> str:
    cleaned = "".join(character if character.isalnum() or character in ".-_" else "_"
                      for character in value.strip())
    return cleaned or "unknown"


def _replace_with_link(target: Path, source: Path, directory: bool = False) -> None:
    """Atomically point ``target`` at ``source``: a symlink, or a copy where the OS refuses one
    (Windows without Developer Mode)."""
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.link")
    try:
        temporary.symlink_to(source, target_is_directory=directory)
    except OSError:
        if directory:
            shutil.copytree(source, temporary)
        else:
            shutil.copy2(source, temporary)
    if directory and target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    os.replace(temporary, target)


def _hardlink_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def _hardlink_tree(source: Path, target: Path) -> None:
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if path.is_dir():
            (target / relative).mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            _hardlink_file(path, target / relative)


def _build_component_directory(root: Path, manifest: dict[str, Any], mpn: str,
                               component_view_root: str = "components") -> None:
    """Build a directly browsable exact-MPN directory containing actual resource files."""
    key = _component_key(mpn)
    component = manifest["components"].get(key)
    if not component:
        return
    target = root / component_view_root / _safe_segment(component["mpn"])
    staging = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    staging.mkdir(parents=True, exist_ok=False)
    try:
        for source_id in component.get("sources", []):
            record = manifest["sources"].get(source_id)
            if not record:
                continue
            source = root / record["global_blob"]
            original_name = Path(str(record.get("local_path") or source.name)).name
            source_root = staging / "sources" / _safe_segment(source_id)
            _hardlink_file(source, source_root / original_name)
            record_path = root / "records" / "sources" / f"{source_id}.json"
            if record_path.is_file():
                _hardlink_file(record_path, source_root / "source.json")
            asset_id = record.get("pdf_asset_id")
            asset = manifest["pdf_assets"].get(asset_id) if asset_id else None
            if asset:
                _hardlink_tree(root / asset["asset_root"], source_root / "pdf-assets")
        for extraction_id in component.get("extractions", []):
            record = manifest["extractions"].get(extraction_id)
            if record:
                _hardlink_file(root / record["global_blob"],
                               staging / "datasheet-extractions" /
                               f"{_safe_segment(record.get('mpn', extraction_id))}.json")
        for collection, directory, extension in (
            ("symbols", "kicad/symbols", ".kicad_sym"),
            ("footprints", "kicad/footprints", ".kicad_mod"),
        ):
            for resource_id in component.get(collection, []):
                record = manifest[collection].get(resource_id)
                if not record:
                    continue
                filename = _safe_segment(record["lib_id"].replace(":", "__")) + extension
                _hardlink_file(root / record["global_blob"], staging / directory / filename)
                record_path = root / "records" / collection / f"{resource_id}.json"
                if record_path.is_file():
                    _hardlink_file(record_path, staging / directory / f"{filename}.metadata.json")
        for artifact_id in component.get("artifacts", []):
            record = manifest["artifacts"].get(artifact_id)
            if record:
                filename = f"{artifact_id[:12]}-{_safe_segment(record['artifact_name'])}"
                _hardlink_file(root / record["global_blob"], staging / "evidence" / filename)
        for field, directory in (("bindings", "kicad/bindings"),
                                 ("retired_bindings", "kicad/retired/bindings")):
            for binding_id in component.get(field, []):
                record_path = root / "records" / "bindings" / f"{binding_id}.json"
                if record_path.is_file():
                    _hardlink_file(record_path, staging / directory /
                                   f"{_safe_segment(binding_id)}.json")
        for entry in component.get("retired_resources", []):
            collection = "symbols" if entry.get("kind") == "symbol" else "footprints"
            extension = ".kicad_sym" if collection == "symbols" else ".kicad_mod"
            for resource_id in entry.get("resource_ids", []):
                record = manifest[collection].get(resource_id)
                if not record:
                    continue
                filename = _safe_segment(record["lib_id"].replace(":", "__")) + extension
                _hardlink_file(root / record["global_blob"],
                               staging / "kicad" / "retired" / collection / filename)
        profile_path = _component_record_path(root, "semantic_profiles", key)
        if profile_path.is_file():
            _hardlink_file(profile_path, staging / "semantics" / "component_semantic_profile.json")
        facts_path = _component_record_path(root, "component_facts", key)
        if facts_path.is_file():
            _hardlink_file(facts_path, staging / "semantics" / "component_facts.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        previous = target.with_name(f".{target.name}.{uuid.uuid4().hex}.old")
        if target.exists():
            os.replace(target, previous)
        os.replace(staging, target)
        if previous.exists():
            shutil.rmtree(previous)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _link_component(manifest: dict[str, Any], mpn: str, field: str, identifier: str) -> None:
    if not mpn.strip():
        return
    component = manifest["components"].setdefault(_component_key(mpn), {
        "mpn": mpn, "sources": [], "extractions": [], "artifacts": [],
        "pdf_assets": [], "symbols": [], "footprints": [], "semantic_profiles": [],
        "component_facts": [], "bindings": [], "preferred_in": [],
    })
    component.setdefault(field, [])
    if identifier not in component[field]:
        component[field].append(identifier)


def _rebuild_component_profile(root: Path, manifest: dict[str, Any], mpn: str) -> None:
    key = _component_key(mpn)
    component = manifest["components"].get(key)
    if not component:
        return
    symbols = [manifest["symbols"][item] for item in component.get("symbols", [])
               if item in manifest["symbols"]]
    footprints = [manifest["footprints"][item] for item in component.get("footprints", [])
                  if item in manifest["footprints"]]
    sources = [manifest["sources"][item] for item in component.get("sources", [])
               if item in manifest["sources"]]
    bindings = [manifest["bindings"][item] for item in component.get("bindings", [])
                if item in manifest["bindings"]]
    binding_evidence = [{**_binding_evidence(binding), "contract": binding["contract"]}
                        for binding in bindings]
    profile = {
        "schema_version": "component_semantic_profile.v1", "profile_id": f"component.{key}",
        "mpn": component["mpn"], "updated_at": _now(),
        "source_ids": component.get("sources", []),
        "datasheet_extractions": component.get("extractions", []),
        "pdf_assets": component.get("pdf_assets", []),
        "symbol_resources": component.get("symbols", []),
        "footprint_resources": component.get("footprints", []),
        "symbol_footprint_bindings": component.get("bindings", []),
        "binding_evidence": binding_evidence,
        "retired_bindings": [_binding_row(manifest["bindings"][item])
                             for item in component.get("retired_bindings", [])
                             if item in manifest["bindings"]],
        "retired_resources": component.get("retired_resources", []),
        "evidence_artifacts": component.get("artifacts", []),
        "component_fact_store": manifest["component_facts"].get(key),
        "preferred_in": component.get("preferred_in", []),
        "manufacturers": sorted({str(item.get("manufacturer")) for item in sources
                                 if item.get("manufacturer")}),
        "source_semantics": [{
            "source_id": item.get("source_id"), "kind": item.get("kind"),
            "revision": item.get("revision"), "sha256": item.get("sha256"),
        } for item in sources],
        "semantic_hints": [{
            "symbol_lib_id": item.get("lib_id"),
            "description": item.get("summary", {}).get("properties", {}).get("Description"),
            "keywords": item.get("summary", {}).get("properties", {}).get("ki_keywords"),
            "pins": item.get("summary", {}).get("pins", []),
        } for item in symbols],
        "package_hints": [{
            "footprint_lib_id": item.get("lib_id"),
            "pad_count": item.get("summary", {}).get("pad_count"),
            "body_size_mm": item.get("summary", {}).get("body_size_mm"),
            "pitch_candidates_mm": item.get("summary", {}).get("pitch_candidates_mm", []),
            "has_exposed_pad": item.get("summary", {}).get("has_exposed_pad"),
        } for item in footprints],
        "datasheet_read_order": [
            "structured_extraction", "cached_page_text", "cached_page_image", "original_pdf"
        ],
    }
    manifest["semantic_profiles"][key] = profile
    component["semantic_profiles"] = [key]
    _atomic_json(_component_record_path(root, "semantic_profiles", key), profile)
    config = load_config()
    _build_component_directory(root, manifest, mpn, str(config.get("component_view_root", "components")))


def cache_pdf_assets(pdf_path: str | Path, config_path: str | Path | None = None) -> dict[str, Any]:
    """Persist searchable per-page text, page renders, and embedded images for a PDF."""
    config = load_config(config_path)
    pdf = Path(pdf_path).expanduser().resolve()
    pdf_sha256 = _sha256(pdf)
    digest = digest_hex(pdf_sha256)
    asset_id = f"pdf.{digest}"
    root = Path(config["root"])
    target = root / "assets" / "pdf" / digest
    record_path = root / "records" / "pdf_assets" / f"{digest}.json"
    if record_path.is_file():
        record = json.loads(record_path.read_text(encoding="utf-8"))
        if (root / record["asset_root"]).is_dir():
            record.setdefault("cache_key", f"pdf-cache.v1:{digest}")
            record["cache_status"] = "hit"
            return record
    settings = config.get("pdf_cache", {})
    staging = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    staging.mkdir(parents=True, exist_ok=False)
    try:
        info_path = staging / "pdfinfo.txt"
        page_count, info = pdf_page_count(pdf)
        info_path.write_text(info, encoding="utf-8")
        text_files: list[str] = []
        if settings.get("extract_text", True):
            combined = staging / "document.txt"
            run_pdf_tool("pdftotext", "-layout", str(pdf), str(combined))
            pages_dir = staging / "pages" / "text"
            pages_dir.mkdir(parents=True, exist_ok=True)
            pages = combined.read_text(encoding="utf-8", errors="replace").split("\f")
            for number in range(1, page_count + 1):
                page_path = pages_dir / f"page-{number:04d}.txt"
                page_path.write_text(pages[number - 1] if number <= len(pages) else "", encoding="utf-8")
                text_files.append(str(page_path.relative_to(staging)))
        image_files: list[str] = []
        if settings.get("render_pages", True):
            pages_dir = staging / "pages" / "images"
            pages_dir.mkdir(parents=True, exist_ok=True)
            prefix = pages_dir / "page"
            run_pdf_tool("pdftoppm", "-png", "-r", str(int(settings.get("page_image_dpi", 120))),
                         str(pdf), str(prefix))
            rendered = sorted(pages_dir.glob("page-*.png"),
                              key=lambda path: int(path.stem.rsplit("-", 1)[1]))
            for number, old_path in enumerate(rendered, 1):
                new_path = pages_dir / f"page-{number:04d}.png"
                if old_path != new_path:
                    old_path.rename(new_path)
                image_files.append(str(new_path.relative_to(staging)))
        embedded_files: list[str] = []
        if settings.get("extract_embedded_images", True):
            embedded = staging / "embedded"
            embedded.mkdir(parents=True, exist_ok=True)
            run_pdf_tool("pdfimages", "-png", str(pdf), str(embedded / "image"))
            embedded_files = [str(path.relative_to(staging)) for path in sorted(embedded.glob("*")) if path.is_file()]
        record = {
            "schema_version": "pdf_asset_bundle.v1", "asset_id": asset_id,
            "source_pdf_sha256": pdf_sha256, "page_count": page_count,
            "cache_key": f"pdf-cache.v1:{digest}", "cache_status": "hit",
            "asset_root": str(target.relative_to(root)), "pdfinfo": "pdfinfo.txt",
            "combined_text": "document.txt" if (staging / "document.txt").exists() else None,
            "page_text": text_files, "page_images": image_files,
            "embedded_images": embedded_files, "render_dpi": int(settings.get("page_image_dpi", 120)),
            "created_at": _now(),
        }
        _atomic_json(staging / "asset.json", record)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.rmtree(target)
        os.replace(staging, target)
        _atomic_json(record_path, record)
        manifest = _load_manifest(root)
        manifest["pdf_assets"][asset_id] = record
        _save_manifest(root, manifest)
        return record
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


# The kinds a source record may carry; anything else is refused before acquisition or
# publication, so a typo never lands in the shared library.
SOURCE_KINDS = frozenset({
    "datasheet", "reference_design", "application_note", "hardware_design_guide", "schematic",
    "mechanical_drawing", "pinout", "product_page", "standard", "kicad_footprint",
    "kicad_symbol_library", "user_confirmation", "private_vendor_material",
})


def publish_source_directory(source_directory: str | Path,
                             config_path: str | Path | None = None) -> dict[str, Any]:
    config = load_config(config_path)
    if not config.get("enabled", True) or not config.get("publish_sources", True):
        return {"success": True, "enabled": False, "sources_imported": 0}
    source_directory = Path(source_directory).expanduser().resolve()
    root = Path(config["root"])
    manifest = _load_manifest(root)
    imported = reused = 0
    for metadata_path in sorted(source_directory.glob("*/source.json")):
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if metadata.get("visibility") == "project_private":
            raise ValueError("project-private sources must not be published to the global library")
        if metadata.get("kind") not in SOURCE_KINDS:
            raise ValueError(f"unknown_source_kind: {metadata.get('kind')!r} in {metadata_path}")
        local_path = Path(str(metadata.get("local_path", "")))
        candidates = [metadata_path.parent / local_path.name]
        if ".kicad-auto" in local_path.parts:
            project_root = source_directory.parent.parent
            candidates.insert(0, project_root / local_path)
        payload = next((path for path in candidates if path.is_file()), None)
        if payload is None:
            raise ValueError(f"source payload missing for {metadata_path}")
        digest, blob = _store_blob(root, payload)
        pdf_assets = (cache_pdf_assets(payload, config_path)
                      if metadata.get("kind") == "datasheet" and payload.suffix.casefold() == ".pdf" else None)
        source_id = str(metadata.get("source_id") or f"source.{digest[7:19]}")
        record = {
            **metadata,
            "sha256": digest,
            "cache_key": source_cache_key(
                str(metadata.get("mpn") or ""), str(metadata.get("kind") or ""),
                str(metadata.get("revision") or ""),
            ),
            "cache_status": "hit",
            "declared_sha256": metadata.get("sha256"),
            "global_blob": str(blob.relative_to(root)),
            "global_library_root": str(root),
            "imported_at": _now(),
            "origin_metadata_path": str(metadata_path),
            "pdf_asset_id": pdf_assets.get("asset_id") if pdf_assets else None,
        }
        previous = manifest["sources"].get(source_id)
        if previous and previous.get("sha256") == digest:
            reused += 1
        else:
            imported += 1
        manifest["sources"][source_id] = record
        _atomic_json(root / "records" / "sources" / f"{source_id}.json", record)
        _link_component(manifest, str(metadata.get("mpn", "")), "sources", source_id)
        if pdf_assets:
            manifest["pdf_assets"][pdf_assets["asset_id"]] = pdf_assets
            _link_component(manifest, str(metadata.get("mpn", "")), "pdf_assets", pdf_assets["asset_id"])
        _rebuild_component_profile(root, manifest, str(metadata.get("mpn", "")))
    _save_manifest(root, manifest)
    return {"success": True, "enabled": True, "root": str(root),
            "sources_imported": imported, "sources_reused": reused}


def publish_extraction(mpn: str, extraction_path: str | Path,
                       config_path: str | Path | None = None) -> dict[str, Any]:
    source = Path(extraction_path).expanduser().resolve()
    return _publish_extraction_path(mpn, source, str(source), config_path)


def _publish_extraction_path(mpn: str, source: Path, origin_path: str | None,
                             config_path: str | Path | None = None) -> dict[str, Any]:
    config = load_config(config_path)
    if not config.get("enabled", True) or not config.get("publish_datasheet_extractions", True):
        return {"success": True, "enabled": False}
    root = Path(config["root"])
    manifest = _load_manifest(root)
    digest, blob = _store_blob(root, source)
    key = _component_key(mpn)
    record = {"mpn": mpn, "sha256": digest, "global_blob": str(blob.relative_to(root)),
              "published_at": _now(), "origin_path": origin_path}
    manifest["extractions"][key] = record
    _link_component(manifest, mpn, "extractions", key)
    _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return {"success": True, "enabled": True, "root": str(root), **record}


def publish_extraction_data(mpn: str, extraction: dict[str, Any],
                            config_path: str | Path | None = None,
                            origin_path: str | None = None) -> dict[str, Any]:
    """Publish generated extraction JSON without first creating a project-local file.

    ``origin_path`` names the publishing project's extraction cache, for provenance only.
    """
    config = load_config(config_path)
    root = Path(config["root"])
    incoming = root / ".incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    temporary = incoming / f"extraction-{uuid.uuid4().hex}.json"
    try:
        _atomic_json(temporary, extraction)
        return _publish_extraction_path(mpn, temporary, origin_path, config_path)
    finally:
        temporary.unlink(missing_ok=True)


def materialize_extraction(mpn: str, target_path: str | Path,
                           config_path: str | Path | None = None) -> dict[str, Any]:
    """Point a project cache entry at the immutable global extraction blob."""
    config = load_config(config_path)
    root = Path(config["root"])
    record = _load_manifest(root)["extractions"].get(_component_key(mpn))
    if not record:
        raise ValueError(f"global extraction not found: {mpn}")
    blob = root / record["global_blob"]
    if not blob.is_file():
        raise ValueError(f"global extraction blob missing: {blob}")
    target = Path(target_path).expanduser().absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    if config.get("project_materialization", "symlink") == "symlink":
        _replace_with_link(target, blob)
    else:
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        shutil.copy2(blob, temporary)
        os.replace(temporary, target)
    return {
        "mpn": mpn, "sha256": record["sha256"], "global_blob": str(blob),
        "local_path": str(target), "materialized_from_global": True,
        "materialization": config.get("project_materialization", "symlink"),
    }


def find_extraction(mpn: str, config_path: str | Path | None = None) -> Path | None:
    config = load_config(config_path)
    if not config.get("enabled", True):
        return None
    root = Path(config["root"])
    record = _load_manifest(root)["extractions"].get(_component_key(mpn))
    if not record:
        return None
    path = root / record["global_blob"]
    return path if path.is_file() else None


def find_sources(mpn: str, kind: str | None = None,
                 config_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return exact-MPN source records, optionally restricted by source kind."""
    config = load_config(config_path)
    if not config.get("enabled", True):
        return []
    root = Path(config["root"])
    manifest = _load_manifest(root)
    component = manifest["components"].get(_component_key(mpn), {})
    records = [_source_record_with_cache(root, manifest["sources"][source_id])
               for source_id in component.get("sources", [])
               if source_id in manifest["sources"]]
    if kind:
        records = [record for record in records if record.get("kind") == kind]
    return records


def source_acquisition_preflight(mpn: str, kind: str, revision: str = "",
                                 force_refresh: bool = False,
                                 config_path: str | Path | None = None) -> dict[str, Any]:
    """Gate acquisition behind an exact-MPN global lookup."""
    if kind not in SOURCE_KINDS:
        return {"status": "blocked", "network_allowed": False,
                "reason": "unknown_source_kind", "accepted_kinds": sorted(SOURCE_KINDS),
                "cache_key": None, "cache_status": "invalid", "sources": []}
    if not mpn.strip():
        return {"status": "blocked", "network_allowed": False,
                "reason": "exact_mpn_required", "cache_key": None,
                "cache_status": "invalid", "sources": []}
    cache_key = source_cache_key(mpn, kind, revision)
    records = find_sources(mpn, kind, config_path)
    if force_refresh:
        return {"status": "refresh_allowed", "network_allowed": True,
                "reason": "explicit_refresh", "cache_key": cache_key,
                "cache_status": "miss", "sources": records}
    if not records:
        return {"status": "acquisition_allowed", "network_allowed": True,
                "reason": "global_miss", "cache_key": cache_key,
                "cache_status": "miss", "sources": []}
    if any(record.get("cache_status") != "hit" for record in records):
        return {"status": "acquisition_allowed", "network_allowed": True,
                "reason": "global_stale", "cache_key": cache_key,
                "cache_status": "stale", "sources": records}
    if revision and not any(str(record.get("revision", "")) == revision for record in records):
        return {"status": "acquisition_allowed", "network_allowed": True,
                "reason": "revision_mismatch", "cache_key": cache_key,
                "cache_status": "stale", "sources": records}
    return {"status": "global_hit", "network_allowed": False,
            "reason": "exact_mpn_kind_match", "cache_key": cache_key,
            "cache_status": "hit", "sources": records}


def resolve_datasheet_resources(mpn: str, config_path: str | Path | None = None) -> dict[str, Any]:
    """Return the permanent datasheet fallback chain without reading the original PDF."""
    config = load_config(config_path)
    root = Path(config["root"])
    manifest = _load_manifest(root)
    component = manifest["components"].get(_component_key(mpn), {})
    extractions = [manifest["extractions"][item] for item in component.get("extractions", [])
                   if item in manifest["extractions"]]
    pdf_assets = [manifest["pdf_assets"][item] for item in component.get("pdf_assets", [])
                  if item in manifest["pdf_assets"]]
    originals = [_source_record_with_cache(root, manifest["sources"][item])
                 for item in component.get("sources", [])
                 if item in manifest["sources"] and manifest["sources"][item].get("kind") == "datasheet"]
    acquisition_mode = ("global_structured_hit" if extractions else
                        "global_pdf_cache_hit" if pdf_assets else
                        "global_original_pdf_hit" if originals else "global_miss")
    return {
        "schema_version": "datasheet_resource_chain.v1", "mpn": mpn,
        "acquisition_mode": acquisition_mode,
        "read_order": ["structured_extraction", "cached_page_text", "cached_page_image", "original_pdf"],
        "structured_extractions": [{**item, "path": str(root / item["global_blob"])} for item in extractions],
        "cached_pdf_assets": [{**item, "path": str(root / item["asset_root"])} for item in pdf_assets],
        "original_pdfs": [{**item, "path": str(root / item["global_blob"])} for item in originals],
    }


def component_facts_evidence_eligible(config_path: str | Path | None = None) -> bool:
    """Whether recorded component facts may be consumed as generation evidence.

    On by default: a hit means the original PDF and page images do not have to be
    read again. A store that is never trusted is pure overhead, so distrust is
    not the safety mechanism here.

    The safety mechanism is re-verification on miss. Every cache miss sends a
    reader back to the PDF, and the pages it opens carry facts recorded earlier
    that can be re-checked at no extra cost, so the store audits itself in
    proportion to how often it fails. Facts that always hit are never re-audited,
    which is why ``verification.count`` is tracked and surfaced per fact.

    Trust still stops where the store itself reports that it does not know:
    conflicting facts, a source-hash mismatch, or a stale predicate schema.
    """
    config = load_config(config_path)
    settings = config.get("component_facts") or {}
    return bool(config.get("enabled", True) and settings.get("evidence_eligible", True))


def publish_component_facts(mpn: str, store: dict[str, Any],
                            config_path: str | Path | None = None) -> dict[str, Any]:
    """Persist one exact-MPN fact store and index a summary in the manifest.

    The payload lives in ``records/component_facts/``; only a small summary
    enters ``manifest.json`` so the manifest stays a browsable index rather than
    growing a copy of every fact.
    """
    if not mpn.strip():
        raise ValueError("exact MPN required to publish component facts")
    config = load_config(config_path)
    if not config.get("enabled", True) or not config.get("publish_component_facts", True):
        return {"success": True, "enabled": False}
    root = Path(config["root"])
    manifest = _load_manifest(root)
    key = _component_key(mpn)
    facts = [item for item in store.get("facts", []) if isinstance(item, dict)]
    conditions = sorted({condition for item in facts for condition in item.get("conditions", [])})
    record_path = _component_record_path(root, "component_facts", key)
    _atomic_json(record_path, store)
    summary = {
        "schema_version": str(store.get("schema_version", "")),
        "mpn": mpn,
        "record_path": str(record_path.relative_to(root)),
        "active_facts": len(facts),
        "predicates": sorted({str(item.get("predicate")) for item in facts if item.get("predicate")}),
        "condition_vocabulary": conditions,
        "page_hint_sources": sorted((store.get("page_hints") or {}).keys()),
        "history_entries": len(store.get("history", []) or []),
        "updated_at": str(store.get("updated_at") or _now()),
        "published_at": _now(),
    }
    manifest["component_facts"][key] = summary
    _link_component(manifest, mpn, "component_facts", key)
    _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return {"success": True, "enabled": True, "root": str(root), **summary}


def find_component_facts(mpn: str, config_path: str | Path | None = None) -> dict[str, Any] | None:
    """Return the exact-MPN fact store payload, or None when nothing is recorded."""
    config = load_config(config_path)
    if not config.get("enabled", True) or not mpn.strip():
        return None
    root = Path(config["root"])
    summary = _load_manifest(root)["component_facts"].get(_component_key(mpn))
    if not summary:
        return None
    path = root / summary["record_path"]
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _component_preferences_path(root: Path) -> Path:
    return root / "records" / "component_preferences" / "global.json"


def find_component_preferences(config_path: str | Path | None = None) -> dict[str, Any] | None:
    """Return ``{store, sha256, record_path}`` for the global preference table, or None.

    None means the table was never written or the global library is disabled.  ``sha256`` is the
    hash of the file bytes, the guard a writer must present to replace it.
    """
    config = load_config(config_path)
    if not config.get("enabled", True):
        return None
    path = _component_preferences_path(Path(config["root"]))
    if not path.is_file():
        return None
    data = path.read_bytes()
    try:
        store = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid component preference table {path}: {exc}") from exc
    return {"store": store, "sha256": f"sha256:{hashlib.sha256(data).hexdigest()}",
            "record_path": str(path)}


def publish_component_preferences(store: dict[str, Any],
                                  config_path: str | Path | None = None) -> dict[str, Any]:
    """Persist the global component preference table and index it in the manifest.

    The table is one document (``records/component_preferences/global.json``); the manifest keeps
    only a summary.  Every MPN a ``must``/``prefer`` entry names is linked to its component record
    as ``preferred_in``, and links of removed entries are dropped, so a component profile shows
    which preferences currently select it.  The caller (``kicad_auto_mcp.sch.component_preferences``)
    owns validation and the stale-write guard.
    """
    config = load_config(config_path)
    if not config.get("enabled", True):
        return {"success": True, "enabled": False}
    root = Path(config["root"])
    manifest = _load_manifest(root)
    record_path = _component_preferences_path(root)
    _atomic_json(record_path, store)
    entries = store["entries"]
    summary = {
        "schema_version": store["schema_version"],
        "record_path": str(record_path.relative_to(root)),
        "entries": len(entries),
        "categories": sorted({item["category"] for item in entries}),
        "seed_version": store.get("seed_version"),
        "published_at": _now(),
        "sha256": _sha256(record_path),
    }
    manifest["component_preferences"] = summary
    wanted: dict[str, tuple[str, list[str]]] = {}
    for item in entries:
        if item["level"] == "avoid":
            continue
        for part in item["parts"]:
            # A series pattern (IL-G-*P-S3L2-SA) is not a component; only exact MPNs are linked.
            if part.get("mpn") and "*" not in part["mpn"]:
                ids = wanted.setdefault(_component_key(part["mpn"]), (part["mpn"], []))[1]
                if item["id"] not in ids:
                    ids.append(item["id"])
    changed: list[str] = []
    for key, component in manifest["components"].items():
        ids = sorted(wanted.get(key, ("", []))[1])
        if component.get("preferred_in", []) != ids:
            component["preferred_in"] = ids
            changed.append(component["mpn"])
    for key, (mpn, ids) in wanted.items():
        if key not in manifest["components"]:
            for identifier in sorted(ids):
                _link_component(manifest, mpn, "preferred_in", identifier)
            changed.append(mpn)
    for mpn in changed:
        _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return {"success": True, "enabled": True, "root": str(root), **summary}


def publish_assembly_placement(record: dict[str, Any],
                               config_path: str | Path | None = None) -> dict[str, Any]:
    """Persist one vendor placement correction (rotation/origin offset of a vendor footprint).

    The key is ``vendor|vendor_part|pad_fingerprint``: the correction belongs to a land pattern
    paired with a vendor part, not to a board, so every board using both reuses it.
    """
    key = str(record.get("record_key") or "")
    if key.count("|") != 2:
        raise ValueError("assembly placement record_key must be vendor|vendor_part|pad_fingerprint")
    config = load_config(config_path)
    if not config.get("enabled", True):
        return {"success": True, "enabled": False}
    root = Path(config["root"])
    manifest = _load_manifest(root)
    record_path = _component_record_path(root, "assembly_placement", key)
    stored = {**record, "updated_at": _now()}
    _atomic_json(record_path, stored)
    summary = {
        "vendor": record.get("vendor"),
        "vendor_part": record.get("vendor_part"),
        "footprint_lib_id": record.get("footprint_lib_id"),
        "rotation_offset_deg": record.get("rotation_offset_deg"),
        "offset_mm": record.get("offset_mm"),
        "verification": record.get("verification"),
        "record_path": str(record_path.relative_to(root)),
        "updated_at": stored["updated_at"],
    }
    manifest["assembly_placement"][key] = summary
    _save_manifest(root, manifest)
    return {"success": True, "enabled": True, "root": str(root), **summary}


def find_assembly_placement(key: str, config_path: str | Path | None = None) -> dict[str, Any] | None:
    """Return the stored placement correction for ``vendor|vendor_part|pad_fingerprint``."""
    config = load_config(config_path)
    if not config.get("enabled", True):
        return None
    path = _component_record_path(Path(config["root"]), "assembly_placement", key)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def publish_artifact(artifact_path: str | Path, config_path: str | Path | None = None) -> dict[str, Any]:
    config = load_config(config_path)
    if not config.get("enabled", True) or not config.get("publish_symbol_footprint_evidence", True):
        return {"success": True, "enabled": False}
    source = Path(artifact_path).expanduser().resolve()
    root = Path(config["root"])
    manifest = _load_manifest(root)
    digest, blob = _store_blob(root, source)
    data = json.loads(source.read_text(encoding="utf-8"))
    artifact_id = digest_hex(digest)
    record = {
        "artifact_id": artifact_id, "artifact_name": source.name,
        "schema_version": data.get("schema_version"), "generation_id": data.get("generation_id"),
        "sha256": digest, "global_blob": str(blob.relative_to(root)),
        "origin_path": str(source), "published_at": _now(),
    }
    manifest["artifacts"][artifact_id] = record
    generation = _safe_segment(str(data.get("generation_id") or "ungrouped"))
    direct_artifact = root / "imports" / generation / _safe_segment(source.name)
    direct_artifact.parent.mkdir(parents=True, exist_ok=True)
    if direct_artifact.exists():
        direct_artifact.unlink()
    _hardlink_file(root / record["global_blob"], direct_artifact)
    # Source rows name the part a datasheet documents ``mpn``; component rows use ``exact_mpn``.
    mpn_key = "mpn" if data.get("schema_version") in {"source_refs.v1", "semantic_source_refs.v1"} \
        else "exact_mpn"
    for item in data.get("items", []):
        if not isinstance(item, dict):
            continue
        mpn = str(item.get(mpn_key) or "")
        _link_component(manifest, mpn, "artifacts", artifact_id)
        _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return {"success": True, "enabled": True, "root": str(root), **record}


def publish_kicad_resource(mpn: str, kind: str, lib_id: str, resource_path: str | Path,
                           summary: dict[str, Any],
                           config_path: str | Path | None = None, *,
                           table_source: str) -> dict[str, Any]:
    """Snapshot an actual table-resolved KiCad symbol library or footprint definition.

    ``table_source`` is the library table the lib_id resolved through.  Only a ``global``
    table's library is published: a project table's library (``SP4Cam:S013``) is a project copy
    under a project nickname, and publishing it would pollute every other project's lookups.
    """
    if kind not in {"symbol", "footprint"}:
        raise ValueError("kind must be symbol or footprint")
    if table_source != "global":
        raise KicadAutoError(
            "project_library_not_global",
            f"{kind} {lib_id} resolves through the {table_source} library table; only global "
            "table libraries are published to the global library", lib_id=lib_id,
            table_source=table_source)
    _require_real_mpn(mpn, *((lib_id, None) if kind == "symbol" else (None, lib_id)))
    config = load_config(config_path)
    root = Path(config["root"])
    manifest = _load_manifest(root)
    retired = _retired_resource(manifest["components"].get(_component_key(mpn), {}), kind, lib_id)
    if retired:
        raise GlobalBindingRetiredError(
            f"{kind} {lib_id} is retired for exact MPN {mpn}: {retired.get('retired_reason')}",
            retired,
        )
    source = Path(resource_path).expanduser().resolve()
    digest, blob = _store_blob(root, source)
    resource_id = f"{kind}.{hashlib.sha256((lib_id + digest).encode()).hexdigest()}"
    retired = _retired_resource_id(manifest["components"].get(_component_key(mpn), {}), resource_id)
    if retired:
        raise GlobalBindingRetiredError(
            f"{kind} resource {resource_id} ({lib_id}) is retired for exact MPN {mpn}: "
            f"{retired.get('retired_reason')}", retired)
    collection = "symbols" if kind == "symbol" else "footprints"
    prior_mpns = manifest[collection].get(resource_id, {}).get("mpns", [])
    record = {
        "schema_version": "kicad_library_resource.v1", "resource_id": resource_id,
        "kind": kind, "mpns": sorted({*prior_mpns, mpn}), "lib_id": lib_id, "sha256": digest,
        "global_blob": str(blob.relative_to(root)), "origin_path": str(source),
        "summary": summary, "published_at": _now(),
    }
    manifest[collection][resource_id] = record
    _atomic_json(root / "records" / collection / f"{resource_id}.json", record)
    _link_component(manifest, mpn, collection, resource_id)
    _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return record


def publish_kicad_binding(mpn: str, symbol_resource_id: str, footprint_resource_id: str,
                          contract: dict[str, Any], resolution_mode: str,
                          config_path: str | Path | None = None) -> dict[str, Any]:
    if not str(mpn).strip():
        raise ValueError("exact MPN required to publish a symbol-footprint binding")
    config = load_config(config_path)
    root = Path(config["root"])
    manifest = _load_manifest(root)
    symbol = manifest["symbols"].get(symbol_resource_id)
    footprint = manifest["footprints"].get(footprint_resource_id)
    if not symbol or not footprint:
        raise ValueError("binding resources must already exist")
    _require_real_mpn(mpn, symbol["lib_id"], footprint["lib_id"])
    binding_id = "binding." + hashlib.sha256(
        f"{_component_key(mpn)}\0{symbol['lib_id']}\0{footprint['lib_id']}".encode()
    ).hexdigest()
    binding_key = component_binding_key(mpn, symbol["lib_id"], footprint["lib_id"])
    previous = manifest["bindings"].get(binding_id)
    if _binding_retired(previous):
        # The id is deterministic, so a plain overwrite would silently resurrect it.
        raise GlobalBindingRetiredError(
            f"binding {binding_id} for exact MPN {mpn} is retired: "
            f"{previous.get('retired_reason')}; reinstate it explicitly", _binding_row(previous),
        )
    component = manifest["components"].get(_component_key(mpn), {})
    for kind, lib_id, resource_id in (("symbol", symbol["lib_id"], symbol_resource_id),
                                      ("footprint", footprint["lib_id"], footprint_resource_id)):
        retired = (_retired_resource(component, kind, lib_id)
                   or _retired_resource_id(component, resource_id))
        if retired:
            raise GlobalBindingRetiredError(
                f"{kind} {lib_id} is retired for exact MPN {mpn}: {retired.get('retired_reason')}",
                retired,
            )
    record = {
        "schema_version": "kicad_symbol_footprint_binding.v1", "binding_id": binding_id,
        "status": "active", "exact_mpn": mpn, "binding_key": binding_key,
        "symbol_resource_id": symbol_resource_id,
        "footprint_resource_id": footprint_resource_id,
        "symbol_lib_id": symbol["lib_id"], "footprint_lib_id": footprint["lib_id"],
        "symbol_resource_sha256": symbol.get("sha256"),
        "footprint_resource_sha256": footprint.get("sha256"),
        "component_binding": {
            "binding_key": binding_key, "exact_mpn": mpn,
            "symbol_lib_id": symbol["lib_id"], "footprint_lib_id": footprint["lib_id"],
        },
        "contract": contract, "resolution_mode": resolution_mode, "updated_at": _now(),
        "history": list((previous or {}).get("history") or []),
    }
    manifest["bindings"][binding_id] = record
    _atomic_json(root / "records" / "bindings" / f"{binding_id}.json", record)
    _link_component(manifest, mpn, "bindings", binding_id)
    _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return record


def _origin_roots(config: dict[str, Any], extra: list[str] | None) -> list[Path]:
    """Config ``exclude_origin_prefixes`` plus the caller's, as resolved directory roots."""
    values = [*(config.get("exclude_origin_prefixes") or []), *(extra or [])]
    return [Path(str(value)).expanduser().resolve() for value in values if str(value).strip()]


def _origin_excluded(origin: str | None, roots: list[Path]) -> bool:
    """True when ``origin`` lies under one of ``roots``, compared by whole path components."""
    if not origin or not roots:
        return False
    path = Path(origin)
    return any(path == root or root in path.parents for root in roots)


def find_kicad_bindings(mpn: str, symbol_lib_id: str | None = None,
                        config_path: str | Path | None = None, *,
                        include_retired: bool = False,
                        exclude_origin_prefixes: list[str] | None = None) -> list[dict[str, Any]]:
    """Return exact-MPN bindings; retired ones only when ``include_retired`` is set.

    A binding whose symbol or footprint resource was last published from under an excluded
    origin (config ``exclude_origin_prefixes`` plus ``exclude_origin_prefixes``) is skipped for
    this lookup only; nothing is retired.
    """
    config = load_config(config_path)
    manifest = _load_manifest(Path(config["root"]))
    excluded_roots = _origin_roots(config, exclude_origin_prefixes)
    component = manifest["components"].get(_component_key(mpn), {})
    identifiers = list(component.get("bindings", []))
    if include_retired:
        identifiers += [item for item in component.get("retired_bindings", [])
                        if item not in identifiers]
    records = [manifest["bindings"][item] for item in identifiers if item in manifest["bindings"]]
    if not include_retired:
        records = [record for record in records if not _binding_retired(record) and not any(
            _retired_resource(component, kind, str(record.get(f"{kind}_lib_id") or ""))
            or _retired_resource_id(component, str(record.get(f"{kind}_resource_id") or ""))
            for kind in ("symbol", "footprint"))]
    if symbol_lib_id:
        records = [record for record in records if record.get("symbol_lib_id") == symbol_lib_id]
    if excluded_roots:
        records = [record for record in records if not any(_origin_excluded(
            manifest[collection].get(record[f"{kind}_resource_id"], {}).get("origin_path"),
            excluded_roots) for kind, collection in (("symbol", "symbols"),
                                                     ("footprint", "footprints")))]
    enriched = []
    for record in records:
        symbol = manifest["symbols"].get(record["symbol_resource_id"], {})
        footprint = manifest["footprints"].get(record["footprint_resource_id"], {})
        enriched.append({
            **record,
            "resource_evidence": {
                "symbol_sha256": symbol.get("sha256"),
                "footprint_sha256": footprint.get("sha256"),
                "symbol_resource_sha256": symbol.get("sha256"),
                "footprint_resource_sha256": footprint.get("sha256"),
                "symbol_summary": symbol.get("summary"),
                "footprint_summary": footprint.get("summary"),
            },
        })
    return enriched


# Binding retirement.
#
# A binding is never deleted: project receipts, footprint assignments and review
# bundles may already cite it, and the reason it was wrong is evidence in itself.
# Retirement moves the id from the component's active ``bindings`` list into
# ``retired_bindings``, so every reader of the active list (global hit, trusted
# fast path, semantic profile, component view, project reference) drops it
# without knowing retirement exists. The record keeps its content plus
# store-owned ``status``/``retired_*``/``superseded_by`` and an append-only
# ``history``. A retired symbol/footprint resource is scoped to one exact MPN by
# lib_id: the same file can be correct for another part.

_RETIREMENT_FIELDS = ("retired_at", "retired_by", "retired_reason", "superseded_by")


class GlobalBindingRetiredError(KicadAutoError, ValueError):
    """A publish would reuse a binding or resource retired for this exact MPN."""

    def __init__(self, message: str, retirement: dict[str, Any]) -> None:
        self.retirement = retirement
        super().__init__("global_binding_retired", message, retirement=retirement)


def _binding_retired(record: dict[str, Any] | None) -> bool:
    return bool(record) and record.get("status") == "retired"


def _retired_resource(component: dict[str, Any], kind: str, lib_id: str) -> dict[str, Any] | None:
    """A ``lib_id``-scope retirement: the lib_id is forbidden for this MPN with any content."""
    return next((entry for entry in component.get("retired_resources", [])
                 if entry["scope"] == "lib_id" and entry.get("kind") == kind
                 and entry.get("lib_id") == lib_id), None)


def _retired_resource_id(component: dict[str, Any], resource_id: str) -> dict[str, Any] | None:
    """A ``resource``-scope retirement: only this content (one resource id) is forbidden, so two
    same-named resources with different content can be told apart."""
    return next((entry for entry in component.get("retired_resources", [])
                 if entry["scope"] == "resource" and resource_id in entry.get("resource_ids", [])),
                None)


def _binding_row(record: dict[str, Any]) -> dict[str, Any]:
    """Compact identity and lifecycle view of one binding record."""
    return {
        "binding_id": record.get("binding_id"),
        "status": "retired" if _binding_retired(record) else "active",
        "exact_mpn": record.get("exact_mpn"),
        "binding_key": record.get("binding_key"),
        "symbol_lib_id": record.get("symbol_lib_id"),
        "footprint_lib_id": record.get("footprint_lib_id"),
        "resolution_mode": record.get("resolution_mode"),
        "updated_at": record.get("updated_at"),
        **{field: record.get(field) for field in _RETIREMENT_FIELDS if field in record},
    }


def _require_audit(reason: str, actor: str) -> tuple[str, str]:
    reason, actor = str(reason or "").strip(), str(actor or "").strip()
    if not reason:
        raise ValueError("a reason is required")
    if not actor:
        raise ValueError("an actor is required")
    return reason, actor


def select_kicad_binding(mpn: str, footprint_lib_id: str, symbol_lib_id: str | None = None,
                         config_path: str | Path | None = None) -> str:
    """Resolve exactly one active binding id from its human-readable identity."""
    matches = [record["binding_id"] for record in find_kicad_bindings(mpn, symbol_lib_id, config_path)
               if record.get("footprint_lib_id") == footprint_lib_id]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one active binding of {mpn} with footprint "
                         f"{footprint_lib_id}, found {len(matches)}: {matches}")
    return matches[0]


def retire_kicad_binding(binding_id: str, *, reason: str, actor: str,
                         superseded_by: str | None = None, retire_symbol: bool = False,
                         retire_footprint: bool = False, dry_run: bool = True,
                         config_path: str | Path | None = None) -> dict[str, Any]:
    """Retire one binding, optionally naming its successor and retiring its resources.

    ``retire_footprint``/``retire_symbol`` additionally forbid that lib_id for this
    exact MPN with any partner, which is the right scope for a resource that is
    itself wrong for the part (e.g. mirrored pin numbering). They refuse while
    another active binding of the MPN still uses the lib_id.
    """
    reason, actor = _require_audit(reason, actor)
    root = Path(load_config(config_path)["root"])
    manifest = _load_manifest(root)
    record = manifest["bindings"].get(binding_id)
    if not record:
        raise ValueError(f"global binding not found: {binding_id}")
    if _binding_retired(record):
        raise ValueError(f"global binding already retired: {binding_id}")
    mpn = str(record["exact_mpn"])
    component = manifest["components"].get(_component_key(mpn))
    if component is None:
        raise ValueError(f"component not found in global library: {mpn}")
    retired_kinds = [kind for kind, enabled in (("symbol", retire_symbol),
                                                ("footprint", retire_footprint)) if enabled]
    if superseded_by:
        successor = manifest["bindings"].get(superseded_by)
        if (superseded_by == binding_id or not successor or _binding_retired(successor) or
                superseded_by not in component.get("bindings", [])):
            raise ValueError("superseded_by must name another active binding of the same exact MPN")
        for kind in retired_kinds:
            if successor.get(f"{kind}_lib_id") == record.get(f"{kind}_lib_id"):
                raise ValueError(f"successor {superseded_by} uses the {kind} being retired")
    stamp = _now()
    retired_resources = []
    for kind in retired_kinds:
        lib_id = str(record.get(f"{kind}_lib_id") or "")
        if _retired_resource(component, kind, lib_id):
            continue
        users = [other for other in component.get("bindings", []) if other != binding_id and
                 manifest["bindings"].get(other, {}).get(f"{kind}_lib_id") == lib_id]
        if users:
            raise ValueError(f"{kind} {lib_id} is still used by active binding(s) of {mpn}: "
                             f"{users}; retire them first")
        collection = "symbols" if kind == "symbol" else "footprints"
        resource_ids = [item for item in component.get(collection, [])
                        if manifest[collection].get(item, {}).get("lib_id") == lib_id]
        component[collection] = [item for item in component.get(collection, [])
                                 if item not in resource_ids]
        retired_resources.append({
            "scope": "lib_id", "kind": kind, "lib_id": lib_id, "resource_ids": resource_ids,
            "binding_id": binding_id, "retired_at": stamp, "retired_by": actor,
            "retired_reason": reason, "superseded_by": superseded_by,
        })
    component.setdefault("retired_resources", []).extend(retired_resources)
    component["bindings"] = [item for item in component.get("bindings", []) if item != binding_id]
    component.setdefault("retired_bindings", [])
    if binding_id not in component["retired_bindings"]:
        component["retired_bindings"].append(binding_id)
    updated = {
        **record, "status": "retired", "retired_at": stamp, "retired_by": actor,
        "retired_reason": reason, "superseded_by": superseded_by,
        "history": [*(record.get("history") or []), {
            "event": "retired", "at": stamp, "actor": actor, "reason": reason,
            "superseded_by": superseded_by,
            "retired_resources": [{"kind": item["kind"], "lib_id": item["lib_id"]}
                                  for item in retired_resources],
        }],
    }
    result = {"success": True, "dry_run": dry_run, **_binding_row(updated),
              "retired_resources": retired_resources, "active_bindings": len(component["bindings"])}
    if dry_run:
        return result
    manifest["bindings"][binding_id] = updated
    _atomic_json(root / "records" / "bindings" / f"{binding_id}.json", updated)
    _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return result


def reinstate_kicad_binding(binding_id: str, *, reason: str, actor: str, dry_run: bool = True,
                            config_path: str | Path | None = None) -> dict[str, Any]:
    """Undo one retirement, including the resources retired together with it."""
    reason, actor = _require_audit(reason, actor)
    root = Path(load_config(config_path)["root"])
    manifest = _load_manifest(root)
    record = manifest["bindings"].get(binding_id)
    if not _binding_retired(record):
        raise ValueError(f"global binding is not retired: {binding_id}")
    mpn = str(record["exact_mpn"])
    component = manifest["components"].get(_component_key(mpn))
    if component is None:
        raise ValueError(f"component not found in global library: {mpn}")
    for kind in ("symbol", "footprint"):
        entry = _retired_resource(component, kind, str(record.get(f"{kind}_lib_id") or ""))
        if entry and entry.get("binding_id") != binding_id:
            raise ValueError(f"{kind} {entry['lib_id']} was retired for {mpn} together with "
                             f"{entry.get('binding_id')}; reinstate that binding first")
    restored = [entry for entry in component.get("retired_resources", [])
                if entry["scope"] == "lib_id" and entry.get("binding_id") == binding_id]
    component["retired_resources"] = [entry for entry in component.get("retired_resources", [])
                                      if entry not in restored]
    for entry in restored:
        collection = "symbols" if entry["kind"] == "symbol" else "footprints"
        for resource_id in entry.get("resource_ids", []):
            if resource_id in manifest[collection]:
                _link_component(manifest, mpn, collection, resource_id)
    component["retired_bindings"] = [item for item in component.get("retired_bindings", [])
                                     if item != binding_id]
    _link_component(manifest, mpn, "bindings", binding_id)
    stamp = _now()
    updated = {
        **{key: value for key, value in record.items() if key not in _RETIREMENT_FIELDS},
        "status": "active",
        "history": [*(record.get("history") or []), {
            "event": "reinstated", "at": stamp, "actor": actor, "reason": reason,
            "restored_resources": [{"kind": item["kind"], "lib_id": item["lib_id"]}
                                   for item in restored],
        }],
    }
    result = {"success": True, "dry_run": dry_run, **_binding_row(updated),
              "restored_resources": restored, "active_bindings": len(component["bindings"])}
    if dry_run:
        return result
    manifest["bindings"][binding_id] = updated
    _atomic_json(root / "records" / "bindings" / f"{binding_id}.json", updated)
    _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return result


def retire_kicad_resource(mpn: str, resource_id: str, *, reason: str, actor: str,
                          dry_run: bool = True,
                          config_path: str | Path | None = None) -> dict[str, Any]:
    """Retire one symbol/footprint resource (one content) of one exact MPN.

    Unlike ``retire_kicad_binding(retire_footprint=True)``, which forbids a lib_id with any
    content, this forbids only ``resource_id``: two resources that share a lib_id but differ in
    content (two ``Stamp-P4:Stamp-P4`` symbols) can be told apart.  Refused while an active
    binding of the MPN still uses the resource.
    """
    reason, actor = _require_audit(reason, actor)
    root = Path(load_config(config_path)["root"])
    manifest = _load_manifest(root)
    component = manifest["components"].get(_component_key(mpn))
    if component is None:
        raise ValueError(f"component not found in global library: {mpn}")
    kind = "symbol" if resource_id.startswith("symbol.") else "footprint"
    collection = "symbols" if kind == "symbol" else "footprints"
    record = manifest[collection].get(resource_id)
    if record is None or resource_id not in component.get(collection, []):
        raise ValueError(f"{resource_id} is not an active {kind} resource of {mpn}")
    users = [binding for binding in component.get("bindings", [])
             if manifest["bindings"].get(binding, {}).get(f"{kind}_resource_id") == resource_id]
    if users:
        raise ValueError(f"{resource_id} is still used by active binding(s) of {mpn}: {users}; "
                         "retire them first")
    entry = {"scope": "resource", "kind": kind, "lib_id": record["lib_id"],
             "resource_ids": [resource_id], "binding_id": None, "retired_at": _now(),
             "retired_by": actor, "retired_reason": reason, "superseded_by": None}
    result = {"success": True, "dry_run": dry_run, "mpn": mpn, "retired_resource": entry}
    if dry_run:
        return result
    component[collection] = [item for item in component[collection] if item != resource_id]
    component.setdefault("retired_resources", []).append(entry)
    _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return result


def reinstate_kicad_resource(mpn: str, resource_id: str, *, reason: str, actor: str,
                             dry_run: bool = True,
                             config_path: str | Path | None = None) -> dict[str, Any]:
    """Undo one ``resource``-scope retirement."""
    _require_audit(reason, actor)
    root = Path(load_config(config_path)["root"])
    manifest = _load_manifest(root)
    component = manifest["components"].get(_component_key(mpn))
    entry = _retired_resource_id(component or {}, resource_id)
    if component is None or entry is None:
        raise ValueError(f"{resource_id} is not retired for {mpn}")
    result = {"success": True, "dry_run": dry_run, "mpn": mpn, "restored_resource": entry}
    if dry_run:
        return result
    component["retired_resources"] = [item for item in component["retired_resources"] if item is not entry]
    _link_component(manifest, mpn, "symbols" if entry["kind"] == "symbol" else "footprints", resource_id)
    _rebuild_component_profile(root, manifest, mpn)
    _save_manifest(root, manifest)
    return result


def describe_component_bindings(mpn: str, config_path: str | Path | None = None) -> dict[str, Any]:
    """List active and retired bindings plus retired resources for one exact MPN."""
    manifest = _load_manifest(Path(load_config(config_path)["root"]))
    component = manifest["components"].get(_component_key(mpn), {})
    rows = {field: [_binding_row(manifest["bindings"][item]) for item in component.get(field, [])
                    if item in manifest["bindings"]]
            for field in ("bindings", "retired_bindings")}
    return {"success": True, "mpn": component.get("mpn", mpn), "active": rows["bindings"],
            "retired": rows["retired_bindings"],
            "retired_resources": component.get("retired_resources", [])}


def describe_component_resources(mpn: str, config_path: str | Path | None = None) -> dict[str, Any]:
    """Every global resource of one exact MPN with where it came from and whether it is active.

    ``origin_exists`` is false when the publishing project (or file) is gone, which is how
    resources left behind by an abandoned run show up.
    """
    config = load_config(config_path)
    root = Path(config["root"])
    manifest = _load_manifest(root)
    key = _component_key(mpn)
    component = manifest["components"].get(key)
    if component is None:
        raise ValueError(f"component not found in global library: {mpn}")
    excluded_roots = _origin_roots(config, None)

    def origin(path: str | None) -> dict[str, Any]:
        return {"origin_path": path, "origin_exists": Path(path).exists() if path else None,
                "origin_excluded_by_config": _origin_excluded(path, excluded_roots)}

    retired_ids = {resource_id for entry in component.get("retired_resources", [])
                   for resource_id in entry.get("resource_ids", [])}
    kicad: dict[str, list[dict[str, Any]]] = {}
    for collection in ("symbols", "footprints"):
        identifiers = [*component.get(collection, []),
                       *(item for item in sorted(retired_ids) if item in manifest[collection]
                         and item not in component.get(collection, []))]
        kicad[collection] = [{
            "resource_id": identifier, "lib_id": record.get("lib_id"),
            "status": "retired" if identifier in retired_ids else "active",
            "sha256": record.get("sha256"), "published_at": record.get("published_at"),
            "shared_with_mpns": [item for item in record.get("mpns", []) if item != component["mpn"]],
            **origin(record.get("origin_path")),
        } for identifier in identifiers if (record := manifest[collection].get(identifier))]
    bindings = []
    for identifier in [*component.get("bindings", []), *component.get("retired_bindings", [])]:
        record = manifest["bindings"].get(identifier)
        if not record:
            continue
        resources = {kind: manifest[collection].get(record.get(f"{kind}_resource_id"), {})
                     for kind, collection in (("symbol", "symbols"), ("footprint", "footprints"))}
        bindings.append({
            **_binding_row(record),
            **{f"{kind}_{field}": value for kind, resource in resources.items()
               for field, value in origin(resource.get("origin_path")).items()},
        })
    extractions = [{"extraction_id": identifier, "sha256": record.get("sha256"),
                    "published_at": record.get("published_at"), **origin(record.get("origin_path"))}
                   for identifier in component.get("extractions", [])
                   if (record := manifest["extractions"].get(identifier))]
    incoming = root / ".incoming"

    def source_origin(record: dict[str, Any]) -> str | None:
        # ``source_store.py add`` publishes from a temporary .incoming directory, which names no project.
        path = record.get("origin_metadata_path")
        return None if not path or incoming in Path(path).parents else path

    sources = [{"source_id": identifier, "kind": record.get("kind"),
                "revision": record.get("revision"), "sha256": record.get("sha256"),
                "acquisition_mode": record.get("acquisition_mode"),
                "original_url": record.get("original_url"),
                "published_at": record.get("imported_at") or record.get("acquired_at"),
                **origin(source_origin(record))}
               for identifier in component.get("sources", [])
               if (record := manifest["sources"].get(identifier))]
    profile = _component_record_path(root, "semantic_profiles", key)
    return {"success": True, "mpn": component["mpn"], "global_library_root": str(root),
            "symbols": kicad["symbols"], "footprints": kicad["footprints"],
            "bindings": bindings, "extractions": extractions, "sources": sources,
            "semantic_profile": {"path": str(profile), "exists": profile.is_file(),
                                 "updated_at": manifest["semantic_profiles"].get(key, {}).get("updated_at")}}


def retired_binding_exclusions(mpn: str, symbol_lib_id: str,
                               config_path: str | Path | None = None) -> dict[str, Any]:
    """What a resolver must not bind ``mpn`` to when it uses ``symbol_lib_id``.

    ``footprints`` maps footprint lib_id to the retirement that forbids it: a
    retired binding with this exact symbol, or a footprint retired for the MPN.
    ``symbol`` is set when the symbol itself is retired for the MPN.
    """
    empty: dict[str, Any] = {"symbol": None, "footprints": {}}
    config = load_config(config_path)
    if not config.get("enabled", True) or not str(mpn).strip():
        return empty
    manifest = _load_manifest(Path(config["root"]))
    component = manifest["components"].get(_component_key(mpn))
    if not component:
        return empty

    def summary(source: str, entry: dict[str, Any]) -> dict[str, Any]:
        successor = manifest["bindings"].get(entry.get("superseded_by") or "", {})
        return {"source": source, "binding_id": entry.get("binding_id"),
                **{field: entry.get(field) for field in _RETIREMENT_FIELDS},
                "superseded_by_footprint_lib_id": successor.get("footprint_lib_id")}

    footprints: dict[str, dict[str, Any]] = {}
    for binding_id in component.get("retired_bindings", []):
        record = manifest["bindings"].get(binding_id, {})
        if _binding_retired(record) and record.get("symbol_lib_id") == symbol_lib_id:
            footprints[str(record.get("footprint_lib_id"))] = summary("binding", record)
    for entry in component.get("retired_resources", []):
        if entry.get("kind") == "footprint":
            footprints[str(entry.get("lib_id"))] = summary("footprint_resource", entry)
    symbol = _retired_resource(component, "symbol", symbol_lib_id)
    return {"symbol": summary("symbol_resource", symbol) if symbol else None,
            "footprints": footprints}


def materialize_component_reference(mpn: str, project_root: str | Path,
                                    config_path: str | Path | None = None) -> dict[str, Any]:
    """Create a project-local reference manifest and symlinks without copying global resources."""
    config = load_config(config_path)
    root = Path(config["root"])
    manifest = _load_manifest(root)
    key = _component_key(mpn)
    component = manifest["components"].get(key)
    if not component:
        raise ValueError(f"component not found in global library: {mpn}")
    project_root = Path(project_root).expanduser().resolve()
    ref_root = project_root / ".kicad-auto" / "library_refs" / hashlib.sha256(key.encode()).hexdigest()[:16]
    links = ref_root / "resources"
    links.mkdir(parents=True, exist_ok=True)
    linked: list[dict[str, str]] = []
    identifiers = [
        *(('source', item) for item in component.get("sources", [])),
        *(('extraction', item) for item in component.get("extractions", [])),
        *(('symbol', item) for item in component.get("symbols", [])),
        *(('footprint', item) for item in component.get("footprints", [])),
    ]
    collections = {"source": "sources", "extraction": "extractions",
                   "symbol": "symbols", "footprint": "footprints"}
    # Link names are positional, so a link left over from an earlier, longer
    # resource list (e.g. before a retirement) must be repointed or removed.
    def point(target: Path, source: Path, directory: bool = False) -> None:
        if target.is_symlink() and target.resolve(strict=False) == source.resolve(strict=False):
            return
        _replace_with_link(target, source, directory)

    for resource_kind, identifier in identifiers:
        record = manifest[collections[resource_kind]].get(identifier)
        if not record or not record.get("global_blob"):
            continue
        source = root / record["global_blob"]
        target = links / f"{resource_kind}-{len(linked):03d}{source.suffix}"
        point(target, source)
        linked.append({"kind": resource_kind, "id": identifier,
                       "path": str(target.relative_to(project_root))})
    for identifier in component.get("pdf_assets", []):
        record = manifest["pdf_assets"].get(identifier)
        if not record:
            continue
        source = root / record["asset_root"]
        target = links / f"pdf-assets-{len(linked):03d}"
        point(target, source, directory=True)
        linked.append({"kind": "pdf_assets", "id": identifier,
                       "path": str(target.relative_to(project_root))})
    binding_evidence = [_binding_evidence(manifest["bindings"][binding_id])
                        for binding_id in component.get("bindings", [])
                        if binding_id in manifest["bindings"]]
    reference = {
        "schema_version": "global_component_reference.v1", "mpn": component["mpn"],
        "global_library_root": str(root), "semantic_profile_id": key,
        "resources": linked, "component_bindings": binding_evidence,
        "retired_component_bindings": [_binding_row(manifest["bindings"][item])
                                       for item in component.get("retired_bindings", [])
                                       if item in manifest["bindings"]],
        "created_at": _now(),
    }
    profile_path = root / "records" / "semantic_profiles" / f"{hashlib.sha256(key.encode()).hexdigest()}.json"
    if profile_path.is_file():
        target = links / "semantic-profile.json"
        point(target, profile_path)
        linked.append({"kind": "semantic_profile", "id": key,
                       "path": str(target.relative_to(project_root))})
    current = {Path(item["path"]).name for item in linked}
    for stale in links.iterdir():
        if stale.name in current or stale.name.startswith("."):
            continue
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
        else:
            stale.unlink()
    _atomic_json(ref_root / "reference.json", reference)
    return {**reference, "reference_path": str(ref_root / "reference.json")}


def import_paths(paths: list[str | Path], config_path: str | Path | None = None, *,
                 dry_run: bool = True) -> dict[str, Any]:
    """Publish source directories, artifacts and extractions under ``paths``.

    ``dry_run`` (the default) only lists what would be published; nothing is written.
    """
    if dry_run:
        return {"success": True, "dry_run": True, "root": load_config(config_path)["root"],
                "operations": _planned_imports(paths)}
    results: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for raw_path in paths:
        path = Path(raw_path).expanduser().resolve()
        if path in seen:
            continue
        seen.add(path)
        if (path / "source.json").is_file():
            results.append(publish_source_directory(path.parent, config_path))
        elif any(path.glob("*/source.json")):
            results.append(publish_source_directory(path, config_path))
        if path.is_dir():
            for artifact in sorted(path.rglob("*.json")):
                if artifact.name in ARTIFACT_NAMES or ".kicad-auto/staging" in str(artifact):
                    results.append(publish_artifact(artifact, config_path))
                elif artifact.parent.name == "extracted" and artifact.name != "manifest.json":
                    try:
                        data = json.loads(artifact.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    mpn = str(data.get("mpn") or "")
                    if mpn:
                        results.append(publish_extraction(mpn, artifact, config_path))
    config = load_config(config_path)
    return {"success": True, "dry_run": False, "root": config["root"], "operations": results}


def _planned_imports(paths: list[str | Path]) -> list[dict[str, str]]:
    """What ``import_paths`` would publish, in the same order, without reading the library."""
    planned: list[dict[str, str]] = []
    seen: set[Path] = set()
    for raw_path in paths:
        path = Path(raw_path).expanduser().resolve()
        if path in seen:
            continue
        seen.add(path)
        if (path / "source.json").is_file():
            planned.append({"operation": "publish_source_directory", "path": str(path.parent)})
        elif any(path.glob("*/source.json")):
            planned.append({"operation": "publish_source_directory", "path": str(path)})
        if path.is_dir():
            for artifact in sorted(path.rglob("*.json")):
                if artifact.name in ARTIFACT_NAMES or ".kicad-auto/staging" in str(artifact):
                    planned.append({"operation": "publish_artifact", "path": str(artifact)})
                elif artifact.parent.name == "extracted" and artifact.name != "manifest.json":
                    planned.append({"operation": "publish_extraction", "path": str(artifact)})
    return planned


def materialize_source(source_id: str, project_root: str | Path,
                       config_path: str | Path | None = None) -> dict[str, Any]:
    config = load_config(config_path)
    root = Path(config["root"])
    raw_record = _load_manifest(root)["sources"].get(source_id)
    if not raw_record:
        raise ValueError(f"global source not found: {source_id}")
    record = _source_record_with_cache(root, raw_record)
    if record.get("cache_status") != "hit":
        raise ValueError(
            f"global source cache is {record.get('cache_status')}: {source_id}"
        )
    blob = root / record["global_blob"]
    project_root = Path(project_root).expanduser().resolve()
    directory = project_root / ".kicad-auto" / "sources" / source_id
    directory_existed = directory.exists()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / Path(str(record.get("local_path") or blob.name)).name
    payload_was_current = False
    if target.is_symlink():
        payload_was_current = target.resolve(strict=False) == blob
    elif target.is_file():
        payload_was_current = _sha256(target) == record["sha256"]
    metadata_path = directory / "source.json"
    metadata_was_current = False
    if metadata_path.is_file():
        try:
            existing_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            metadata_was_current = (existing_metadata.get("sha256") == record["sha256"] and
                                    existing_metadata.get("source_id") == source_id)
        except (OSError, json.JSONDecodeError):
            pass
    if config.get("project_materialization", "symlink") == "symlink":
        if target.is_symlink():
            if target.resolve(strict=False) != blob:
                _replace_with_link(target, blob)
        elif target.exists():
            if _sha256(target) != record["sha256"]:
                raise ValueError(f"refusing to replace changed project source: {target}")
            _replace_with_link(target, blob)
        else:
            _replace_with_link(target, blob)
    elif not target.exists():
        shutil.copy2(blob, target)
    local_record = {key: value for key, value in record.items()
                    if key not in {"global_blob", "global_library_root", "origin_metadata_path"}}
    local_record["local_path"] = str(target.relative_to(project_root))
    local_record["materialized_from_global"] = True
    _atomic_json(metadata_path, local_record)
    if payload_was_current and metadata_was_current:
        materialization_status = "already_materialized"
    elif directory_existed:
        materialization_status = "partial_recovered"
    else:
        materialization_status = "materialized"
    local_record["materialization_status"] = materialization_status
    local_record["project_export"] = _export_to_project(project_root, local_record)
    return local_record


def _export_to_project(project_root: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Mirror one public source into the project's committed, flat ``sources/``."""
    if not is_public_source(record):
        return {"status": "not_public"}
    result = export_project_sources(project_root, dry_run=False,
                                    source_ids={record["source_id"]})
    if not result["success"]:
        return {"status": "blocked", "conflicts": result["conflicts"],
                "blockers": result["blockers"]}
    item = next(item for item in result["items"] if item["source_id"] == record["source_id"])
    return {"status": item["action"], "path": item["path"]}


def materialize_component_sources(mpn: str, project_root: str | Path, kind: str | None = None,
                                  config_path: str | Path | None = None) -> list[dict[str, Any]]:
    records = find_sources(mpn, kind, config_path)
    if not records:
        raise ValueError(f"no global sources found for exact MPN: {mpn}")
    return [materialize_source(record["source_id"], project_root, config_path) for record in records]


def materialize_datasheet_resources(
    mpn: str, project_root: str | Path, extraction_filename: str | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Materialize one exact-MPN global resource chain into the project.

    Payloads land in machine-local ``.kicad-auto`` (source PDFs are also exported to the
    committed ``sources/``); the structured extraction goes to the local extraction cache.
    """
    project_root = Path(project_root).expanduser().resolve()
    chain = resolve_datasheet_resources(mpn, config_path)
    if chain["acquisition_mode"] == "global_miss":
        return {**chain, "materialization_status": "missing", "project_resources": []}
    project_resources: list[dict[str, Any]] = []
    statuses: list[str] = []
    reference = materialize_component_reference(mpn, project_root, config_path)
    project_resources.append({"kind": "component_reference",
                              "path": reference["reference_path"]})
    for source in find_sources(mpn, "datasheet", config_path):
        materialized = materialize_source(source["source_id"], project_root, config_path)
        statuses.append(materialized["materialization_status"])
        export = materialized["project_export"]
        if (materialized["materialization_status"] == "already_materialized"
                and export["status"] in {"create", "replace_symlink"}):
            statuses.append("partial_recovered")
        path = project_root / (export.get("path") or materialized["local_path"])
        project_resources.append({**materialized, "kind": "original_pdf", "path": str(path)})
    if chain["structured_extractions"]:
        filename = extraction_filename or f"{_safe_segment(mpn)}.json"
        target = project_root / EXTRACTION_CACHE / filename
        before = target.exists() or target.is_symlink()
        materialized = materialize_extraction(mpn, target, config_path)
        statuses.append("already_materialized" if before else "materialized")
        project_resources.append({"kind": "structured_extraction",
                                  "path": materialized["local_path"]})
    status = ("partial_recovered" if "partial_recovered" in statuses else
              "already_materialized" if statuses and all(item == "already_materialized" for item in statuses)
              else "materialized")
    return {**chain, "materialization_status": status,
            "project_resources": project_resources,
            "component_reference_path": reference["reference_path"]}


def _single_active_binding(mpn: str, binding_id: str | None,
                           config_path: str | Path | None) -> dict[str, Any]:
    bindings = find_kicad_bindings(mpn, config_path=config_path)
    if binding_id:
        bindings = [item for item in bindings if item["binding_id"] == binding_id]
    if len(bindings) != 1:
        raise ValueError(f"expected exactly one active global binding of {mpn}"
                         + (f" with id {binding_id}" if binding_id else "")
                         + f", found {len(bindings)}; pass --binding-id one of "
                         + str(sorted(item["binding_id"] for item in bindings)))
    return bindings[0]


def _project_library_conflict(message: str, **reason: Any) -> KicadAutoError:
    return KicadAutoError("project_library_conflict", message, **reason)


def _symbol_install(project: Path, lib_id: str, blob: Path) -> dict[str, Any]:
    """The project symbol library bytes after adding ``lib_id`` from the global library file."""
    nickname, name = lib_id.split(":", 1)
    relative = f"libraries/{nickname}.kicad_sym"
    target = project / relative
    if not target.is_file():
        return {"path": relative, "action": "install", "data": blob.read_bytes()}
    if target.read_bytes() == blob.read_bytes():
        return {"path": relative, "action": "unchanged", "data": None}
    content = blob.read_text(encoding="utf-8")
    existing = target.read_text(encoding="utf-8")
    start, end = top_level_symbol_spans(content)[name]
    block = content[start:end]
    spans = top_level_symbol_spans(existing)
    if name in spans:
        if existing[slice(*spans[name])] == block:
            return {"path": relative, "action": "unchanged", "data": None}
        raise _project_library_conflict(
            f"{relative} already defines a different symbol {name}", path=relative, lib_id=lib_id)
    close = existing.rstrip().rfind(")")
    # The merged file no longer hashes to the global resource, so resolution reaches the part
    # through its validated symbol default instead of the trusted global-binding fingerprint.
    return {"path": relative, "action": "merge",
            "data": (existing[:close].rstrip() + "\n\t" + block + "\n)\n").encode("utf-8")}


def install_component(mpn: str, project_root: str | Path, binding_id: str | None = None, *,
                      dry_run: bool = True,
                      config_path: str | Path | None = None) -> dict[str, Any]:
    """Install the symbol and footprint of one active global binding of ``mpn`` into the project.

    Each side is written under the binding's own lib_id: the symbol into
    ``libraries/<nickname>.kicad_sym`` (a byte copy of the global library file, or merged into an
    existing project library that lacks the symbol), the footprint into
    ``libraries/<nickname>.pretty/<name>.kicad_mod``, both registered in the project
    sym/fp-lib-table with ``${KIPRJMOD}`` URIs. A side whose lib_id already resolves through a
    global table to the same content is left alone. A different same-named symbol, footprint file
    or table entry is refused. Provenance goes to ``libraries/manifest.json``
    ``installed_bindings[]``. Repeating an install changes nothing.
    """
    binding = _single_active_binding(mpn, binding_id, config_path)
    root = Path(load_config(config_path)["root"])
    manifest = _load_manifest(root)
    project = Path(project_root).expanduser().resolve()
    if not any(project.glob("*.kicad_pro")):
        raise ValueError(f"project_root has no .kicad_pro: {project}")
    tables = resolve_effective_library_tables(project)
    writes: dict[Path, bytes] = {}
    sides: dict[str, dict[str, Any]] = {}
    for kind, collection in (("symbol", "symbols"), ("footprint", "footprints")):
        lib_id = binding[f"{kind}_lib_id"]
        nickname, name = lib_id.split(":", 1)
        resource = manifest[collection][binding[f"{kind}_resource_id"]]
        blob = root / resource["global_blob"]
        scope = tables["entry_scopes"][kind].get(nickname)
        if scope == "global":
            resolved = exact_library_item(kind, lib_id, tables["tables"][kind])
            if not resolved or _sha256(Path(resolved["path"])) != resource["sha256"]:
                raise _project_library_conflict(
                    f"{lib_id} resolves through the global {kind} table to other content; a "
                    "project copy would shadow that library", lib_id=lib_id)
            sides[kind] = {"lib_id": lib_id, "action": "global_table", "path": resolved["path"]}
            continue
        if kind == "symbol":
            plan = _symbol_install(project, lib_id, blob)
            uri_path = plan["path"]
        else:
            uri_path = f"libraries/{nickname}.pretty"
            relative = f"{uri_path}/{name}.kicad_mod"
            target = project / relative
            if target.is_file() and _sha256(target) != resource["sha256"]:
                raise _project_library_conflict(
                    f"{relative} already exists with different content", path=relative,
                    lib_id=lib_id)
            plan = {"path": relative, "action": "unchanged" if target.is_file() else "install",
                    "data": None if target.is_file() else blob.read_bytes()}
        if plan["data"] is not None:
            writes[project / plan["path"]] = plan["data"]
        table_path = project / ("sym-lib-table" if kind == "symbol" else "fp-lib-table")
        try:
            table = table_with_library(
                table_path.read_text(encoding="utf-8") if table_path.is_file() else None,
                kind, nickname, f"${{KIPRJMOD}}/{uri_path}")
        except ValueError as exc:
            raise _project_library_conflict(str(exc), lib_id=lib_id) from exc
        if table is not None:
            writes[table_path] = table.encode("utf-8")
        sides[kind] = {"lib_id": lib_id, "action": plan["action"], "path": plan["path"],
                       "table_changed": table is not None}
    record = {"binding_id": binding["binding_id"], "exact_mpn": binding["exact_mpn"],
              **{f"{kind}_{field}": binding[f"{kind}_{field}"]
                 for kind in ("symbol", "footprint")
                 for field in ("lib_id", "resource_id", "resource_sha256")}}
    manifest_path = project / MANIFEST_RELATIVE_PATH
    document = (json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file()
                else {"schema_version": MANIFEST_SCHEMA})
    installed = [item for item in document.get("installed_bindings", [])
                 if item["binding_id"] != record["binding_id"]]
    if record not in document.get("installed_bindings", []):
        document["installed_bindings"] = sorted([*installed, record],
                                                key=lambda item: item["binding_id"])
        errors = schema_errors(document, load_public_schema(MANIFEST_SCHEMA))
        if errors:
            raise ValueError(f"{MANIFEST_RELATIVE_PATH} would not match {MANIFEST_SCHEMA}: "
                             + "; ".join(errors[:10]))
        writes[manifest_path] = json_text(document).encode("utf-8")
    result = {"success": True, "dry_run": dry_run, "mpn": binding["exact_mpn"],
              "binding_id": binding["binding_id"], "symbol": sides["symbol"],
              "footprint": sides["footprint"], "status": "installed" if writes else "unchanged",
              "files_to_write": sorted(str(path.relative_to(project)) for path in writes)}
    if dry_run or not writes:
        return result
    with writer_lock(project, f"install-component-{uuid.uuid4().hex}"):
        for path, data in writes.items():
            write_bytes_atomic(path, data)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config")
    subparsers = parser.add_subparsers(dest="command", required=True)
    importer = subparsers.add_parser("import", help="publish sources/artifacts/extractions; "
                                                    "dry-run unless --apply")
    importer.add_argument("paths", nargs="+")
    materializer = subparsers.add_parser("materialize-source")
    materializer.add_argument("--source-id", required=True)
    materializer.add_argument("--project-root", required=True)
    finder = subparsers.add_parser("find-sources")
    finder.add_argument("--mpn", required=True)
    finder.add_argument("--kind")
    component_ref = subparsers.add_parser("materialize-component")
    component_ref.add_argument("--mpn", required=True)
    component_ref.add_argument("--project-root", required=True)
    installer = subparsers.add_parser(
        "install-component", help="install the symbol and footprint of one exact MPN's active "
                                  "global binding into the project's libraries/ and lib tables")
    installer.add_argument("--mpn", required=True)
    installer.add_argument("--project-root", required=True)
    installer.add_argument("--binding-id", help="binding to install when the MPN has several")
    facts = subparsers.add_parser("find-component-facts")
    facts.add_argument("--mpn", required=True)
    subparsers.add_parser("find-component-preferences",
                          help="the global component preference table and its sha256")
    lister = subparsers.add_parser(
        "list-bindings", help="active and retired symbol-footprint bindings of one exact MPN")
    lister.add_argument("--mpn", required=True)
    resources = subparsers.add_parser(
        "list-resources", help="every global resource of one exact MPN with origin_path, "
                               "published_at and active/retired status")
    resources.add_argument("--mpn", required=True)
    retire = subparsers.add_parser(
        "retire-binding", help="retire one binding; it stays auditable but is never resolved again",
        description="Select the binding by --binding-id, or by --mpn and --footprint-lib-id "
                    "(plus --symbol-lib-id when the MPN has several bindings with that footprint).")
    reinstate = subparsers.add_parser(
        "reinstate-binding", help="undo one retirement together with the resources it retired")
    retire_resource = subparsers.add_parser(
        "retire-resource", help="retire one symbol/footprint resource (one content) of an exact MPN; "
                                "a same-named resource with other content stays active")
    reinstate_resource = subparsers.add_parser(
        "reinstate-resource", help="undo one retire-resource")
    for command in (retire, reinstate):
        command.add_argument("--binding-id")
    for command in (retire, reinstate, retire_resource, reinstate_resource):
        command.add_argument("--reason", required=True)
        command.add_argument("--actor", required=True)
    for command in (retire_resource, reinstate_resource):
        command.add_argument("--mpn", required=True)
        command.add_argument("--resource-id", required=True,
                             help="resource id from list-resources (symbol.<hex> / footprint.<hex>)")
    for command in (importer, installer, retire, reinstate, retire_resource, reinstate_resource):
        command.add_argument("--apply", action="store_true",
                             help="write; without it the command is a dry run that reports what "
                                  "would change")
    retire.add_argument("--mpn")
    retire.add_argument("--footprint-lib-id")
    retire.add_argument("--symbol-lib-id")
    retire.add_argument("--superseded-by", metavar="BINDING_ID",
                        help="active binding of the same exact MPN that replaces this one")
    retire.add_argument("--retire-footprint", action="store_true",
                        help="also forbid this footprint lib_id for the MPN with any symbol")
    retire.add_argument("--retire-symbol", action="store_true",
                        help="also forbid this symbol lib_id for the MPN with any footprint")
    args = parser.parse_args()
    try:
        if args.command == "list-bindings":
            result = describe_component_bindings(args.mpn, args.config)
        elif args.command == "list-resources":
            result = describe_component_resources(args.mpn, args.config)
        elif args.command == "retire-binding":
            binding_id = args.binding_id
            if not binding_id:
                if not args.mpn or not args.footprint_lib_id:
                    raise ValueError("pass --binding-id, or --mpn with --footprint-lib-id")
                binding_id = select_kicad_binding(args.mpn, args.footprint_lib_id,
                                                  args.symbol_lib_id, args.config)
            result = retire_kicad_binding(
                binding_id, reason=args.reason, actor=args.actor,
                superseded_by=args.superseded_by, retire_symbol=args.retire_symbol,
                retire_footprint=args.retire_footprint, dry_run=not args.apply,
                config_path=args.config,
            )
        elif args.command == "reinstate-binding":
            if not args.binding_id:
                raise ValueError("--binding-id is required")
            result = reinstate_kicad_binding(args.binding_id, reason=args.reason,
                                             actor=args.actor, dry_run=not args.apply,
                                             config_path=args.config)
        elif args.command == "retire-resource":
            result = retire_kicad_resource(args.mpn, args.resource_id, reason=args.reason,
                                           actor=args.actor, dry_run=not args.apply,
                                           config_path=args.config)
        elif args.command == "reinstate-resource":
            result = reinstate_kicad_resource(args.mpn, args.resource_id, reason=args.reason,
                                              actor=args.actor, dry_run=not args.apply,
                                              config_path=args.config)
        elif args.command == "import":
            result = import_paths(args.paths, args.config, dry_run=not args.apply)
        elif args.command == "materialize-source":
            result = materialize_source(args.source_id, args.project_root, args.config)
        elif args.command == "install-component":
            result = install_component(args.mpn, args.project_root, args.binding_id,
                                       dry_run=not args.apply, config_path=args.config)
        elif args.command == "find-sources":
            result = {"success": True, "sources": find_sources(args.mpn, args.kind, args.config)}
        elif args.command == "find-component-preferences":
            result = {"success": True, "table": find_component_preferences(args.config)}
        elif args.command == "find-component-facts":
            result = {"success": True, "mpn": args.mpn,
                      "evidence_eligible": component_facts_evidence_eligible(args.config),
                      "store": find_component_facts(args.mpn, args.config)}
        else:
            result = materialize_component_reference(args.mpn, args.project_root, args.config)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
