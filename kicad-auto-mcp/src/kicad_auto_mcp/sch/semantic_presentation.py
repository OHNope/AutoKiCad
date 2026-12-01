"""Hash-bound proof that semantic functional blocks are visible in a schematic."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .block_geometry import resolve_rigid_block_scope
from .schematic import load, read_sheet_graph
from ..core.sexpr_lite import child as _first, tag as _tag
from ..core.hash_utils import file_sha256
from ..core.fileio import is_within
from .object_binding import object_ref_id_for_reference
from .pins import pinless_symbol_references
from .schematic_placement import LAYOUT_BLOCK_ID_PROPERTY


SCHEMA_VERSION = "semantic_presentation_coverage.v1"
SEMANTIC_HANDOFF_SCHEMA = "sch_semantic_analysis_handoff.v1"
SEMANTIC_MANIFEST_SCHEMA = "semantic_manifest.v1"
OBJECT_REF_PATTERN = re.compile(r"object\.[A-Za-z0-9_.:-]+")
RIGID_SCOPE_OWNED_KINDS = (
    "movable_symbols", "owned_power_symbols", "owned_wires", "owned_labels", "owned_junctions",
    "owned_no_connects", "owned_texts", "owned_rectangles", "owned_graphics",
)
# Resolver lists that a semantic rigid scope publishes verbatim (UUID, mcp_ref, reference).
_RESOLVER_OWNED_KINDS = (
    "owned_wires", "owned_labels", "owned_junctions", "owned_no_connects", "owned_texts",
    "owned_rectangles",
)



def semantic_manifest(handoff_path: Path) -> tuple[dict[str, Any], Path, str]:
    handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    if not isinstance(handoff, dict) or handoff.get("schema_version") != SEMANTIC_HANDOFF_SCHEMA:
        raise ValueError(f"semantic handoff must use {SEMANTIC_HANDOFF_SCHEMA}")
    artifacts = handoff.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("semantic handoff artifacts must be an array")
    matches = [item for item in artifacts if isinstance(item, dict) and item.get("kind") == "semantic_manifest"]
    if len(matches) != 1:
        raise ValueError("semantic handoff must contain exactly one semantic_manifest artifact")
    artifact = matches[0]
    relative, expected = artifact.get("path"), artifact.get("sha256")
    if not isinstance(relative, str) or not isinstance(expected, str):
        raise ValueError("semantic_manifest artifact needs path and sha256")
    manifest_path = (handoff_path.parent / relative).resolve()
    if not is_within(manifest_path, handoff_path.parent) or not manifest_path.is_file():
        raise ValueError("semantic_manifest artifact is unsafe or missing")
    if file_sha256(manifest_path) != expected:
        raise ValueError("semantic_manifest artifact hash mismatch")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SEMANTIC_MANIFEST_SCHEMA:
        raise ValueError(f"semantic_manifest must use {SEMANTIC_MANIFEST_SCHEMA}")
    if not isinstance(manifest.get("items"), list):
        raise ValueError("semantic_manifest items must be an array")
    return manifest, manifest_path, file_sha256(manifest_path)


def semantic_groups(path: Path, graph: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    if graph is not None:
        return [
            {
                "name": str(item.get("name") or ""),
                "uuid": str(item.get("uuid") or ""),
                "members": {str(value) for value in item.get("members", [])},
            }
            for item in graph.get("groups", [])
            if isinstance(item, dict) and item.get("uuid") and item.get("name")
        ]
    groups: list[dict[str, Any]] = []
    for item in load(path)[1:]:
        if not isinstance(item, list) or not item or _tag(item[0]) != "group":
            continue
        uuid = _first(item, "uuid")
        members = _first(item, "members")
        if len(item) < 2 or not uuid or len(uuid) < 2 or not members:
            continue
        groups.append({"name": str(item[1]), "uuid": str(uuid[1]),
                       "members": {str(value) for value in members[1:]}})
    return groups


def _logical_member_references(block: dict[str, Any], graph: dict[str, Any]) -> list[str]:
    """Resolve AI-selected logical object IDs to current KiCad symbol references.

    The semantic partition intentionally names only its core parts. Local wire geometry,
    power symbols, PWR_FLAGs, labels and NC markers are deterministic schematic closure, not
    extra AI-owned semantic members.
    """
    logical_ids = block.get("member_object_refs")
    if not isinstance(logical_ids, list) or not logical_ids:
        raise ValueError("functional block has no logical member_object_refs")
    wanted = {str(value) for value in logical_ids}
    symbols_by_uuid = {str(item.get("uuid")): item for item in graph["symbols"] if item.get("uuid")}
    scope = block.get("rigid_scope")
    entries = scope.get("movable_symbols", []) if isinstance(scope, dict) else []
    resolved: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("object_ref_id") not in wanted:
            continue
        symbol = symbols_by_uuid.get(str(entry.get("uuid", "")))
        if symbol and isinstance(symbol.get("reference"), str):
            resolved[str(entry["object_ref_id"])] = str(symbol["reference"])
    # Current semantic object IDs are normally ``object.<lowercase-reference>``. Retain this
    # deterministic fallback for handoffs created before movable-symbol UUID binding existed.
    references = {str(item.get("reference", "")).lower(): str(item.get("reference", ""))
                  for item in graph["symbols"] if item.get("reference")}
    for object_id in sorted(wanted - resolved.keys()):
        candidate = object_id.rsplit(".", 1)[-1].lower()
        if candidate in references:
            resolved[object_id] = references[candidate]
    missing = sorted(wanted - resolved.keys())
    if missing:
        raise ValueError(f"logical members cannot be resolved to schematic symbols: {missing}")
    return sorted(set(resolved.values()))


def resolve_semantic_rigid_scope(
    path: Path, block: dict[str, Any], graph: dict[str, Any] | None = None,
    parent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the safe, complete KiCad closure for one logical semantic block.

    A subfunction's wires into the rest of its ``parent`` block are not boundary conflicts, as in
    ``semantic_block_rigid_scope``: they stay inside the parent's native group.
    """
    graph = graph if graph is not None else read_sheet_graph(path)
    references = _logical_member_references(block, graph)
    scope = resolve_rigid_block_scope(path, references, block_id=str(block.get("block_id", "")))
    parent_scope = (parent or {}).get("rigid_scope") or {}
    parent_uuids = {str(entry["uuid"]) for kind in RIGID_SCOPE_OWNED_KINDS
                    for entry in parent_scope.get(kind, []) if isinstance(entry, dict)
                    and entry.get("uuid")}
    if any(set(conflict.get("wire_uuids", [])) - parent_uuids
           for conflict in scope.get("conflicts", [])):
        raise ValueError(f"{block.get('block_id')}: rigid scope has boundary conflicts")
    return scope


def stage4_block_partition(path: Path, graph: dict[str, Any] | None = None) -> dict[str, Any]:
    """The Stage 4 ``placement_intent.block_id`` partition persisted on each placed symbol.

    Power and virtual symbols are schematic closure, never partition members.  Pinless
    mechanical symbols (mounting holes, fiducials) belong to no functional block: they are
    reported in ``mechanical_references`` whatever their property says.  Any other placed symbol
    without the property is reported in ``unpartitioned_references``.
    """
    graph = graph if graph is not None else read_sheet_graph(path)
    pinless = pinless_symbol_references(load(path))
    blocks: dict[str, list[str]] = {}
    unpartitioned: list[str] = []
    mechanical: list[str] = []
    for symbol in graph["symbols"]:
        reference = str(symbol.get("reference") or "").strip()
        if (symbol.get("is_power_symbol") or symbol.get("virtual_symbol") or not reference
                or reference.startswith("#")):
            continue
        if reference in pinless:
            mechanical.append(reference)
            continue
        properties = {str(field.get("name")): str(field.get("value") or "")
                      for field in symbol.get("properties", []) if isinstance(field, dict)}
        block_id = properties.get(LAYOUT_BLOCK_ID_PROPERTY, "").strip()
        if block_id:
            blocks.setdefault(block_id, []).append(reference)
        else:
            unpartitioned.append(reference)
    return {"blocks": {key: sorted(set(value)) for key, value in sorted(blocks.items())},
            "unpartitioned_references": sorted(set(unpartitioned)),
            "mechanical_references": sorted(set(mechanical))}


def _scope_entry(item: dict[str, Any], object_ref_id: str | None = None) -> dict[str, Any]:
    entry = {"uuid": item["uuid"], "mcp_ref": item.get("mcp_ref")}
    if item.get("reference"):
        entry["reference"] = item["reference"]
    if object_ref_id:
        entry["object_ref_id"] = object_ref_id
    return entry


def semantic_block_rigid_scope(path: Path, block_id: str, members: list[str], *,
                               member_source: str,
                               parent_scope: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compile one block's ``rigid_block_scope.v2`` exactly as ``semantic_manifest.v1`` stores it.

    ``members`` are the logical member references.  They alone become ``movable_symbols`` (with
    ``object_ref_id``), so ``member_object_refs`` equals the movable object refs.  Power and
    PWR_FLAG symbols the resolver moves with the members are local closure and go to
    ``owned_power_symbols``; the rail they name stays global and is never a boundary claim.

    A top-level block refuses a direct wire to a non-member symbol (``direct_cross_block_wire``).
    A wire shared with other blocks under one rail's power symbol is no conflict: it is passed
    through as ``shared_rail_wires`` and its member pins are ``rail`` boundary ports.
    A subfunction (``parent_scope`` given) is the part of its parent's scope that its members
    own: wires into the rest of the parent are allowed when the parent owns them, and every
    owned UUID is restricted to the parent's set.
    """
    scope = resolve_rigid_block_scope(path, members, block_id=block_id)
    member_set = set(members)
    graph_symbols = {item.get("uuid"): item for item in read_sheet_graph(path)["symbols"]}
    parent_uuids: set[str] | None = None
    if parent_scope is not None:
        parent_uuids = {str(entry["uuid"]) for kind in RIGID_SCOPE_OWNED_KINDS
                        for entry in parent_scope.get(kind, []) if isinstance(entry, dict)
                        and entry.get("uuid")}
    for conflict in scope.get("conflicts", []):
        stray = sorted(set(conflict.get("wire_uuids", [])) - (parent_uuids or set()))
        if stray:
            raise ValueError(f"{block_id}: direct wire to a symbol outside the block "
                             f"(wire UUIDs {stray}); join blocks with labels, not wires")

    def keep(item: dict[str, Any]) -> bool:
        return parent_uuids is None or str(item.get("uuid")) in parent_uuids

    movable: list[dict[str, Any]] = []
    power: list[dict[str, Any]] = []
    for item in scope["movable_symbols"]:
        reference = str(item.get("reference") or "")
        if reference in member_set:
            movable.append(_scope_entry(item, object_ref_id_for_reference(reference)))
        elif graph_symbols.get(item.get("uuid"), {}).get("is_power_symbol"):
            if keep(item):
                power.append(_scope_entry(item))
        else:
            raise ValueError(f"{block_id}: resolver moved non-member symbol {reference}")
    result: dict[str, Any] = {"schema_version": "rigid_block_scope.v2",
                              "movable_symbols": movable, "owned_power_symbols": power}
    for kind in _RESOLVER_OWNED_KINDS:
        result[kind] = [_scope_entry(item) for item in scope.get(kind, []) if keep(item)]
    result["boundary_ports"] = scope["boundary_ports"]
    result["boundary_nets"] = scope["boundary_nets"]
    result["shared_rail_wires"] = scope["shared_rail_wires"]
    result["provenance"] = {**scope["provenance"], "member_source": member_source}
    return result


def settle_shared_free_graphics(path: Path, scopes: dict[str, dict[str, Any]]
                                ) -> dict[str, list[str]]:
    """Give each free text or rectangle claimed by several top-level ``scopes`` to one block.

    Free graphics join a block by lying inside its content bounds, so a text between two blocks
    whose bounds overlap was owned by both, and validation then refused the manifest.  The item
    stays only in the block whose member symbols' mean position is nearest to it (ties: the
    lower block ID).  ``scopes`` (block ID -> rigid scope) is edited in place; the return value
    names the blocks each settled UUID was removed from.
    """
    claimed: dict[str, int] = {}
    for scope in scopes.values():
        for kind in ("owned_texts", "owned_rectangles"):
            for entry in scope.get(kind, []):
                claimed[str(entry["uuid"])] = claimed.get(str(entry["uuid"]), 0) + 1
    if all(count < 2 for count in claimed.values()):
        return {}
    graph = read_sheet_graph(Path(path))
    positions: dict[str, tuple[float, float]] = {}
    for item in graph.get("symbols", []):
        if item.get("uuid") and item.get("position"):
            positions[str(item["uuid"])] = (float(item["position"][0]), float(item["position"][1]))
    for item in graph.get("texts", []):
        if item.get("uuid") and item.get("position"):
            positions[str(item["uuid"])] = (float(item["position"][0]), float(item["position"][1]))
    for item in graph.get("rectangles", []):
        if item.get("uuid") and item.get("start") and item.get("end"):
            positions[str(item["uuid"])] = ((float(item["start"][0]) + float(item["end"][0])) / 2,
                                            (float(item["start"][1]) + float(item["end"][1])) / 2)
    centres: dict[str, tuple[float, float]] = {}
    for block_id, scope in scopes.items():
        points = [positions[str(entry["uuid"])] for entry in scope.get("movable_symbols", [])
                  if str(entry.get("uuid")) in positions]
        if points:
            centres[block_id] = (sum(x for x, _ in points) / len(points),
                                 sum(y for _, y in points) / len(points))
    removed: dict[str, list[str]] = {}
    for kind in ("owned_texts", "owned_rectangles"):
        claims: dict[str, list[str]] = {}
        for block_id, scope in scopes.items():
            for entry in scope.get(kind, []):
                claims.setdefault(str(entry["uuid"]), []).append(block_id)
        for uuid, owners in claims.items():
            if len(owners) < 2 or uuid not in positions:
                continue
            x, y = positions[uuid]
            keeper = min(owners, key=lambda block_id: (
                (centres[block_id][0] - x) ** 2 + (centres[block_id][1] - y) ** 2
                if block_id in centres else float("inf"), block_id))
            for block_id in owners:
                if block_id != keeper:
                    scopes[block_id][kind] = [entry for entry in scopes[block_id][kind]
                                              if str(entry["uuid"]) != uuid]
                    removed.setdefault(uuid, []).append(block_id)
    return removed


def rigid_scope_member_uuids(scope: dict[str, Any]) -> set[str]:
    """Flatten a resolver result into the exact UUID set native KiCad groups require."""
    result = {
        str(entry["uuid"]) for entry in scope.get("movable_symbols", [])
        if isinstance(entry, dict) and entry.get("uuid")
    }
    selectors = scope.get("selectors", {})
    if not isinstance(selectors, dict):
        raise ValueError("rigid scope selectors must be an object")
    for kind in ("wires", "labels", "junctions", "no_connects", "texts", "rectangles"):
        values = selectors.get(kind, [])
        if not isinstance(values, list):
            raise ValueError(f"rigid scope selectors.{kind} must be an array")
        result.update(str(value) for value in values if isinstance(value, str) and value)
    if not result:
        raise ValueError("resolved rigid scope has no groupable objects")
    return result


def _functional_block_candidates(items: list[Any]) -> list[dict[str, Any]]:
    """Identify blocks by their contract shape, not by their domain-specific ``kind``."""
    return [
        item for item in items
        if isinstance(item, dict)
        and any(key in item for key in ("block_id", "block_level", "anchor_object_ref"))
        and "relation_id" not in item
    ]


def compile_semantic_presentation_contract(manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate block ownership once and compile the final native-group membership contract.

    This deliberately operates on the semantic artifact alone so semantic publication can reject
    a handoff before generation enters the presentation phase.  Subfunctions never get a peer
    group; their complete scope must already be included in their top-level parent's rigid scope.
    """
    items = manifest.get("items")
    if not isinstance(items, list):
        return {
            "schema_version": "semantic_presentation_contract.v1",
            "valid": False,
            "errors": ["semantic_manifest.items must be an array"],
            "top_level_groups": [],
            "subfunctions": [],
        }
    blocks = _functional_block_candidates(items)
    errors: list[str] = []
    by_id: dict[str, dict[str, Any]] = {}
    compiled: dict[str, dict[str, Any]] = {}
    for index, block in enumerate(blocks):
        block_id = str(block.get("block_id") or "")
        label = block_id or f"items[{index}]"
        if not block_id:
            errors.append(f"{label}: functional block requires block_id")
            continue
        if block_id in by_id:
            errors.append(f"{label}: duplicate functional block_id")
            continue
        by_id[block_id] = block
        members = block.get("member_object_refs")
        if (not isinstance(members, list) or not members
                or any(not isinstance(item, str) or not item for item in members)):
            errors.append(f"{label}: member_object_refs must be a non-empty string array")
            members = []
        scope = block.get("rigid_scope")
        if not isinstance(scope, dict) or scope.get("schema_version") != "rigid_block_scope.v2":
            errors.append(f"{label}: rigid_block_scope.v2 is required; derive the blocks again")
            continue
        movable = scope.get("movable_symbols")
        movable_refs: list[str] = []
        if not isinstance(movable, list) or not movable:
            errors.append(f"{label}: rigid_scope.movable_symbols must be non-empty")
        else:
            for entry in movable:
                object_ref = entry.get("object_ref_id") if isinstance(entry, dict) else None
                if not isinstance(object_ref, str) or not object_ref:
                    errors.append(
                        f"{label}: every rigid_scope.movable_symbols entry needs object_ref_id"
                    )
                else:
                    movable_refs.append(object_ref)
        if set(members) != set(movable_refs) or len(members) != len(movable_refs):
            errors.append(
                f"{label}: member_object_refs must exactly equal rigid_scope movable object refs"
            )
        owned_uuids: list[str] = []
        for kind in RIGID_SCOPE_OWNED_KINDS:
            values = scope.get(kind, [])
            if not isinstance(values, list):
                errors.append(f"{label}: rigid_scope.{kind} must be an array")
                continue
            for entry in values:
                uuid_value = entry.get("uuid") if isinstance(entry, dict) else None
                if not isinstance(uuid_value, str) or not uuid_value:
                    errors.append(f"{label}: rigid_scope.{kind} requires UUID-backed objects")
                else:
                    owned_uuids.append(uuid_value)
        if len(set(owned_uuids)) != len(owned_uuids):
            errors.append(f"{label}: rigid_scope contains duplicate owned UUIDs")
        anchor = block.get("anchor_object_ref")
        # A subfunction inherits its parent's anchor without listing it (checked below).
        if not isinstance(anchor, str) or (anchor not in members
                                           and block.get("block_level") != "subfunction"):
            errors.append(f"{label}: anchor_object_ref must be a block member")
        compiled[block_id] = {
            "block_id": block_id,
            "block_level": block.get("block_level"),
            "parent_block_id": block.get("parent_block_id"),
            "anchor_object_ref": anchor,
            "member_object_refs": sorted(set(members)),
            "members": sorted(set(owned_uuids)),
            # A top-level semantic partition is user-facing. Keep display metadata in the
            # presentation contract so its renderer can materialize a persistent frame.
            "presentation": block.get("presentation", {}),
        }

    top_level_groups: list[dict[str, Any]] = []
    subfunctions: list[dict[str, Any]] = []
    top_level_uuid_owner: dict[str, str] = {}
    for block_id, block in compiled.items():
        level = block["block_level"]
        parent_id = block["parent_block_id"]
        if level == "top_level":
            if parent_id is not None:
                errors.append(f"{block_id}: top_level block must have parent_block_id=null")
            for uuid_value in block["members"]:
                owner = top_level_uuid_owner.get(uuid_value)
                if owner and owner != block_id:
                    errors.append(
                        f"{block_id}: owned UUID {uuid_value} also belongs to top-level block {owner}"
                    )
                top_level_uuid_owner[uuid_value] = block_id
            top_level_groups.append({
                **block,
                "merge_policy": "native_peer_group",
            })
            continue
        if level != "subfunction":
            errors.append(f"{block_id}: block_level must be top_level or subfunction")
            continue
        parent = compiled.get(str(parent_id or ""))
        if parent is None:
            errors.append(f"{block_id}: subfunction parent does not exist")
            continue
        if parent.get("block_level") != "top_level":
            errors.append(f"{block_id}: subfunction parent must be top_level")
        if block.get("anchor_object_ref") != parent.get("anchor_object_ref"):
            errors.append(f"{block_id}: subfunction anchor must equal parent anchor")
        missing_refs = sorted(
            set(block["member_object_refs"]) - set(parent["member_object_refs"])
        )
        missing_uuids = sorted(
            set(block["members"]) - set(parent["members"])
        )
        if missing_refs or missing_uuids:
            errors.append(
                f"{block_id}: subfunction scope must merge into parent {parent_id}; "
                f"missing refs={missing_refs}, missing UUIDs={missing_uuids}"
            )
        subfunctions.append({
            **block,
            "merge_policy": "merge_into_parent",
            "merged_into_group": parent_id,
        })
    return {
        "schema_version": "semantic_presentation_contract.v1",
        "valid": not errors,
        "errors": errors,
        "top_level_groups": sorted(top_level_groups, key=lambda item: item["block_id"]),
        "subfunctions": sorted(subfunctions, key=lambda item: item["block_id"]),
    }


def _valid_anchor(block: dict[str, Any]) -> bool:
    anchor = block.get("anchor_object_ref")
    return isinstance(anchor, str) and OBJECT_REF_PATTERN.fullmatch(anchor) is not None


def validate_semantic_presentation_coverage(
    schematic_path: Path, semantic_handoff_path: Path,
    *, graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify every semantic functional block has a complete visible/group presentation."""
    schematic_path = schematic_path.expanduser().resolve()
    semantic_handoff_path = semantic_handoff_path.expanduser().resolve()
    manifest, manifest_path, manifest_sha256 = semantic_manifest(semantic_handoff_path)
    graph = graph if graph is not None else read_sheet_graph(schematic_path)
    groups_by_name: dict[str, list[dict[str, Any]]] = {}
    for group in semantic_groups(schematic_path, graph):
        groups_by_name.setdefault(group["name"], []).append(group)
    texts = {str(item["uuid"]): item for item in graph["texts"] if item.get("uuid")}
    rectangles = {str(item["uuid"]): item for item in graph["rectangles"] if item.get("uuid")}

    findings: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    block_candidates = _functional_block_candidates(manifest["items"])
    blocks = [item for item in block_candidates if _valid_anchor(item)]
    invalid_anchor_blocks = [item for item in block_candidates if not _valid_anchor(item)]
    for block in invalid_anchor_blocks:
        findings.append({
            "code": "invalid_semantic_block_anchor",
            "severity": "error",
            "blocking": True,
            "block_id": str(block.get("block_id") or ""),
            "anchor_object_ref": block.get("anchor_object_ref"),
            "reason": "functional block requires an object.* anchor_object_ref",
        })
    top_level_candidates = [
        item for item in block_candidates
        if item.get("block_level", "top_level") == "top_level"
    ]
    required_blocks = [
        item for item in blocks
        if item.get("block_level", "top_level") == "top_level"
    ]
    if top_level_candidates and not required_blocks:
        findings.append({
            "code": "semantic_presentation_required_blocks_not_derived",
            "severity": "warning",
            "blocking": False,
            "candidate_block_count": len(top_level_candidates),
            "reason": "semantic manifest contains block candidates but no valid top-level required block",
        })
    blocks_by_id = {str(item.get("block_id") or ""): item for item in blocks}
    for block in blocks:
        block_id = str(block.get("block_id") or "")
        members = [str(item) for item in block.get("member_object_refs", [])]
        block_level = block.get("block_level", "top_level")
        parent_block_id = block.get("parent_block_id")
        if not block_id or (not members and not isinstance(block.get("rigid_scope"), dict)):
            findings.append({"code": "invalid_semantic_functional_block", "severity": "error",
                             "blocking": True, "block_id": block_id,
                             "reason": "functional_block requires block_id and members"})
            continue
        try:
            expected_uuids = rigid_scope_member_uuids(resolve_semantic_rigid_scope(
                schematic_path, block, graph,
                blocks_by_id.get(str(parent_block_id or "")) if block_level == "subfunction"
                else None))
        except ValueError as exc:
            findings.append({"code": "semantic_block_scope_resolution_failed", "severity": "error",
                             "blocking": True, "block_id": block_id, "reason": str(exc)})
            coverage.append({"block_id": block_id, "status": "incomplete", "mode": None,
                             "objects": {}, "reason": str(exc)})
            continue
        groups = groups_by_name.get(block_id, [])
        if block_level == "subfunction":
            parent = blocks_by_id.get(str(parent_block_id or ""))
            parent_groups = groups_by_name.get(str(parent_block_id or ""), [])
            if parent is None or len(parent_groups) != 1:
                findings.append({"code": "semantic_subfunction_parent_missing", "severity": "error",
                                 "blocking": True, "block_id": block_id,
                                 "parent_block_id": parent_block_id})
                coverage.append({"block_id": block_id, "status": "incomplete", "mode": "subfunction",
                                 "parent_block_id": parent_block_id, "objects": {}})
                continue
            if groups:
                findings.append({"code": "semantic_subfunction_has_peer_group", "severity": "error",
                                 "blocking": True, "block_id": block_id,
                                 "parent_block_id": parent_block_id})
            parent_group = parent_groups[0]
            missing_group_members = sorted(expected_uuids - parent_group["members"])
            if missing_group_members:
                findings.append({"code": "semantic_subfunction_not_merged_into_parent", "severity": "error",
                                 "blocking": True, "block_id": block_id,
                                 "parent_block_id": parent_block_id,
                                 "missing_members": missing_group_members})
            coverage.append({
                "block_id": block_id,
                "status": "covered" if not (groups or missing_group_members) else "incomplete",
                "mode": "subfunction", "parent_block_id": parent_block_id,
                "anchor_object_ref": block.get("anchor_object_ref"),
                "objects": {"parent_group": parent_group["uuid"]},
                "members": sorted(expected_uuids),
                "group_members": sorted(parent_group["members"]),
            })
            continue
        if block_level != "top_level":
            findings.append({"code": "invalid_semantic_block_level", "severity": "error", "blocking": True,
                             "block_id": block_id, "block_level": block_level})
            continue
        if len(groups) != 1:
            findings.append({"code": "semantic_block_presentation_missing", "severity": "error",
                             "blocking": True, "block_id": block_id,
                             "reason": "expected exactly one KiCad group named by block_id",
                             "group_count": len(groups)})
            coverage.append({"block_id": block_id, "status": "missing", "mode": None,
                             "objects": {}})
            continue
        group = groups[0]
        missing_group_members = sorted(expected_uuids - group["members"])
        # Frame/title graphics are materialized after the immutable semantic core and are
        # legitimate group extras. Any other UUID is a stale or wrongly-owned member.
        presentation_uuids = set(texts).union(rectangles)
        unowned_group_members = sorted((group["members"] - expected_uuids) - presentation_uuids)
        if missing_group_members or unowned_group_members:
            findings.append({"code": "semantic_block_group_incomplete", "severity": "error",
                             "blocking": True, "block_id": block_id,
                             "missing_members": missing_group_members,
                             "unowned_members": unowned_group_members,
                             "group_uuid": group["uuid"]})
        title_items = [item for uuid, item in texts.items() if uuid in group["members"]]
        frame_items = [item for uuid, item in rectangles.items() if uuid in group["members"]]
        mode = "frame" if frame_items else "title_only" if title_items else "group_only"
        coverage.append({
            "block_id": block_id,
            "status": "covered" if not (missing_group_members or unowned_group_members) else "incomplete",
            "mode": mode,
            "objects": {
                "group": group["uuid"],
                "titles": [item["uuid"] for item in title_items],
                "frames": [item["uuid"] for item in frame_items],
            },
            "object_refs": {
                "titles": [item["mcp_ref"] for item in title_items],
                "frames": [item["mcp_ref"] for item in frame_items],
            },
            "members": sorted(expected_uuids),
            "group_members": sorted(group["members"]),
            "coverage_mismatch": {"missing": missing_group_members,
                                  "unowned": unowned_group_members},
            "anchor_object_ref": block.get("anchor_object_ref"),
            "anchor_kind": block.get("anchor_kind"),
            "parent_block_id": None,
        })
    blocking = [item for item in findings if item.get("blocking")]
    required_block_ids = {
        str(item.get("block_id") or "") for item in required_blocks
    }
    covered_required_count = sum(
        item["status"] == "covered" and item.get("block_id") in required_block_ids
        for item in coverage
    )
    return {
        "success": True,
        "schema_version": SCHEMA_VERSION,
        "schematic_path": str(schematic_path),
        "schematic_sha256": graph["file_sha256"],
        "semantic_handoff_path": str(semantic_handoff_path),
        "semantic_handoff_sha256": file_sha256(semantic_handoff_path),
        "semantic_manifest_path": str(manifest_path),
        "semantic_manifest_sha256": manifest_sha256,
        "required_block_count": len(required_blocks),
        "covered_block_count": covered_required_count,
        "presentation_ok": not blocking,
        "block_coverage": coverage,
        "findings": findings,
        "counts": {"required_blocks": len(required_blocks),
                   "covered_blocks": covered_required_count,
                   "blocking_count": len(blocking),
                   "candidate_blocks": len(block_candidates)},
    }
