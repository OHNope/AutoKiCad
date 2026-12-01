"""MCP result projection, schema compaction and input-validation responses."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError as PydanticValidationError

from .mcp_dispatch import install_tool_dispatch as _install_tool_dispatch
from .mcp_runtime import mcp
from ..sch.object_aliases import (
    alias_for_uuid, alias_for_value, build_object_alias_registry, is_kicad_uuid,
)
from .response_rounding import round_floats
from ..core.errors import KicadAutoError
from ..core.snapshot_refs import make_snapshot_ref
from .response_contracts import (COMPACT_RESPONSE_CEILING_BYTES, CONTRACTS, compact_response_bytes,
                                 require_wire_contract)



_OMIT_FROM_JSON = object()


def _schema_subschemas(schema: Any, defs: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand one schema position into the concrete object schemas it may take."""
    if not isinstance(schema, dict):
        return []
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        return _schema_subschemas(defs.get(reference.rsplit("/", 1)[1]), defs)
    expanded = [schema]
    for keyword in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(keyword) or []:
            expanded.extend(_schema_subschemas(branch, defs))
    return expanded


def _schema_required(schema: Any, defs: dict[str, Any]) -> set[str]:
    return {name for item in _schema_subschemas(schema, defs)
            for name in item.get("required") or []}


def _schema_property(schema: Any, defs: dict[str, Any], name: str) -> Any:
    for item in _schema_subschemas(schema, defs):
        properties = item.get("properties")
        if isinstance(properties, dict) and name in properties:
            return properties[name]
    return None


def _schema_items(schema: Any, defs: dict[str, Any]) -> Any:
    for item in _schema_subschemas(schema, defs):
        if item.get("items") is not None:
            return item["items"]
    return None


def _prune_empty_json_values(value: Any, *, _root: bool = True, schema: Any = None,
                             defs: dict[str, Any] | None = None,
                             preserve_empty_strings: bool = False) -> Any:
    """Drop model-irrelevant empty JSON values while preserving declared fields.

    Compaction runs after FastMCP's own output validation, so a pruned property that the declared
    output schema marks required leaves the client validating a payload the server promised to
    send.  An empty ``operations`` list is a legitimate result ("nothing to do"), so schema-required
    keys are retained even when empty.  ``full`` responses opt out of empty-string pruning below so
    they remain useful as complete diagnostic receipts.
    """
    if defs is None:
        defs = schema.get("$defs", {}) if isinstance(schema, dict) else {}
    if value is None:
        return None if _root else _OMIT_FROM_JSON
    if isinstance(value, str) and value == "":
        return value if _root or preserve_empty_strings else _OMIT_FROM_JSON
    if isinstance(value, dict):
        required = _schema_required(schema, defs)
        compacted: dict[Any, Any] = {}
        for key, item in value.items():
            projected = _prune_empty_json_values(
                item, _root=False, schema=_schema_property(schema, defs, key), defs=defs,
                preserve_empty_strings=preserve_empty_strings,
            )
            if projected is not _OMIT_FROM_JSON:
                compacted[key] = projected
            elif key in required:
                compacted[key] = item
        return compacted if compacted or _root else _OMIT_FROM_JSON
    if isinstance(value, list):
        item_schema = _schema_items(schema, defs)
        compacted = []
        for item in value:
            projected = _prune_empty_json_values(
                item, _root=False, schema=item_schema, defs=defs,
                preserve_empty_strings=preserve_empty_strings,
            )
            if projected is not _OMIT_FROM_JSON:
                compacted.append(projected)
        return compacted if compacted or _root else _OMIT_FROM_JSON
    return value


def _is_guard_ref_key(key: Any) -> bool:
    """A wire guard: ``snapshot_ref`` or any ``*_ref`` field.  Its digest value is the next call's
    freshness guard, so the projection shortens it instead of dropping it as backend evidence."""
    return isinstance(key, str) and key.endswith("_ref")


#: Parents whose ``expected``/``before``/``after`` digests are guards the model reads: a schematic
#: write's ``snapshot`` and the named states of an apply's ``effects.written``.
_MODEL_STATE_GUARD_PARENTS = frozenset({
    "snapshot", "board", "project_rules", "workflow_state", "artifact", "active_board", "export",
    "schematic",
})


_MODEL_ARTIFACT_CONTAINER_KEYS = {
    "artifact", "artifacts", "artifact_path", "graph_artifact", "patch_artifact",
    "response_artifact", "response_artifacts", "artifact_refs",
    "operation_receipt", "constraints_artifact_ref", "handoff",
    "semantic_handoff", "manifest", "review_manifest",
}


_MODEL_OBJECT_VALUE_KEYS = {
    "members", "group_members", "missing_members", "unowned_members", "member_object_refs",
    "anchor_object_ref", "object_refs", "objects",
}


_PAD_REF_TEXT_RE = re.compile(r"(?<![A-Za-z0-9_])pad:[^\s,;)\]}]+")


_SHA256_TEXT_RE = re.compile(r"sha256:[0-9a-fA-F]{64}")


# Digests that are the next call's input rather than evidence, so the envelope keeps them:
# ``receipt_id`` is the connectivity preparation receipt that commit_connectivity_gate,
# precheck/close_power_flags and finalize_schematic_verification take; ``binding_key``
# (``component-binding.v1:<hex>``) must equal the key the footprint receipts carry.
# Order writes and symbol derivation use full file digests as their guards.
_MODEL_INPUT_DIGEST_KEYS = frozenset({"schema_hash", "plan_id", "receipt_id", "binding_key",
                                      "library_index_hash", "order_sha256",
                                      "library_sha256"})


_BARE_HASH_TEXT_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")


def _is_integrity_digest(value: Any) -> bool:
    """Return whether a scalar is a complete backend integrity digest."""
    return isinstance(value, str) and bool(
        _SHA256_TEXT_RE.fullmatch(value) or _BARE_HASH_TEXT_RE.fullmatch(value)
    )


def _is_empty_json_value(value: Any) -> bool:
    """Return whether a value carries no model-facing information."""
    return value is None or (
        isinstance(value, (str, list, dict)) and not value
    )


def _contains_model_object_identity(value: Any) -> bool:
    if isinstance(value, dict):
        if any(key in value for key in ("uuid", "mcp_ref")):
            return True
        if any(isinstance(key, str) and key.endswith("_uuids") for key in value):
            return True
        return any(_contains_model_object_identity(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_model_object_identity(item) for item in value)
    return False


def _is_pcb_artifact_ref(value: dict[Any, Any]) -> bool:
    schema_version = str(value.get("schema_version") or "")
    return bool(value.get("workspace_relative_path")) or schema_version in {
        "pcb_graph.v1", "patch_receipt.v3", "graph_patch.v1", "pcb_layout_plan.v1",
        "pcb_generation_operation.v1", "board_snapshot.v1", "placement_constraints.v1",
        "pcb_board_constraints.v1",
        "pcb_generation_artifact_list.v1", "pcb_generation_artifact_read.v1",
    }


def _find_model_schematic_path(value: Any) -> Path | None:
    if isinstance(value, dict):
        candidate = value.get("schematic_path")
        if isinstance(candidate, str) and candidate:
            path = Path(candidate).expanduser()
            if path.is_file():
                return path.resolve()
        for item in value.values():
            found = _find_model_schematic_path(item)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_model_schematic_path(item)
            if found is not None:
                return found
    return None


def _short_snapshot_or_original(value: Any) -> Any:
    """Shorten a valid file snapshot hash while leaving unrelated diagnostic strings intact."""
    if not isinstance(value, str):
        return value
    try:
        return make_snapshot_ref(value)
    except ValueError:
        return value


def _redact_transport_text(value: str, parent_key: str | None) -> str:
    """Remove opaque routing/integrity tokens embedded in human diagnostic text."""
    redacted = _PAD_REF_TEXT_RE.sub("<pad-ref>", value)
    # ``schema_hash`` is the one non-routing hash consumed as a schema cache key.  Other
    # full 64-hex hashes in prose are backend evidence and belong in the persisted artifact.
    if parent_key != "schema_hash":
        redacted = _SHA256_TEXT_RE.sub("", redacted)
        if parent_key not in _MODEL_INPUT_DIGEST_KEYS:
            redacted = _BARE_HASH_TEXT_RE.sub("", redacted)
    # A path named by its hash is an address, not prose: cut, it would point nowhere (rec10 got
    # ``sch2pcb-proposals/.bin``), so it leaves the response whole.
    if parent_key is not None and parent_key.endswith("path") and redacted != value:
        return ""
    return re.sub(r"[ \t]{2,}", " ", redacted).strip()


def _project_model_response(
    value: Any, *, _full: bool = False, _schema_context: bool = False,
    _artifact_context: bool = False, _parent_key: str | None = None,
    _schema: Any = None, _schema_defs: dict[str, Any] | None = None,
    _alias_registry: dict[str, Any] | None = None,
) -> Any:
    """Remove backend receipt metadata from the MCP conversation envelope.

    The projection only drops fields and shortens values; it never renames a key, because the
    code already returns the wire names (``snapshot_ref``, ``members``).  It drops native UUIDs
    (exposing their alias), absolute paths, receipt ids and integrity digests, and shortens the
    digest of every ``*_ref`` guard to a ``snapshot:`` handle the guard inputs accept.  Explicit
    ``response_profile=full`` keeps the complete payload for debugging.
    """
    if _schema_defs is None:
        _schema_defs = _schema.get("$defs", {}) if isinstance(_schema, dict) else {}
    # Write aliases address the one physical drawing being edited. Child instance references
    # carry their own scoped locators and must never acquire an alias from a different page.
    if isinstance(value, dict) and value.get("sheet_path", "/") != "/":
        _alias_registry = {}
    if (_alias_registry is None and not _full and not _schema_context
            and _contains_model_object_identity(value)):
        path = _find_model_schematic_path(value)
        if path is not None:
            try:
                _alias_registry = build_object_alias_registry(path)
            except Exception:
                # Filtering must never turn a successful read into a transport
                # failure.  Raw native identities are still removed below; a
                # caller can request the explicit full profile for diagnostics.
                _alias_registry = None
    if isinstance(value, dict):
        local_full = _full or value.get("response_profile") == "full"
        schema_context = _schema_context or _parent_key in {
            "input_schema", "expected_schema", "$defs",
        }
        artifact_context = _artifact_context or _parent_key in _MODEL_ARTIFACT_CONTAINER_KEYS
        required = _schema_required(_schema, _schema_defs)
        projected: dict[Any, Any] = {}
        for key, item in value.items():
            if (not local_full and not schema_context and key not in required
                    and _is_empty_json_value(item)):
                continue
            if schema_context and key == "default" and item == "" and key not in required:
                # Empty schema defaults add no information: absence already means no default.
                continue
            if not local_full and not schema_context:
                if (isinstance(key, str)
                        and (key == "topology_fingerprint" or
                             key.endswith("_topology_fingerprint"))
                        and _is_integrity_digest(item) and key not in required):
                    # Topology fingerprints are backend evidence.  They are persisted with the
                    # validation/write receipt, but are not accepted as compact model selectors;
                    # exposing a literal placeholder is less useful than omitting the field.
                    continue
                if key == "mcp_ref":
                    # Keep a compact, locator-only compatibility selector for
                    # endpoint tools.  Native UUID/fingerprint fields inside it
                    # are projected away; symbol rows that already expose their
                    # reference do not receive a second copy.
                    if value.get("kind") == "symbol" and value.get("reference"):
                        continue
                    child = _project_model_response(
                        item,
                        _full=local_full,
                        _schema_context=schema_context,
                        _artifact_context=artifact_context,
                        _parent_key="mcp_ref",
                        _schema=_schema_property(_schema, _schema_defs, key),
                        _schema_defs=_schema_defs,
                        _alias_registry=_alias_registry,
                    )
                    if child is not _OMIT_FROM_JSON:
                        projected[key] = child
                    continue
                if key == "fingerprint":
                    # Fingerprints are backend fallback evidence, not a model
                    # selector.  The backend retains them in the artifact.
                    # Keep schema-required fingerprints in the projected response.  FastMCP
                    # validates the transport envelope after this projection as well as before
                    # it; dropping a required ObjectRef field otherwise produces the misleading
                    # "fingerprint is a required property" error even though the write applied.
                    if key in required:
                        projected[key] = item
                        continue
                    continue
                if key == "identity" and isinstance(item, str) and any(
                        is_kicad_uuid(part) for part in item.split("|")):
                    # A DRC violation identity is "<type>|<uuid>|<uuid>": backend dedup evidence.
                    # The cited items already carry the human facts (pos/description).
                    continue
                if key == "uuid":
                    alias = alias_for_uuid(_alias_registry, item)
                    if alias and not any(value.get(name) == alias for name in ("alias", "reference", "name")):
                        projected["reference" if value.get("kind") == "symbol" else "alias"] = alias
                    # Never leak a native UUID just because a response schema
                    # happened to make it required; validation already happened.
                    continue
                if key == "object_ref_id":
                    alias = alias_for_value(_alias_registry, item)
                    if alias:
                        projected["reference"] = alias
                    continue
                if key in {"response_hash", "artifact_id"}:
                    # These identify a backend receipt, but no public MCP input consumes them.
                    # The complete receipt remains on disk and is still available in ``full``.
                    if not (artifact_context and _is_pcb_artifact_ref(value)):
                        continue
                if _parent_key == "layout_receipt" and key == "schematic_sha256":
                    # Frame creation consumes this exact receipt from layout validation.
                    projected[key] = item
                    continue
                if key == "artifact_path":
                    # Absolute artifact paths are backend bookkeeping.  The relative locator
                    # remains available through ``workspace_relative_path``.
                    continue
                if artifact_context and key in {"path", "sha256"}:
                    # Artifact refs are locators, not conversational evidence: their absolute
                    # path and integrity receipt stay in the persisted JSON.
                    continue
                if _is_guard_ref_key(key) and _is_integrity_digest(item):
                    projected[key] = _short_snapshot_or_original(item)
                    continue
                if (_parent_key in _MODEL_STATE_GUARD_PARENTS
                        and key in {"expected", "before", "after"}
                        and _is_integrity_digest(item)):
                    # A schematic write's snapshot guards and an apply's ``effects.written``
                    # states: the model checks that ``after`` moved and passes it back as the
                    # next write's expected snapshot.
                    projected[key] = _short_snapshot_or_original(item)
                    continue
                if _parent_key == "snapshot" and key == "path":
                    continue
                if key == "locator" and value.get("kind") == "symbol":
                    duplicate_reference = (
                        isinstance(item, dict)
                        and item.get("reference") is not None
                        and item.get("reference") == projected.get("reference")
                    )
                    if (_parent_key == "mcp_ref" and value.get("sheet_path", "/") == "/") or duplicate_reference:
                        # A standalone symbol mcp_ref or a symbol ref row already
                        # exposes ``reference``; repeating it through ``locator``
                        # adds no usable selector.
                        continue
            child = _project_model_response(
                item,
                _full=local_full,
                _schema_context=schema_context,
                _artifact_context=artifact_context,
                _parent_key=str(key),
                _schema=_schema_property(_schema, _schema_defs, key),
                _schema_defs=_schema_defs,
                _alias_registry=_alias_registry,
            )
            if child is not _OMIT_FROM_JSON:
                if (not local_full and not schema_context and key not in required
                        and isinstance(child, dict) and not child):
                    continue
                projected[key] = child
        return projected
    if isinstance(value, list):
        projected_items: list[Any] = []
        for item in value:
            projected = _project_model_response(
                item,
                _full=_full,
                _schema_context=_schema_context,
                _artifact_context=_artifact_context,
                _parent_key=_parent_key,
                _schema=_schema_items(_schema, _schema_defs),
                _schema_defs=_schema_defs,
                _alias_registry=_alias_registry,
            )
            if projected is not _OMIT_FROM_JSON:
                projected_items.append(projected)
        return projected_items
    if not _full and not _schema_context and isinstance(value, str):
        if value == "":
            return _OMIT_FROM_JSON
        # Native KiCad pad IDs are opaque backend identities.  Routing-specific shaping aliases
        # them when a board is available; this transport-level guard covers generic/error paths
        # and drops any raw ``pad:<uuid>`` that escaped the specialized response projector.
        if value.startswith("pad:"):
            return _OMIT_FROM_JSON
        if _is_integrity_digest(value):
            # A standalone digest is backend evidence, not a model-facing value, unless the next
            # call takes it back.  Guard digests (``*_ref``) were already shortened above.
            return value if _parent_key in _MODEL_INPUT_DIGEST_KEYS else _OMIT_FROM_JSON
        if "pad:" in value or "sha256:" in value or _BARE_HASH_TEXT_RE.search(value):
            redacted = _redact_transport_text(value, _parent_key)
            return redacted if redacted else _OMIT_FROM_JSON
        identity_context = (
            _parent_key in _MODEL_OBJECT_VALUE_KEYS
            or bool(isinstance(_parent_key, str) and _parent_key.endswith("_uuids"))
            or bool(isinstance(_parent_key, str) and _parent_key.endswith("_object_refs"))
        )
        if identity_context:
            alias = alias_for_value(_alias_registry, value)
            if alias and (is_kicad_uuid(value) or value.startswith("object.")):
                return alias
            if is_kicad_uuid(value):
                return _OMIT_FROM_JSON
    return value


# Publish schemas without empty annotation defaults; calls still validate against the live ones.
mcp.publish_input_schema = lambda schema: _project_model_response(schema, _schema_context=True)


def _tool_output_schema(name: str) -> dict[str, Any] | None:
    tool = mcp.get_tool(name)
    return tool.output_schema if tool is not None else None


def _prune_transport_value(value: Any, schema: Any, *, preserve_empty_strings: bool = False) -> Any:
    """Prune a model response, retaining empty strings only for an explicit full profile."""
    preserve_empty_strings = preserve_empty_strings or (
        isinstance(value, dict) and value.get("response_profile") == "full"
    )
    return _prune_empty_json_values(
        value, schema=schema, preserve_empty_strings=preserve_empty_strings,
    )


def _wire_value(value: Any, schema: Any, explicit_full: bool, tool_name: str | None,
                profile: str | None) -> Any:
    """Prune and project one structured payload, then hold it to the tool's wire contract."""
    wire = round_floats(_project_model_response(
        _prune_transport_value(value, schema, preserve_empty_strings=explicit_full),
        _full=explicit_full, _schema=schema,
    ))
    if tool_name is not None:
        require_wire_contract(tool_name, wire, profile)
    return wire


def fits_compact(report: dict[str, Any], *, schema: dict | None = None) -> bool:
    return compact_response_bytes(_wire_value(report, schema, False, None, None)) <= COMPACT_RESPONSE_CEILING_BYTES


def _compact_converted_tool_result(
    result: Any, schema: Any = None, arguments: dict[str, Any] | None = None,
    tool_name: str | None = None,
) -> Any:
    """Apply response compaction after FastMCP output validation and serialization.

    A tool with a declared wire contract prunes and projects against that contract's schema, so
    the fields it requires survive even when empty; the projected payload is then validated
    against it (``response_contract_violation`` on a break).
    """
    profile = arguments.get("response_profile") if isinstance(arguments, dict) else None
    explicit_full = profile == "full"
    if tool_name is not None and tool_name in CONTRACTS:
        profiles = CONTRACTS[tool_name].profiles
        schema = profiles.get(profile or "default") or profiles["default"]
    if isinstance(result, tuple) and len(result) == 2:
        content, structured = result
        compacted = _wire_value(structured, schema, explicit_full, tool_name, profile)
        if isinstance(content, list) and len(content) == 1 and hasattr(content[0], "text"):
            text_content = content[0].model_copy(update={
                "text": json.dumps(compacted, ensure_ascii=False, indent=2),
            })
            content = [text_content]
        return content, compacted
    if isinstance(result, list):
        compacted_content = []
        for item in result:
            if not hasattr(item, "text"):
                compacted_content.append(item)
                continue
            try:
                parsed = json.loads(item.text)
            except (TypeError, json.JSONDecodeError):
                compacted_content.append(item)
                continue
            compacted_content.append(item.model_copy(update={
                "text": json.dumps(_wire_value(parsed, schema, explicit_full, tool_name, profile),
                                   ensure_ascii=False, indent=2),
            }))
        return compacted_content
    return _wire_value(result, schema, explicit_full, tool_name, profile)


def _json_pointer(location: tuple[Any, ...], arguments: Any = None) -> str:
    """Encode a Pydantic error location as an RFC 6901 JSON pointer."""
    parts: list[str] = []
    current = arguments
    for part in location:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and isinstance(part, int) and 0 <= part < len(current):
            current = current[part]
        else:
            # Pydantic inserts discriminated-union tags and model branch names into ``loc``.
            # They are useful diagnostics but are not members of the caller's JSON document.
            continue
        parts.append(str(part).replace("~", "~0").replace("/", "~1"))
    return "/" + "/".join(parts) if parts else "/"


def _json_safe(value: Any) -> Any:
    """Coerce pydantic error payloads to JSON: a model validator's ``ValueError`` lands in
    ``ctx["error"]`` as the exception object, which would otherwise break the error response."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    return str(value)


def _object_variants(schema: Any, defs: dict[str, Any], value: Any) -> list[dict[str, Any]]:
    """The object schemas ``value`` may be validated against, narrowed by its ``const`` tags.

    A discriminated union (an operation list keyed by ``op``) lists every variant; the ones whose
    ``const`` properties ``value`` matches are the variant the caller meant.
    """
    variants = [item for item in _schema_subschemas(schema, defs)
                if isinstance(item.get("properties"), dict)]
    if not isinstance(value, dict):
        return variants
    tagged = [item for item in variants
              if all(value.get(name) == prop["const"]
                     for name, prop in item["properties"].items()
                     if isinstance(prop, dict) and "const" in prop)]
    return tagged or variants


def _schema_at(schema: Any, defs: dict[str, Any], document: Any,
               parts: list[str]) -> tuple[Any, Any]:
    """Walk ``parts`` (a JSON pointer's segments) through the schema and the caller's document."""
    for part in parts:
        if isinstance(document, list):
            schema, document = _schema_items(schema, defs), document[int(part)]
            continue
        variants = _object_variants(schema, defs, document)
        schema = next((item["properties"][part] for item in variants if part in item["properties"]),
                      None)
        document = document.get(part) if isinstance(document, dict) else None
    return schema, document


def _unexpected_field_detail(schema: Any, arguments: dict[str, Any],
                             pointer: str) -> dict[str, Any]:
    """Where a rejected extra field belongs: the parent's fields and the child that accepts it."""
    defs = schema.get("$defs", {}) if isinstance(schema, dict) else {}
    parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer.strip("/").split("/")]
    field, parent_parts = parts[-1], parts[:-1]
    parent_schema, parent_value = _schema_at(schema, defs, arguments, parent_parts)
    variants = _object_variants(parent_schema, defs, parent_value)
    allowed = sorted({name for item in variants for name in item["properties"]})
    detail: dict[str, Any] = {"unexpected_fields": [field], "expected_fields": allowed}
    for name in allowed:
        child_value = parent_value.get(name) if isinstance(parent_value, dict) else None
        child_schema = next(item["properties"][name] for item in variants if name in item["properties"])
        if any(field in item["properties"]
               for item in _object_variants(child_schema, defs, child_value)):
            detail["expected_parent"] = name
            detail["suggested_pointer"] = "/" + "/".join(
                part.replace("~", "~0").replace("/", "~1") for part in [*parent_parts, name, field])
            break
    return detail


def _schema_validation_detail(
    api_id: str, arguments: dict[str, Any], exc: PydanticValidationError,
) -> KicadAutoError:
    """Expose actionable validation evidence without requiring schema-probing calls.

    An extra field reports ``unexpected_fields``, the parent's ``expected_fields`` and, when a
    child object of that parent accepts the field, ``expected_parent`` and ``suggested_pointer``.
    """
    tool = mcp.get_tool(api_id)
    expected_schema = tool.parameters if tool is not None else None
    errors = _json_safe(exc.errors(include_url=False, include_input=False))
    first = errors[0] if errors else {}
    context = first.get("ctx") if isinstance(first.get("ctx"), dict) else {}
    pointers = [_json_pointer(tuple(item.get("loc") or ()), arguments) for item in errors]
    pointer = pointers[0] if pointers else "/"
    extra = next((index for index, item in enumerate(errors)
                  if item.get("type") == "extra_forbidden" and pointers[index] != "/"), None)
    if extra is not None and expected_schema is not None:
        pointer = pointers[extra]
        return KicadAutoError(
            "invalid_tool_input", str(errors[extra].get("msg") or "tool input has an unexpected field"),
            tool=api_id, json_pointer=pointer,
            **_unexpected_field_detail(expected_schema, arguments, pointer),
            validation_errors=errors, expected_schema=expected_schema)
    expected_fields = sorted({
        str(item["loc"][-1]) for item in errors if item.get("loc")
    })
    expected_literal = context.get("expected")
    enum = (
        re.findall(r"'([^']+)'", expected_literal)
        if isinstance(expected_literal, str) else None
    )
    return KicadAutoError(
        "invalid_tool_input", str(first.get("msg") or "tool input failed schema validation"),
        tool=api_id, json_pointer=pointer,
        expected_fields=expected_fields, enum=enum or None, validation_errors=errors,
        expected_schema=expected_schema)


TOOL_VISIBILITY, _call_tool, _call_tool_with_schema_errors = _install_tool_dispatch(
    mcp,
    compact_result=_compact_converted_tool_result,
    output_schema=_tool_output_schema,
    schema_validation_detail=_schema_validation_detail,
    project_response=_project_model_response,
    round_floats=round_floats,
)
