#!/usr/bin/env python3
"""Create validated semantic relations owned by sch-semantic-analysis."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCH_GENERATION_SCRIPTS = Path(__file__).resolve().parents[2] / "sch-generation" / "scripts"
sys.path.insert(0, str(SCH_GENERATION_SCRIPTS))
import bundle
from semantic_partition import recover_blocks


def add_decoupling(args: argparse.Namespace) -> int:
    path = Path(args.manifest).expanduser().resolve()
    data = bundle.load(path)
    if data.get("schema_version") != "semantic_manifest.v1":
        raise ValueError("semantic manifest must use semantic_manifest.v1")
    if not (bundle.nonempty_string(data.get("analysis_id")) or
            bundle.nonempty_string(data.get("generation_id"))):
        raise ValueError("semantic manifest analysis_id or producer generation_id is required")
    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError("semantic manifest items must be an array")
    if any(isinstance(item, dict) and item.get("relation_id") == args.relation_id for item in items):
        raise ValueError(f"duplicate relation_id: {args.relation_id}")

    relation = {
        "relation_id": args.relation_id,
        "kind": "decoupling_service",
        "provider": {
            "component_ref": args.capacitor_ref,
            "power_pin": args.capacitor_power_pin,
            "ground_pin": args.capacitor_ground_pin,
        },
        "consumer": {
            "component_ref": args.device_ref,
            "power_pins": args.device_power_pin,
        },
        "rail": args.rail,
        "provenance": args.provenance,
        "source_refs": args.source_ref,
        "evidence_refs": args.evidence_ref,
        "confidence": args.confidence,
        "constraint_profile_id": args.constraint_profile_id,
        "deferred_to_pcb": list(bundle.DECOUPLING_DEFERRED_CHECKS),
    }
    if args.group_id:
        relation["group_id"] = args.group_id

    shape_errors = bundle.validate_semantic_manifest(
        {"items": [relation]},
        {args.capacitor_ref, args.device_ref},
        set(args.source_ref),
    )
    if shape_errors:
        raise ValueError("; ".join(shape_errors))
    items.append(relation)
    bundle.write_json_atomic(path, data)
    print(json.dumps({"ok": True, "manifest": str(path), "relation": relation}, ensure_ascii=False, indent=2))
    return 0


def recover_block_hierarchy(args: argparse.Namespace) -> int:
    """Recover anchor-owned block hierarchy from graph-derived JSON evidence.

    This command is intentionally read-only with respect to the KiCad schematic.  The caller
    supplies rebound objects and candidate service relations, then merges the resulting hierarchy
    into the immutable semantic manifest along with rigid scopes.
    """
    objects = json.loads(Path(args.objects).expanduser().read_text(encoding="utf-8"))
    candidates = json.loads(Path(args.candidates).expanduser().read_text(encoding="utf-8"))
    if not isinstance(objects, list) or not isinstance(candidates, list):
        raise ValueError("objects and candidates must each be JSON arrays")
    recovered = recover_blocks(objects, candidates)
    output = Path(args.output).expanduser().resolve()
    bundle.write_json_atomic(output, recovered)
    print(json.dumps(recovered, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("add-decoupling")
    command.add_argument("--manifest", required=True)
    command.add_argument("--relation-id", required=True)
    command.add_argument("--group-id")
    command.add_argument("--capacitor-ref", required=True,
                         help="the capacitor's object_refs id, e.g. object.C1 (not the bare reference)")
    command.add_argument("--capacitor-power-pin", required=True)
    command.add_argument("--capacitor-ground-pin", required=True)
    command.add_argument("--device-ref", required=True,
                         help="the served device's object_refs id, e.g. object.U1")
    command.add_argument("--device-power-pin", action="append", required=True)
    command.add_argument("--rail", required=True)
    command.add_argument("--provenance", choices=sorted(bundle.DECOUPLING_PROVENANCE), default="sch_generation")
    command.add_argument("--source-ref", action="append", default=[])
    command.add_argument("--evidence-ref", action="append", required=True)
    command.add_argument("--confidence", choices=sorted(bundle.CONFIDENCE_LEVELS), default="high")
    command.add_argument("--constraint-profile-id", required=True)
    command.set_defaults(func=add_decoupling)
    command = sub.add_parser("recover-blocks")
    command.add_argument("--objects", required=True,
                         help="graph-rebound object inventory JSON array")
    command.add_argument("--candidates", required=True,
                         help="candidate member/service-relation JSON array")
    command.add_argument("--output", required=True)
    command.set_defaults(func=recover_block_hierarchy)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
