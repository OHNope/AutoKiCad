"""Stable confirmation projections shared by generation and freshness checks."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

from ..core.errors import KicadAutoError
from .confirmation_rules import supersession_index, unverified_transcriptions


CONFIRMATION_PROJECTION_SCHEMA = "confirmation_state_projection.v1"
CONFIRMATION_DEPENDENCIES_SCHEMA = "confirmation_partition_dependencies.v1"
#: The confirmation queue's place under a project root (the skill's ``confirmation.py`` writes it).
CONFIRMATION_QUEUE = Path(".kicad-auto") / "confirmations" / "items.json"


def confirmation_queue_path(schematic: Path) -> Path:
    """The queue governing a schematic: the nearest ancestor holding one, else beside the schematic.

    A schematic in a sub-directory has its own ``.kicad-auto`` (workflow state lives beside it), so
    stopping at the first ``.kicad-auto`` would miss the project's queue.
    """
    for parent in (schematic.parent, *schematic.parents):
        if (parent / CONFIRMATION_QUEUE).is_file():
            return parent / CONFIRMATION_QUEUE
    return schematic.parent / CONFIRMATION_QUEUE


#: The semantic-analysis partitions every confirmation, handoff and sch-review packet is keyed by.
SEMANTIC_CONFIRMATION_PARTITIONS = (
    "requirements_traceability",
    "power_and_decoupling",
    "reset_enable_and_boot_straps",
    "interface_protocol_roles",
    "datasheet_profile_required_support",
)


def _canonical_scope(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _canonical_scope(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        normalized = [_canonical_scope(item) for item in value]
        return sorted(normalized, key=lambda item: json.dumps(
            item, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ))
    return value


def confirmation_projection_item(item: dict[str, Any]) -> dict[str, Any]:
    confirmation_id = item.get("confirmation_id")
    if not isinstance(confirmation_id, str) or not confirmation_id.strip():
        raise ValueError("confirmation item requires a non-empty confirmation_id")
    input_hash = item.get("input_hash")
    if not isinstance(input_hash, str) or not input_hash.strip():
        raise ValueError(f"{confirmation_id}: confirmation item requires input_hash")
    decision = item.get("decision")
    if decision is not None and not isinstance(decision, dict):
        raise ValueError(f"{confirmation_id}: decision must be an object or null")
    option_id = decision.get("option_id") if isinstance(decision, dict) else None
    if option_id is not None and (not isinstance(option_id, str) or not option_id.strip()):
        raise ValueError(f"{confirmation_id}: decision.option_id must be a non-empty string")
    scope = item.get("object_scope")
    if scope is None:
        scope = item.get("objects", item.get("object_refs", []))
    projected = {
        "confirmation_id": confirmation_id,
        "option_id": option_id,
        "object_scope": _canonical_scope(scope),
        "input_hash": input_hash,
    }
    # Optional keys appear only when set, so queues without supersession or transcribed tables
    # keep their existing projection hash.
    if item.get("superseded_by") is not None:
        projected["superseded_by"] = item["superseded_by"]
    unverified = unverified_transcriptions(item)
    if unverified:
        projected["unverified_transcriptions"] = unverified
    return projected


def confirmation_state_projection(queue: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(queue, dict) or not isinstance(queue.get("items"), list):
        raise ValueError("confirmation queue must contain an items array")
    items = queue["items"]
    projection = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise KicadAutoError("invalid_batch_item", f"confirmation items[{index}] must be an object",
                                 item_index=index, field_path=f"items[{index}]")
        projection.append(confirmation_projection_item(item))
    supersession_index(items)
    projection.sort(key=lambda item: str(item.get("confirmation_id", "")))
    return {"schema_version": CONFIRMATION_PROJECTION_SCHEMA, "items": projection}


def confirmation_projection_sha256(projection: dict[str, Any]) -> str:
    """Hash an already-normalized ``confirmation_state_projection.v1`` document."""
    if (not isinstance(projection, dict)
            or projection.get("schema_version") != CONFIRMATION_PROJECTION_SCHEMA
            or not isinstance(projection.get("items"), list)):
        raise ValueError(f"confirmation projection must use {CONFIRMATION_PROJECTION_SCHEMA}")

    normalized_items = []
    for index, item in enumerate(projection["items"]):
        if not isinstance(item, dict):
            raise KicadAutoError("invalid_batch_item",
                                 f"confirmation projection items[{index}] must be an object",
                                 item_index=index, field_path=f"items[{index}]")
        confirmation_id = item.get("confirmation_id")
        if not isinstance(confirmation_id, str) or not confirmation_id.strip():
            raise ValueError(
                f"confirmation projection items[{index}] requires a non-empty confirmation_id"
            )
        input_hash = item.get("input_hash")
        if not isinstance(input_hash, str) or not input_hash.strip():
            raise ValueError(f"{confirmation_id}: confirmation projection item requires input_hash")
        if "option_id" not in item or "object_scope" not in item:
            raise ValueError(
                f"{confirmation_id}: confirmation projection item requires option_id and object_scope"
            )
        option_id = item["option_id"]
        if option_id is not None and (not isinstance(option_id, str) or not option_id.strip()):
            raise ValueError(f"{confirmation_id}: projection option_id must be a non-empty string")
        normalized = {
            "confirmation_id": confirmation_id,
            "option_id": option_id,
            "object_scope": _canonical_scope(item["object_scope"]),
            "input_hash": input_hash,
        }
        superseded_by = item.get("superseded_by")
        if superseded_by is not None:
            if not isinstance(superseded_by, str) or not superseded_by.strip():
                raise ValueError(f"{confirmation_id}: projection superseded_by must be a string")
            normalized["superseded_by"] = superseded_by
        unverified = item.get("unverified_transcriptions")
        if unverified is not None:
            if (not isinstance(unverified, dict) or not unverified
                    or any(not isinstance(value, str) for value in unverified.values())):
                raise ValueError(
                    f"{confirmation_id}: projection unverified_transcriptions must map keys to status"
                )
            normalized["unverified_transcriptions"] = {
                str(key): unverified[key] for key in sorted(unverified)
            }
        normalized_items.append(normalized)
    normalized_items.sort(key=lambda item: item["confirmation_id"])
    normalized_projection = {
        "schema_version": CONFIRMATION_PROJECTION_SCHEMA,
        "items": normalized_items,
    }
    encoded = json.dumps(
        normalized_projection, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def confirmation_state_sha256(queue: dict[str, Any]) -> str:
    return confirmation_projection_sha256(confirmation_state_projection(queue))


def confirmation_partition_dependencies(
    queue: dict[str, Any], partition_ids: Iterable[str],
) -> dict[str, Any]:
    projection = confirmation_state_projection(queue)["items"]
    by_id = {item["confirmation_id"]: item for item in projection}
    superseded = {item["confirmation_id"]: item["superseded_by"]
                  for item in projection if "superseded_by" in item}
    partitions = {str(partition): set() for partition in partition_ids}
    for item in queue.get("items", []) if isinstance(queue, dict) else []:
        if not isinstance(item, dict) or not item.get("confirmation_id"):
            continue
        if item["confirmation_id"] in superseded:
            # A superseded decision is not consumed; its successor carries the dependency.
            continue
        requested = item.get("semantic_partitions")
        if isinstance(requested, list):
            requested_ids = [str(value) for value in requested if isinstance(value, str)]
            unknown = set(requested_ids) - set(partitions)
            if any(not isinstance(value, str) for value in requested):
                unknown.add("<invalid>")
            # A misspelled partition must not become an accidental empty dependency.  Treat it
            # as global until the producer and the consumer agree on the partition registry.
            selected = list(partitions) if unknown else requested_ids
        else:
            # Omitted metadata is a legacy/global dependency; an explicit empty list means
            # this confirmation is intentionally not consumed by any semantic partition.
            selected = list(partitions)
        for partition in selected:
            partitions[partition].add(str(item["confirmation_id"]))
    all_ids = set(by_id) - set(superseded)
    declared_ids = set().union(*(values for values in partitions.values())) if partitions else set()
    return {
        "schema_version": CONFIRMATION_DEPENDENCIES_SCHEMA,
        # An explicit ``semantic_partitions: []`` is a proof that the item is not consumed by
        # any semantic partition.  Keep that proof separate from an omitted/legacy item, whose
        # dependency is conservatively expanded to every partition above.
        "unassigned_confirmation_ids": sorted(all_ids - declared_ids),
        # Present only when non-empty so dependency maps of queues without supersession are
        # unchanged.  Consumers redirect each key to its value instead of applying the old item.
        **({"superseded_confirmation_ids": dict(sorted(superseded.items()))} if superseded else {}),
        "partitions": {
            partition: {
                "confirmation_ids": sorted(ids),
                "input_hashes": {
                    identifier: by_id[identifier].get("input_hash")
                    for identifier in sorted(ids) if identifier in by_id
                },
            }
            for partition, ids in sorted(partitions.items())
        },
    }
