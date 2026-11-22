"""The producer of ``footprint_assignment.v1``: per-reference resolver rows to one artifact.

Every row names one placed (non-power) symbol by its annotated reference and either a resolver
``resolution_id`` or ``locked_exact_footprint=true``.  A resolution receipt is revalidated against
the row's symbol, footprint, datasheet evidence and exact MPN; a locked footprint gets a fresh
receipt through the same contract validation.  The full receipt is written inline, so the
artifact carries ``contract_valid`` and the index or trusted-binding proof the public schema
requires, and expired receipts are never copied by reference.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from .generation_artifact_schemas import footprint_assignment_content_errors, summarize_errors
from ..core.hash_utils import GENERIC_PART_EVIDENCE_HASH, same_mpn
from .library import (FootprintResolutionReceiptError, create_footprint_resolution_receipt,
                      footprint_assignment_evidence)
from .object_binding import object_ref_id_for_reference

FOOTPRINT_ASSIGNMENT_VERSION = "footprint_assignment.v1"
NO_MPN_VARIANTS = {"generic", "unknown", "ambiguous", "conflict", "mismatch"}


class FootprintAssignmentBuildError(KicadAutoError, ValueError):
    """One or more rows could not be turned into assignment items; nothing was written."""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        super().__init__("footprint_assignment_rows_rejected",
                         "footprint assignment rows rejected: " + summarize_errors(
                             [f"{item.get('reference')}: {item['message']}" for item in errors]),
                         row_errors=errors)


def project_path_for_schematic(schematic: Path) -> Path:
    """The ``.kicad_pro`` whose directory namespaces resolution receipts for ``schematic``."""
    sibling = schematic.with_suffix(".kicad_pro")
    if sibling.is_file():
        return sibling
    for directory in (schematic.parent, *schematic.parent.parents):
        projects = sorted(directory.glob("*.kicad_pro"))
        if projects:
            return projects[0]
    return schematic


def footprint_assignment_item(reference: str, evidence: dict[str, Any], *, variant_status: str,
                              selection_reason: str, core_device: bool = False) -> dict[str, Any]:
    """Map revalidated resolver evidence onto one footprint_assignment.v1 item.

    A receipt bound to an exact MPN yields a unique exact component binding.  A receipt without
    one is a generic row: ``binding_status`` ``unbound`` and no ``exact_mpn``/``binding_key``.
    """
    footprint_lib_id = str(evidence["footprint_lib_id"])
    symbol_lib_id = str(evidence["symbol_lib_id"])
    exact_mpn = str(evidence.get("exact_mpn") or "").strip()
    bound = bool(exact_mpn and evidence.get("binding_key"))
    receipt = dict(evidence["resolution_receipt"])
    item: dict[str, Any] = {
        "object_ref_id": object_ref_id_for_reference(reference),
        "reference": reference,
        "symbol_lib_id": symbol_lib_id,
        "footprint_lib_id": footprint_lib_id,
        "selected_footprint": footprint_lib_id,
    }
    if bound:
        item.update({
            "exact_mpn": exact_mpn,
            "binding_key": evidence["binding_key"],
            "component_binding": evidence.get("component_binding") or {
                "exact_mpn": exact_mpn, "symbol_lib_id": symbol_lib_id,
                "footprint_lib_id": footprint_lib_id, "binding_key": evidence["binding_key"],
            },
            "footprint_variant_match": variant_status == "exact",
        })
    item["variant_status"] = variant_status
    item["binding_status"] = "unique" if bound else "unbound"
    if core_device:
        item["core_device"] = True
    if evidence.get("library_index_hash"):
        item["library_index_hash"] = evidence["library_index_hash"]
    item.update({
        "candidates": evidence["candidates"],
        "selection_reason": selection_reason,
        "package_evidence": {**evidence["package_evidence"],
                             "datasheet_evidence_hash": receipt.get("datasheet_evidence_hash")},
        "contract_result": evidence["contract_result"],
        "resolution_receipt": receipt,
    })
    return item


def _row_errors(row: dict[str, Any], seen: set[str]) -> list[str]:
    errors: list[str] = []
    reference = str(row.get("reference") or "").strip()
    try:
        object_ref_id_for_reference(reference)
    except ValueError as exc:
        errors.append(str(exc))
    if any(character.isspace() for character in reference):
        errors.append("reference must not contain whitespace")
    if reference in seen:
        errors.append("reference appears in more than one row")
    for field in ("symbol_lib_id", "footprint_lib_id"):
        if not str(row.get(field) or "").strip():
            errors.append(f"{field} is required")
    locked = bool(row.get("locked_exact_footprint"))
    if bool(str(row.get("resolution_id") or "").strip()) == locked:
        errors.append("give exactly one of resolution_id or locked_exact_footprint=true")
    if row.get("allowed_unconnected_pad_numbers") and not locked:
        errors.append("allowed_unconnected_pad_numbers applies only to locked_exact_footprint rows; "
                      "a resolution_id already binds them")
    exact_mpn = str(row.get("exact_mpn") or "").strip()
    evidence = str(row.get("datasheet_evidence_hash") or "").strip()
    if exact_mpn and not evidence:
        errors.append("datasheet_evidence_hash is required for an exact_mpn row")
    if exact_mpn and evidence == GENERIC_PART_EVIDENCE_HASH:
        errors.append("the generic-part evidence marker is for rows without exact_mpn; pass the "
                      "exact part's datasheet evidence hash")
    variant = row.get("variant_status")
    if exact_mpn and variant == "generic":
        errors.append("variant_status generic is for rows without exact_mpn")
    if not exact_mpn:
        if variant not in NO_MPN_VARIANTS:
            errors.append("a row without exact_mpn cannot have variant_status exact; use generic")
        if row.get("core_device"):
            errors.append("core_device requires exact_mpn: placement evidence binds core devices "
                          "by exact MPN")
    return errors


def build_footprint_assignment_items(project_path: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve placed parts into assignment items with fresh pin-pad and library evidence."""
    if not rows:
        raise FootprintAssignmentBuildError([{"reference": None, "message": "rows is empty"}])
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    locked_receipts: dict[tuple[Any, ...], str] = {}
    evidence_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        reference = str(row.get("reference") or "").strip()
        problems = _row_errors(row, seen)
        seen.add(reference)
        if problems:
            errors.extend({"row": index, "reference": reference, "message": problem}
                          for problem in problems)
            continue
        exact_mpn = str(row.get("exact_mpn") or "").strip() or None
        symbol_lib_id = str(row["symbol_lib_id"]).strip()
        footprint_lib_id = str(row["footprint_lib_id"]).strip()
        datasheet = (str(row.get("datasheet_evidence_hash") or "").strip()
                     or GENERIC_PART_EVIDENCE_HASH)
        try:
            resolution_id = str(row.get("resolution_id") or "").strip()
            if not resolution_id:
                allowed = sorted(str(value) for value in row.get("allowed_unconnected_pad_numbers") or [])
                key = (symbol_lib_id, footprint_lib_id, exact_mpn, datasheet, tuple(allowed))
                if key not in locked_receipts:
                    locked_receipts[key] = create_footprint_resolution_receipt(
                        symbol_lib_id, footprint_lib_id, datasheet, project_path, allowed or None,
                        exact_mpn,
                    )["resolution_id"]
                resolution_id = locked_receipts[key]
            evidence_key = (resolution_id, symbol_lib_id, footprint_lib_id, datasheet, exact_mpn)
            if evidence_key not in evidence_cache:
                evidence_cache[evidence_key] = footprint_assignment_evidence(
                    resolution_id, project_path,
                    expected_symbol_lib_id=symbol_lib_id,
                    expected_footprint_lib_id=footprint_lib_id,
                    expected_datasheet_evidence_hash=datasheet,
                    expected_exact_mpn=exact_mpn,
                )
            evidence = evidence_cache[evidence_key]
        except FootprintResolutionReceiptError as exc:
            errors.append({"row": index, "reference": reference, "message": str(exc),
                           "receipt_status": exc.diagnostic.get("status"),
                           "recovery_action": exc.diagnostic.get("recovery_action")})
            continue
        except ValueError as exc:
            errors.append({"row": index, "reference": reference, "message": str(exc)})
            continue
        if not exact_mpn and str(evidence.get("exact_mpn") or "").strip():
            errors.append({"row": index, "reference": reference,
                           "message": f"resolution is bound to exact MPN {evidence['exact_mpn']}; "
                                      "pass that exact_mpn"})
            continue
        reason = str(row.get("selection_reason") or "").strip() or (
            "locked exact footprint validated against the symbol pin-pad contract"
            if row.get("locked_exact_footprint")
            else "resolver-selected candidate revalidated from its resolution receipt")
        items.append(footprint_assignment_item(
            reference, evidence, variant_status=str(row["variant_status"]),
            selection_reason=reason, core_device=bool(row.get("core_device")),
        ))
    if errors:
        raise FootprintAssignmentBuildError(errors)
    return sorted(items, key=lambda item: item["object_ref_id"])


def build_footprint_assignment_document(
    project_path: Path, generation_id: str, rows: list[dict[str, Any]],
    producer: dict[str, Any],
) -> dict[str, Any]:
    """Revalidate every row and return a schema-valid footprint_assignment.v1 document.

    All rows are checked before anything is returned; any failure raises
    ``FootprintAssignmentBuildError`` with one structured error per rejected row.
    """
    items = build_footprint_assignment_items(project_path, rows)
    document = {
        "schema_version": FOOTPRINT_ASSIGNMENT_VERSION,
        "generation_id": generation_id,
        "producer": {
            **producer,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "row_count": len(items),
            "receipt_count": len({item["resolution_receipt"].get("resolution_id")
                                  for item in items}),
        },
        "items": items,
    }
    content_errors = footprint_assignment_content_errors(document, generation_id)
    if content_errors:
        # A builder defect, not a caller error: never hand out an artifact the gate rejects.
        raise FootprintAssignmentBuildError([{"reference": None, "message": message}
                                             for message in content_errors])
    return document


def schematic_assignment_errors(document: dict[str, Any],
                                components: list[dict[str, Any]]) -> list[str]:
    """Differences between an assignment and the placed symbols it must describe.

    ``components`` are ``component_roles.schematic_components`` rows.  Every non-power symbol
    needs exactly one item with its symbol and footprint library IDs, and the item's exact MPN
    must equal an MPN the symbol carries.  This is what keeps a refresh from changing topology.
    """
    placed = {row["reference"]: row for row in components
              if not str(row.get("reference") or "").startswith("#")}
    items = {str(item.get("reference")): item for item in document.get("items") or []
             if isinstance(item, dict)}
    errors = [f"{reference}: placed symbol has no assignment row"
              for reference in sorted(set(placed) - set(items))]
    errors += [f"{reference}: no such placed symbol in the schematic"
               for reference in sorted(set(items) - set(placed))]
    for reference in sorted(set(placed) & set(items)):
        row, item = placed[reference], items[reference]
        for field in ("symbol_lib_id", "footprint_lib_id"):
            if row.get(field) != item.get(field):
                errors.append(f"{reference}: {field} {item.get(field)!r} differs from the "
                              f"schematic's {row.get(field)!r}")
        if row.get("exact_mpn") and not same_mpn(row["exact_mpn"], item.get("exact_mpn")):
            errors.append(f"{reference}: exact_mpn {item.get('exact_mpn')!r} differs from the "
                          f"schematic's {row['exact_mpn']!r}")
    return errors
