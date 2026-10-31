#!/usr/bin/env python3
"""Publish and close the schematic semantic input for a routing-test template.

Usage:
  build_semantic.py <template_dir> [facts.json] --semantic-staging <staging_dir>
  build_semantic.py <template_dir> [facts.json] --semantic-handoff <handoff.json>

The schematic semantic artifacts are authored by ``sch-semantic-analysis``. This script is
deliberately only a verifier/consumer: it never reconstructs a semantic manifest from PCB
geometry or from capacitor reference/value/name heuristics. When a staging directory is given,
the canonical semantic CLI publishes it atomically before this script writes the routing-test
closure receipt.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    file_sha256 as sha256, read_json_object as load_json, write_json_atomic as write_json,
    is_within as inside,
)


REQUIRED_SEMANTIC_KINDS = {
    "semantic_manifest",
    "object_refs",
    "source_refs",
    "constraint_set",
    "footprint_assignment",
    "confidence_annotations",
    "pcb_guidance",
    "coverage",
    "analysis_errors",
}


def run_semantic_cli(command: str, staging: Path, state: str | None = None) -> None:
    cli = Path(__file__).resolve().parents[2] / "sch-semantic-analysis" / "scripts" / "semantic_bundle.py"
    command_args = [sys.executable, str(cli), command, "--staging", str(staging)]
    if state is not None:
        command_args.extend(["--state", state])
    result = subprocess.run(
        command_args,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise ValueError(
            f"sch-semantic-analysis {command} failed for {staging}: {detail[-4000:]}"
        )


def publish_staging(template_dir: Path, staging: Path) -> Path:
    staging = staging.expanduser().resolve()
    if not inside(staging, template_dir):
        raise ValueError("semantic staging must be inside the routing-test template")
    handoff = staging / "handoff.json"
    if not handoff.is_file():
        raise ValueError("semantic staging must contain handoff.json")
    aid = load_json(handoff).get("analysis_id")
    if not isinstance(aid, str) or not aid:
        raise ValueError("semantic staging handoff.analysis_id is required")
    destination = template_dir / ".kicad-auto" / "design-data" / "semantics" / aid / "handoff.json"
    if destination.exists():
        raise ValueError(
            f"published semantic handoff already exists: {destination}; "
            "use --semantic-handoff for an existing publication"
        )
    run_semantic_cli("publish", staging)
    if not destination.is_file():
        raise ValueError("semantic publish completed without a published handoff")
    return destination


def relation_items(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    items = manifest.get("items")
    if not isinstance(items, list):
        raise ValueError("semantic_manifest.items must be an array")
    return [item for item in items if isinstance(item, dict)]


def validate_semantic_content(
    template_dir: Path,
    facts: dict[str, Any],
    handoff_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    if not inside(handoff_path, template_dir):
        raise ValueError("semantic handoff must be inside the routing-test template")
    handoff = load_json(handoff_path)
    if handoff.get("schema_version") != "sch_semantic_analysis_handoff.v1":
        raise ValueError("semantic handoff must use sch_semantic_analysis_handoff.v1")
    if handoff.get("analysis_mode") != "imported_recovery":
        raise ValueError("build-routing-test requires an imported_recovery semantic analysis")
    if handoff.get("state") == "failed":
        raise ValueError("failed semantic handoff cannot seed a routing-test template")
    if handoff.get("state") not in {"partial", "blocked"}:
        raise ValueError("routing-test semantic handoff must be partial or blocked")

    analysis_id = facts.get("analysis_id")
    if not isinstance(analysis_id, str) or handoff.get("analysis_id") != analysis_id:
        raise ValueError("facts.analysis_id must match the published semantic handoff")

    project = handoff.get("project")
    if not isinstance(project, dict):
        raise ValueError("semantic handoff project is required")
    schematic_path = (template_dir / str(project.get("schematic_path", ""))).resolve()
    if not inside(schematic_path, template_dir) or not schematic_path.is_file():
        raise ValueError("semantic handoff schematic_path must point inside the template")
    expected_schematic = facts.get("schematic_sha256")
    if project.get("semantic_core_schematic_sha256") != expected_schematic:
        raise ValueError("semantic handoff schematic hash does not match facts.json")
    if not project.get("schematic_projection_sha256"):
        raise ValueError("semantic handoff does not bind a schematic projection; republish it")

    coverage = handoff.get("coverage")
    if not isinstance(coverage, dict):
        raise ValueError("semantic handoff coverage is required")
    readiness = coverage.get("readiness")
    if not isinstance(readiness, dict) or readiness.get("schematic_ready") is not True:
        blockers = readiness.get("schematic_blockers", []) if isinstance(readiness, dict) else []
        raise ValueError(
            "schematic semantic analysis is not ready; close schematic blockers before building "
            f"the routing test: {blockers}"
        )

    artifacts = handoff.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("semantic handoff artifacts must be an array")
    artifact_by_kind: dict[str, Path] = {}
    for entry in artifacts:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        relative = entry.get("path")
        if kind in REQUIRED_SEMANTIC_KINDS and isinstance(relative, str):
            path = (handoff_path.parent / relative).resolve()
            if not inside(path, handoff_path.parent) or not path.is_file():
                raise ValueError(f"semantic artifact is missing or unsafe: {kind}")
            if entry.get("sha256") != sha256(path):
                raise ValueError(f"semantic artifact hash mismatch: {kind}")
            artifact_by_kind[kind] = path
    missing = sorted(REQUIRED_SEMANTIC_KINDS - set(artifact_by_kind))
    if missing:
        raise ValueError("semantic handoff is missing required artifacts: " + ", ".join(missing))

    manifest = load_json(artifact_by_kind["semantic_manifest"])
    items = relation_items(manifest)
    required_relations = facts.get("required_service_relation_ids", [])
    if not isinstance(required_relations, list) or any(not isinstance(item, str) for item in required_relations):
        raise ValueError("facts.required_service_relation_ids must be a string array")
    known_relations = {item.get("relation_id") for item in items}
    missing_relations = sorted(set(required_relations) - known_relations)
    if missing_relations:
        raise ValueError(
            "schematic semantic handoff is missing required service relations: "
            + ", ".join(missing_relations)
        )

    requested_power_tree = facts.get("power_tree")
    published_power_tree = manifest.get("power_tree")
    if requested_power_tree is not None and published_power_tree != requested_power_tree:
        raise ValueError(
            "power_tree in facts.json differs from semantic_manifest; "
            "do not repair it from PCB geometry"
        )

    return handoff, manifest, items


def build_receipt(
    template_dir: Path,
    facts: dict[str, Any],
    handoff_path: Path,
    handoff: dict[str, Any],
    manifest: dict[str, Any],
    items: list[dict[str, Any]],
) -> Path:
    decoupling = [item for item in items if item.get("kind") == "decoupling_service"]
    power_tree = manifest.get("power_tree")
    receipt = {
        "schema_version": "routing_test_semantic_closure.v1",
        "analysis_id": handoff["analysis_id"],
        "source_workflow": "sch-semantic-analysis",
        "semantic_handoff_path": handoff_path.relative_to(template_dir).as_posix(),
        "semantic_handoff_sha256": sha256(handoff_path),
        "schematic_sha256": handoff["project"]["semantic_core_schematic_sha256"],
        "schematic_projection_sha256": handoff["project"]["schematic_projection_sha256"],
        "semantic_state": handoff.get("state"),
        "schematic_ready": handoff["coverage"]["readiness"]["schematic_ready"],
        "pcb_ready": handoff["coverage"]["readiness"]["pcb_ready"],
        "decoupling_service": {
            "count": len(decoupling),
            "relation_ids": sorted(
                item["relation_id"] for item in decoupling
                if isinstance(item.get("relation_id"), str)
            ),
            "authority": "semantic_manifest",
        },
        "power_tree": {
            "present": isinstance(power_tree, dict),
            "status": power_tree.get("status") if isinstance(power_tree, dict) else "missing",
            "authority": "semantic_manifest" if isinstance(power_tree, dict) else "none",
        },
        "special_net_count": len(facts.get("diff_pairs", [])),
        "input_artifacts": [
            {"kind": item.get("kind"), "path": item.get("path"), "sha256": item.get("sha256")}
            for item in handoff.get("artifacts", [])
            if isinstance(item, dict)
        ],
    }
    output = template_dir / "inputs" / "semantic-handoff-closure.json"
    write_json(output, receipt)
    return output


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template_dir")
    parser.add_argument("facts_path", nargs="?")
    source = parser.add_mutually_exclusive_group(required=False)
    source.add_argument("--semantic-staging", help="sch-semantic-analysis staging directory to publish")
    source.add_argument("--semantic-handoff", help="already-published semantic handoff.json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    template_dir = Path(args.template_dir).expanduser().resolve()
    facts_path = Path(args.facts_path or template_dir / "facts.json").expanduser().resolve()
    facts = load_json(facts_path)
    staging_arg = args.semantic_staging or facts.get("semantic_staging_path")
    handoff_arg = args.semantic_handoff or facts.get("semantic_handoff_path")
    if staging_arg and handoff_arg:
        raise ValueError("provide only one semantic staging path or semantic handoff path")
    if not staging_arg and not handoff_arg:
        raise ValueError(
            "a fresh sch-semantic-analysis handoff is required; pass --semantic-staging or "
            "--semantic-handoff"
        )
    if staging_arg:
        staging = Path(str(staging_arg)).expanduser()
        if not staging.is_absolute():
            staging = template_dir / staging
        handoff_path = publish_staging(template_dir, staging)
    else:
        handoff_path = Path(str(handoff_arg)).expanduser()
        if not handoff_path.is_absolute():
            handoff_path = template_dir / handoff_path
        handoff_path = handoff_path.resolve()
    handoff, manifest, items = validate_semantic_content(template_dir, facts, handoff_path)
    receipt = build_receipt(template_dir, facts, handoff_path, handoff, manifest, items)
    print(f"semantic handoff: {handoff_path}")
    print(f"routing-test semantic closure: {receipt}")
    print(f"decoupling_service relations: {len([item for item in items if item.get('kind') == 'decoupling_service'])}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)
