"""footprint_assignment.json: content validation and the per-object CLI producer.

The workflow's producer is the `build_footprint_assignment` MCP tool. `assign-footprint` is its
per-object CLI form for a staging directory outside an active library_contract phase: it builds
the item with the same `footprint_assignment_item` and canonical `object.<Reference>` identity.
The same content rules gate `attach-semantic`, where the artifact's hash is bound, and stage-7
validation.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    component_binding_key, footprint_assignment_evidence, footprint_assignment_item,
    object_ref_id_for_reference, read_json_object as load, same_mpn, write_json_atomic,
)

FOOTPRINT_ASSIGNMENT_VERSION = "footprint_assignment.v1"


def artifact_path(staging: Path, kind: str) -> Path:
    return staging / f"{kind}.json"


def nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_footprint_assignment_coverage(object_refs: list[object], assignments: list[object],
                                           require_complete: bool = True) -> list[str]:
    """Require one authoritative, non-empty footprint assignment for each board symbol.

    `require_complete=False` treats `object_refs` as a partial inventory: an unassigned board
    symbol or an assignment to an unlisted object is not an error, but a listed object is still
    checked.

    `object_refs` is the generation snapshot's canonical object inventory.  Symbols with a
    reference beginning with `#` are KiCad power/annotation symbols and do not become board
    footprints; every other symbol must be represented exactly once in the assignment artifact.
    """
    errors: list[str] = []
    board_symbols: set[str] = set()
    for index, item in enumerate(object_refs):
        if not isinstance(item, dict) or item.get("kind") != "symbol":
            continue
        reference = item.get("reference")
        object_ref_id = item.get("object_ref_id")
        if not nonempty_string(reference) or not nonempty_string(object_ref_id):
            errors.append(f"object_refs.json: items[{index}] symbol requires reference and object_ref_id")
        elif not reference.startswith("#"):
            board_symbols.add(object_ref_id)

    by_object: dict[str, list[tuple[int, dict]]] = {}
    for index, item in enumerate(assignments):
        if not isinstance(item, dict):
            errors.append(f"footprint_assignment.json: items[{index}] must be an object")
            continue
        object_ref_id = item.get("object_ref_id")
        if not nonempty_string(object_ref_id):
            errors.append(f"footprint_assignment.json: items[{index}] requires object_ref_id")
            continue
        by_object.setdefault(object_ref_id, []).append((index, item))

    for object_ref_id in sorted(board_symbols):
        matches = by_object.get(object_ref_id, [])
        if not matches:
            if require_complete:
                errors.append(f"footprint_assignment.json: missing assignment for board symbol {object_ref_id}")
        elif len(matches) != 1:
            errors.append(f"footprint_assignment.json: board symbol {object_ref_id} has {len(matches)} assignments; expected exactly one")
        elif not nonempty_string(matches[0][1].get("selected_footprint")):
            errors.append(f"footprint_assignment.json: board symbol {object_ref_id} has an empty selected_footprint")
        elif isinstance(object_refs, list) and matches:
            object_item = next((item for item in object_refs
                                if isinstance(item, dict)
                                and item.get("object_ref_id") == object_ref_id), {})
            assignment = matches[0][1]
            object_mpn = object_item.get("exact_mpn")
            object_symbol = object_item.get("symbol_lib_id")
            if object_mpn and not same_mpn(assignment.get("exact_mpn"), object_mpn):
                errors.append(
                    f"footprint_assignment.json: {object_ref_id} exact MPN does not match object_refs"
                )
            if object_symbol and assignment.get("symbol_lib_id") != object_symbol:
                errors.append(
                    f"footprint_assignment.json: {object_ref_id} symbol library ID does not match object_refs"
                )
    listed = {item.get("object_ref_id") for item in object_refs if isinstance(item, dict)}
    for object_ref_id in sorted(set(by_object) - board_symbols):
        if require_complete or object_ref_id in listed:
            errors.append(f"footprint_assignment.json: assignment targets non-board or unknown symbol {object_ref_id}")
    return errors


def validate_footprint_assignment_items(items: list[object]) -> list[str]:
    """Per-item resolution evidence: receipt, exact component binding and pin-pad contract."""
    errors: list[str] = []
    required_footprint_fields = {
        "candidates", "selection_reason", "package_evidence", "contract_result",
        "resolution_receipt",
    }
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        missing = sorted(required_footprint_fields - item.keys())
        if missing:
            errors.append(f"footprint_assignment.json: items[{index}] missing {missing}")
            continue
        receipt = item.get("resolution_receipt")
        if not isinstance(receipt, dict) or receipt.get("contract_valid") is not True:
            errors.append(f"footprint_assignment.json: items[{index}] invalid resolution receipt")
        else:
            exact_mpn = str(item.get("exact_mpn") or "").strip()
            symbol_lib_id = str(item.get("symbol_lib_id") or "").strip()
            footprint_lib_id = str(item.get("footprint_lib_id") or "").strip()
            if exact_mpn or receipt.get("exact_mpn"):
                missing_binding = [field for field, value in (
                    ("exact_mpn", exact_mpn), ("symbol_lib_id", symbol_lib_id),
                    ("footprint_lib_id", footprint_lib_id),
                    ("binding_key", item.get("binding_key")),
                ) if not value]
                if missing_binding:
                    errors.append(
                        f"footprint_assignment.json: items[{index}] exact component binding missing {missing_binding}"
                    )
                elif footprint_lib_id != item.get("selected_footprint"):
                    errors.append(
                        f"footprint_assignment.json: items[{index}] footprint_lib_id differs from selected_footprint"
                    )
                else:
                    expected_key = component_binding_key(
                        exact_mpn, symbol_lib_id, footprint_lib_id,
                    )
                    actual_key = item.get("binding_key")
                    if actual_key != expected_key:
                        errors.append(
                            f"footprint_assignment.json: items[{index}] component binding key mismatch"
                        )
                    for field, expected in (
                        ("exact_mpn", exact_mpn), ("symbol_lib_id", symbol_lib_id),
                        ("footprint_lib_id", footprint_lib_id),
                    ):
                        received = receipt.get(field)
                        if received is not None and not (
                                same_mpn(received, expected) if field == "exact_mpn"
                                else str(received).strip() == expected):
                            errors.append(
                                f"footprint_assignment.json: items[{index}] receipt {field} mismatch"
                            )
            if receipt.get("validation_mode") == "trusted_global_binding_fingerprint_v1":
                trusted_fields = {
                    "binding_id", "binding_contract_sha256",
                    "symbol_resource_sha256", "footprint_resource_sha256",
                }
                missing_trusted = sorted(
                    key for key in trusted_fields if not receipt.get(key)
                )
                if missing_trusted:
                    errors.append(
                        f"footprint_assignment.json: items[{index}] trusted receipt "
                        f"missing {missing_trusted}"
                    )
            elif "library_index_hash" not in item:
                errors.append(
                    f"footprint_assignment.json: items[{index}] missing ['library_index_hash']"
                )
            elif receipt.get("library_index_hash") != item.get("library_index_hash"):
                errors.append(f"footprint_assignment.json: items[{index}] receipt library index hash mismatch")
        if not isinstance(item.get("contract_result"), dict) or item["contract_result"].get("valid") is not True:
            errors.append(f"footprint_assignment.json: items[{index}] footprint contract is not valid")
    return errors


def footprint_assignment_errors(items: object, object_refs: list[object],
                                require_complete: bool = True) -> list[str]:
    """All footprint_assignment.json content rules: coverage plus per-item resolution evidence."""
    if not isinstance(items, list):
        return ["footprint_assignment.json: items must be an array"]
    return [
        *validate_footprint_assignment_coverage(object_refs, items, require_complete),
        *validate_footprint_assignment_items(items),
    ]


def validate_footprint_assignment_artifact(staging: Path, object_refs: list[object] | None = None,
                                           require_complete: bool = True) -> list[str]:
    """Validate staging footprint_assignment.json against an object inventory.

    `object_refs` defaults to staging object_refs.json; attach-semantic passes the inventory
    finalize will persist. An absent artifact is left to the required-artifact check.
    """
    path = artifact_path(staging, "footprint_assignment")
    if not path.exists():
        return []
    try:
        items = load(path).get("items", [])
        if object_refs is None:
            object_refs = load_object_refs(staging)
    except (OSError, ValueError) as exc:
        return [f"footprint_assignment.json: {exc}"]
    return footprint_assignment_errors(items, object_refs, require_complete)


def load_object_refs(staging: Path) -> list[object]:
    path = artifact_path(staging, "object_refs")
    items = load(path).get("items", []) if path.exists() else []
    return items if isinstance(items, list) else []


def _refuse(errors: list[str], **extra: object) -> int:
    print(json.dumps({"ok": False, "command": "assign-footprint", "errors": errors, **extra},
                     ensure_ascii=False, indent=2))
    return 2


def assign_footprint(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    manifest = load(staging / "handoff_manifest.json")
    if manifest.get("generation_id") != staging.name:
        return _refuse(["staging is not a generation bundle: generation_id differs from its name"])
    if isinstance(manifest.get("semantic_analysis"), dict):
        return _refuse(["footprint_assignment.json is already bound by an attached semantic "
                        "handoff; changing it requires a new generation"])
    if not nonempty_string(args.selection_reason):
        return _refuse(["--selection-reason must be a non-empty string"])
    object_refs = load_object_refs(staging)
    listed = next((item for item in object_refs if isinstance(item, dict) and args.object_ref
                   and item.get("object_ref_id") == args.object_ref), None)
    listed_reference = (listed or {}).get("reference")
    if args.reference and listed_reference and args.reference != listed_reference:
        return _refuse([f"--reference {args.reference} differs from object_refs.json "
                        f"reference {listed_reference} for {args.object_ref}"])
    reference = listed_reference or args.reference
    if not nonempty_string(reference):
        return _refuse(["--reference is required when object_refs.json does not list --object-ref"])
    try:
        object_ref_id = object_ref_id_for_reference(reference)
    except ValueError as exc:
        return _refuse([str(exc)])
    if args.object_ref and args.object_ref != object_ref_id:
        return _refuse([f"--object-ref {args.object_ref} is not the canonical {object_ref_id}; "
                        "generation object refs are object.<Reference>"])
    root = (staging / manifest.get("project", {}).get("project_root", "")).resolve()
    try:
        evidence = footprint_assignment_evidence(args.resolution_id, root)
    except ValueError as exc:
        diagnostic = getattr(exc, "diagnostic", None) or {}
        return _refuse([str(exc)], receipt_status=diagnostic.get("status"),
                       recovery_action=diagnostic.get("recovery_action"))
    bound = bool(str(evidence.get("exact_mpn") or "").strip() and evidence.get("binding_key"))
    try:
        item = footprint_assignment_item(
            reference, evidence, variant_status="exact" if bound else "generic",
            selection_reason=args.selection_reason, core_device=bool(args.core_device),
        )
    except ValueError as exc:
        return _refuse([str(exc)])
    path = artifact_path(staging, "footprint_assignment")
    document = load(path) if path.exists() else {
        "schema_version": FOOTPRINT_ASSIGNMENT_VERSION, "generation_id": staging.name, "items": [],
    }
    existing = document.get("items")
    if not isinstance(existing, list):
        return _refuse(["footprint_assignment.json: items must be an array"])
    items = [entry for entry in existing
             if not (isinstance(entry, dict) and entry.get("object_ref_id") == object_ref_id)]
    replaced = len(items) != len(existing)
    items.append(item)
    errors = footprint_assignment_errors(items, object_refs, require_complete=False)
    if errors:
        return _refuse(errors)
    document["items"] = items
    write_json_atomic(path, document)
    print(json.dumps({
        "ok": True, "command": "assign-footprint", "object_ref_id": object_ref_id,
        "reference": reference, "selected_footprint": item["selected_footprint"],
        "exact_mpn": item.get("exact_mpn"), "binding_status": item["binding_status"],
        "replaced": replaced, "item_count": len(items),
    }, ensure_ascii=False, indent=2))
    return 0


def add_assign_footprint_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "assign-footprint",
        help="write one footprint_assignment item from a fresh resolution receipt",
        description=(
            "Per-object CLI form of the build_footprint_assignment MCP tool, which is the "
            "library_contract producer inside a generation workflow. Revalidate a footprint "
            "resolution_id (from resolve_footprints_batch or create_footprint_resolution_receipt), "
            "build the object's footprint_assignment.json item from it, validate the result and "
            "write it. An existing item for the same object is replaced. Exit 2 prints JSON "
            "errors and leaves the artifact unchanged."
        ),
    )
    p.add_argument("--staging", required=True, help="generation staging directory")
    p.add_argument("--object-ref",
                   help="optional check: must equal the canonical object.<Reference>, e.g. object.U1")
    p.add_argument("--resolution-id", required=True,
                   help="resolution_id returned by the footprint resolver for this object")
    p.add_argument("--selection-reason", required=True,
                   help="why this footprint was selected for this object")
    p.add_argument("--reference",
                   help="schematic reference; required when object_refs.json does not list the object")
    p.add_argument("--core-device", action="store_true",
                   help="mark the object as a core device for placement-evidence collection")
    p.set_defaults(func=assign_footprint)
