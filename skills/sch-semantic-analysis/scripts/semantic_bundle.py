#!/usr/bin/env python3
"""Create, validate, bind, and publish standalone semantic-analysis handoffs."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import uuid
from pathlib import Path

# `validate` and `publish` share the server's closure validator, so this script needs the server
# package importable even when it is run as a plain CLI.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    file_sha256 as sha256, schematic_snapshot_sha256, global_library_root, sha256_ref, write_bytes_atomic, PROJECTION_FILE,
    projection_bytes,
    schematic_projection, read_json_object as load, write_json_atomic as write, is_within as under,
    validate_source_evidence_closure_file, CONFIRMATION_PROJECTION_SCHEMA,
    SEMANTIC_CONFIRMATION_PARTITIONS, confirmation_partition_dependencies,
    confirmation_projection_sha256, confirmation_state_projection, confirmation_state_sha256,
    inspect_semantic_analysis_handoff, collect_object_ids, object_binding_receipt,
    object_ref_id_for_reference, snapshot_object_refs, semantic_artifact_schema_errors,
    semantic_block_rigid_scope, settle_shared_free_graphics, stage4_block_partition,
    compile_semantic_presentation_contract, SEMANTIC_ARTIFACT_REGISTRY, SEMANTIC_HANDOFF_ARTIFACTS,
    KicadAutoError,
)
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
GENERATION_SCRIPT_DIR = SCRIPT_DIR.parents[1] / "sch-generation" / "scripts"
if str(GENERATION_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(GENERATION_SCRIPT_DIR))


# The one registry of semantic artifact kinds and their only schema.
ARTIFACTS = {kind: SEMANTIC_ARTIFACT_REGISTRY[kind] for kind in sorted(SEMANTIC_HANDOFF_ARTIFACTS)}
# Kinds init does not seed: the AI writes each one, so an absent file fails validation instead of
# an empty seed passing closure.
UNSEEDED_KINDS = {"signal_intent"}

GENERATED_REQUIRED_INPUTS = (
    "project_spec",
    "parameter_results",
    "connectivity_contract",
    "source_refs",
    "footprint_assignment",
    "placement_analysis_evidence",
)

SCHEMA_DIR = SCRIPT_DIR.parent / "references" / "schemas"
# Generation inputs whose absence blocks the schematic gate; every other generation input gap
# (placement evidence) blocks only PCB readiness.
SCHEMATIC_BINDING_GAPS = {
    "generation.topology_spec",
    "generation_binding.project_spec",
    "generation_binding.parameter_results",
    "generation_binding.connectivity_contract",
    "generation_binding.source_refs",
    "generation_binding.footprint_assignment",
}
PCB_BINDING_GAPS = {
    "generation.placement_analysis_evidence",
    "generation_binding.placement_analysis_evidence",
}
# Scopes one successful derive-blocks run closes.
BLOCK_SCOPES = (
    "semantic.semantic_manifest", "semantic.functional_blocks", "semantic.interfaces",
    "semantic.service_relations",
)
DECOUPLING_DEFERRED_CHECKS = ["distance", "loop_area", "layer", "ground_via", "return_path"]
GENERATED_DECOUPLING_PROFILE = "connectivity_contract.v1.decoupling"
# confirmation_state_sha256 of a project without any confirmation queue: the hash of the empty
# confirmation_state_projection.v1 (`{"items": []}`).
EMPTY_CONFIRMATION_STATE_SHA256 = confirmation_state_sha256({"items": []})


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def artifact_document(kind: str, analysis_id: str) -> dict:
    if kind == "pcb_guidance":
        return {"schema_version": ARTIFACTS["pcb_guidance"], "analysis_id": analysis_id,
                "recovery_pipeline": "sch_semantic_analysis", "items": [],
                "placement_scopes": [], "signal_paths": [], "non_series_passives": [],
                "special_net_classification": []}
    if kind == "coverage":
        return {"schema_version": ARTIFACTS["coverage"], "analysis_id": analysis_id,
                "status": "partial", "covered_scopes": [], "degraded_scopes": [],
                "blocked_scopes": [], "unknown_scopes": [], "unresolved_items": [],
                "placement_scopes": [],
                "readiness": {
                    "schematic_ready": False,
                    "pcb_ready": False,
                    "schematic_blockers": [],
                    "pcb_blockers": [],
                }}
    return {"schema_version": ARTIFACTS[kind], "analysis_id": analysis_id, "items": []}


def coverage_readiness(coverage: dict) -> tuple[dict, list[str]]:
    value = coverage.get("readiness")
    if value is None:
        return {}, ["coverage.readiness is required"]
    errors: list[str] = []
    if not isinstance(value, dict):
        return {}, ["coverage.readiness must be an object"]
    for key in ("schematic_ready", "pcb_ready"):
        if not isinstance(value.get(key), bool):
            errors.append(f"coverage.readiness.{key} must be boolean")
    for key in ("schematic_blockers", "pcb_blockers"):
        items = value.get(key)
        if (not isinstance(items, list)
                or any(not isinstance(item, str) or not item for item in items)):
            errors.append(f"coverage.readiness.{key} must be a string array")
    if value.get("schematic_ready") and value.get("schematic_blockers"):
        errors.append("schematic_ready cannot have schematic_blockers")
    if value.get("pcb_ready") and value.get("pcb_blockers"):
        errors.append("pcb_ready cannot have pcb_blockers")
    return value, errors


def init(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    schematic = (root / args.schematic).resolve()
    if not under(schematic, root) or not schematic.is_file():
        raise ValueError("schematic must be an existing file inside project root")
    analysis_id = args.analysis_id or f"sem-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    staging = root / ".kicad-auto" / "semantic-staging" / analysis_id
    staging.mkdir(parents=True, exist_ok=False)
    for kind in ARTIFACTS:
        if kind not in UNSEEDED_KINDS:
            write(staging / f"{kind}.json", artifact_document(kind, analysis_id))
    snapshot = schematic_snapshot_sha256(schematic)
    handoff = {
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "analysis_id": analysis_id,
        "analysis_mode": (
            "generated_compile" if getattr(args, "mode", "imported") == "generated"
            else "imported_recovery"
        ),
        "state": "partial",
        "project": {
            "schematic_path": str(schematic.relative_to(root)),
            "schematic_sha256": snapshot,
            "semantic_core_schematic_sha256": snapshot,
        },
        "artifacts": [],
        "coverage": {"status": "partial", "covered_scopes": [], "degraded_scopes": [],
                     "blocked_scopes": [], "unresolved_items": [],
                     "readiness": {
                         "schematic_ready": False,
                         "pcb_ready": False,
                         "schematic_blockers": [],
                         "pcb_blockers": [],
                     }},
        "input_hashes": {},
        "confirmation_state_sha256": args.confirmation_state_sha256,
        "producer": {"name": "sch-semantic-analysis", "version": "1"},
        "created_at": now(),
    }
    confirmation_path = Path(getattr(args, "confirmation_state_json", "") or (
        root / ".kicad-auto" / "confirmations" / "items.json"
    )).expanduser().resolve()
    queue = load(confirmation_path) if confirmation_path.is_file() else None
    if queue is None and not args.confirmation_state_sha256:
        # No confirmation queue and no supplied hash: bind the empty projection
        # (EMPTY_CONFIRMATION_STATE_SHA256), so validation still cross-checks it.
        queue = {"items": []}
    if queue is not None:
        actual_hash = confirmation_state_sha256(queue)
        if args.confirmation_state_sha256 and args.confirmation_state_sha256 != actual_hash:
            raise ValueError(
                "confirmation_state_sha256 does not match the normalized confirmation projection"
            )
        handoff["confirmation_state_sha256"] = actual_hash
        handoff["confirmation_state_projection"] = confirmation_state_projection(queue)
        handoff["confirmation_partition_dependencies"] = confirmation_partition_dependencies(
            queue, SEMANTIC_CONFIRMATION_PARTITIONS
        )
    write(staging / "handoff.json", handoff)
    print(staging)
    return 0


def compile_object_refs(staging: Path, handoff: dict, analysis_id: str,
                        gap_scopes: list[str], compiled_scopes: list[str]) -> list[str]:
    """Complete object_refs.json from the analysed snapshot and check the object ID convention.

    Generation fills its own object_refs only at finalize, so the seed copied above is usually
    empty.  Every placed symbol without a row gets one from the snapshot, with the ID
    ``object.<reference>``; a row the generation already published keeps its ID.  Footprint rows
    whose ID is not ``object.<reference>`` are reported, because every later binding step
    (bind-final, rebind, finalize) matches objects by that exact ID.
    """
    root = staging.parents[2]
    schematic = (root / str(handoff.get("project", {}).get("schematic_path", ""))).resolve()
    if not under(schematic, root) or not schematic.is_file():
        gap_scopes.append("semantic.object_refs")
        return []
    path = staging / "object_refs.json"
    document = load(path) if path.is_file() else artifact_document("object_refs", analysis_id)
    items = [item for item in document.get("items", []) if isinstance(item, dict)]
    known_references = {str(item.get("reference")) for item in items if item.get("reference")}
    known_ids = {str(item.get("object_ref_id")) for item in items if item.get("object_ref_id")}
    try:
        snapshot = snapshot_object_refs(schematic)
    except (OSError, ValueError):
        # An unparsable snapshot leaves the seeded rows alone; with no rows at all the scope is
        # a gap rather than an empty inventory that silently binds nothing.
        snapshot = []
        if not items:
            gap_scopes.append("semantic.object_refs")
    added = [row for row in snapshot
             if row["reference"] not in known_references and row["object_ref_id"] not in known_ids]
    items.extend(added)
    document.update({"schema_version": ARTIFACTS["object_refs"], "analysis_id": analysis_id,
                     "schematic_sha256": schematic_snapshot_sha256(schematic), "items": items})
    write(path, document)
    if added:
        compiled_scopes.append("semantic.object_refs.snapshot")
        if "semantic.object_refs" in gap_scopes:
            gap_scopes.remove("semantic.object_refs")
            compiled_scopes.append("semantic.object_refs")
    if any(item.get("binding_status") not in {None, "unique"} for item in items):
        gap_scopes.append("semantic.object_binding")
    errors: list[str] = []
    ids = {str(item.get("object_ref_id")) for item in items if item.get("object_ref_id")}
    for kind in ("object_refs", "footprint_assignment"):
        artifact = staging / f"{kind}.json"
        rows = load(artifact).get("items", []) if artifact.is_file() else []
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or not row.get("reference"):
                continue
            reference = str(row["reference"])
            if reference.startswith("#"):
                continue
            expected = object_ref_id_for_reference(reference)
            actual = row.get("object_ref_id")
            if actual != expected:
                errors.append(f"{kind}.json items[{index}] {reference}: object_ref_id {actual!r}"
                              f" must be {expected!r}")
            elif kind == "footprint_assignment" and actual not in ids:
                errors.append(f"{kind}.json items[{index}] {reference}: {actual} is not a placed"
                              " symbol of the analysed snapshot")
    if errors:
        gap_scopes.append("semantic.object_ref_convention")
    return errors


def compile_generated(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    generation = Path(args.generation_staging).expanduser().resolve()
    handoff_path = staging / "handoff.json"
    handoff = load(handoff_path)
    analysis_id = str(handoff.get("analysis_id") or "")
    if handoff.get("analysis_mode") != "generated_compile":
        raise ValueError("compile-generated requires init --mode generated")
    if not generation.is_dir():
        raise ValueError("generation_staging must be an existing directory")
    schema_overrides = {
        "object_refs": "semantic_object_refs.v1",
        "source_refs": "semantic_source_refs.v1",
        "footprint_assignment": "semantic_footprint_assignment.v1",
    }
    seed_kinds = (
        "semantic_manifest",
        "object_refs",
        "source_refs",
        "constraint_set",
        "footprint_assignment",
        "confidence_annotations",
        "signal_intent",
    )
    compiled_scopes: list[str] = []
    gap_scopes: list[str] = []
    input_hashes = handoff.setdefault("input_hashes", {})
    for kind in seed_kinds:
        source = generation / f"{kind}.json"
        if not source.is_file():
            gap_scopes.append(f"semantic.{kind}")
            continue
        document = load(source)
        document["schema_version"] = schema_overrides.get(kind, ARTIFACTS[kind])
        document["analysis_id"] = analysis_id
        write(staging / f"{kind}.json", document)
        input_hashes[f"generation.{kind}"] = sha256(source)
        compiled_scopes.append(f"semantic.{kind}")
        if kind == "semantic_manifest" and not document.get("items"):
            gap_scopes.extend([
                "semantic.functional_blocks",
                "semantic.interfaces",
                "semantic.service_relations",
            ])
        if kind == "object_refs" and any(
            isinstance(item, dict) and item.get("binding_status") not in {None, "unique"}
            for item in document.get("items", [])
        ):
            gap_scopes.append("semantic.object_binding")
    convention_errors = compile_object_refs(staging, handoff, analysis_id, gap_scopes,
                                            compiled_scopes)
    for kind in ("topology_spec", "placement_analysis_evidence"):
        source = generation / f"{kind}.json"
        if source.is_file():
            input_hashes[f"generation.{kind}"] = sha256(source)
            compiled_scopes.append(f"generation.{kind}")
        else:
            gap_scopes.append(f"generation.{kind}")
    for kind in GENERATED_REQUIRED_INPUTS:
        source = generation / f"{kind}.json"
        if source.is_file():
            digest = sha256(source)
            input_hashes[kind] = digest
            input_hashes[f"generation.{kind}"] = digest
            compiled_scopes.append(f"generation_binding.{kind}")
        else:
            gap_scopes.append(f"generation_binding.{kind}")
    placement = generation / "placement_analysis_evidence.json"
    if placement.is_file():
        placement_document = load(placement)
        if placement_document.get("coverage", {}).get("status") != "complete":
            gap_scopes.append("pcb_guidance.placement")
    else:
        gap_scopes.append("pcb_guidance.placement")
    gap_scopes.append("pcb_guidance.compile")
    derived = derive_generated_relations(staging, generation, compiled_scopes)
    gap_scopes = list(dict.fromkeys(gap_scopes))
    compiled_scopes = list(dict.fromkeys(compiled_scopes))
    schematic_blockers, pcb_blockers = classify_gaps(gap_scopes)
    coverage_path = staging / "coverage.json"
    coverage = load(coverage_path)
    coverage.update({
        "status": "partial" if gap_scopes else "complete",
        "covered_scopes": compiled_scopes,
        "degraded_scopes": gap_scopes,
        "blocked_scopes": [],
        "unresolved_items": gap_scopes,
        "readiness": {
            "schematic_ready": not schematic_blockers,
            "pcb_ready": not schematic_blockers and not pcb_blockers and not gap_scopes,
            "schematic_blockers": schematic_blockers,
            "pcb_blockers": list(dict.fromkeys([*schematic_blockers, *pcb_blockers])),
        },
    })
    write(coverage_path, coverage)
    handoff["compiler"] = {
        "schema_version": "generated_semantic_compiler_receipt.v1",
        "generation_staging": str(generation),
        "compiled_scopes": compiled_scopes,
        "gap_scopes": gap_scopes,
        "derived": derived,
        "object_ref_convention_errors": convention_errors,
    }
    write(handoff_path, handoff)
    if getattr(args, "block_intent", None):
        report = derive_blocks(staging, load(Path(args.block_intent).expanduser().resolve()))
        handoff = load(handoff_path)
        handoff["compiler"]["derive_blocks"] = report
        write(handoff_path, handoff)
    print(json.dumps(handoff["compiler"], ensure_ascii=False, indent=2))
    return 0


def classify_gaps(gap_scopes: list[str]) -> tuple[list[str], list[str]]:
    """Split open scopes into schematic blockers and PCB-only blockers."""
    schematic = [scope for scope in gap_scopes
                 if scope.startswith("semantic.") or scope in SCHEMATIC_BINDING_GAPS]
    pcb = [scope for scope in gap_scopes
           if scope.startswith(("pcb_guidance.", "pcb_placement.")) or scope in PCB_BINDING_GAPS]
    return schematic, pcb


def close_scopes(staging: Path, scopes: list[str], *, recovered_serially: bool = False) -> dict:
    """Move scopes to ``covered_scopes`` and recompute readiness; record serial recovery.

    Readiness follows ``compile-generated``: schematic-ready once no schematic blocker remains,
    PCB-ready once nothing at all is open, including every ``placement_scopes`` entry.
    """
    closing = list(dict.fromkeys(scopes))
    coverage_path = staging / "coverage.json"
    coverage = load(coverage_path)
    # coverage.placement_scopes must equal pcb_guidance's, so take them from there.
    guidance_path = staging / "pcb_guidance.json"
    if guidance_path.is_file():
        coverage["placement_scopes"] = load(guidance_path).get("placement_scopes", [])

    def drop(values: object) -> list[str]:
        return [value for value in values or [] if value not in closing]

    for key in ("degraded_scopes", "blocked_scopes", "unresolved_items"):
        coverage[key] = drop(coverage.get(key))
    if "unknown_scopes" in coverage:
        coverage["unknown_scopes"] = drop(coverage["unknown_scopes"])
    coverage["covered_scopes"] = list(dict.fromkeys([*coverage.get("covered_scopes", []),
                                                     *closing]))
    readiness = coverage.get("readiness") or {}
    schematic_blockers = drop(readiness.get("schematic_blockers"))
    placement = {entry.get("scope_id"): entry.get("status")
                 for entry in coverage.get("placement_scopes", []) if isinstance(entry, dict)}
    # pcb_ready needs an explicit antenna decision, closed component roles and closed signal
    # paths, so any of these scopes being absent keeps it open.
    placement.setdefault("pcb_placement.antenna", None)
    placement.setdefault("pcb_placement.component_roles", None)
    placement.setdefault("pcb_placement.signal_paths", None)
    open_placement = [scope for scope, status in placement.items()
                      if status not in {"complete", "not_applicable"}]
    pcb_blockers = list(dict.fromkeys([*drop(readiness.get("pcb_blockers")),
                                       *[scope for scope in open_placement if scope]]))
    open_scopes = coverage["degraded_scopes"] + coverage["blocked_scopes"]
    coverage["readiness"] = {
        "schematic_ready": not schematic_blockers,
        "pcb_ready": not schematic_blockers and not pcb_blockers and not open_scopes,
        "schematic_blockers": schematic_blockers,
        "pcb_blockers": pcb_blockers,
    }
    if coverage["blocked_scopes"]:
        coverage["status"] = "blocked"
    elif open_scopes or coverage["unresolved_items"] or pcb_blockers:
        coverage["status"] = "partial"
    else:
        coverage["status"] = "complete"
    if recovered_serially:
        coverage["recovered_serially"] = list(dict.fromkeys(
            [*coverage.get("recovered_serially", []), *closing]))
    write(coverage_path, coverage)
    handoff_path = staging / "handoff.json"
    handoff = load(handoff_path)
    compiler = handoff.get("compiler")
    if isinstance(compiler, dict) and isinstance(compiler.get("gap_scopes"), list):
        compiler["gap_scopes"] = drop(compiler["gap_scopes"])
        write(handoff_path, handoff)
    return {"closed_scopes": closing, "status": coverage["status"],
            "readiness": coverage["readiness"]}


def close_scopes_command(args: argparse.Namespace) -> int:
    result = close_scopes(Path(args.staging).expanduser().resolve(), args.scope,
                          recovered_serially=args.recovered_serially)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _pin_locator(value: object) -> tuple[str | None, str | None]:
    if not isinstance(value, dict):
        return None, None
    locator = (value.get("mcp_ref") or {}).get("locator") if "mcp_ref" in value else value
    locator = locator if isinstance(locator, dict) else {}
    pin = locator.get("pin_number") or locator.get("pin")
    return locator.get("reference"), str(pin) if pin is not None else None


def derive_generated_relations(staging: Path, generation: Path,
                               compiled_scopes: list[str]) -> dict:
    """Fill decoupling relations and the power tree from the fresh connectivity contract.

    Each ``decoupling_capacitors`` row becomes one ``decoupling_service`` relation bound to the
    capacitor's rail/ground pins and the served IC pin; the contract's ``power_tree`` becomes the
    manifest power tree.  Existing relations and an existing power tree are kept.
    """
    contract_path = generation / "connectivity_contract.json"
    manifest_path = staging / "semantic_manifest.json"
    if not contract_path.is_file() or not manifest_path.is_file():
        return {"decoupling_relations": 0, "power_tree": False, "skipped": []}
    contract = load(contract_path)
    manifest = load(manifest_path)
    items = manifest.setdefault("items", [])
    object_ids = {str(item.get("object_ref_id")) for item in
                  load(staging / "object_refs.json").get("items", []) if isinstance(item, dict)}
    taken = {str(item.get("relation_id")) for item in items if isinstance(item, dict)}
    providers = {str((item.get("provider") or {}).get("component_ref")) for item in items
                 if isinstance(item, dict) and item.get("kind") == "decoupling_service"}
    added = 0
    skipped: list[str] = []
    for index, row in enumerate(contract.get("decoupling_capacitors") or []):
        if not isinstance(row, dict):
            continue
        reference, rail, pins = row.get("reference"), row.get("rail"), row.get("pins") or {}
        consumer, consumer_pin = _pin_locator(row.get("consumer_pin"))
        provider_id = object_ref_id_for_reference(str(reference or ""))
        consumer_id = object_ref_id_for_reference(str(consumer or ""))
        relation_id = f"relation.decouple.{str(reference or '').lower()}"
        if provider_id in providers or relation_id in taken:
            continue
        if (not reference or not rail or not consumer or not consumer_pin
                or not pins.get("rail") or not pins.get("ground")
                or provider_id not in object_ids or consumer_id not in object_ids):
            skipped.append(f"decoupling_capacitors[{index}]")
            continue
        items.append({
            "relation_id": relation_id, "kind": "decoupling_service",
            "group_id": f"group.{str(consumer).lower()}.{rail}",
            "provider": {"component_ref": provider_id, "power_pin": str(pins["rail"]),
                         "ground_pin": str(pins["ground"])},
            "consumer": {"component_ref": consumer_id, "power_pins": [consumer_pin]},
            "rail": str(rail), "provenance": "sch_generation",
            "evidence_refs": [f"connectivity_contract#/decoupling_capacitors/{index}"],
            "confidence": "high", "constraint_profile_id": GENERATED_DECOUPLING_PROFILE,
            "deferred_to_pcb": list(DECOUPLING_DEFERRED_CHECKS),
        })
        taken.add(relation_id)
        added += 1
    power_tree = False
    if manifest.get("power_tree") is None and isinstance(contract.get("power_tree"), dict):
        manifest["power_tree"] = contract["power_tree"]
        power_tree = True
    if added or power_tree:
        write(manifest_path, manifest)
    if added:
        compiled_scopes.append("semantic.decoupling_relations")
    if power_tree:
        compiled_scopes.append("semantic.power_tree")
    return {"decoupling_relations": added, "power_tree": power_tree, "skipped": skipped}


def _is_functional_block(item: object) -> bool:
    return isinstance(item, dict) and "relation_id" not in item and "block_id" in item


def _block_intent_errors(intent: object) -> list[str]:
    from jsonschema import Draft202012Validator

    schema = load(SCHEMA_DIR / "semantic_block_intent.v1.schema.json")
    return [f"{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
            for error in Draft202012Validator(schema).iter_errors(intent)]


def derive_blocks(staging: Path, intent: dict) -> dict:
    """Write every functional block of the manifest from agent intent plus the schematic graph.

    The intent names each block's kind and anchor kind.  Members come from the Stage 4
    ``placement_intent.block_id`` partition when the schematic carries one, otherwise from the
    intent.  In a generated run the partition is authoritative: every Stage 4 block needs an
    intent entry and listed members must equal it.  In an imported run the partition is a
    leftover hint: listed members win, and Stage 4 blocks without intent are only reported.
    Pinless mechanical symbols are never partition members.  A subfunction lists only its own
    members and inherits its parent's anchor without listing it.  Rigid scopes, boundary ports/nets and
    decoupling service relations are derived, never authored.  Any error leaves the manifest
    untouched.
    """
    errors = _block_intent_errors(intent)
    if errors:
        raise ValueError("semantic_block_intent.v1: " + "; ".join(errors))
    handoff = load(staging / "handoff.json")
    root = staging.parents[2]
    schematic = (root / str(handoff.get("project", {}).get("schematic_path", ""))).resolve()
    if not under(schematic, root) or not schematic.is_file():
        raise ValueError("semantic source schematic is missing or unsafe")
    analysis_id = str(handoff.get("analysis_id") or "")
    generated = handoff.get("analysis_mode") == "generated_compile"
    compile_object_refs(staging, handoff, analysis_id, [], [])
    references = {str(item["object_ref_id"]): str(item["reference"]) for item in
                  load(staging / "object_refs.json").get("items", [])
                  if isinstance(item, dict) and item.get("object_ref_id") and item.get("reference")}
    partition = stage4_block_partition(schematic)
    stage4 = {block_id: [object_ref_id_for_reference(reference) for reference in members]
              for block_id, members in partition["blocks"].items()}
    manifest_path = staging / "semantic_manifest.json"
    manifest = load(manifest_path)
    decoupling = [item for item in manifest.get("items", []) if isinstance(item, dict)
                  and item.get("kind") == "decoupling_service"]
    entries = intent["blocks"]
    ids = [entry["block_id"] for entry in entries]
    errors.extend(f"duplicate block_id {block_id}" for block_id in sorted(
        {value for value in ids if ids.count(value) > 1}))
    top = {entry["block_id"]: entry for entry in entries
           if entry.get("block_level", "top_level") == "top_level"}
    unclaimed = sorted(set(stage4) - set(top))
    if generated and unclaimed:
        errors.append("Stage 4 blocks without intent: " + ", ".join(unclaimed))
    blocks: dict[str, dict] = {}
    for entry in [*top.values(), *[item for item in entries if item["block_id"] not in top]]:
        block_id = entry["block_id"]
        level = entry.get("block_level", "top_level")
        parent = blocks.get(str(entry.get("parent_block_id"))) if level == "subfunction" else None
        if level == "subfunction" and parent is None:
            errors.append(f"{block_id}: parent {entry.get('parent_block_id')} is not a derived "
                          "top-level block")
            continue
        members = list(entry.get("member_object_refs") or [])
        if level == "top_level" and block_id in stage4 and (generated or not members):
            if members and set(members) != set(stage4[block_id]):
                errors.append(f"{block_id}: member_object_refs differ from the Stage 4 partition "
                              f"{stage4[block_id]}; fix the Stage 4 placement_intent instead")
                continue
            members, source = stage4[block_id], "stage4_placement_intent"
        else:
            source = "block_intent"
        if not members:
            errors.append(f"{block_id}: no Stage 4 partition; list member_object_refs")
            continue
        unknown = sorted(set(members) - set(references))
        if unknown:
            errors.append(f"{block_id}: members are not placed symbols: {unknown}")
            continue
        if parent is not None and not set(members) <= set(parent["member_object_refs"]):
            errors.append(f"{block_id}: subfunction members must be members of "
                          f"{parent['block_id']}")
            continue
        anchor = entry.get("anchor_object_ref")
        if parent is not None:
            anchor = anchor or parent["anchor_object_ref"]
            if anchor != parent["anchor_object_ref"]:
                errors.append(f"{block_id}: subfunction anchor must equal the parent anchor")
                continue
        elif anchor is None:
            suffix = block_id.split(".", 1)[-1].lower()
            matches = [member for member in members if references[member].lower() == suffix]
            anchor = matches[0] if len(matches) == 1 else None
        if parent is None and anchor not in members:
            errors.append(f"{block_id}: anchor_object_ref {anchor} is not a member; set "
                          "anchor_object_ref to a member, or name the block after its anchor "
                          "(block.u1 defaults to object.U1)")
            continue
        try:
            scope = semantic_block_rigid_scope(
                schematic, block_id, [references[member] for member in members],
                member_source=source, parent_scope=parent["rigid_scope"] if parent else None)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        relations = [{
            "kind": "decoupling_service", "relation_id": item["relation_id"],
            "provider_object_refs": [item["provider"]["component_ref"]],
            "served_object_ref": item["consumer"]["component_ref"],
            "served_pins": list(item["consumer"].get("power_pins", [])), "rail": item["rail"],
        } for item in decoupling if (item.get("provider") or {}).get("component_ref") in members]
        block = {
            "block_id": block_id, "kind": entry["kind"],
            # A subfunction lists only its dependent parts; it inherits the parent's anchor.
            "member_object_refs": ([anchor, *sorted(set(members) - {anchor})] if parent is None
                                   else sorted(set(members))),
            "anchor_object_ref": anchor,
            "anchor_kind": parent["anchor_kind"] if parent else entry["anchor_kind"],
            "parent_block_id": parent["block_id"] if parent else None,
            "block_level": level,
            "service_relations": [*relations, *entry.get("service_relations", [])],
            "relation_refs": [relation["relation_id"] for relation in relations],
            "rigid_scope": scope,
            "confidence": entry.get("confidence", "high"),
        }
        for key in ("presentation", "source_refs", "user_confirmed"):
            if key in entry:
                block[key] = entry[key]
        blocks[block_id] = block
    # A free text or frame inside two top-level blocks' bounds goes to the nearer one; a
    # subfunction keeps only what its parent still owns.
    settled = settle_shared_free_graphics(schematic, {
        block_id: block["rigid_scope"] for block_id, block in blocks.items()
        if block["block_level"] == "top_level"})
    for block in blocks.values():
        parent = blocks.get(str(block.get("parent_block_id")))
        if parent is None:
            continue
        for kind in ("owned_texts", "owned_rectangles"):
            if kind not in block["rigid_scope"]:
                continue
            kept = {entry["uuid"] for entry in parent["rigid_scope"].get(kind, [])}
            block["rigid_scope"][kind] = [entry for entry in block["rigid_scope"][kind]
                                          if entry["uuid"] in kept]
    if errors:
        raise ValueError("derive-blocks: " + "; ".join(errors))
    manifest["items"] = [item for item in manifest.get("items", [])
                         if not _is_functional_block(item)] + list(blocks.values())
    write(manifest_path, manifest)
    closed = close_scopes(staging, list(BLOCK_SCOPES))
    return {
        "blocks": [{"block_id": block["block_id"], "member_count": len(block["member_object_refs"]),
                    "power_symbols": len(block["rigid_scope"]["owned_power_symbols"]),
                    "boundary_nets": [net["name"] for net in block["rigid_scope"]["boundary_nets"]],
                    "member_source": block["rigid_scope"]["provenance"]["member_source"]}
                   for block in blocks.values()],
        "unpartitioned_references": partition["unpartitioned_references"] if stage4 else [],
        "mechanical_references": partition["mechanical_references"],
        "unclaimed_stage4_blocks": [] if generated else unclaimed,
        "settled_shared_graphics": settled,
        **closed,
    }


def derive_blocks_command(args: argparse.Namespace) -> int:
    report = derive_blocks(Path(args.staging).expanduser().resolve(),
                           load(Path(args.block_intent).expanduser().resolve()))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def validate_staging(staging: Path) -> tuple[dict, list[str]]:
    handoff_path = staging / "handoff.json"
    handoff = load(handoff_path)
    errors: list[str] = []
    if handoff.get("schema_version") != "sch_semantic_analysis_handoff.v1":
        errors.append("unsupported semantic handoff schema")
    analysis_id = handoff.get("analysis_id")
    if not analysis_id or staging.name != analysis_id:
        errors.append("analysis_id must equal staging directory name")
    root = staging.parents[2]
    project = handoff.get("project", {})
    schematic = (root / str(project.get("schematic_path", ""))).resolve()
    if not under(schematic, root) or not schematic.is_file():
        errors.append("semantic source schematic is missing or unsafe")
    else:
        expected = project.get("semantic_core_schematic_sha256") or project.get("schematic_sha256")
        if expected != schematic_snapshot_sha256(schematic):
            errors.append("semantic source schematic hash is stale")
    confirmation_hash = handoff.get("confirmation_state_sha256")
    if not isinstance(confirmation_hash, str) or not confirmation_hash:
        errors.append("confirmation_state_sha256 is required")
    projection = handoff.get("confirmation_state_projection")
    dependencies = handoff.get("confirmation_partition_dependencies")
    if projection is not None:
        if not isinstance(projection, dict) or projection.get("schema_version") != CONFIRMATION_PROJECTION_SCHEMA:
            errors.append("confirmation_state_projection has an unsupported schema")
        elif not isinstance(projection.get("items"), list):
            errors.append("confirmation_state_projection.items must be an array")
        else:
            try:
                # The stored document is already a projection; re-projecting it as queue items
                # would drop every decision.option_id.
                projection_hash = confirmation_projection_sha256(projection)
            except ValueError as exc:
                errors.append(f"confirmation_state_projection is invalid: {exc}")
            else:
                if projection_hash != confirmation_hash:
                    errors.append("confirmation_state_projection hash does not match confirmation_state_sha256")
    if dependencies is not None:
        if not isinstance(dependencies, dict) or not isinstance(dependencies.get("partitions"), dict):
            errors.append("confirmation_partition_dependencies must contain partitions")
        else:
            missing = sorted(set(SEMANTIC_CONFIRMATION_PARTITIONS) - set(dependencies["partitions"]))
            if missing:
                errors.append("confirmation_partition_dependencies missing: " + ", ".join(missing))
            unassigned = dependencies.get("unassigned_confirmation_ids", [])
            if (not isinstance(unassigned, list)
                    or any(not isinstance(item, str) or not item for item in unassigned)):
                errors.append("confirmation_partition_dependencies.unassigned_confirmation_ids must be a string array")
            for partition_id in SEMANTIC_CONFIRMATION_PARTITIONS:
                entry = dependencies["partitions"].get(partition_id)
                if not isinstance(entry, dict):
                    continue
                ids = entry.get("confirmation_ids")
                input_hashes = entry.get("input_hashes")
                if (not isinstance(ids, list)
                        or any(not isinstance(item, str) or not item for item in ids)
                        or len(set(ids)) != len(ids)
                        or not isinstance(input_hashes, dict)
                        or any(identifier not in input_hashes for identifier in ids)):
                    errors.append(
                        f"confirmation_partition_dependencies.{partition_id} has invalid ids/input_hashes"
                    )
    artifacts = []
    for kind, schema in ARTIFACTS.items():
        path = staging / f"{kind}.json"
        if not path.is_file():
            errors.append(f"missing required semantic artifact: {kind}")
            continue
        document = load(path)
        if document.get("schema_version") != schema:
            errors.append(f"{kind}.json must use {schema}, not "
                          f"{document.get('schema_version')!r}")
        else:
            # The published JSON Schema is the contract; publication enforces the same check.
            errors.extend(f"{kind}.json: {error}"
                          for error in semantic_artifact_schema_errors(kind, document))
        if kind == "semantic_manifest":
            # Report presentation-contract errors in the same pass as schema errors.
            errors.extend(f"semantic presentation contract invalid: {error}" for error in
                          compile_semantic_presentation_contract(document)["errors"])
        artifacts.append({"kind": kind, "path": path.name, "sha256": sha256(path),
                          "schema_version": schema})
    coverage_path = staging / "coverage.json"
    coverage = load(coverage_path) if coverage_path.is_file() else {}
    handoff["coverage"] = {
        key: coverage.get(key, [] if key != "status" else "partial")
        for key in (
            "status", "covered_scopes", "degraded_scopes",
            "blocked_scopes", "unresolved_items",
        )
    }
    # Enforce here exactly what the publisher enforces. coverage.v2 already declares these as
    # string arrays; skipping the check locally only moved the failure to publication time.
    for key in ("covered_scopes", "degraded_scopes", "blocked_scopes", "unresolved_items"):
        value = handoff["coverage"].get(key)
        if (not isinstance(value, list)
                or any(not isinstance(item, str) or not item for item in value)):
            errors.append(f"coverage.{key} must be a string array")
        elif len(set(value)) != len(value):
            errors.append(f"coverage.{key} repeats an entry")
    serial = coverage.get("recovered_serially", [])
    recorded = {scope for key in ("covered_scopes", "degraded_scopes", "blocked_scopes")
                for scope in coverage.get(key, []) if isinstance(scope, str)}
    if isinstance(serial, list):
        for scope in serial:
            if scope not in recorded:
                errors.append(f"coverage.recovered_serially {scope!r} is not a covered, degraded "
                              "or blocked scope")
    readiness, readiness_errors = coverage_readiness(coverage)
    handoff["coverage"]["readiness"] = readiness
    errors.extend(readiness_errors)
    object_refs = load(staging / "object_refs.json").get("items", []) if (staging / "object_refs.json").is_file() else []
    source_refs = load(staging / "source_refs.json").get("items", []) if (staging / "source_refs.json").is_file() else []
    object_ids = {item.get("object_ref_id") for item in object_refs if isinstance(item, dict)}
    source_ids = {item.get("source_id") for item in source_refs if isinstance(item, dict)}
    referenced_objects: set[str] = set()
    referenced_sources: set[str] = set()
    def collect_refs(value: object, key: str | None = None) -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                collect_refs(child, child_key)
        elif isinstance(value, list):
            for child in value: collect_refs(child, key)
        elif isinstance(value, str):
            if key in {"object_ref_id", "component_ref", "object_refs", "member_object_refs", "objects"} and value.startswith("object."):
                referenced_objects.add(value)
            if key in {"source_ref", "source_refs"} and value.startswith("source."):
                referenced_sources.add(value)
    for kind in ("semantic_manifest", "constraint_set", "footprint_assignment", "pcb_guidance",
                 "component_roles"):
        path = staging / f"{kind}.json"
        if path.is_file(): collect_refs(load(path))
    for identifier in sorted(referenced_objects - object_ids):
        errors.append(f"unresolved semantic object ref: {identifier}")
    for identifier in sorted(referenced_sources - source_ids):
        errors.append(f"unresolved semantic source ref: {identifier}")
    analysis_errors = staging / "analysis_errors.json"
    items = load(analysis_errors).get("items", []) if analysis_errors.is_file() else []
    if items:
        handoff["state"] = "failed"
    elif coverage.get("status") == "blocked":
        handoff["state"] = "blocked"
    elif (not errors and coverage.get("status") == "complete" and readiness.get("schematic_ready")
          and readiness.get("pcb_ready")):
        handoff["state"] = "ready"
    else:
        handoff["state"] = "partial"
    if handoff["state"] == "ready":
        for index, item in enumerate(object_refs):
            if isinstance(item, dict) and item.get("binding_status") != "unique":
                errors.append(f"ready semantic object binding is not unique: items[{index}]")
    handoff["artifacts"] = artifacts
    if not errors:
        # The CLI and MCP publication path deliberately share the same closure validator.  Use a
        # sibling temporary manifest so relative artifact paths resolve exactly as they will after
        # publication, without mutating the caller's handoff during `validate`.
        temporary = staging / f".handoff.validation.{uuid.uuid4().hex}.json"
        try:
            write(temporary, handoff)
            inspect_semantic_analysis_handoff(
                schematic, temporary, verify_current_circuit=False,
            )
            # validate_and_publish_semantic_handoff also runs the source-evidence closure; run it
            # here too so that `validate` passing means the MCP publish gate will not reject it.
            closure = validate_source_evidence_closure_file(
                schematic_path=schematic, semantic_handoff_path=temporary,
            )
            errors.extend(
                f"source evidence closure: {item.get('error_code')} at {item.get('field_path')}"
                + (f": {item['received']!r}" if item.get("received") not in (None, "", []) else "")
                for item in closure.get("findings", []) if isinstance(item, dict)
            )
        except (ValueError, KicadAutoError) as exc:
            errors.append(str(exc))
        finally:
            temporary.unlink(missing_ok=True)
    if errors and handoff["state"] == "ready":
        handoff["state"] = "partial"
    return handoff, errors


def validate(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    handoff, errors = validate_staging(staging)
    print(json.dumps({"ok": not errors, "errors": errors, "handoff": handoff}, ensure_ascii=False, indent=2))
    return 0 if not errors else 2


def record_projection(staging: Path, root: Path, handoff: dict) -> None:
    """Bind the analysed circuit's projection: the circuit identity every freshness check uses.

    ``validate_staging`` has already proved the schematic is still at the analysed bytes.
    """
    project = handoff["project"]
    schematic = (root / project["schematic_path"]).resolve()
    try:
        data = projection_bytes(schematic_projection(schematic))
    except Exception as exc:  # noqa: BLE001 - surfaced as a publish error
        raise ValueError(f"cannot project the analysed schematic: {exc}") from exc
    write_bytes_atomic(staging / PROJECTION_FILE, data)
    project["schematic_projection_sha256"] = sha256_ref(data)


def publish(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    handoff, errors = validate_staging(staging)
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, ensure_ascii=False), file=sys.stderr)
        return 2
    root = staging.parents[2]
    record_projection(staging, root, handoff)
    write(staging / "handoff.json", handoff)
    destination = root / ".kicad-auto" / "design-data" / "semantics" / handoff["analysis_id"]
    if destination.exists():
        raise ValueError("published semantic analysis already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.replace(staging, destination)
    print(destination / "handoff.json")
    return 0


def bind_file(staging: Path, handoff: dict, kind: str, source: Path, *, recover: bool = False) -> Path:
    """Retain exactly the bytes consumed; staging artifacts already have a bundle path."""
    if not kind or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_." for c in kind):
        raise ValueError("input kind must contain only lowercase letters, digits, underscore or dot")
    data = source.read_bytes()
    digest = sha256_ref(data)
    hashes = handoff.setdefault("input_hashes", {})
    if not recover and kind in hashes and hashes[kind] != digest:
        raise ValueError(f"input kind is already bound to a different artifact: {kind}")
    if recover and source.parent == staging and source.name in {f"{k}.json" for k in ARTIFACTS}:
        target = source
    else:
        target = staging / "inputs" / f"{kind}-{digest[7:]}{source.suffix}"
        write_bytes_atomic(target, data)
    handoff.setdefault("bound_inputs", {})[kind] = str(target.relative_to(staging))
    hashes[kind] = digest
    return target


def bind_input(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    handoff = load(staging / "handoff.json")
    kind = args.kind.strip()
    bind_file(staging, handoff, kind, Path(args.artifact).expanduser().resolve())
    write(staging / "handoff.json", handoff)
    digest = handoff["input_hashes"][kind]
    print(json.dumps({"kind": kind, "sha256": digest}, ensure_ascii=False, indent=2))
    return 0


def referenced_object_ids(handoff_path: Path, handoff: dict) -> set[str]:
    """Every object the handoff's object_refs list or its other artifacts name.

    `rebind_semantic_handoff` requires a binding for each object_refs row, so the receipt covers
    them all and can be passed to it unchanged.
    """
    result: set[str] = set()
    for artifact in handoff.get("artifacts", []):
        if not isinstance(artifact, dict):
            continue
        kind = artifact.get("kind")
        if kind == "object_refs":
            document = load((handoff_path.parent / artifact["path"]).resolve())
            result.update(str(item["object_ref_id"]) for item in document.get("items", [])
                          if isinstance(item, dict) and item.get("object_ref_id"))
        elif kind in {"semantic_manifest", "constraint_set", "footprint_assignment", "pcb_guidance",
                      "component_roles"}:
            collect_object_ids(load((handoff_path.parent / artifact["path"]).resolve()), result)
    return result


def bind_final(args: argparse.Namespace) -> int:
    handoff_path = Path(args.handoff).expanduser().resolve()
    handoff = load(handoff_path)
    schematic = Path(args.schematic).expanduser().resolve()
    if args.object_refs:
        rows = load(Path(args.object_refs).expanduser().resolve()).get("items", [])
    else:
        rows = snapshot_object_refs(schematic)
    receipt = object_binding_receipt(
        analysis_id=handoff.get("analysis_id"), handoff_path=handoff_path, schematic=schematic,
        rows=rows, required_ids=referenced_object_ids(handoff_path, handoff),
    )
    write(Path(args.output).expanduser().resolve(), receipt)
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0


def find_source_record(root: Path, source_id: str) -> Path:
    """The persisted ``source.json`` of one source, project-private or materialized public."""
    sources = root / ".kicad-auto" / "sources"
    if source_id.startswith("source.private."):
        digest = source_id.removeprefix("source.private.")
        candidate = sources / "private" / "sha256" / digest[:2] / digest / "source.json"
    else:
        candidate = sources / source_id / "source.json"
    if not candidate.is_file():
        raise ValueError(f"no persisted source record for {source_id}; persist it with "
                         "sch-generation scripts/source_store.py first")
    return candidate


def persisted_source_file(root: Path, local_path: str) -> Path | None:
    """The file behind a source record's project-relative ``local_path``, or None.

    The path itself must lie inside the project.  ``source_store.py materialize`` writes a public
    source as a symlink into the global library blob store (``project_materialization:
    "symlink"``), so a symlink is followed only into that store; the caller still verifies the
    recorded hash on the target bytes.
    """
    if not local_path:
        return None
    lexical = Path(os.path.normpath(root / local_path))
    if not under(lexical.parent, root):
        return None
    target = lexical.resolve()
    if not target.is_file():
        return None
    if lexical.is_symlink() and not under(target, root):
        if not under(target, global_library_root() / "blobs"):
            return None
    elif not under(target, root):
        return None
    return target


def add_source(args: argparse.Namespace) -> int:
    """Copy one persisted source record into the staging source_refs.json.

    The row carries the record's own hash and project-relative path, and it is checked against
    the file on disk, so a guidance item can cite it as an ``evidence_refs`` entry.
    """
    staging = Path(args.staging).expanduser().resolve()
    root = staging.parents[2]
    record = load(find_source_record(root, args.source_id))
    if record.get("source_id") != args.source_id:
        raise ValueError("source record does not carry the requested source_id")
    local = persisted_source_file(root, str(record.get("local_path") or ""))
    if local is None or sha256(local) != record.get("sha256"):
        raise ValueError(f"persisted source file is missing or changed: {args.source_id}")
    row = {key: record[key] for key in (
        "source_id", "kind", "title", "mpn", "manufacturer", "revision", "local_path", "sha256",
        "visibility", "acquired_at", "original_url",
    ) if record.get(key) not in (None, "")}
    if args.provenance:
        row["provenance"] = args.provenance
    path = staging / "source_refs.json"
    document = load(path) if path.is_file() else artifact_document("source_refs", "")
    items = document.setdefault("items", [])
    existing = next((item for item in items if isinstance(item, dict)
                     and item.get("source_id") == args.source_id), None)
    if existing is not None and existing.get("sha256") != row["sha256"]:
        raise ValueError(f"source_refs.json already binds {args.source_id} to another hash")
    if existing is None:
        items.append(row)
    else:
        existing.update(row)
    write(path, document)
    evidence = {"source_ref": row["source_id"], "source_sha256": row["sha256"], "source_page": 1,
                "section": "<section of the source>", "confidence": "high",
                "provenance": args.provenance or "source"}
    print(json.dumps({"source_ref": row, "evidence_ref_template": evidence},
                     ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("init")
    command.add_argument("--project-root", required=True)
    command.add_argument("--schematic", required=True)
    command.add_argument("--analysis-id")
    command.add_argument("--mode", choices=("generated", "imported"), default="imported")
    command.add_argument(
        "--confirmation-state-sha256",
        help="normalized confirmation projection hash; computed from the queue when it exists, "
             "otherwise defaults to the empty projection " + EMPTY_CONFIRMATION_STATE_SHA256,
    )
    command.add_argument(
        "--confirmation-state-json",
        help="optional confirmation queue path; defaults to .kicad-auto/confirmations/items.json",
    )
    command.set_defaults(func=init)
    for name in ("validate", "publish"):
        command = commands.add_parser(name)
        command.add_argument("--staging", required=True)
        command.set_defaults(func=validate if name == "validate" else publish)
    command = commands.add_parser("bind-input")
    command.add_argument("--staging", required=True)
    command.add_argument(
        "--kind", required=True,
        help=(
            "input hash key; generated mode requires all of: "
            + ", ".join(GENERATED_REQUIRED_INPUTS)
        ),
    )
    command.add_argument("--artifact", required=True)
    command.set_defaults(func=bind_input)
    command = commands.add_parser(
        "compile-generated",
        help="seed staging from fresh generation artifacts, derive decoupling relations and the "
             "power tree from the connectivity contract, and report gap scopes",
    )
    command.add_argument("--staging", required=True)
    command.add_argument("--generation-staging", required=True)
    command.add_argument("--block-intent",
                         help="semantic_block_intent.v1 JSON; also runs derive-blocks")
    command.set_defaults(func=compile_generated)
    command = commands.add_parser(
        "derive-blocks",
        help="write every functional block from semantic_block_intent.v1: members from the "
             "Stage 4 partition (or the intent), rigid scopes, boundary ports/nets and "
             "decoupling service relations from the schematic",
    )
    command.add_argument("--staging", required=True)
    command.add_argument("--block-intent", required=True,
                         help="semantic_block_intent.v1 JSON (references/schemas)")
    command.set_defaults(func=derive_blocks_command)
    command = commands.add_parser(
        "close-scopes",
        help="mark recovered scopes covered in coverage.json and recompute readiness",
    )
    command.add_argument("--staging", required=True)
    command.add_argument("--scope", action="append", required=True)
    command.add_argument("--recovered-serially", action="store_true",
                         help="also record the scopes in coverage.recovered_serially")
    command.set_defaults(func=close_scopes_command)
    command = commands.add_parser("bind-final")
    command.add_argument("--handoff", required=True)
    command.add_argument("--schematic", required=True)
    command.add_argument(
        "--object-refs",
        help="semantic_object_refs.v1 rows to bind; defaults to the schematic snapshot "
             "(object.<reference> IDs)",
    )
    command.add_argument("--output", required=True)
    command.set_defaults(func=bind_final)
    command = commands.add_parser(
        "add-source", help="add a persisted source record (e.g. a user_confirmation) to source_refs",
    )
    command.add_argument("--staging", required=True)
    command.add_argument("--source-id", required=True)
    command.add_argument(
        "--provenance", choices=("datasheet", "source", "user_confirmed", "organization_profile"),
        help="provenance stored on the row; user_confirmation sources use user_confirmed",
    )
    command.set_defaults(func=add_source)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
