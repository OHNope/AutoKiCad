#!/usr/bin/env python3
"""Check frozen board-level functional requirements against a candidate root schematic."""

import argparse
import json
import sys
from pathlib import Path

import _kicad_auto_env  # noqa: F401
from kicad_auto_mcp.api import (
    KiCadCliError, KicadAutoError, diff_schematic_projections, file_sha256, functional_erc_context,
    kicad_version,
    read_semantic_document, run_erc, schematic_projection, schematic_snapshot_sha256,
    validate_source_evidence_closure_file,
    verify_functional_constraints,
)


def evaluate(schematic: Path, staging: Path) -> tuple[dict, dict]:
    paths = {kind: staging / f"{kind}.json" for kind in ("constraint_set", "source_refs")}
    brief_path = staging / "functional_brief.json"
    brief_hash = file_sha256(brief_path)
    brief = read_semantic_document("constraint_set", brief_path)
    hashes = {kind: file_sha256(path) for kind, path in paths.items()}
    docs = {kind: read_semantic_document(kind, path) for kind, path in paths.items()}
    if any(doc["analysis_id"] != brief["analysis_id"] for doc in docs.values()):
        raise ValueError("constraints and source registry belong to different analyses")
    snapshot = schematic_snapshot_sha256(schematic)
    closure = validate_source_evidence_closure_file(schematic_path=schematic,
                                                     source_refs_path=paths["source_refs"])
    if not closure["success"]:
        raise ValueError(f"invalid source evidence: {closure['findings']}")
    projection = schematic_projection(schematic)
    result = verify_functional_constraints(projection, docs["constraint_set"], set(closure["source_hashes"]), brief)
    if (schematic_snapshot_sha256(schematic) != snapshot or file_sha256(brief_path) != brief_hash
            or any(file_sha256(path) != hashes[kind] for kind, path in paths.items())):
        raise ValueError("inputs changed during functional verification")
    return {"schema_version": "sch_functional_verification.v1", "evaluator_version": 2,
            "input_hashes": {**hashes, "functional_brief": brief_hash, "schematic": snapshot,
                             "sources": closure["source_hashes"]},
            "analysis_id": docs["constraint_set"]["analysis_id"], **result}, projection


def paired(reference: Path, candidate: Path, staging: Path) -> dict:
    records = []
    projections = []
    for schematic in (reference, candidate):
        check, projection = evaluate(schematic, staging)
        projections.append(projection)
        before = functional_erc_context(schematic, projection)
        erc = run_erc(schematic)["report"]
        if (check["input_hashes"]["schematic"] != schematic_snapshot_sha256(schematic)
                or before != functional_erc_context(schematic, projection)):
            raise ValueError("candidate or ERC context changed during comparison")
        records.append({"path": str(schematic), "functional": check, "erc": erc, "erc_inputs": before})
    contexts = [entry["erc_inputs"] for entry in records]
    libraries = [ctx["resources"] for ctx in contexts]
    if contexts[0]["settings"] != contexts[1]["settings"]:
        comparison = "different_project_settings"
    elif any(None in libs.values() for libs in libraries):
        comparison = "unresolved_library"
    elif libraries[0] != libraries[1]:
        comparison = "different_library_inputs"
    else:
        comparison = "matched"
    left, right = [entry["functional"] for entry in records]
    if any(left["input_hashes"][key] != value for key, value in right["input_hashes"].items()
           if key != "schematic"):
        raise ValueError("functional inputs changed between candidates")
    changes = [{"id": was["constraint_id"], "before": was["status"], "after": now["status"]}
               for was, now in zip(left["results"], right["results"], strict=True)
               if was["status"] != now["status"]]
    return {"schema_version": "sch_functional_comparison.v1", "kicad_version": kicad_version(),
            "reference": records[0], "candidate": records[1], "changed_checks": changes,
            "erc_comparable": comparison == "matched", "erc_comparison_basis": comparison,
            "schematic_diff": diff_schematic_projections(*projections, consumer="semantic_handoff"),
            "status": records[1]["functional"]["status"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, epilog="Exit 0 pass, 1 unknown, 2 fail or invalid input.")
    parser.add_argument("--schematic", type=Path, required=True)
    parser.add_argument("--staging", type=Path, required=True,
                        help="directory containing functional_brief.json, constraint_set.json and source_refs.json")
    parser.add_argument("--compare-to", type=Path,
                        help="also evaluate this reference with the same frozen inputs; include both ERC reports")
    args = parser.parse_args()
    try:
        schematic, staging = args.schematic.resolve(), args.staging.resolve()
        if args.compare_to:
            report = paired(args.compare_to.resolve(), schematic, staging)
        else:
            report, _ = evaluate(schematic, staging)
    except (OSError, ValueError, KiCadCliError, KicadAutoError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}))
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return {"pass": 0, "unknown": 1, "fail": 2}[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
