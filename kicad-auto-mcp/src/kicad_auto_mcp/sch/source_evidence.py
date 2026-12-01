"""Validate the immutable source-evidence closure used by schematic generation.

A source row is ``{source_id, sha256, local_path, mpn}`` (semantic_source_refs.v1); a component
row is ``{object_ref_id, exact_mpn, symbol_lib_id, footprint_lib_id, binding_key, source_refs}``.
Each field has exactly that one spelling; any other spelling is rejected as a missing field.  The
module reports exact paths for invalid rows and emits one canonical closure receipt for the
generation gate.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.errors import SemanticBindingInvalid
from .generation_artifact_schemas import read_semantic_artifact, read_semantic_document
from ..core.schematic_files import schematic_snapshot_sha256
from ..core.hash_utils import (SHA256_PATTERN, component_binding_key, file_sha256, normalize_mpn,
                               same_mpn)


SCHEMA_VERSION = "source_evidence_closure.v1"

def _load_json(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"{label} must name an existing JSON artifact: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} root must be an object")
    return value


def _project_root_of(base: Path) -> Path | None:
    """Return the KiCad project directory that owns a ``.kicad-auto`` artifact directory."""
    for parent in (base, *base.parents):
        if parent.name == ".kicad-auto":
            return parent.parent
    return None


def _resolve(value: Any, base: Path, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} path is missing")
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    resolved = (base / candidate).resolve()
    # Published generation bundles record project files relative to the project root (the
    # persisted-source policy), while older rows are relative to the artifact directory.
    project_root = _project_root_of(base.resolve())
    if not resolved.is_file() and project_root is not None:
        project_relative = (project_root / candidate).resolve()
        if project_relative.is_file():
            return project_relative
    return resolved


def _items(document: dict[str, Any]) -> list[dict[str, Any]]:
    value = document.get("items")
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _references(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _source_mpns(source: dict[str, Any]) -> set[str]:
    """MPNs a source row documents (``mpn`` plus a family datasheet's ``mpns`` list), in
    ``normalize_mpn`` form."""
    values = [source.get("mpn"), *(source.get("mpns") if isinstance(source.get("mpns"), list) else [])]
    return {normalize_mpn(value) for value in values if isinstance(value, str) and value.strip()}


def _is_generic_component(item: dict[str, Any]) -> bool:
    """A generic binding (``variant_status="generic"``, no MPN) carries no datasheet obligation.

    A symbol with an MPN always binds exactly, so a generic row that names an MPN is not generic
    and stays fully checked.
    """
    return item.get("variant_status") == "generic" and not str(item.get("exact_mpn") or "").strip()


# Keys that make a dict a component binding row rather than an evidence citation that merely
# names an MPN (for example a footprint row's ``package_evidence``).
_COMPONENT_IDENTITY_FIELDS = ("object_ref_id", "reference", "symbol_lib_id", "footprint_lib_id",
                              "binding_key")


def source_id_of_ref(ref: str) -> str:
    """The source ID a citation names: ``source.x#pins/VDD`` cites ``source.x`` at a locator."""
    return ref.split("#", 1)[0].strip()


#: Artifacts whose string ``evidence_refs`` are source citations only: a signal path's or match
#: group's ``must`` level rests on them, so each must resolve to a ``source_refs`` id.
STRICT_EVIDENCE_KINDS = frozenset({"signal_intent", "pcb_guidance"})


def _walk_source_refs(value: Any, path: str, output: dict[str, list[tuple[str, str]]],
                      strict: bool = False) -> None:
    """Collect every cited source ID with the JSON path and raw value of each citation.

    ``strict``: every string in an ``evidence_refs`` list is a source citation."""
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if key == "source_ref" and isinstance(child, str) and child.strip():
                output.setdefault(source_id_of_ref(child), []).append((child_path, child))
            elif key in {"source_refs", "evidence_refs"} and isinstance(child, list):
                for index, ref in enumerate(child):
                    # evidence_refs mixes evidence kinds; its ``source.*`` entries cite sources.
                    if isinstance(ref, str) and ref.strip() and (
                            key == "source_refs" or strict or ref.strip().startswith("source.")):
                        output.setdefault(source_id_of_ref(ref), []).append(
                            (f"{child_path}[{index}]", ref))
            _walk_source_refs(child, child_path, output, strict)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _walk_source_refs(child, f"{path}[{index}]", output, strict)


def _semantic_component_candidates(value: Any, output: list[dict[str, Any]]) -> None:
    """Find component rows (an ``object_ref_id`` plus an ``exact_mpn``) in semantic artifacts."""
    if isinstance(value, dict):
        identifier = value.get("object_ref_id")
        mpn = value.get("exact_mpn")
        if isinstance(identifier, str) and identifier.strip() and isinstance(mpn, str) and mpn.strip():
            output.append(value)
        for child in value.values():
            _semantic_component_candidates(child, output)
    elif isinstance(value, list):
        for child in value:
            _semantic_component_candidates(child, output)


def _same_field(field: str, actual: Any, expected: str) -> bool:
    """Compare one binding field; MPNs compare in their ``normalize_mpn`` form."""
    if field == "exact_mpn":
        return same_mpn(actual, expected)
    return str(actual or "").strip() == expected


def _walk_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _validate_component_binding_closure(
    documents: list[dict[str, Any]], explicit_components: list[dict[str, Any]],
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Validate semantic evidence against one exact MPN/symbol/footprint identity.

    Once semantic evidence declares an exact MPN it must carry the complete component tuple and
    its deterministic binding key, so a changed device, symbol, or footprint is a stale evidence
    condition instead of a silently reusable source citation.  ``component_binding`` and
    ``resolution_receipt``, when present, must agree with the row's own tuple.
    """
    candidates: list[dict[str, Any]] = []
    for document in documents:
        schema = str(document.get("schema_version") or "")
        if schema in {"source_refs.v1", "semantic_source_refs.v1"}:
            continue
        candidates.extend(item for item in _walk_dicts(document)
                          if isinstance(item, dict) and not _is_generic_component(item) and (
                              (item.get("exact_mpn") and any(
                                  item.get(field) for field in _COMPONENT_IDENTITY_FIELDS)) or
                              isinstance(item.get("component_binding"), dict) or
                              isinstance(item.get("resolution_receipt"), dict)
                          ))
    candidates.extend(item for item in explicit_components if isinstance(item, dict)
                      and not _is_generic_component(item) and (
        item.get("symbol_lib_id") or item.get("footprint_lib_id")
        or isinstance(item.get("component_binding"), dict)
        or isinstance(item.get("resolution_receipt"), dict)
    ))

    object_map: dict[str, dict[str, Any]] = {}
    for document in documents:
        schema = str(document.get("schema_version") or "")
        if schema != "semantic_object_refs.v1":
            continue
        for item in _items(document):
            identifier = str(item.get("object_ref_id") or "").strip()
            if identifier:
                object_map[identifier] = item

    bindings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for index, item in enumerate(candidates):
        binding = item.get("component_binding") if isinstance(item.get("component_binding"), dict) else {}
        receipt = item.get("resolution_receipt") if isinstance(item.get("resolution_receipt"), dict) else {}
        exact_mpn = str(item.get("exact_mpn") or "").strip()
        if not exact_mpn:
            findings.append({
                "error_code": "component_binding_incomplete",
                "field_path": f"component_binding[{index}]",
                "expected": "exact_mpn, symbol_lib_id, footprint_lib_id, binding_key",
                "received": ["exact_mpn"],
            })
            continue
        symbol_lib_id = str(item.get("symbol_lib_id") or "").strip()
        footprint_lib_id = str(item.get("footprint_lib_id") or "").strip()
        key = str(item.get("binding_key") or "").strip()
        label = f"component_binding[{index}]"
        missing = [field for field, value in (
            ("exact_mpn", exact_mpn), ("symbol_lib_id", symbol_lib_id),
            ("footprint_lib_id", footprint_lib_id), ("binding_key", key),
        ) if not value]
        if missing:
            findings.append({
                "error_code": "component_binding_incomplete",
                "field_path": label,
                "expected": "exact_mpn, symbol_lib_id, footprint_lib_id, binding_key",
                "received": missing,
            })
            continue
        expected_key = component_binding_key(exact_mpn, symbol_lib_id, footprint_lib_id)
        if key != expected_key:
            findings.append({
                "error_code": "component_binding_key_mismatch",
                "field_path": f"{label}.binding_key",
                "expected": expected_key,
                "received": key,
            })
        for field, expected in (
            ("exact_mpn", exact_mpn), ("symbol_lib_id", symbol_lib_id),
            ("footprint_lib_id", footprint_lib_id),
        ):
            if field in receipt and not _same_field(field, receipt.get(field), expected):
                findings.append({
                    "error_code": "component_binding_receipt_mismatch",
                    "field_path": f"{label}.resolution_receipt.{field}",
                    "expected": expected,
                    "received": receipt.get(field),
                })
            if field in binding and not _same_field(field, binding.get(field), expected):
                findings.append({
                    "error_code": "component_binding_evidence_mismatch",
                    "field_path": f"{label}.component_binding.{field}",
                    "expected": expected,
                    "received": binding.get(field),
                })
        object_ref_id = str(item.get("object_ref_id") or "").strip()
        object_item = object_map.get(object_ref_id)
        if object_item:
            object_mpn = str(object_item.get("exact_mpn") or "").strip()
            object_symbol = str(object_item.get("symbol_lib_id") or "").strip()
            object_footprint = str(object_item.get("footprint_lib_id") or "").strip()
            for field, actual, expected in (
                ("exact_mpn", object_mpn, exact_mpn),
                ("symbol_lib_id", object_symbol, symbol_lib_id),
                ("footprint_lib_id", object_footprint, footprint_lib_id),
            ):
                if actual and not _same_field(field, actual, expected):
                    findings.append({
                        "error_code": "component_binding_object_mismatch",
                        "field_path": f"{label}.object_ref_id.{field}",
                        "expected": expected,
                        "received": actual,
                    })
        identity = (normalize_mpn(exact_mpn), symbol_lib_id, footprint_lib_id)
        if identity not in seen:
            seen.add(identity)
            bindings.append({
                "binding_key": expected_key, "exact_mpn": exact_mpn,
                "symbol_lib_id": symbol_lib_id, "footprint_lib_id": footprint_lib_id,
            })
    return bindings


def _artifact_entries(handoff: dict[str, Any], handoff_path: Path) -> list[tuple[str, Path, str]]:
    entries: list[tuple[str, Path, str]] = []
    for index, artifact in enumerate(handoff.get("artifacts", [])):
        if not isinstance(artifact, dict):
            continue
        path_value, expected = artifact.get("path"), artifact.get("sha256")
        if not isinstance(path_value, str):
            continue
        path = _resolve(path_value, handoff_path.parent, f"artifacts[{index}]")
        entries.append((str(artifact.get("kind") or ""), path, str(expected or "")))
    return entries


def validate_source_evidence_closure_file(
    *,
    schematic_path: Path,
    source_refs_path: Path | None = None,
    semantic_handoff_path: Path | None = None,
    source_refs: list[dict[str, Any]] | None = None,
    component_refs: list[dict[str, Any]] | None = None,
    signal_intent_path: Path | None = None,
) -> dict[str, Any]:
    """Validate source IDs, hashes, files, semantic references, and MPN coverage.

    ``signal_intent_path``: the generation's frozen ``signal_intent.json``.  Its evidence refs are
    checked here, at sources, where a missing source can still be added; the intent itself cannot
    change after requirements."""
    findings: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    components = list(component_refs or [])
    semantic_documents: list[dict[str, Any]] = []
    semantic_kinds: list[str] = []
    handoff: dict[str, Any] | None = None
    handoff_path = semantic_handoff_path.resolve() if semantic_handoff_path else None
    if source_refs:
        sources.extend(item for item in source_refs if isinstance(item, dict))

    try:
        if source_refs_path is not None:
            source_document = _load_json(source_refs_path.resolve(), "source_refs")
            sources.extend(_items(source_document))
        if handoff_path is not None and handoff_path.is_file():
            handoff = _load_json(handoff_path, "semantic_handoff")
            for kind, path, expected in _artifact_entries(handoff, handoff_path):
                try:
                    document = read_semantic_artifact(kind, path, expected)
                except SemanticBindingInvalid as exc:
                    findings.append({"error_code": "source_artifact_invalid",
                                     "field_path": f"handoff.artifacts.{kind}",
                                     "message": str(exc), "path": str(path)})
                    continue
                if kind != "source_refs":
                    semantic_documents.append(document)
                    semantic_kinds.append(kind)
                elif source_refs_path is None:
                    source_refs_path = path
                    sources.extend(_items(document))
    except ValueError as exc:
        findings.append({
            "error_code": "source_artifact_invalid",
            "field_path": "source_refs",
            "message": str(exc),
        })
    if signal_intent_path is not None:
        try:
            semantic_documents.append(read_semantic_document("signal_intent", signal_intent_path))
            semantic_kinds.append("signal_intent")
        except SemanticBindingInvalid as exc:
            findings.append({"error_code": "source_artifact_invalid",
                             "field_path": "signal_intent", "message": str(exc),
                             "path": str(signal_intent_path)})

    if not sources and not components and not semantic_documents and not findings:
        # A handoff that declares no sources or components is a non-semantic input.  Keep the
        # result explicit so publish can distinguish "not applicable" from a passed closure.
        return {
            "success": True,
            "gate_passed": True,
            "schema_version": SCHEMA_VERSION,
            "status": "not_applicable",
            "findings": [],
            "counts": {"sources": 0, "components": 0, "semantic_findings": 0},
            "source_hashes": {},
            "next_action": "source_closure_not_declared",
        }

    source_by_id: dict[str, dict[str, Any]] = {}
    base = source_refs_path.parent if source_refs_path else schematic_path.parent
    for index, item in enumerate(sources):
        identifier = str(item.get("source_id") or "").strip()
        path_value = item.get("local_path")
        expected = str(item.get("sha256") or "")
        if not identifier:
            findings.append({
                "error_code": "source_id_missing",
                "field_path": f"source_refs.items[{index}].source_id",
                "expected": "non-empty source_id string",
                "received": None,
            })
            continue
        if identifier in source_by_id:
            findings.append({
                "error_code": "duplicate_source_id",
                "field_path": f"source_refs.items[{index}].source_id",
                "received": identifier,
            })
        source_by_id[identifier] = item
        if not expected:
            findings.append({
                "error_code": "source_hash_missing",
                "field_path": f"source_refs.items[{index}].sha256",
                "expected": "sha256:<64 lowercase hex characters>",
                "received": None,
            })
        elif not SHA256_PATTERN.fullmatch(expected):
            findings.append({
                "error_code": "source_hash_noncanonical",
                "field_path": f"source_refs.items[{index}].sha256",
                "expected": "sha256:<64 lowercase hex characters>",
                "received": expected,
            })
        if path_value is None:
            findings.append({
                "error_code": "source_artifact_path_missing",
                "field_path": f"source_refs.items[{index}].local_path",
                "expected": "existing source artifact path",
                "received": None,
            })
            continue
        try:
            path = _resolve(path_value, base, f"source_refs.items[{index}]")
        except ValueError as exc:
            findings.append({"error_code": "source_artifact_path_invalid",
                             "field_path": f"source_refs.items[{index}].local_path",
                             "message": str(exc)})
            continue
        if not path.is_file():
            findings.append({
                "error_code": "source_artifact_missing",
                "field_path": f"source_refs.items[{index}].local_path",
                "received": str(path),
            })
        elif expected:
            try:
                actual = file_sha256(path)
                if actual != expected:
                    findings.append({
                        "error_code": "source_artifact_hash_mismatch",
                        "field_path": f"source_refs.items[{index}].sha256",
                        "expected": expected,
                        "received": actual,
                        "path": str(path),
                    })
            except ValueError:
                findings.append({
                    "error_code": "source_hash_invalid",
                    "field_path": f"source_refs.items[{index}].sha256",
                    "expected": "sha256:<64 lowercase hex characters>",
                    "received": expected,
                })

    if not components and semantic_documents:
        derived: list[dict[str, Any]] = []
        for document in semantic_documents:
            _semantic_component_candidates(document, derived)
        # The same component is commonly repeated in semantic manifest and PCB guidance.  Keep
        # one deterministic row while retaining conflicting rows for the diagnostics below.
        seen_components: set[tuple[str, str]] = set()
        components = []
        for item in derived:
            key = (str(item["object_ref_id"]), str(item["exact_mpn"]))
            if key not in seen_components:
                seen_components.add(key)
                components.append(item)
    generic_components: list[str] = []
    for index, component in enumerate(components):
        mpn = str(component.get("exact_mpn") or "").strip()
        if _is_generic_component(component):
            # A generic part (no MPN, e.g. a 2.54 mm pin header) has no datasheet obligation.
            generic_components.append(str(component.get("object_ref_id") or f"component_refs[{index}]"))
            continue
        if not mpn:
            findings.append({
                "error_code": "component_exact_mpn_missing",
                "field_path": f"component_refs[{index}].exact_mpn",
                "expected": "exact manufacturer part number string",
                "received": None,
            })
        refs = [source_id_of_ref(ref) for ref in _references(component.get("source_refs"))]
        if not refs and mpn:
            # Semantic component rows (footprint assignment, PCB guidance bindings) do not cite
            # sources themselves; their datasheet evidence is the hash-verified source row that
            # declares the same exact MPN.
            refs = sorted(identifier for identifier, source in source_by_id.items()
                          if normalize_mpn(mpn) in _source_mpns(source))
        if not refs:
            findings.append({
                "error_code": "datasheet_evidence_missing",
                "field_path": f"component_refs[{index}].source_refs",
                "expected": "source_refs, or a source row whose mpn/mpns names exact_mpn",
                "received": mpn or None,
            })
        for ref in refs:
            if ref not in source_by_id:
                findings.append({
                    "error_code": "source_ref_unresolved",
                    "field_path": f"component_refs[{index}].source_refs",
                    "expected": sorted(source_by_id),
                    "received": ref,
                })
            else:
                source_mpns = _source_mpns(source_by_id[ref])
                if source_mpns and normalize_mpn(mpn) not in source_mpns:
                    findings.append({
                        "error_code": "source_mpn_mismatch",
                        "field_path": f"component_refs[{index}].source_refs",
                        "expected": mpn,
                        "received": sorted(source_mpns),
                        "source_id": ref,
                    })

    semantic_refs: dict[str, list[tuple[str, str]]] = {}
    for kind, document in zip(semantic_kinds, semantic_documents):
        _walk_source_refs(document, kind, semantic_refs, kind in STRICT_EVIDENCE_KINDS)
    for ref in sorted(semantic_refs):
        if ref not in source_by_id:
            for field_path, raw in semantic_refs[ref]:
                findings.append({
                    "error_code": "semantic_source_ref_unresolved",
                    "field_path": field_path,
                    "expected": sorted(source_by_id),
                    "received": raw,
                    "source_id": ref,
                })

    component_bindings = _validate_component_binding_closure(
        semantic_documents, components, findings,
    )
    source_hashes = {
        identifier: item["sha256"]
        for identifier, item in source_by_id.items() if item.get("sha256")
    }
    passed = not findings
    return {
        "success": passed,
        "gate_passed": passed,
        "schema_version": SCHEMA_VERSION,
        "status": "passed" if passed else "failed",
        "findings": findings,
        "counts": {
            "sources": len(source_by_id),
            "components": len(components),
            "semantic_findings": len(semantic_refs),
            "generic_components": len(generic_components),
            "blocking": len(findings),
        },
        "source_hashes": source_hashes,
        "generic_components": generic_components,
        "component_bindings": component_bindings,
        "schematic_path": str(schematic_path.resolve()),
        "schematic_sha256": schematic_snapshot_sha256(schematic_path) if schematic_path.is_file() else None,
        "next_action": "continue_to_generation_publish" if passed else "repair_source_evidence_and_retry",
    }


__all__ = ["SCHEMA_VERSION", "validate_source_evidence_closure_file"]
