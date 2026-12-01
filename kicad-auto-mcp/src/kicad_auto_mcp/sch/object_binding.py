"""Canonical array-form object binding receipts.

Object IDs are semantic identifiers.  A schematic symbol's ID is ``object.<reference>`` with the
reference spelled exactly as in the schematic (``object.C1``); `object_ref_id_for_reference` is
the one place that spells it, for generation and semantic analysis alike.  Native UUIDs and bare
schematic references are binding evidence, never map keys, and an object ID is never parsed back
into a reference.  ``bindings`` (a binding receipt) and ``items`` (semantic_object_refs.v1) carry
the same rows.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.schematic_files import schematic_snapshot_sha256
from ..core.hash_utils import file_sha256, require_digest
from .schematic import read_graph

OBJECT_REF_PREFIX = "object."
# Artifact keys whose string values (or string-list values) name semantic objects.
OBJECT_ID_KEYS = frozenset({"object_ref_id", "component_ref"})
OBJECT_ID_LIST_KEYS = frozenset({"object_refs", "member_object_refs", "objects"})


def object_ref_id_for_reference(reference: str) -> str:
    """The object ID of the schematic symbol ``reference``: ``object.<reference>``, case kept."""
    reference = str(reference or "").strip()
    if not reference or reference.startswith("#"):
        raise ValueError(f"no object ID for schematic reference {reference!r}")
    return OBJECT_REF_PREFIX + reference


def snapshot_object_refs(schematic: Path) -> list[dict[str, Any]]:
    """semantic_object_refs.v1 items for every placed, non-virtual symbol of one snapshot.

    IDs follow `object_ref_id_for_reference`.  A reference carried by more than one symbol is
    ambiguous: its rows are ``binding_status="ambiguous"`` and never published as unique.
    """
    graph = read_graph(Path(schematic))
    symbols = [item for item in graph.get("symbols", [])
               if not item.get("virtual_symbol") and not item.get("is_power_symbol")
               and str(item.get("reference") or "").strip()
               and not str(item["reference"]).startswith("#")]
    counts: dict[str, int] = {}
    for item in symbols:
        counts[str(item["reference"]).strip()] = counts.get(str(item["reference"]).strip(), 0) + 1
    rows: list[dict[str, Any]] = []
    for item in sorted(symbols, key=lambda value: str(value["reference"])):
        reference = str(item["reference"]).strip()
        unique = counts[reference] == 1
        mcp_ref = item.get("mcp_ref") if isinstance(item.get("mcp_ref"), dict) else None
        rows.append({
            "object_ref_id": object_ref_id_for_reference(reference),
            "kind": "symbol",
            "reference": reference,
            "binding_status": "unique" if unique else "ambiguous",
            "binding_basis": "schematic_snapshot",
            "uuid": item.get("uuid"),
            "mcp_ref": mcp_ref,
            "fingerprint": (mcp_ref or {}).get("fingerprint"),
            "lib_id": item.get("lib_id"),
            "value": item.get("value"),
            "footprint": item.get("footprint"),
            "position": item.get("position"),
        })
    return rows


def collect_object_ids(value: Any, result: set[str] | None = None) -> set[str]:
    """Every object ID a semantic artifact names, under the keys of `OBJECT_ID_KEYS`."""
    result = set() if result is None else result
    if isinstance(value, dict):
        for key, item in value.items():
            if key in OBJECT_ID_KEYS and isinstance(item, str):
                result.add(item)
            elif key in OBJECT_ID_LIST_KEYS and isinstance(item, list):
                result.update(entry for entry in item if isinstance(entry, str))
                for entry in item:
                    collect_object_ids(entry, result)
            else:
                collect_object_ids(item, result)
    elif isinstance(value, list):
        for item in value:
            collect_object_ids(item, result)
    return result


def object_binding_receipt(
    *, analysis_id: str, handoff_path: Path, schematic: Path,
    rows: list[dict[str, Any]], required_ids: set[str],
) -> dict[str, Any]:
    """An ``object_binding_receipt.v1`` binding one handoff to one schematic snapshot.

    Every ID in ``required_ids`` (all rows when empty) must have a unique row with ``mcp_ref`` or
    ``uuid`` evidence.  The receipt hashes the handoff file, so it is valid for that exact handoff
    only: a rebound handoff needs the receipt its rebind returned.
    """
    by_id = {str(row.get("object_ref_id")): row for row in rows
             if isinstance(row, dict) and row.get("object_ref_id")}
    bindings = []
    for object_id in sorted(required_ids or by_id):
        row = by_id.get(object_id)
        if not row:
            raise ValueError(f"final object binding is missing: {object_id}")
        status = row.get("binding_status", "unique" if row.get("mcp_ref") or row.get("uuid") else "missing")
        if status != "unique" or not (row.get("mcp_ref") or row.get("uuid")):
            raise ValueError(f"final object binding is not unique: {object_id}")
        bindings.append({"object_ref_id": object_id, "binding_status": "unique",
                         "mcp_ref": row.get("mcp_ref"), "uuid": row.get("uuid"),
                         "reference": row.get("reference")})
    return {
        "schema_version": "object_binding_receipt.v1",
        "analysis_id": analysis_id,
        "semantic_handoff_sha256": file_sha256(handoff_path),
        "schematic_sha256": schematic_snapshot_sha256(schematic),
        "bindings": bindings,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def normalize_binding_document(document: Any, *, label: str = "object_bindings") -> list[dict[str, Any]]:
    if not isinstance(document, dict):
        raise ValueError(f"{label} must be an object containing a bindings array")
    if isinstance(document.get("bindings"), list):
        rows = document["bindings"]
        canonical_key = "bindings"
    elif isinstance(document.get("items"), list):
        rows = document["items"]
        canonical_key = "items"
    else:
        raise ValueError(f"{label} must contain bindings (a binding receipt) or items "
                         "(semantic_object_refs.v1)")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, value in enumerate(rows):
        if not isinstance(value, dict):
            raise ValueError(f"{label}.{canonical_key}[{index}] must be an object")
        object_ref_id = value.get("object_ref_id")
        if not isinstance(object_ref_id, str) or not object_ref_id.strip():
            raise ValueError(
                f"{label}.{canonical_key}[{index}].object_ref_id is required; "
                "do not use a map key or bare schematic reference"
            )
        object_ref_id = object_ref_id.strip()
        if object_ref_id in seen:
            raise ValueError(f"{label}.{canonical_key}[{index}] duplicates {object_ref_id}")
        seen.add(object_ref_id)
        row = dict(value)
        row["object_ref_id"] = object_ref_id
        status = str(row.get("binding_status") or "unique")
        row["binding_status"] = status
        if status != "unique":
            raise ValueError(f"{label}.{canonical_key}[{index}] must have binding_status=unique")
        if not row.get("mcp_ref") and not row.get("uuid"):
            raise ValueError(
                f"{label}.{canonical_key}[{index}] needs mcp_ref or uuid evidence"
            )
        if row.get("fingerprint") is not None:
            row["fingerprint"] = require_digest(
                row["fingerprint"], field=f"{label}.{canonical_key}[{index}].fingerprint"
            )
        elif isinstance(row.get("mcp_ref"), dict) and row["mcp_ref"].get("fingerprint"):
            row["fingerprint"] = row["mcp_ref"]["fingerprint"]
        normalized.append(row)
    return normalized


def enrich_bindings_from_schematic(
    schematic: Path, rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Refresh current UUID/ref/fingerprint/position by exact object identity."""
    try:
        graph = read_graph(schematic)
    except Exception:
        return rows
    by_uuid = {
        (item["sheet_path"], str(item.get("uuid"))): item for item in graph.get("symbols", [])
        if item.get("uuid")
    }
    by_reference: dict[str, list] = {}
    for symbol in graph["symbols"]:
        by_reference.setdefault(symbol["reference"], []).append(symbol)
    enriched: list[dict[str, Any]] = []
    for row in rows:
        scope = (row.get("mcp_ref") or {}).get("sheet_path", "/")
        current = by_uuid.get((scope, str(row.get("uuid"))))
        reference = str(row.get("reference") or "")
        updated = dict(row)
        if current is None and reference:
            matches = by_reference.get(reference, [])
            if len(matches) == 1:
                current = matches[0]
            elif matches:
                updated["binding_status"] = "ambiguous"
        if current:
            if current.get("mcp_ref"):
                updated["mcp_ref"] = current["mcp_ref"]
            if current.get("uuid"):
                updated["uuid"] = current["uuid"]
            if current.get("reference"):
                updated["reference"] = current["reference"]
            if current.get("position") is not None:
                updated["position"] = current["position"]
            if isinstance(current.get("mcp_ref"), dict) and current["mcp_ref"].get("fingerprint"):
                updated["fingerprint"] = current["mcp_ref"]["fingerprint"]
        enriched.append(updated)
    return enriched


def canonical_binding_receipt(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Emit a stable field order/shape for new receipts without map aliases."""
    result: list[dict[str, Any]] = []
    for row in rows:
        item = {
            "object_ref_id": row.get("object_ref_id"),
            "binding_status": row.get("binding_status", "unique"),
            "mcp_ref": row.get("mcp_ref"),
            "uuid": row.get("uuid"),
            "fingerprint": row.get("fingerprint"),
        }
        for key in ("reference", "position"):
            if key in row:
                item[key] = row[key]
        result.append(item)
    return result


__all__ = ["OBJECT_ID_KEYS", "OBJECT_ID_LIST_KEYS", "OBJECT_REF_PREFIX",
           "canonical_binding_receipt", "collect_object_ids", "enrich_bindings_from_schematic",
           "normalize_binding_document", "object_binding_receipt", "object_ref_id_for_reference",
           "snapshot_object_refs"]
