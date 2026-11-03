"""Public JSON schemas the schematic generation phase gate validates artifact content against.

The schemas ship inside this package (``resources/schemas/<skill>``).  The sch-generation and
sch-semantic-analysis skills publish byte-identical copies under ``references/schemas``
(``tests/test_packaged_schemas.py`` keeps them equal), so a document the skill's
``schema_validate.py`` rejects cannot pass a phase transition either.  A missing or unreadable
schema fails closed.

Footprint assignments use the one ``object_ref_id`` convention of
``object_binding.object_ref_id_for_reference``: ``object.<Reference>`` with the KiCad reference
spelled exactly as annotated (``object.U1``).  ``ref:U1`` is never valid.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError, SemanticBindingInvalid
from ..core.hash_utils import component_binding_key, file_sha256
from .object_binding import object_ref_id_for_reference

SCHEMA_ROOT = Path(str(files("kicad_auto_mcp") / "resources" / "schemas"))
#: The one artifact registry of sch-semantic-analysis: kind -> the only schema it may carry.
#: Every schema lives under ``resources/schemas/sch-semantic-analysis``.  A kind that is not
#: listed, an older version, or a document whose ``schema_version`` is not its kind's schema is
#: rejected; there is no second accepted version of any kind.
SEMANTIC_ARTIFACT_REGISTRY: dict[str, str] = {
    "semantic_manifest": "semantic_manifest.v1",
    "object_refs": "semantic_object_refs.v1",
    "source_refs": "semantic_source_refs.v1",
    "constraint_set": "constraint_set.v1",
    "footprint_assignment": "semantic_footprint_assignment.v1",
    "confidence_annotations": "confidence_annotations.v1",
    "signal_intent": "signal_intent.v1",
    "pcb_guidance": "pcb_guidance.v3",
    "coverage": "coverage.v2",
    "analysis_errors": "analysis_errors.v1",
    "component_roles": "component_roles.v1",
    "object_binding_receipt": "object_binding_receipt.v1",
    "semantic_block_intent": "semantic_block_intent.v1",
}
#: The kinds every semantic handoff binds, each exactly once.
SEMANTIC_HANDOFF_ARTIFACTS = frozenset(SEMANTIC_ARTIFACT_REGISTRY) - {
    "object_binding_receipt", "semantic_block_intent"}
MAX_REPORTED_ERRORS = 20


class UnsupportedSemanticArtifact(KicadAutoError, ValueError):
    """A semantic artifact of an unregistered kind, or not carrying its kind's only schema."""

    def __init__(self, message: str, **reason: Any) -> None:
        super().__init__("artifact_format_outdated", message, **reason)


class PublicSchemaUnavailable(KicadAutoError, ValueError):
    """A registered public schema could not be loaded, so validation cannot pass."""

    def __init__(self, message: str) -> None:
        super().__init__("public_schema_unavailable", message)


def public_schema_dir() -> Path:
    return SCHEMA_ROOT / "sch-generation"


@lru_cache(maxsize=16)
def _load_schema(path: str, mtime_ns: int) -> dict[str, Any]:
    del mtime_ns  # cache key only
    return json.loads(Path(path).read_text(encoding="utf-8"))


def semantic_schema_dir() -> Path:
    return SCHEMA_ROOT / "sch-semantic-analysis"


def load_public_schema(schema_id: str, directory: Path | None = None) -> dict[str, Any]:
    """Load ``<schema_id>.schema.json`` from a public schema directory (sch-generation's default)."""
    path = (directory or public_schema_dir()) / f"{schema_id}.schema.json"
    try:
        schema = _load_schema(str(path), path.stat().st_mtime_ns)
    except (OSError, json.JSONDecodeError) as exc:
        raise PublicSchemaUnavailable(f"public schema {schema_id} is unavailable: {exc}") from exc
    if schema.get("$id") != schema_id:
        raise PublicSchemaUnavailable(f"public schema {path.name} does not declare $id {schema_id}")
    return schema


def public_schema_path(schema_id: str) -> str:
    return str(public_schema_dir() / f"{schema_id}.schema.json")


def schema_errors(document: Any, schema: dict[str, Any]) -> list[str]:
    """Every JSON Schema violation as ``<json path>: <message>``, in a stable order."""
    # ``jsonschema`` ships with the ``mcp`` dependency; import lazily so a schema-free code path
    # never pays for it.
    from jsonschema import Draft202012Validator

    errors = sorted(Draft202012Validator(schema).iter_errors(document),
                    key=lambda error: [str(part) for part in error.absolute_path])
    result = []
    for error in errors:
        location = "".join(f"[{part}]" if isinstance(part, int) else f".{part}"
                           for part in error.absolute_path) or "<root>"
        result.append(f"{location.lstrip('.')}: {error.message}")
    return result


def semantic_artifact_schema(kind: str) -> str:
    """The only schema a semantic artifact of ``kind`` may carry; an unknown kind raises."""
    schema_id = SEMANTIC_ARTIFACT_REGISTRY.get(kind)
    if schema_id is None:
        raise UnsupportedSemanticArtifact(f"unknown semantic artifact kind {kind!r}", kind=kind)
    return schema_id


def semantic_artifact_schema_errors(kind: str, document: Any) -> list[str]:
    """Every violation of ``kind``'s registered sch-semantic-analysis schema.

    An unknown kind, or a document whose ``schema_version`` is not that kind's registered schema
    (an older version, another kind's schema, none at all), raises ``UnsupportedSemanticArtifact``;
    a registered schema that cannot be loaded fails closed with ``PublicSchemaUnavailable``.
    """
    schema_id = semantic_artifact_schema(kind)
    declared = document.get("schema_version") if isinstance(document, dict) else None
    if declared != schema_id:
        raise UnsupportedSemanticArtifact(
            f"semantic artifact {kind} must use {schema_id}, not {declared!r}; regenerate it",
            kind=kind, schema_version=declared, expected=schema_id)
    return schema_errors(document, load_public_schema(schema_id, semantic_schema_dir()))


def read_semantic_artifact(kind: str, path: Path, expected_sha256: Any) -> dict[str, Any]:
    """The one reader of a bound semantic artifact.

    Every consumer of a semantic handoff's artifacts reads them here or through
    :func:`read_semantic_document` (``tests/test_semantic_read_boundary.py``).  The file must
    exist and hash to the bound ``expected_sha256``; otherwise, and for anything
    :func:`read_semantic_document` rejects, it raises ``SemanticBindingInvalid``, never an empty
    answer.
    """
    path = Path(path)
    if not path.is_file():
        raise SemanticBindingInvalid(f"bound semantic artifact {kind} is missing: {path}",
                                     kind=kind, path=str(path))
    if not isinstance(expected_sha256, str) or file_sha256(path) != expected_sha256:
        raise SemanticBindingInvalid(f"bound semantic artifact {kind} is stale: hash mismatch",
                                     kind=kind, path=str(path))
    return read_semantic_document(kind, path)


def read_semantic_document(kind: str, path: Path) -> dict[str, Any]:
    """A semantic document of ``kind`` a caller names by path, with no handoff binding.

    It must parse as a JSON object and satisfy its kind's only registered schema; anything else
    raises ``SemanticBindingInvalid``.
    """
    path = Path(path)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SemanticBindingInvalid(f"semantic artifact {kind} is missing or not valid JSON",
                                     kind=kind, path=str(path)) from exc
    if not isinstance(document, dict):
        raise SemanticBindingInvalid(f"semantic artifact {kind} must be an object",
                                     kind=kind, path=str(path))
    try:
        errors = semantic_artifact_schema_errors(kind, document)
    except UnsupportedSemanticArtifact as exc:
        raise SemanticBindingInvalid(str(exc), **exc.reason) from exc
    if errors:
        raise SemanticBindingInvalid(
            f"semantic artifact {kind} violates {document['schema_version']}: "
            + summarize_errors(errors), kind=kind, path=str(path))
    return document


def footprint_assignment_content_errors(document: Any,
                                        generation_id: str | None = None) -> list[str]:
    """footprint_assignment.v1 public schema plus the rules a schema cannot express.

    Item rules: the canonical ``object.<reference>`` identity, one item per object, an exact
    MPN only together with its component binding key, and no ``exact`` variant claim on a
    generic (no-MPN) row.  Coverage against the schematic's object inventory is a later-stage
    check, because ``library_contract`` completes before topology exists.
    """
    errors = schema_errors(document, load_public_schema("footprint_assignment.v1"))
    if not isinstance(document, dict):
        return errors
    if generation_id is not None and document.get("generation_id") != generation_id:
        errors.append("generation_id: does not match the generation workflow")
    items = document.get("items")
    if not isinstance(items, list):
        return errors
    seen: dict[str, int] = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        label = f"items[{index}]"
        object_ref_id = item.get("object_ref_id")
        reference = item.get("reference")
        if not isinstance(reference, str) or not reference.strip():
            errors.append(f"{label}.reference: required to derive the canonical object_ref_id")
        else:
            try:
                expected = object_ref_id_for_reference(reference)
            except ValueError as exc:
                errors.append(f"{label}.reference: {exc}")
            else:
                if object_ref_id != expected:
                    errors.append(f"{label}.object_ref_id: {object_ref_id!r} must be {expected!r}")
        if isinstance(object_ref_id, str):
            if object_ref_id in seen:
                errors.append(f"{label}.object_ref_id: duplicates items[{seen[object_ref_id]}]")
            seen.setdefault(object_ref_id, index)
        exact_mpn = str(item.get("exact_mpn") or "").strip()
        if exact_mpn:
            expected_key = component_binding_key(exact_mpn, str(item.get("symbol_lib_id") or ""),
                                                 str(item.get("footprint_lib_id") or ""))
            if item.get("binding_key") != expected_key:
                errors.append(f"{label}.binding_key: does not bind exact_mpn, symbol_lib_id and "
                              "footprint_lib_id")
        elif item.get("variant_status") == "exact":
            errors.append(f"{label}.variant_status: a row without exact_mpn cannot be exact")
        if (item.get("footprint_lib_id") is not None
                and item.get("footprint_lib_id") != item.get("selected_footprint")):
            errors.append(f"{label}.footprint_lib_id: differs from selected_footprint")
    return errors


def summarize_errors(errors: list[str], limit: int = MAX_REPORTED_ERRORS) -> str:
    shown = "; ".join(errors[:limit])
    return shown + (f"; ... {len(errors) - limit} more" if len(errors) > limit else "")
