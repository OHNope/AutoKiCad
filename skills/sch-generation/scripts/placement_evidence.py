#!/usr/bin/env python3
"""Collect exact-MPN PCB placement evidence for sch-semantic-analysis.

This artifact is analysis input only.  It deliberately does not compile or publish
PCB guidance, and it never reads schematic display coordinates.
"""

from __future__ import annotations

import argparse
import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

DATASHEET_SCRIPTS = Path(__file__).resolve().parents[2] / "datasheets" / "scripts"
sys.path.insert(0, str(DATASHEET_SCRIPTS))

from datasheet_features import (extraction_coverage,  # noqa: E402
                                get_pcb_placement_requirements,
                                pcb_placement_availability)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    read_json_object as load, file_sha256 as sha256, write_json_atomic,
)


def _items(document: dict[str, Any]) -> list[dict[str, Any]]:
    items = document.get("items", [])
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _provenances(value: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(value, dict):
        provenance = value.get("provenance")
        if isinstance(provenance, dict):
            found.append(provenance)
        for child in value.values():
            found.extend(_provenances(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_provenances(child))
    unique: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in found:
        key = (item.get("source_hash"), item.get("revision"), item.get("pdf_page"), item.get("section"))
        unique[key] = item
    return list(unique.values())


def _has_must(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("guidance_strength") == "must":
            return True
        return any(_has_must(child) for child in value.values())
    if isinstance(value, list):
        return any(_has_must(child) for child in value)
    return False


def _has_unpublishable_must(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("guidance_strength") == "must" and value.get("authoritative") is not True:
            return True
        return any(_has_unpublishable_must(child) for child in value.values())
    if isinstance(value, list):
        return any(_has_unpublishable_must(child) for child in value)
    return False


def _core_parts(project_spec: dict[str, Any]) -> list[dict[str, Any]]:
    core_parts = project_spec.get("core_parts")
    return [item for item in core_parts if isinstance(item, dict)] if isinstance(core_parts, list) else []


def _core_assignments(footprints: dict[str, Any],
                      project_spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Identify the core-device subset of footprint_assignment.json.

    Returns the matching assignments plus the scope diagnostics needed to correct the inputs.
    """
    assignments = _items(footprints)
    core_parts = _core_parts(project_spec)
    core_mpns = {str(item["mpn"]).casefold() for item in core_parts if item.get("mpn")}
    core_refs = {item["component_ref"] for item in core_parts if item.get("component_ref")}
    diagnostics = {
        "assignment_count": len(assignments),
        "project_spec_core_parts": len(core_parts),
        "observed_assignment_keys": sorted({key for item in assignments for key in item}),
    }
    explicitly_marked = [item for item in assignments if item.get("core_device") is True]
    if explicitly_marked:
        return explicitly_marked, {**diagnostics, "scope_source": "assignment_marker"}
    matched = [item for item in assignments if (
        (item.get("exact_mpn") and str(item["exact_mpn"]).casefold() in core_mpns)
        or (item.get("reference") and item["reference"] in core_refs)
    )]
    return matched, {**diagnostics,
                     "scope_source": "project_spec_core_parts" if matched else "none"}


def _mechanical_intent(project_spec: dict[str, Any], external: dict[str, Any] | None) -> list[Any]:
    intent: list[Any] = []
    value = project_spec.get("mechanical_intent")
    if isinstance(value, list):
        intent.extend(deepcopy(value))
    if external and isinstance(external.get("items"), list):
        intent.extend(deepcopy(external["items"]))
    return intent


def _provenance_binding_failure(provenance: dict[str, Any],
                                source: dict[str, Any] | None) -> str | None:
    """Name why a placement provenance does not bind to a persisted source ref, or None.

    All four failures used to read as one sentence, which left the operator to diff the
    extraction's provenance against source_refs.json by hand to find out which document was
    unpersisted.
    """
    if source is None:
        return "cited source hash is absent from source_refs.json"
    if not source.get("source_id"):
        return "persisted source ref has no source_id"
    if not source.get("local_path"):
        return "persisted source ref has no local_path"
    # The revision string must equal the persisted source's exactly; the hash already matched,
    # so this only catches an extraction and a source ref that disagree about the document.
    persisted = source.get("revision") or ""
    if provenance.get("revision_unavailable") is True:
        if persisted:
            return (f"revision mismatch: extraction declares revision_unavailable but persisted "
                    f"source {source['source_id']} has revision {persisted!r}; cite that revision")
        return None
    revision = provenance.get("revision")
    if revision and persisted != revision:
        hint = ("; the persisted source has no revision, so cite revision_unavailable: true "
                "with an empty revision instead" if not persisted else "")
        return (f"revision mismatch: extraction cites {revision!r}, persisted source "
                f"{source['source_id']} has {persisted!r}{hint}")
    return None


def collect(staging: Path, project_root: Path, mechanical: dict[str, Any] | None = None) -> dict[str, Any]:
    footprints = load(staging / "footprint_assignment.json")
    sources = load(staging / "source_refs.json")
    project_spec = load(staging / "project_spec.json")
    source_by_hash = {item["sha256"]: item for item in _items(sources) if item.get("sha256")}
    intent = _mechanical_intent(project_spec, mechanical)
    evidence_items: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []

    core_assignments, scope_diagnostics = _core_assignments(footprints, project_spec)
    if not core_assignments and _items(footprints):
        gaps.append({
            "gap_id": "placement.core_scope", "reference": "project",
            "scope": "pcb_placement.device", "severity": "degraded",
            "reason": (
                "no footprint_assignment item is identifiable as a core device: set "
                "core_device=true on each core item, or make its exact_mpn/reference match a "
                "project_spec.core_parts mpn/component_ref"
            ),
            "scope_diagnostics": scope_diagnostics,
        })
    for assignment in core_assignments:
        reference = assignment.get("reference") or assignment.get("object_ref_id") or "unknown"
        exact_mpn = assignment.get("exact_mpn")
        selected_footprint = assignment.get("selected_footprint")
        if not isinstance(exact_mpn, str) or not exact_mpn.strip():
            gaps.append({
                "gap_id": f"placement.{reference}.exact_mpn", "reference": reference,
                "scope": "pcb_placement.device", "severity": "needs_confirmation",
                "reason": "core device has only a generic Value and no exact MPN/variant",
                "confirmation_type": "low_confidence_recognition",
            })
            continue
        exact_mpn = exact_mpn.strip()
        placement = get_pcb_placement_requirements(exact_mpn, project_dir=project_root)
        if placement is None:
            # "Unavailable" covers a missing extraction, a stale one, and one whose placement is
            # scoped to a family; each is repaired differently, so publish which one it was.
            availability = pcb_placement_availability(exact_mpn, project_dir=project_root)
            if (availability["reason"] == "placement_section_absent" and
                    not extraction_coverage(exact_mpn, project_dir=project_root)["is_skeleton"]):
                # A current, substantive extraction without a placement section means the datasheet
                # gives no placement guidance (CAN transceiver, load switch, ESD): nothing to repair.
                gaps.append({
                    "gap_id": f"placement.{reference}.no_placement_guidance", "reference": reference,
                    "exact_mpn": exact_mpn, "scope": "pcb_placement.device", "severity": "info",
                    "reason_code": "no_placement_guidance_in_source",
                    "reason": "the exact-MPN extraction is current and its datasheet gives no PCB "
                              "placement guidance",
                    "diagnosis": availability,
                })
                continue
            gaps.append({
                "gap_id": f"placement.{reference}.unavailable", "reference": reference,
                "exact_mpn": exact_mpn, "scope": "pcb_placement.device", "severity": "degraded",
                "reason_code": availability["reason"],
                "reason": (f"no current exact-MPN PCB placement extraction is available: "
                           f"{availability['reason']}"),
                "diagnosis": availability,
            })
            continue
        coverage = extraction_coverage(exact_mpn, project_dir=project_root)

        must = _has_must(placement)
        bound_sources: list[dict[str, Any]] = []
        missing_provenance: list[dict[str, Any]] = []
        for provenance in _provenances(placement):
            source_hash = provenance.get("source_hash")
            source = source_by_hash.get(source_hash)
            cause = _provenance_binding_failure(provenance, source)
            if cause is not None:
                # Naming the document and the cause is what turns this into an action: the usual
                # case is a datasheet the extraction cites that the project never persisted.
                missing_provenance.append({
                    "source_hash": source_hash, "source_pdf": provenance.get("source_pdf"),
                    "section": provenance.get("section"), "revision": provenance.get("revision"),
                    "cause": cause,
                })
                continue
            bound_sources.append({
                "source_ref": source.get("source_id"), "source_sha256": source_hash,
                "source_revision": provenance.get("revision") or source.get("revision"),
                "source_page": provenance.get("pdf_page"), "section": provenance.get("section"),
                "persisted_path": source.get("local_path"),
            })

        variant_status = assignment.get("variant_status") or ("exact" if exact_mpn else "unknown")
        footprint_match = assignment.get("footprint_variant_match")
        binding_status = assignment.get("binding_status") or ("unique" if assignment.get("object_ref_id") else "unbound")
        # Each gap is a published reason plus the evidence needed to act on it; the reason alone
        # stays the item-level summary, so the bundle schema is unchanged.
        item_gaps: list[tuple[str, dict[str, Any] | None]] = []
        if not selected_footprint:
            item_gaps.append(("selected footprint is missing", None))
        if variant_status in {"ambiguous", "conflict", "mismatch", "unknown"}:
            item_gaps.append(("exact variant is not established", None))
        if footprint_match is False or footprint_match == "mismatch":
            item_gaps.append(("selected footprint does not match the exact variant", None))
        if binding_status != "unique":
            item_gaps.append(("placement evidence cannot bind to a unique schematic object", None))
        if missing_provenance:
            causes = "; ".join(dict.fromkeys(item["cause"] for item in missing_provenance))
            item_gaps.append((
                f"placement provenance does not resolve to persisted source refs: {causes}",
                {"unbound_provenance": missing_provenance,
                 "persisted_source_hashes": sorted(source_by_hash)},
            ))
        if must and _has_unpublishable_must(placement):
            item_gaps.append(
                ("datasheet PCB must requirement lacks authoritative provenance: it needs "
                 "source_pdf, source_hash, pdf_page, section, and a revision or "
                 "revision_unavailable: true", None))
        if must and not bound_sources:
            item_gaps.append(
                ("datasheet PCB must requirement has no bound persisted datasheet evidence", None))

        evidence_items.append({
            "evidence_id": f"placement.{reference}.{exact_mpn}",
            "object_ref_id": assignment.get("object_ref_id"), "reference": reference,
            "exact_mpn": exact_mpn, "variant_status": variant_status,
            "selected_footprint": selected_footprint,
            "footprint_convention": {
                "orientation": deepcopy(assignment.get("footprint_orientation") or {"zero_rotation": "library_defined"}),
                "local_coordinate_system": deepcopy(placement.get("coordinate_system")),
            },
            "datasheet_placement_semantics": deepcopy(placement),
            "known_user_mechanical_intent": deepcopy(intent),
            "source_evidence": bound_sources,
            "must_requirement_present": must,
            "binding_status": binding_status,
            # An extraction can carry complete placement semantics while the rest of it is a
            # skeleton, so publish coverage rather than let a reader infer it from empty fields.
            "extraction_coverage": coverage,
            "status": "blocked" if must and item_gaps else ("partial" if item_gaps else "complete"),
            "gaps": [reason for reason, _ in item_gaps],
        })
        for index, (reason, diagnosis) in enumerate(item_gaps):
            severity = "blocking" if must else "needs_confirmation"
            gap = {
                "gap_id": f"placement.{reference}.binding.{index}", "reference": reference,
                "exact_mpn": exact_mpn, "scope": "pcb_placement.device",
                "severity": severity, "reason": reason,
                "confirmation_type": "unsatisfied_requirement" if severity == "blocking" else "low_confidence_recognition",
            }
            gaps.append(gap if diagnosis is None else {**gap, "diagnosis": diagnosis})

    # ``info`` gaps record a checked absence (no placement guidance in the source) and degrade nothing.
    if any(gap["severity"] == "blocking" for gap in gaps):
        status = "blocked"
    elif any(gap["severity"] != "info" for gap in gaps):
        status = "degraded"
    else:
        status = "complete"
    return {
        "schema_version": "placement_analysis_evidence.v1",
        "generation_id": staging.name,
        "consumer": "sch-semantic-analysis",
        "authority": "analysis_evidence_only",
        "items": evidence_items,
        "coverage": {
            "status": status,
            "covered_refs": [item["reference"] for item in evidence_items if item["status"] == "complete"],
            "degraded_refs": sorted({gap["reference"] for gap in gaps
                                     if gap["severity"] not in {"blocking", "info"}}),
            "blocked_refs": sorted({gap["reference"] for gap in gaps if gap["severity"] == "blocking"}),
            "gaps": gaps,
        },
        "input_hashes": {
            "footprint_assignment": sha256(staging / "footprint_assignment.json"),
            "source_refs": sha256(staging / "source_refs.json"),
            "project_spec": sha256(staging / "project_spec.json"),
        },
    }


STAGING_INPUTS = """\
--staging DIR must already contain these three files; each is a JSON object whose "items" is the
list this script reads.

  footprint_assignment.json   one item per assigned component.  Keys read:
      reference, exact_mpn, selected_footprint, variant_status, footprint_variant_match,
      binding_status, object_ref_id, footprint_orientation
    Only core devices are collected.  An item is core when it sets core_device=true, or when its
    exact_mpn/reference matches a project_spec.core_parts mpn/component_ref.

  source_refs.json            the datasheets the project has actually persisted, used to bind the
    provenance each extraction cites.  Per item: source_id, local_path, revision, sha256
    (sha256:<64 hex>).

  project_spec.json           core_parts[] carrying mpn and component_ref, plus an optional
    mechanical_intent list.

--mechanical-intent FILE is an optional JSON object whose "items" list is merged on top of the
project spec's intent.

--project-root defaults to three levels above --staging, and is where exact-MPN datasheet
extractions are looked up.

collect writes <staging>/placement_analysis_evidence.json and prints its path and coverage.
It exits 0 when coverage is complete or degraded, and 2 when coverage is blocked or an input is
missing or malformed.\
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=STAGING_INPUTS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", choices=("collect",),
                        help="collect exact-MPN placement evidence from --staging")
    parser.add_argument("--staging", required=True, metavar="DIR",
                        help="generation staging directory holding the three input files")
    parser.add_argument("--project-root", metavar="DIR",
                        help="project root used to resolve datasheet extractions")
    parser.add_argument("--mechanical-intent", metavar="FILE",
                        help="extra mechanical intent merged over the project spec's own")
    args = parser.parse_args()
    try:
        staging = Path(args.staging).expanduser().resolve()
        root = Path(args.project_root).expanduser().resolve() if args.project_root else (staging / "../../..").resolve()
        mechanical = load(Path(args.mechanical_intent).expanduser().resolve()) if args.mechanical_intent else None
        output = collect(staging, root, mechanical)
        target = staging / "placement_analysis_evidence.json"
        write_json_atomic(target, output)
        print(json.dumps({"path": str(target), "coverage": output["coverage"]}, ensure_ascii=False, indent=2))
        return 0 if output["coverage"]["status"] != "blocked" else 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
