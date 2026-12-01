"""Backend-only object alias registry for model-facing schematic references.

The native KiCad UUID is the write-time identity, but it is a poor conversation
identifier.  This module builds a snapshot-bound lookup table whose primary
human-facing aliases are schematic references such as ``R1`` and ``U1``.  The
table is intentionally not serialized into normal MCP responses: callers use the
short alias and the backend resolves it against the current snapshot immediately
before a guarded write.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..core.hash_utils import file_sha256
from .object_binding import object_ref_id_for_reference
from .pins import list_sheet_pin_locations
from .presentation_contracts import TRANSACTION_GRAPHIC_OPS, transaction_graphic_uuid
from .schematic import read_sheet_graph


KICAD_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def is_kicad_uuid(value: Any) -> bool:
    return isinstance(value, str) and KICAD_UUID_RE.fullmatch(value) is not None


def _kind_items(graph: dict[str, Any]) -> list[tuple[str, list[dict[str, Any]]]]:
    return [
        ("symbol", list(graph.get("symbols", []))),
        ("wire", list(graph.get("wires", []))),
        ("label", list(graph.get("labels", []))),
        ("junction", list(graph.get("junctions", []))),
        ("no_connect", list(graph.get("no_connects", []))),
        ("text", list(graph.get("texts", []))),
        ("rectangle", list(graph.get("rectangles", []))),
        ("functional_block", list(graph.get("groups", []))),
    ]


def _indexed_alias(kind: str, index: int) -> str:
    return f"{kind}:{index}"


def _text_alias(kind: str, item: dict[str, Any], index: int) -> str:
    if kind == "label" and str(item.get("text") or "").strip():
        return f"label:{str(item['text']).strip()}#{index}"
    if kind == "text" and str(item.get("text") or "").strip():
        return f"text:{str(item['text']).strip()}#{index}"
    return _indexed_alias(kind, index)


def build_object_alias_registry(
    path: Path, graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build aliases for one immutable schematic snapshot.

    ``by_uuid`` and ``by_alias`` are backend data.  ``aliases`` is useful for
    diagnostics and tests, but should not be copied into a model response.
    Ambiguous aliases are stored as ``None`` and therefore fail closed during a
    write instead of silently selecting one object.
    """
    resolved = path.expanduser().resolve()
    graph = graph or read_sheet_graph(resolved)
    by_uuid: dict[str, str] = {}
    by_alias: dict[str, str | None] = {}
    kinds: dict[str, str] = {}

    def register(uuid: Any, alias: str, kind: str) -> None:
        if not is_kicad_uuid(uuid) or not alias:
            return
        uuid_value = str(uuid)
        existing_uuid = by_alias.get(alias)
        if existing_uuid is None and alias in by_alias:
            return
        if existing_uuid is not None and existing_uuid != uuid_value:
            by_alias[alias] = None
            return
        by_uuid.setdefault(uuid_value, alias)
        by_alias[alias] = uuid_value
        kinds[uuid_value] = kind

    # Component references are the canonical model aliases.  A valid KiCad
    # schematic normally guarantees uniqueness; duplicate references remain
    # ambiguous and are never resolved by guessing.
    reference_counts: dict[str, int] = {}
    for symbol in graph.get("symbols", []):
        reference = str(symbol.get("reference") or "").strip()
        if reference:
            reference_counts[reference] = reference_counts.get(reference, 0) + 1
    for symbol_index, symbol in enumerate(graph.get("symbols", []), start=1):
        reference = str(symbol.get("reference") or "").strip()
        uuid = symbol.get("uuid")
        if not reference or not is_kicad_uuid(uuid):
            continue
        if reference_counts[reference] == 1:
            register(uuid, reference, "symbol")
            # The artifact object ID (``object.<reference>``, case kept) and its legacy
            # lower-case spelling both name the symbol.  Power and flag symbols
            # (``#PWR01``) have no object ID; their reference stays their only alias.
            if not reference.startswith("#"):
                register(uuid, object_ref_id_for_reference(reference), "symbol")
                register(uuid, f"object.{reference.lower()}", "symbol")
        else:
            # Keep a deterministic diagnostic alias for rendering, but make the
            # user-facing reference itself unavailable for writes.
            duplicate_index = sum(
                1 for item in graph.get("symbols", [])[:symbol_index]
                if str(item.get("reference") or "").strip() == reference
            )
            register(uuid, f"symbol:{reference}#{duplicate_index}", "symbol")

    for kind, items in _kind_items(graph):
        for index, item in enumerate(items, start=1):
            uuid = item.get("uuid")
            if not is_kicad_uuid(uuid):
                continue
            if str(uuid) in by_uuid:
                continue
            if kind == "functional_block":
                alias = str(item.get("name") or "").strip() or _indexed_alias("block", index)
            else:
                alias = _text_alias(kind, item, index)
            register(uuid, alias, kind)

    # Pins are not top-level graph objects, but their placed UUIDs can appear in
    # review evidence.  Use the component reference as the stable prefix.
    try:
        pins = list_sheet_pin_locations(resolved)
    except Exception:
        pins = []
    pin_counts: dict[str, int] = {}
    for pin in pins:
        key = f"{pin.get('reference')}.{pin.get('number')}"
        pin_counts[key] = pin_counts.get(key, 0) + 1
    for pin in pins:
        uuid = pin.get("uuid")
        if not is_kicad_uuid(uuid):
            continue
        base = f"{pin.get('reference')}.{pin.get('number')}"
        alias = base if pin_counts[base] == 1 else f"{base}@u{pin.get('unit', 1)}"
        register(uuid, alias, "pin")

    return {
        "schematic_path": str(resolved),
        "snapshot_ref": str(graph.get("file_sha256") or ""),
        "by_uuid": by_uuid,
        "by_alias": by_alias,
        "kinds": kinds,
        "aliases": {alias: uuid for alias, uuid in by_alias.items() if uuid is not None},
    }


def alias_for_uuid(registry: dict[str, Any] | None, value: Any) -> str | None:
    if not registry or not is_kicad_uuid(value):
        return None
    return registry.get("by_uuid", {}).get(str(value))


def alias_for_value(registry: dict[str, Any] | None, value: Any) -> str | None:
    """Return the canonical model alias for a UUID or backend semantic alias."""
    if not isinstance(value, str) or not registry:
        return None
    by_uuid = registry.get("by_uuid", {})
    by_alias = registry.get("by_alias", {})
    if value in by_uuid:
        return by_uuid[value]
    target = by_alias.get(value)
    return by_uuid.get(target) if isinstance(target, str) else None


def resolve_alias(
    value: Any, registry: dict[str, Any], *, kind: str | None = None,
) -> str:
    """Resolve a model alias, legacy UUID, or UUID-bearing mcp_ref to a UUID."""
    if isinstance(value, dict):
        declared_path = value.get("schematic_path")
        if declared_path and Path(str(declared_path)).expanduser().resolve() != Path(
            registry["schematic_path"]
        ).resolve():
            raise ValueError("object alias belongs to another schematic")
        if value.get("uuid"):
            value = value["uuid"]
        elif value.get("alias"):
            value = value["alias"]
        elif value.get("reference"):
            value = value["reference"]
        elif isinstance(value.get("locator"), dict):
            locator = value["locator"]
            value = locator.get("reference") or locator.get("alias") or value
    if not isinstance(value, str) or not value:
        raise ValueError("object alias must be a non-empty string or object reference")
    if is_kicad_uuid(value):
        if value not in registry.get("by_uuid", {}):
            raise ValueError("object UUID is missing from the current schematic snapshot")
        resolved = value
    else:
        resolved = registry.get("by_alias", {}).get(value)
        if resolved is None:
            if value in registry.get("by_alias", {}):
                raise ValueError(f"object alias is ambiguous: {value}")
            raise ValueError(f"object alias is not present in the current schematic: {value}")
    if kind and registry.get("kinds", {}).get(resolved) != kind:
        raise ValueError(f"object alias {value} is not a {kind}")
    return str(resolved)


def resolve_group_target(value: Any, registry: dict[str, Any]) -> str:
    return resolve_alias(value, registry, kind="functional_block")


def resolve_group_members(
    values: list[Any], registry: dict[str, Any],
    transaction_aliases: dict[str, str] | None = None,
) -> list[str]:
    local = transaction_aliases or {}
    resolved = [
        local[value] if isinstance(value, str) and value in local else resolve_alias(value, registry)
        for value in values
    ]
    if not resolved or len(resolved) != len(set(resolved)):
        raise ValueError("group needs unique members")
    return resolved


def resolve_presentation_operations(
    operations: list[dict[str, Any]], path: Path,
) -> list[dict[str, Any]]:
    """Canonicalize model-friendly presentation operations before native apply."""
    registry = build_object_alias_registry(path)
    snapshot = file_sha256(path)
    # Graphics created in this transaction are not in the snapshot registry; bind their
    # transaction-local handles to UUIDs first so group members later in the batch can cite them.
    transaction_aliases: dict[str, str] = {}
    resolved_operations: list[dict[str, Any]] = []
    for operation in operations:
        item = dict(operation)
        args = dict(item.get("arguments") or {})
        op = item.get("op")
        if op in TRANSACTION_GRAPHIC_OPS and args.get("alias"):
            handle = str(args["alias"])
            if handle in registry.get("by_alias", {}) or handle in transaction_aliases:
                raise ValueError(f"transaction graphic alias is not unique: {handle}")
            args["uuid"] = str(args.get("uuid") or transaction_graphic_uuid(snapshot, handle))
            if args["uuid"] in registry.get("by_uuid", {}):
                raise ValueError(f"transaction graphic UUID already exists: {handle}")
            transaction_aliases[handle] = args["uuid"]
        elif op == "add_group":
            args["members"] = resolve_group_members(
                list(args.get("members") or []), registry, transaction_aliases,
            )
        elif op in {"replace_group_members", "remove_group"}:
            target = item.get("target") or {}
            item["target"] = {"uuid": resolve_group_target(target, registry)}
            if op == "replace_group_members":
                args["expected_members"] = resolve_group_members(
                    list(args.get("expected_members") or []), registry,
                )
                args["members"] = resolve_group_members(
                    list(args.get("members") or []), registry, transaction_aliases,
                )
            else:
                args["expected_members"] = resolve_group_members(
                    list(args.get("expected_members") or []), registry,
                )
        elif op == "set_graphic_geometry":
            target = item.get("target") or {}
            uuid_value = resolve_alias(target, registry)
            if registry.get("kinds", {}).get(uuid_value) not in {"rectangle", "text"}:
                raise ValueError("set_graphic_geometry targets a sheet rectangle or text")
            item["target"] = {"uuid": uuid_value}
        elif op in {"set_field_position", "set_field_visibility"}:
            target = dict(item.get("target") or {})
            if target.get("reference") and not target.get("locator"):
                target["locator"] = {"reference": target["reference"]}
            elif target.get("alias") and not target.get("locator"):
                target["locator"] = {"reference": target["alias"]}
            item["target"] = target or None
        item["arguments"] = args
        resolved_operations.append(item)
    return resolved_operations


def presentation_operations_need_alias_resolution(operations: list[dict[str, Any]]) -> bool:
    """Avoid parsing a schematic when a caller already supplied native operations."""
    for operation in operations:
        op = operation.get("op")
        if op in TRANSACTION_GRAPHIC_OPS:
            args = operation.get("arguments") or {}
            if args.get("alias") and not args.get("uuid"):
                return True
        elif op == "add_group":
            if any(not is_kicad_uuid(value) for value in (operation.get("arguments") or {}).get("members", [])):
                return True
        elif op == "set_graphic_geometry":
            if not is_kicad_uuid((operation.get("target") or {}).get("uuid")):
                return True
        elif op == "replace_group_members":
            target = operation.get("target") or {}
            args = operation.get("arguments") or {}
            if not is_kicad_uuid(target.get("uuid")):
                return True
            if any(not is_kicad_uuid(value) for value in [
                *(args.get("expected_members") or []), *(args.get("members") or []),
            ]):
                return True
        elif op == "remove_group":
            target = operation.get("target") or {}
            args = operation.get("arguments") or {}
            if not is_kicad_uuid(target.get("uuid")) or any(
                not is_kicad_uuid(value) for value in (args.get("expected_members") or [])
            ):
                return True
        elif op in {"set_field_position", "set_field_visibility"}:
            target = operation.get("target") or {}
            if (target.get("alias") or target.get("reference")) and not target.get("locator"):
                return True
    return False
