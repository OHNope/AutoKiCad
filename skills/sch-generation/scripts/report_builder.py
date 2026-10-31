#!/usr/bin/env python3
"""Compile the schematic-generation technical report from persisted evidence.

The report is deliberately a projection, not a second source of design truth.  All
claims point back to generation artifacts and source references; the Markdown view is
rendered from the same JSON document so the two cannot drift.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Iterable
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    cache_pdf_assets, commit_project_paths, write_json_atomic as _atomic_json, workflow_state_path,
    file_sha256 as _sha256, load_global_library_config as load_config, resolve_datasheet_resources,
    write_text_atomic as _atomic_text,
)


REPORT_SCHEMA_VERSION = "sch_generation_report.v1"
REPORT_MARKDOWN_SCHEMA_VERSION = "sch_generation_report_markdown.v1"
REPORT_JSON_NAME = "generation_report.json"
REPORT_MARKDOWN_NAME = "generation_report.md"
REPORT_ASSET_ROOT = "report-assets"
#: The committed, visible directory reports are exported to, relative to the project root.
EXPORTED_REPORTS_DIR = "reports"
REVIEW_SUMMARY_NAME = "review_summary.md"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _load(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.is_file():
        return {} if default is None else default
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {} if default is None else default
    return value if isinstance(value, dict) else ({} if default is None else default)


def _safe_segment(value: str) -> str:
    result = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value).strip())
    return result[:80] or "source"


def _root_from_manifest(staging: Path, manifest: dict[str, Any]) -> Path:
    return (staging / str(manifest.get("project", {}).get("project_root", "../../.."))).resolve()


def _rel(path: Path, base: Path) -> str:
    try:
        return str(path.resolve().relative_to(base.resolve()))
    except ValueError:
        return str(path)


def _artifact_files(staging: Path) -> list[tuple[str, Path]]:
    names = (
        "project_spec", "topology_spec", "semantic_manifest", "constraint_set",
        "source_refs", "footprint_assignment", "parameter_results",
        "confidence_annotations", "generation_errors", "object_refs",
        "placement_analysis_evidence", "generation_report",
        "verification_receipt", "evidence_closure_receipt",
        "final_object_binding_receipt",
    )
    result: list[tuple[str, Path]] = []
    for name in names:
        path = staging / f"{name}.json"
        if path.is_file():
            result.append((name, path))
    return result


def _walk(value: Any, path: str = "") -> Iterable[tuple[str, Any]]:
    yield path, value
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}/{key}" if path else f"/{key}"
            yield from _walk(child, child_path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, f"{path}/{index}")


def _string_values(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    if isinstance(value, dict):
        identifier = value.get("source_id")
        return [identifier.strip()] if isinstance(identifier, str) and identifier.strip() else []
    return []


def _refs(item: Any) -> tuple[list[str], list[str]]:
    source_refs: set[str] = set()
    evidence_refs: set[str] = set()
    for path, value in _walk(item):
        key = path.rsplit("/", 1)[-1].casefold()
        values = _string_values(value)
        if key in {"source_ref", "source_id", "source_refs"}:
            source_refs.update(values)
        elif key == "evidence_refs":
            evidence_refs.update(values)
        elif isinstance(value, str):
            if value.startswith("source."):
                source_refs.add(value)
            elif value.startswith("evidence.") or value.startswith("profile."):
                evidence_refs.add(value)
    return sorted(source_refs), sorted(evidence_refs)


def _urls(value: Any) -> list[str]:
    found: set[str] = set()
    for path, child in _walk(value):
        key = path.rsplit("/", 1)[-1].casefold()
        if key in {"url", "uri", "source_url", "reference_url", "web_url", "link"}:
            if isinstance(child, str) and child.startswith(("http://", "https://")):
                found.add(child.strip())
            elif isinstance(child, list):
                found.update(item.strip() for item in child if isinstance(item, str)
                             and item.startswith(("http://", "https://")))
    return sorted(found)


def _pages(value: Any) -> list[int]:
    result: set[int] = set()
    page_keys = {"page", "pages", "pdf_page", "pdf_pages", "page_number", "page_numbers",
                 "pdf_page_number", "pdf_page_numbers"}
    for path, child in _walk(value):
        key = path.rsplit("/", 1)[-1].casefold()
        if key not in page_keys:
            continue
        values = child if isinstance(child, list) else [child]
        for value_item in values:
            try:
                page = int(value_item)
            except (TypeError, ValueError):
                continue
            if page > 0:
                result.add(page)
    return sorted(result)


def _resolve_path(raw: Any, project_root: Path) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = Path(raw).expanduser()
    return (candidate if candidate.is_absolute() else project_root / candidate).resolve()


def _source_path(source: dict[str, Any], project_root: Path) -> Path | None:
    # ``local_path`` is the project's persisted copy; ``path`` is the global-library blob merged
    # in from the datasheet resource chain.
    for key in ("local_path", "path"):
        path = _resolve_path(source.get(key), project_root)
        if path is not None and path.is_file():
            return path
    return None


def _resource_chain(source: dict[str, Any]) -> dict[str, Any]:
    mpn = str(source.get("mpn") or "").strip()
    if not mpn:
        return {}
    try:
        chain = resolve_datasheet_resources(mpn)
    except Exception:
        return {}
    return chain if isinstance(chain, dict) else {}


def _merge_source_record(source: dict[str, Any], chain: dict[str, Any]) -> dict[str, Any]:
    originals = chain.get("original_pdfs", []) if isinstance(chain, dict) else []
    chain_source = originals[0] if originals and isinstance(originals[0], dict) else {}
    merged = {**chain_source, **source}
    merged["resource_chain"] = chain
    return merged


def _provenance(source: dict[str, Any], path: Path | None, chain: dict[str, Any]) -> dict[str, Any]:
    cache_status = str(source.get("cache_status") or "").strip() or None
    acquisition = str(chain.get("acquisition_mode") or "").strip() or None
    if source.get("visibility") == "project_private":
        origin = "project_private"
    elif source.get("materialized_from_global") is True:
        origin = "project_materialized_from_global"
    elif cache_status == "hit" or acquisition in {
        "global_structured_hit", "global_pdf_cache_hit", "global_original_pdf_hit",
    }:
        origin = "global_library_cache"
    elif source.get("url") and path is None:
        origin = "web_reference"
    elif path is not None:
        origin = "project_file"
    else:
        origin = "unknown"
    layers: list[str] = []
    if chain.get("structured_extractions"):
        layers.append("structured_extraction")
    if chain.get("cached_pdf_assets"):
        layers.extend(["cached_page_text", "cached_page_image"])
    if chain.get("original_pdfs"):
        layers.append("original_pdf")
    return {
        "origin": origin,
        "cache_status": cache_status or ("hit" if origin == "global_library_cache" else "unknown"),
        "cache_key": source.get("cache_key"),
        "acquisition_mode": acquisition,
        "resource_layers": layers,
        "global_cache": origin in {"global_library_cache", "project_materialized_from_global"},
        "local_path_is_symlink": bool(path and path.is_symlink()),
    }


def _asset_root(chain: dict[str, Any], source: dict[str, Any], project_root: Path) -> Path | None:
    candidates: list[Path] = []
    raw_root = source.get("asset_root") or source.get("pdf_asset_root")
    if isinstance(raw_root, str):
        candidate = _resolve_path(raw_root, project_root)
        if candidate is not None:
            candidates.append(candidate)
    for item in chain.get("cached_pdf_assets", []) if isinstance(chain, dict) else []:
        if isinstance(item, dict):
            path = _resolve_path(item.get("path") or item.get("asset_root"), project_root)
            if path is not None:
                candidates.append(path)
    return next((candidate for candidate in candidates if candidate.is_dir()), None)


def _ensure_asset_root(source: dict[str, Any], chain: dict[str, Any], project_root: Path) -> Path | None:
    existing = _asset_root(chain, source, project_root)
    if existing is not None:
        return existing
    pdf = _source_path(source, project_root)
    if pdf is None or pdf.suffix.casefold() != ".pdf":
        return None
    try:
        record = cache_pdf_assets(pdf)
    except Exception:
        return None
    raw_root = record.get("asset_root") if isinstance(record, dict) else None
    if not isinstance(raw_root, str):
        return None
    try:
        return (Path(load_config()["root"]).expanduser().resolve() / raw_root).resolve()
    except Exception:
        pass
    return _resolve_path(raw_root, project_root)


def _page_image(asset_root: Path, page: int) -> Path | None:
    expected = asset_root / "pages" / "images" / f"page-{page:04d}.png"
    if expected.is_file():
        return expected
    for candidate in (
        asset_root / "pages" / "images" / f"page-{page}.png",
        asset_root / "pages" / "images" / f"page-{page:03d}.png",
    ):
        if candidate.is_file():
            return candidate
    return None


def _copy_page_assets(
    source: dict[str, Any], pages: list[int], chain: dict[str, Any],
    staging: Path, project_root: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not pages:
        return [], []
    asset_root = _ensure_asset_root(source, chain, project_root)
    if asset_root is None:
        return [], ["datasheet page image cache is unavailable"]
    source_id = str(source.get("source_id") or "source")
    destination_root = staging / REPORT_ASSET_ROOT / "datasheets" / _safe_segment(source_id)
    assets: list[dict[str, Any]] = []
    missing: list[str] = []
    for page in pages:
        image = _page_image(asset_root, page)
        if image is None:
            missing.append(f"PDF page {page} image is unavailable")
            continue
        target = destination_root / f"page-{page:04d}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or _sha256(target) != _sha256(image):
            shutil.copy2(image, target)
        assets.append({
            "asset_id": f"asset.{_safe_segment(source_id)}.pdf_page_{page}",
            "role": "datasheet_pdf_page_screenshot",
            "page": page,
            "mime_type": "image/png",
            "path": _rel(target, staging),
            "sha256": _sha256(target),
            "source_pdf_sha256": source.get("sha256") or chain.get("source_pdf_sha256"),
            "cache_snapshot": True,
        })
    return assets, missing


def _source_entries(
    staging: Path, project_root: Path, sources: list[dict[str, Any]],
    *, include_assets: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    entries: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    unresolved: list[str] = []
    for source in sources:
        source_id = str(source.get("source_id") or "").strip()
        if not source_id:
            unresolved.append("source_refs contains an item without source_id")
            continue
        chain = _resource_chain(source)
        merged = _merge_source_record(source, chain)
        local = _source_path(merged, project_root)
        pages = _pages(source)
        if str(source.get("kind") or "").casefold() == "datasheet" and not pages:
            unresolved.append(f"{source_id}: datasheet evidence has no PDF page locator")
        assets, asset_gaps = (
            _copy_page_assets(merged, pages, chain, staging, project_root)
            if include_assets else ([], [])
        )
        unresolved.extend(f"{source_id}: {gap}" for gap in asset_gaps)
        urls = _urls(source)
        if not urls and isinstance(merged.get("url"), str) and merged["url"].strip():
            urls = [merged["url"].strip()]
        entry = {
            "source_id": source_id,
            "kind": source.get("kind", "unknown"),
            "title": source.get("title") or source.get("name") or source_id,
            "mpn_scope": source.get("mpn_scope") or ([source.get("mpn")] if source.get("mpn") else []),
            "revision": source.get("revision"),
            "sha256": source.get("sha256") or ("" if local is None else _sha256(local)),
            "url": urls[0] if urls else None,
            "urls": urls,
            "local_path": source.get("local_path"),
            "retrieved_at": source.get("retrieved_at"),
            "locator": {
                "pdf_pages": pages,
                "sections": source.get("sections") or (
                    [source.get("section")] if source.get("section") else []
                ),
            },
            "provenance": _provenance(merged, local, chain),
            "assets": assets,
            "used_by": [],
        }
        entries.append(entry)
        for page in pages:
            page_assets = [item for item in assets if item.get("page") == page]
            evidence.append({
                "evidence_id": f"evidence.{_safe_segment(source_id)}.pdf_page_{page}",
                "source_ref": source_id,
                "kind": "datasheet_page",
                "title": f"{entry['title']} PDF p.{page}",
                "locator": {
                    "pdf_page": page,
                    "sections": source.get("sections") or (
                        [source.get("section")] if source.get("section") else []
                    ),
                },
                "urls": urls,
                "quote": source.get("quote") or source.get("evidence_text") or None,
                "assets": page_assets,
                "provenance": entry["provenance"],
            })
    return entries, evidence, unresolved


def _usage_map(staging: Path, source_entries: list[dict[str, Any]]) -> None:
    by_id = {item["source_id"]: item for item in source_entries}
    for kind, path in _artifact_files(staging):
        if kind in {"generation_report", "verification_receipt", "evidence_closure_receipt"}:
            continue
        document = _load(path)
        for item_path, item in _walk(document.get("items", []), "/items"):
            if not isinstance(item, dict):
                continue
            source_refs, evidence_refs = _refs(item)
            if not source_refs and not evidence_refs:
                continue
            item_id = next((str(item[key]) for key in (
                "decision_id", "requirement_id", "constraint_id", "param_id", "relation_id",
                "object_ref_id", "error_id", "block_id", "id",
            ) if isinstance(item.get(key), str) and item[key]), item_path)
            usage = {"artifact_kind": kind, "item_id": item_id, "item_path": item_path,
                     "evidence_refs": evidence_refs}
            for source_ref in source_refs:
                if source_ref in by_id:
                    by_id[source_ref]["used_by"].append(usage)


def _decision_items(staging: Path) -> list[dict[str, Any]]:
    decisions: list[dict[str, Any]] = []
    decision_kinds = {"project_spec", "semantic_manifest", "parameter_results",
                      "footprint_assignment", "confidence_annotations", "generation_errors"}
    for kind, path in _artifact_files(staging):
        if kind not in decision_kinds:
            continue
        document = _load(path)
        for item_path, item in _walk(document.get("items", []), "/items"):
            if not isinstance(item, dict):
                continue
            source_refs, evidence_refs = _refs(item)
            if not (source_refs or evidence_refs or kind in {"parameter_results", "generation_errors"}):
                continue
            identifier = next((str(item[key]) for key in (
                "decision_id", "requirement_id", "constraint_id", "param_id", "relation_id",
                "object_ref_id", "error_id", "block_id", "id",
            ) if isinstance(item.get(key), str) and item[key]), f"{kind}{item_path}")
            statement = next((str(item[key]) for key in (
                "message", "text", "selection_reason", "formula", "notes", "reason",
            ) if isinstance(item.get(key), str) and item[key].strip()),
                             f"{item.get('kind', kind)} decision")
            decisions.append({
                "decision_id": identifier,
                "artifact_kind": kind,
                "statement": statement,
                "status": item.get("status") or item.get("state") or "recorded",
                "object_refs": item.get("object_refs") or item.get("object_ref_id") or [],
                "source_refs": source_refs,
                "evidence_refs": evidence_refs,
                "confidence": item.get("confidence"),
            })
    return decisions


def _workflow_summary(staging: Path, project_root: Path) -> dict[str, Any]:
    schematic = str(_load(staging / "handoff_manifest.json").get("project", {}).get("schematic_path", ""))
    workflow = _load(workflow_state_path((project_root / schematic).resolve()))
    phases = []
    for receipt in workflow.get("receipts", []) if isinstance(workflow, dict) else []:
        if not isinstance(receipt, dict):
            continue
        phases.append({
            "phase": receipt.get("phase"), "sequence": receipt.get("sequence"),
            "status": receipt.get("status"),
            "input_schematic_sha256": receipt.get("input_snapshot", {}).get("schematic_sha256"),
            "output_schematic_sha256": receipt.get("output_snapshot", {}).get("schematic_sha256"),
            "artifact_kinds": sorted({item.get("kind") for item in
                                       receipt.get("output_snapshot", {}).get("artifacts", [])
                                       if isinstance(item, dict) and item.get("kind")}),
        })
    return {"workflow_id": workflow.get("workflow_id"), "phase": workflow.get("phase"),
            "status": workflow.get("status"), "phases": phases}


def _markdown(report: dict[str, Any]) -> str:
    project = report.get("project", {})
    summary = report.get("summary", {})
    lines = [
        "# 原理图生成技术报告",
        "",
        f"- Generation: `{report.get('generation_id', '')}`",
        f"- 状态: **{report.get('state', '')}**",
        f"- 生成时间: `{project.get('generated_at', '')}`",
        f"- Schematic snapshot: `{project.get('schematic_sha256', '')}`",
        f"- Topology fingerprint: `{project.get('topology_fingerprint') or '未提供'}`",
        "",
        "## 1. 结果摘要",
        "",
        f"{summary.get('narrative') or '本报告由已持久化的 generation artifact 和来源证据自动编译。'}",
        "",
        f"- 设计决策: {len(report.get('design_decisions', []))}",
        f"- 来源: {len(report.get('sources', []))}",
        f"- 证据条目: {len(report.get('evidence', []))}",
        f"- 待人工确认: {len(report.get('unresolved', []))}",
        "",
        "## 2. 设计决策与实现依据",
        "",
    ]
    decisions = report.get("design_decisions", [])
    if not decisions:
        lines.append("暂无带有 source/evidence 绑定的设计决策记录。")
    for decision in decisions:
        refs = ", ".join(f"`{item}`" for item in decision.get("source_refs", [])) or "无直接来源引用"
        evidence_refs = ", ".join(f"`{item}`" for item in decision.get("evidence_refs", []))
        lines.extend([
            f"### `{decision.get('decision_id', '')}`",
            "",
            f"{decision.get('statement', '')}",
            "",
            f"- 来源: {refs}",
            f"- 证据引用: {evidence_refs or '无'}",
            f"- 状态/置信度: `{decision.get('status', '')}` / `{decision.get('confidence') or '未声明'}`",
            "",
        ])
    lines.extend(["## 3. 来源与缓存溯源", "", "| 来源 | 类型 | URL | PDF 页码 | 缓存状态 |", "|---|---|---|---:|---|"])
    for source in report.get("sources", []):
        urls = "<br>".join(f"[{url}]({url})" for url in source.get("urls", [])) or "-"
        pages = ", ".join(str(page) for page in source.get("locator", {}).get("pdf_pages", [])) or "-"
        provenance = source.get("provenance", {})
        cache = f"{provenance.get('origin')} / {provenance.get('cache_status')}"
        lines.append(f"| `{source.get('source_id')}` {source.get('title', '')} | {source.get('kind', '')} | {urls} | {pages} | `{cache}` |")
    lines.extend(["", "## 4. Datasheet 页面截图", ""])
    screenshots = [asset for source in report.get("sources", []) for asset in source.get("assets", [])]
    if not screenshots:
        lines.append("没有可用的页码截图；请检查 source evidence 是否包含 `pdf_page`/`page` 定位，以及全局 PDF cache 是否可用。")
    for asset in screenshots:
        lines.extend([
            f"### PDF p.{asset.get('page')} — `{asset.get('source_pdf_sha256') or 'hash 未提供'}`",
            "",
            f"![datasheet page {asset.get('page')}]({asset.get('path')})",
            "",
            f"- Evidence asset: `{asset.get('path')}`",
            f"- Asset hash: `{asset.get('sha256')}`",
            "",
        ])
    lines.extend(["## 5. 验证与流程收据", "", "```json", json.dumps(report.get("verification", {}), ensure_ascii=False, indent=2, sort_keys=True), "```", ""])
    lines.extend(["## 6. 待处理与证据缺口", ""])
    unresolved = report.get("unresolved", [])
    if unresolved:
        lines.extend(f"- {item}" for item in unresolved)
    else:
        lines.append("没有未解决的报告编译缺口。")
    lines.extend(["", "## 7. Artifact 索引", "", "| 类型 | 路径 | SHA-256 |", "|---|---|---|"])
    for artifact in report.get("artifacts", []):
        lines.append(f"| `{artifact.get('kind')}` | `{artifact.get('path')}` | `{artifact.get('sha256')}` |")
    lines.append("")
    return "\n".join(lines)


def build_report(staging: str | Path, state: str | None = None,
                 *, include_assets: bool = True) -> dict[str, Any]:
    """Build and persist JSON + Markdown reports for one generation staging bundle."""
    staging = Path(staging).expanduser().resolve()
    manifest = _load(staging / "handoff_manifest.json")
    generation_id = str(manifest.get("generation_id") or staging.name)
    project_root = _root_from_manifest(staging, manifest)
    source_document = _load(staging / "source_refs.json", {"items": []})
    sources = [item for item in source_document.get("items", []) if isinstance(item, dict)]
    source_entries, evidence, unresolved = _source_entries(
        staging, project_root, sources, include_assets=include_assets,
    )
    _usage_map(staging, source_entries)
    decisions = _decision_items(staging)
    errors = _load(staging / "generation_errors.json", {"items": []}).get("items", [])
    for item in errors if isinstance(errors, list) else []:
        if isinstance(item, dict) and item.get("severity") in {"blocking", "error"}:
            unresolved.append(str(item.get("message") or item.get("error_id") or "generation error"))
    schematic_path = _resolve_path(manifest.get("project", {}).get("schematic_path"), project_root)
    verification_path = staging / "verification_receipt.json"
    verification = _load(verification_path)
    if verification:
        verification = {
            "status": verification.get("status"),
            "generation_checks": verification.get("generation_checks", {}),
            "counts": verification.get("counts", {}),
            "receipt": {"path": verification_path.name, "sha256": _sha256(verification_path)},
        }
    artifact_refs: dict[str, str] = {}
    artifacts: list[dict[str, Any]] = []
    for kind, path in _artifact_files(staging):
        if kind == "generation_report":
            # A report must not claim its own pre-write hash.  The handoff
            # manifest binds the final report bytes after compilation.
            continue
        artifact_refs[kind] = path.name
        artifacts.append({"kind": kind, "path": path.name, "sha256": _sha256(path)})
    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generation_id": generation_id,
        "state": state or manifest.get("state", "draft"),
        "project": {
            "generated_at": _now(),
            "generator": manifest.get("producer", {}).get("name", "kicad-auto-sch-generation"),
            "mvp_scope": "single_sheet_core_parts_given",
            "schematic_path": _rel(schematic_path, project_root) if schematic_path else None,
            "schematic_sha256": (manifest.get("project", {}).get("schematic_sha256")
                                  or (_sha256(schematic_path) if schematic_path and schematic_path.is_file() else None)),
            "topology_fingerprint": manifest.get("project", {}).get("topology_fingerprint"),
        },
        "summary": {
            "narrative": manifest.get("report_summary") or "",
            "core_parts": [item.get("human_ref") or item.get("reference")
                           for item in _load(staging / "object_refs.json", {"items": []}).get("items", [])
                           if isinstance(item, dict) and item.get("role") == "core_part"],
            "generated_blocks": [item.get("block_id") for item in
                                 _load(staging / "semantic_manifest.json", {"items": []}).get("items", [])
                                 if isinstance(item, dict) and item.get("block_id")],
            "manual_review_required": unresolved,
            "notes": [],
        },
        "artifact_refs": artifact_refs,
        "artifacts": artifacts,
        "sources": source_entries,
        "evidence": evidence,
        "design_decisions": decisions,
        "verification": verification,
        "workflow": _workflow_summary(staging, project_root),
        "unresolved": sorted(dict.fromkeys(unresolved)),
        "items": decisions,
    }
    json_path = staging / REPORT_JSON_NAME
    markdown_path = staging / REPORT_MARKDOWN_NAME
    report["artifact_refs"]["generation_report"] = json_path.name
    report["artifact_refs"]["generation_report_markdown"] = markdown_path.name
    _atomic_json(json_path, report)
    _atomic_text(markdown_path, _markdown(report))
    report["report_files"] = {
        "json": {"path": json_path.name, "sha256": _sha256(json_path)},
        "markdown": {"path": markdown_path.name, "sha256": _sha256(markdown_path),
                      "schema_version": REPORT_MARKDOWN_SCHEMA_VERSION},
    }
    return report


def git_location(project_root: Path) -> dict[str, Any]:
    """The project's absolute path and Git branch, so the user can find the published output."""
    root = Path(project_root).resolve()
    result = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root,
                            capture_output=True, text=True, check=False)
    branch = result.stdout.strip() if result.returncode == 0 else None
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root,
                         capture_output=True, text=True, check=False)
    return {"project_root": str(root), "git_branch": branch,
            "git_worktree": top.stdout.strip() if top.returncode == 0 else None}


def _review_summary_markdown(review: dict[str, Any], review_id: str) -> str:
    gate = review.get("gate_result", {})
    erc = review.get("erc", {})
    items = [item for item in review.get("review_items", []) if isinstance(item, dict)]
    blocking = [item for item in items if item.get("blocking_level") not in {None, "non_blocking"}
                and not item.get("covered_by_waiver_id")]
    lines = [
        "# 原理图评审摘要",
        "",
        f"- Review: `{review_id}`",
        f"- Generation: `{review.get('project', {}).get('generation_id') or ''}`",
        f"- Gate: **{gate.get('status', '')}**, sch2pcb_allowed: "
        f"**{str(gate.get('sch2pcb_allowed', False)).lower()}**",
        f"- ERC clean: `{str(erc.get('clean', False)).lower()}`",
        f"- 评审条目: {len(items)}（阻塞 {len(blocking)}）",
        "",
        "## 判定理由",
        "",
        *(f"- {reason}" for reason in gate.get("reasons", []) or ["无"]),
        "",
        "## 阻塞条目",
        "",
    ]
    if not blocking:
        lines.append("无。")
    for item in blocking:
        lines.append(f"- `{item.get('review_id', '')}` [{item.get('level', '')}/"
                     f"{item.get('category', '')}] {item.get('message', '')}")
    open_items = [item for item in review.get("open_confirmations", [])
                  if isinstance(item, dict) and item.get("status") == "open"]
    lines.extend(["", "## 待确认", ""])
    lines.extend([f"- `{item.get('confirmation_id', '')}` {item.get('question', '')}"
                  for item in open_items] or ["无。"])
    lines.extend(["", "## 残余风险", ""])
    lines.extend([f"- {risk if isinstance(risk, str) else json.dumps(risk, ensure_ascii=False)}"
                  for risk in review.get("residual_risks", [])] or ["无。"])
    lines.append("")
    return "\n".join(lines)


def export_reports(project_root: str | Path, generation_id: str, review_id: str | None = None,
                   commit: bool = True) -> dict[str, Any]:
    """Copy the published generation report (and a review summary) to ``<root>/reports/<id>/``.

    ``.kicad-auto/`` is machine-local and Git-excluded, so a report left only there is invisible
    to the user and never reaches the repository.  The export reads the immutable published
    bundle, writes ``generation_report.md`` (links into the bundle rewritten to resolve from the
    export) and, with ``review_id``, ``review_summary.md`` rendered from that review's
    ``sch_review.json``; then commits exactly those files when the project is in a Git worktree.
    """
    root = Path(project_root).expanduser().resolve()
    bundle = root / ".kicad-auto" / "generations" / generation_id
    source = bundle / REPORT_MARKDOWN_NAME
    if not source.is_file():
        raise ValueError(f"no published generation report at {source}; publish first")
    destination = root / EXPORTED_REPORTS_DIR / generation_id
    destination.mkdir(parents=True, exist_ok=True)
    to_bundle = Path(os.path.relpath(bundle, destination)).as_posix()
    text = re.sub(r"\]\((" + re.escape(REPORT_ASSET_ROOT) + r"/[^)]+)\)",
                  lambda match: f"]({to_bundle}/{match.group(1)})",
                  source.read_text(encoding="utf-8"))
    written = [destination / REPORT_MARKDOWN_NAME]
    _atomic_text(written[0], text)
    if review_id:
        review_path = root / ".kicad-auto" / "reviews" / review_id / "sch_review.json"
        review = _load(review_path)
        if not review:
            raise ValueError(f"no published review report at {review_path}")
        written.append(destination / REVIEW_SUMMARY_NAME)
        _atomic_text(written[1], _review_summary_markdown(review, review_id))
    location = git_location(root)
    checkpoint: dict[str, Any] = {"committed": False, "reason": "not_a_git_repository"}
    if not commit:
        checkpoint = {"committed": False, "reason": "commit_disabled"}
    elif location["git_worktree"]:
        changed = subprocess.run(
            ["git", "status", "--porcelain", "--", *(str(path) for path in written)], cwd=root,
            capture_output=True, text=True, check=True).stdout.strip()
        checkpoint = (commit_project_paths(
            root, written, f"docs: export schematic generation report {generation_id}")
            if changed else {"committed": False, "reason": "no_changes"})
    return {**location, "files": [str(path) for path in written], "git_checkpoint": checkpoint}


__all__ = ["REPORT_SCHEMA_VERSION", "REPORT_MARKDOWN_SCHEMA_VERSION", "build_report",
           "export_reports", "git_location"]
