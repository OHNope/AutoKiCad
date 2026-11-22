"""Workspace-scoped JSON artifact discovery and bounded JSON Pointer reads."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.hash_utils import canonical_json_sha256, file_sha256


ARTIFACT_LIST_SCHEMA = "pcb_generation_artifact_list.v1"
ARTIFACT_READ_SCHEMA = "pcb_generation_artifact_read.v1"
ARTIFACT_BATCH_READ_SCHEMA = "pcb_generation_artifact_batch_read.v1"

#: How many pointer suggestions a failed read may carry before it is a bigger response than the
#: read it was trying to replace.
_POINTER_HINT_LIMIT = 24


def _document_digest(value: Any) -> str | None:
    """Digest the parsed JSON body, independently of file framing/newline bytes."""
    try:
        return canonical_json_sha256(value)
    except (TypeError, ValueError):
        return None


def _pointer_escape(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _artifact_id(relative_path: Path) -> str:
    return f"artifact:{relative_path.as_posix()}"


def _schema_version(path: Path) -> str | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value.get("schema_version") if isinstance(value, dict) and isinstance(value.get("schema_version"), str) else None


def _available_pointers(value: Any, *, limit: int = 64) -> list[str]:
    """Return a shallow pointer index; nested data is fetched only by explicit reads."""
    pointers: list[str] = []

    def visit(current: Any, pointer: str, depth: int) -> None:
        if len(pointers) >= limit or depth > 0:
            return
        if isinstance(current, dict):
            for key in sorted(current):
                child = f"{pointer}/{_pointer_escape(str(key))}"
                pointers.append(child)
                if len(pointers) >= limit:
                    return
                visit(current[key], child, depth + 1)
        elif isinstance(current, list):
            for index, child_value in enumerate(current[:8]):
                child = f"{pointer}/{index}"
                pointers.append(child)
                if len(pointers) >= limit:
                    return
                visit(child_value, child, depth + 1)

    visit(value, "", 0)
    return pointers


def _artifact_metadata(root: Path, path: Path, *, include_pointers: bool = True) -> dict[str, Any]:
    """Describe one artifact; the pointer index is optional because it is large and repetitive.

    The index answers "what can I ask for", so it is worth its size exactly once per artifact.  A
    caller that already names a JSON Pointer has answered that question and is re-reading an
    identical several-hundred-token list on every subsequent slice of the same file.
    """
    relative = path.relative_to(root)
    file_hash = file_sha256(path)
    metadata: dict[str, Any] = {
        "artifact_id": _artifact_id(relative),
        "schema_version": _schema_version(path),
        "sha256": file_hash,
        "artifact_id_semantics": "workspace-relative identity; not a content digest",
        "canonical_sha256": None,
        "file_sha256": file_hash,
        "path": relative.as_posix(),
        "workspace_relative_path": relative.as_posix(),
    }
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return metadata
    metadata["canonical_sha256"] = _document_digest(document)
    if not include_pointers:
        return metadata
    metadata["available_json_pointers"] = []
    metadata["available_json_pointers"] = _available_pointers(document)
    return metadata


def _workspace_root(workspace: str | Path) -> Path:
    root = Path(workspace).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("workspace must be an existing directory")
    # A full workspace is a directory with ``workspace.json``.  A bare board directory is a
    # directory whose ``.kicad-auto/response-artifacts/`` already holds persisted reports -- the
    # ``artifact_backed`` tools write there next to the board, so the artifact reads must be able
    # to address them without a workspace manifest.
    if not (root / "workspace.json").is_file() and not (root / ".kicad-auto" / "response-artifacts").is_dir():
        raise ValueError("directory must contain workspace.json or .kicad-auto/response-artifacts")
    return root


def _paths(root: Path) -> list[Path]:
    # A bare board directory must not be scanned for every JSON under it (that could be a whole
    # project tree); only the persisted response-artifacts are in scope there.  A full workspace
    # keeps the historical recursive scan.
    if not (root / "workspace.json").is_file():
        artifact_dir = root / ".kicad-auto" / "response-artifacts"
        paths = [path for path in artifact_dir.glob("*.json") if path.is_file()]
    else:
        paths = [path for path in root.rglob("*.json")
                 if path.is_file() and not path.name.startswith(".")]
    return sorted(paths, key=lambda path: path.relative_to(root).as_posix())


def list_artifacts(workspace: str | Path,
                   include_json_pointers: bool = True) -> dict[str, Any]:
    root = _workspace_root(workspace)
    artifacts = [_artifact_metadata(root, path, include_pointers=include_json_pointers)
                 for path in _paths(root)]
    return {"success": True, "schema_version": ARTIFACT_LIST_SCHEMA,
            "workspace": str(root), "artifacts": artifacts, "artifact_count": len(artifacts)}


def _find_artifact(root: Path, artifact_id: str, *,
                   include_pointers: bool = True) -> tuple[Path, dict[str, Any]]:
    if not isinstance(artifact_id, str) or not artifact_id:
        raise ValueError("artifact_id must be a non-empty string")
    prefix = "artifact:"
    relative_text = artifact_id[len(prefix):] if artifact_id.startswith(prefix) else None
    if relative_text is None:
        raise ValueError("unknown artifact_id; use an artifact_id returned by list_pcb_generation_artifacts")
    relative = Path(relative_text)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("artifact_id path must stay inside the workspace")
    path = (root / relative).resolve()
    if path.parent != root and root not in path.parents:
        raise ValueError("artifact_id path must stay inside the workspace")
    if not path.is_file() or path.suffix != ".json":
        raise ValueError(f"artifact was not found: {artifact_id}")
    return path, _artifact_metadata(root, path, include_pointers=include_pointers)


def _json_pointer(document: Any, pointer: str) -> Any:
    if pointer in {"", "/"}:
        return document
    if not pointer.startswith("/"):
        raise ValueError("json_pointer must be '/' or start with '/'")
    current = document
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict):
            if token not in current:
                raise ValueError(f"json_pointer does not exist: {pointer}")
            current = current[token]
        elif isinstance(current, list):
            if token == "-" or not token.isdigit():
                raise ValueError(f"json_pointer array index is invalid: {pointer}")
            index = int(token)
            if index >= len(current):
                raise ValueError(f"json_pointer does not exist: {pointer}")
            current = current[index]
        else:
            raise ValueError(f"json_pointer traverses a scalar: {pointer}")
    return current


def _bounded(value: Any, max_items: int) -> tuple[Any, bool, int | None]:
    if isinstance(value, list):
        bounded = value[:max_items]
        return bounded, len(value) > max_items, len(bounded)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        truncated = False
        for key, child in value.items():
            projected, child_truncated, _ = _bounded(child, max_items)
            result[key] = projected
            truncated = truncated or child_truncated
        return result, truncated, None
    return value, False, None


def _value_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return "null"


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":")))


def _items_of(value: Any) -> list[Any]:
    """Return the elements a field selector applies to: array elements, or the object itself."""
    return value if isinstance(value, list) else [value]


def _item_field_names(value: Any) -> list[str]:
    names: list[str] = []
    for item in _items_of(value):
        if isinstance(item, dict):
            names.extend(key for key in item if key not in names)
    return sorted(names)


def _field_names_projection(value: Any) -> dict[str, Any]:
    """Describe the shape and per-field byte cost without emitting any leaf content.

    A caller whose read blew the token budget cannot see the fields it needed to exclude, so the
    only recovery is to re-read the file off disk.  This returns the field names plus the size each
    one contributes, which is exactly the information needed to pick the next projected read.
    """
    items = _items_of(value)
    fields: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        for key, child in item.items():
            entry = fields.setdefault(str(key), {"name": str(key), "kinds": [], "json_bytes": 0})
            kind = _value_kind(child)
            if kind not in entry["kinds"]:
                entry["kinds"].append(kind)
            entry["json_bytes"] += _json_bytes(child)
            if isinstance(child, (list, dict)):
                entry["max_child_count"] = max(entry.get("max_child_count", 0), len(child))
    for entry in fields.values():
        entry["kinds"] = sorted(entry["kinds"])
    projection: dict[str, Any] = {
        "kind": _value_kind(value),
        "json_bytes": _json_bytes(value),
        "fields": [fields[name] for name in sorted(fields)],
    }
    if isinstance(value, list):
        projection["length"] = len(value)
    return projection


def _project_fields(value: Any, fields: list[str] | None,
                    drop_fields: list[str] | None) -> Any:
    if not fields and not drop_fields:
        return value
    available = _item_field_names(value)
    for name in (fields or []) + (drop_fields or []):
        if name not in available:
            raise ValueError(
                f"unknown field {name!r} at this json_pointer; available fields: "
                f"{', '.join(available) or '(none: the pointed-at value holds no objects)'}")

    def project(item: Any) -> Any:
        if not isinstance(item, dict):
            return item
        if fields:
            return {key: item[key] for key in item if key in fields}
        return {key: item[key] for key in item if key not in (drop_fields or [])}

    if isinstance(value, list):
        return [project(item) for item in value]
    return project(value)


def _field_list(value: Any, name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(
            isinstance(item, str) and item for item in value):
        raise ValueError(f"{name} must be a list of non-empty field-name strings")
    return list(value)


def read_artifact(workspace: str | Path, artifact_id: str, json_pointer: str = "/",
                  max_items: int = 100, response_profile: str = "compact",
                  fields: list[str] | None = None, drop_fields: list[str] | None = None,
                  projection: str = "value") -> dict[str, Any]:
    if response_profile not in {"compact", "summary", "full"}:
        raise ValueError("response_profile must be compact, summary or full")
    if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= 5000:
        raise ValueError("max_items must be an integer between 1 and 5000")
    if projection not in {"value", "field_names"}:
        raise ValueError("projection must be value or field_names")
    fields = _field_list(fields, "fields")
    drop_fields = _field_list(drop_fields, "drop_fields")
    if fields and drop_fields:
        raise ValueError("supply either fields or drop_fields, not both")
    if projection == "field_names" and (fields or drop_fields):
        raise ValueError("projection=field_names describes the unprojected value; "
                         "omit fields and drop_fields")
    if (response_profile != "full" and json_pointer in {"", "/"}
            and projection != "field_names"):
        # A root *value* read is the unbounded one the budget exists to refuse.  A root
        # field_names read returns names and byte costs and no leaf content at all, which is
        # exactly the call that discovers an artifact's shape before pointing at it -- refusing
        # it left the shape-probing projection with nowhere to start.
        raise ValueError("compact and summary artifact reads require a non-root JSON Pointer "
                         "unless projection=field_names; use full only for explicit debugging")
    root = _workspace_root(workspace)
    # A root read is the one that is still discovering the artifact's shape; a pointed read has
    # already used the index and would only be re-reading it verbatim.
    path, metadata = _find_artifact(root, artifact_id,
                                    include_pointers=json_pointer in {"", "/"})
    document = json.loads(path.read_text(encoding="utf-8"))
    version = document.get("schema_version") if isinstance(document, dict) else None
    if isinstance(version, str) and version.startswith("patch_receipt.") and version != "patch_receipt.v3":
        raise KicadAutoError("artifact_format_outdated", "unsupported patch receipt schema", version=version)
    try:
        selected = _json_pointer(document, json_pointer)
    except ValueError as exc:
        # A pointer guessed from a schema name fails like a missing field.  The index already
        # exists in memory -- hand back a bounded slice of it so the caller sees its options
        # instead of re-guessing or falling back to jq.
        available = _available_pointers(document, limit=64)
        return {
            "success": False,
            "schema_version": ARTIFACT_READ_SCHEMA,
            "response_profile": response_profile,
            "workspace": str(root),
            "artifact": metadata,
            "json_pointer": json_pointer,
            "error": "json_pointer_does_not_exist",
            "message": str(exc),
            "available_pointer_count": len(available),
            "available_pointer_overflow": len(available) >= 64,
            "suggested_json_pointers": available[:_POINTER_HINT_LIMIT],
        }
    if projection == "field_names":
        return {
            "success": True,
            "schema_version": ARTIFACT_READ_SCHEMA,
            "response_profile": response_profile,
            "workspace": str(root),
            "artifact": metadata,
            "json_pointer": json_pointer,
            "projection": projection,
            "field_names": _field_names_projection(selected),
            "truncated": False,
            "returned_count": None,
            "max_items": max_items,
        }
    value, truncated, returned_count = _bounded(
        _project_fields(selected, fields, drop_fields), max_items)
    return {
        "success": True,
        "schema_version": ARTIFACT_READ_SCHEMA,
        "response_profile": response_profile,
        "workspace": str(root),
        "artifact": metadata,
        "json_pointer": json_pointer,
        "projection": projection,
        "fields": fields,
        "drop_fields": drop_fields,
        "available_fields": _item_field_names(selected),
        "value": value,
        "truncated": truncated,
        "returned_count": returned_count,
        "max_items": max_items,
    }


def read_artifact_slices(
    workspace: str | Path, queries: list[dict[str, Any]], *,
    response_profile: str = "compact",
) -> dict[str, Any]:
    """Read several bounded artifact pointers against one workspace snapshot.

    Each slice is independently validated and an invalid field/pointer becomes a
    slice-local error.  This lets a caller recover one bad selector without
    reissuing all successful reads or guessing a field name against a huge artifact.
    """
    if response_profile not in {"compact", "summary", "full"}:
        raise ValueError("response_profile must be compact, summary or full")
    if not isinstance(queries, list) or not queries:
        raise ValueError("queries must be a non-empty array")
    if len(queries) > 64:
        raise ValueError("queries may contain at most 64 slices")
    root = _workspace_root(workspace)
    slices: list[dict[str, Any]] = []
    for index, query in enumerate(queries):
        if not isinstance(query, dict):
            slices.append({"index": index, "success": False,
                           "error": "query must be an object"})
            continue
        try:
            artifact_id = query.get("artifact_id")
            pointer = query.get("json_pointer", "/")
            max_items = query.get("max_items", 100)
            profile = query.get("response_profile", response_profile)
            result = read_artifact(
                root, artifact_id, pointer, max_items, profile,
                query.get("fields"), query.get("drop_fields"),
                query.get("projection", "value"),
            )
            slices.append({"index": index, **result})
        except Exception as exc:
            slices.append({"index": index, "success": False,
                           "error": "invalid_slice", "message": str(exc)})
    return {"success": all(item.get("success") is True for item in slices),
            "schema_version": ARTIFACT_BATCH_READ_SCHEMA, "workspace": str(root),
            "response_profile": response_profile, "slice_count": len(slices),
            "slices": slices}


def artifact_ref(root: str | Path, path: str | Path, *, artifact_id: str | None = None,
                 schema_version: str | None = None) -> dict[str, Any]:
    workspace = Path(root).expanduser().resolve()
    resolved = Path(path).expanduser().resolve()
    if resolved != workspace and workspace not in resolved.parents:
        raise ValueError("artifact path must stay inside the workspace")
    metadata = _artifact_metadata(workspace, resolved)
    if artifact_id is not None:
        metadata["artifact_id"] = artifact_id
    if schema_version is not None:
        metadata["schema_version"] = schema_version
    return metadata


__all__ = ["ARTIFACT_LIST_SCHEMA", "ARTIFACT_READ_SCHEMA", "ARTIFACT_BATCH_READ_SCHEMA",
           "artifact_ref", "list_artifacts", "read_artifact", "read_artifact_slices"]
