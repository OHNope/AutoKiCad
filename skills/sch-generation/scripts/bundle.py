#!/usr/bin/env python3
"""Create, validate, and atomically publish sch-generation handoff bundles."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import uuid
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    file_sha256 as sha256, write_json_atomic, read_json_object as load, is_within as under,
    generate_netlist, handoff_circuit_status, derive_object_binding_receipt, ELECTRICAL_LAYERS, PHASES, complete_phase,
    phase_token_sha256, validate_generation_id, workflow_state_path as generation_workflow_path,
    validate_power_tree,
)

from bundle_finalize import (  # noqa: E402
    merged_object_refs,
    normalize_semantic_compatibility,
    semantic_documents,
    valid_persisted_source_path,
    validate_verification_receipt as _validate_verification_receipt,
)
from bundle_contract import (  # noqa: E402
    build_explanation,
    load_schema,
    public_contract,
)
from confirmation import confirmation_state_sha256  # noqa: E402
from footprint_assignment import (  # noqa: E402
    add_assign_footprint_parser,
    load_object_refs,
    validate_footprint_assignment_artifact,
)
from report_builder import build_report, export_reports, git_location  # noqa: E402

ARTIFACTS = {
    "generation_report": "sch_generation_report.v1",
    "project_spec": "project_spec.v1",
    "topology_spec": "topology_spec.v1",
    "semantic_manifest": "semantic_manifest.v1",
    "constraint_set": "constraint_set.v1",
    "source_refs": "source_refs.v1",
    "footprint_assignment": "footprint_assignment.v1",
    "parameter_results": "parameter_results.v1",
    "confidence_annotations": "confidence_annotations.v1",
    "generation_errors": "generation_errors.v1",
    "object_refs": "object_refs.v1",
    "placement_analysis_evidence": "placement_analysis_evidence.v1",
}
CHECKS = (
    "save_ok", "reopen_ok", "parse_ok", "netlist_ok", "object_remap_ok",
    "erc_ok", "static_integrity_ok", "native_format_ok", "presentation_ok",
    "library_resolution_ok", "footprint_contracts_ok", "grid_integrity_ok",
    "required_pin_closure_ok", "semantic_handoff_ready", "gui_state_not_conflicting",
)
# Must match the functional_block kind enum of sch-semantic-analysis semantic_manifest.v1.
SEMANTIC_BLOCK_KINDS = {
    "power_regulator", "power_input", "mcu_minimum_system", "decoupling", "reset_boot",
    "usb_c_sink_native_usb", "esd_protection", "test_points", "external_interface",
    "storage_interface", "can_transceiver", "motor_driver",
}
PRIMARY_ANCHOR_KINDS = {
    "ic", "mcu", "soc", "module", "power_converter", "ldo", "external_interface_connector",
    "user_confirmed",
}
BLOCK_LEVELS = {"top_level", "subfunction"}
DECOUPLING_DEFERRED_CHECKS = ("distance", "loop_area", "layer", "ground_via", "return_path")
DECOUPLING_PROVENANCE = {"sch_generation", "user_confirmed", "import_inferred", "organization_profile"}
CONFIDENCE_LEVELS = {"high", "medium", "low"}
SEMANTIC_ARTIFACT_KINDS = {
    "semantic_manifest", "object_refs", "source_refs", "constraint_set",
    "footprint_assignment", "confidence_annotations", "pcb_guidance", "coverage",
    "analysis_errors",
}
GENERATED_SEMANTIC_INPUTS = (
    "project_spec", "parameter_results", "connectivity_contract", "source_refs",
    "footprint_assignment", "placement_analysis_evidence",
)
RECEIPT_PROVED_CHECKS = set(CHECKS) - {"object_remap_ok"}


class ValidationErrors(ValueError):
    """A fail-closed refusal that carries every validation error string separately."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def validate_verification_receipt(receipt: dict, schematic_hash: str,
                                  topology_fingerprint: str,
                                  semantic_handoff_sha256: str) -> list[str]:
    return _validate_verification_receipt(
        receipt, schematic_hash, topology_fingerprint,
        semantic_handoff_sha256, RECEIPT_PROVED_CHECKS,
    )


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def semantic_circuit_binding(schematic: Path, handoff_path: Path, handoff: dict) -> tuple[str, str]:
    """Prove the semantic handoff analysed this schematic's circuit.

    Returns the handoff's projection hash and the schematic's netlist topology, which remains the
    generation's own circuit identity for its verification receipts.
    """
    status = handoff_circuit_status(schematic, handoff_path, handoff.get("project", {}))
    if not status["equivalent"]:
        raise ValueError("semantic handoff does not match the schematic's circuit: " + (
            status.get("reason") or ", ".join(layer for layer in status["diff"]["changed_layers"]
                                              if layer in ELECTRICAL_LAYERS)))
    return (handoff["project"]["schematic_projection_sha256"],
            generate_netlist(schematic)["topology_fingerprint"])


def artifact_path(staging: Path, kind: str) -> Path:
    return staging / f"{kind}.json"


def nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def bound_generation_workflow(staging: Path, manifest: dict) -> dict:
    root = (staging / manifest.get("project", {}).get("project_root", "")).resolve()
    schematic = (root / manifest.get("project", {}).get("schematic_path", "")).resolve()
    path = generation_workflow_path(schematic)
    if not path.is_file():
        raise ValueError("bound schematic generation workflow is missing")
    workflow = load(path)
    if workflow.get("schema_version") != "schematic_generation_workflow.v1":
        raise ValueError("bound schematic generation workflow schema is unsupported")
    if workflow.get("generation_id") != manifest.get("generation_id"):
        raise ValueError("workflow generation_id does not match staging")
    bound_staging = Path(str(workflow.get("generation_staging", ""))).expanduser().resolve()
    if bound_staging != staging.resolve():
        raise ValueError("workflow is not bound to this canonical generation staging")
    return workflow


def workflow_artifact_path(staging: Path, manifest: dict, kind: str) -> Path:
    workflow = bound_generation_workflow(staging, manifest)
    snapshots = [
        receipt.get("output_snapshot", {})
        for receipt in reversed(workflow.get("receipts", []))
        if isinstance(receipt, dict)
    ]
    snapshots.insert(0, workflow.get("phase_input", {}))
    for snapshot in snapshots:
        for artifact in snapshot.get("artifacts", []) if isinstance(snapshot, dict) else []:
            if isinstance(artifact, dict) and artifact.get("kind") == kind:
                path = Path(str(artifact.get("path", ""))).expanduser().resolve()
                if not path.is_file() or sha256(path) != artifact.get("sha256"):
                    raise ValueError(f"workflow artifact is missing or hash-mismatched: {kind}")
                return path
    raise ValueError(f"workflow artifact chain does not contain {kind}")


def validate_publish_phase(schematic: Path, phase_token: str | None,
                           staging: Path | None = None,
                           semantic_handoff_sha256: str | None = None) -> tuple[Path | None, list[str]]:
    """Require an active hard-state workflow at immutable_publish and its current token."""
    path = generation_workflow_path(schematic)
    if not path.exists():
        return None, ["candidate_ready publication requires the schematic generation workflow"]
    errors: list[str] = []
    workflow = load(path)
    expected_phases = list(PHASES[:-1])
    if workflow.get("schema_version") != "schematic_generation_workflow.v1":
        errors.append("unsupported schematic generation workflow state")
    bound_staging = Path(str(workflow.get("generation_staging", ""))).resolve()
    if staging is not None and bound_staging != staging.resolve():
        errors.append("hard-state workflow is not bound to this canonical generation staging")
    if workflow.get("phase") != "immutable_publish" or workflow.get("status") != "active":
        errors.append("hard-state workflow has not reached immutable_publish")
    if not phase_token or phase_token_sha256(phase_token) != workflow.get("phase_token_sha256"):
        errors.append("missing, stale or invalid immutable_publish phase token")
    phases = [item.get("phase") for item in workflow.get("receipts", [])]
    if phases != expected_phases:
        errors.append("hard-state workflow receipt chain is incomplete or out of order")
    current_hash = sha256(schematic) if schematic.is_file() else None
    if workflow.get("phase_input", {}).get("schematic_sha256") != current_hash:
        errors.append("immutable_publish phase input snapshot is stale")
    verification_receipts = [
        item for item in workflow.get("receipts", [])
        if item.get("phase") == "erc_static_roundtrip"
    ]
    references: list[dict] = []
    if len(verification_receipts) != 1:
        errors.append("hard-state workflow requires one final verification receipt")
    else:
        references = verification_receipts[0].get("output_snapshot", {}).get("artifacts", [])
        matches = [item for item in references if item.get("kind") == "verification_receipt"]
        if len(matches) != 1:
            errors.append("hard-state workflow requires one verification_receipt artifact")
        else:
            receipt_path = Path(str(matches[0].get("path", ""))).expanduser().resolve()
            if not receipt_path.is_file() or sha256(receipt_path) != matches[0].get("sha256"):
                errors.append("workflow verification_receipt artifact is missing or stale")
            else:
                receipt = load(receipt_path)
                if receipt.get("semantic_handoff_sha256") != semantic_handoff_sha256:
                    errors.append("verification receipt semantic handoff hash mismatch")
        closure_matches = [
            item for item in references if item.get("kind") == "evidence_closure_receipt"
        ]
        if len(closure_matches) != 1:
            errors.append("hard-state workflow requires one evidence_closure_receipt artifact")
        else:
            closure_path = Path(str(closure_matches[0].get("path", ""))).expanduser().resolve()
            if (not closure_path.is_file()
                    or sha256(closure_path) != closure_matches[0].get("sha256")):
                errors.append("workflow evidence_closure_receipt artifact is missing or stale")
            else:
                closure = load(closure_path)
                if closure.get("status") != "passed" or closure.get("gate_passed") is not True:
                    errors.append("workflow evidence closure did not pass")
                semantic_binding = closure.get("semantic_handoff", {})
                if (not isinstance(semantic_binding, dict)
                        or semantic_binding.get("sha256") != semantic_handoff_sha256):
                    errors.append("evidence closure semantic handoff hash mismatch")
                if closure.get("schematic_sha256") != current_hash:
                    errors.append("evidence closure schematic snapshot is stale")
    return path, errors


def validate_semantic_handoff(manifest: dict, root: Path, schematic_hash: str,
                              placement_hash: str, state: str) -> list[str]:
    """Validate the projection-bound semantic core and its artifact closure."""
    errors: list[str] = []
    reference = manifest.get("semantic_analysis")
    if not isinstance(reference, dict):
        return ["fresh semantic_analysis handoff reference is required"]
    relative_path = reference.get("handoff_path")
    if not nonempty_string(relative_path):
        return ["semantic_analysis.handoff_path is required"]
    handoff_path = (root / relative_path).resolve()
    if not under(handoff_path, root) or not handoff_path.is_file():
        return ["semantic_analysis handoff path is missing or unsafe"]
    if sha256(handoff_path) != reference.get("handoff_sha256"):
        errors.append("semantic_analysis handoff hash mismatch")
        return errors
    handoff = load(handoff_path)
    if handoff.get("schema_version") != "sch_semantic_analysis_handoff.v1":
        errors.append("semantic_analysis handoff schema is unsupported")
    if handoff.get("analysis_id") != reference.get("analysis_id"):
        errors.append("semantic_analysis analysis_id mismatch")
    semantic_state = handoff.get("state")
    semantic_coverage = handoff.get("coverage", {})
    semantic_readiness = semantic_coverage.get("readiness", {})
    schematic_ready = semantic_readiness.get("schematic_ready") is True
    if state == "candidate_ready" and not schematic_ready:
        errors.append("candidate_ready requires a schematic_ready semantic_analysis handoff")
    if state == "partial" and semantic_state not in {"ready", "partial"}:
        errors.append("partial generation requires a ready or partial semantic_analysis handoff")
    project = handoff.get("project", {})
    core_hash = project.get("semantic_core_schematic_sha256") or project.get("schematic_sha256")
    if not nonempty_string(core_hash):
        errors.append("semantic_analysis handoff does not bind its topology snapshot")
    if not nonempty_string(project.get("schematic_projection_sha256")):
        errors.append("semantic_analysis handoff does not bind a schematic projection")
    input_hashes = handoff.get("input_hashes", {})
    if input_hashes.get("placement_analysis_evidence") != placement_hash:
        errors.append("semantic_analysis handoff does not bind placement analysis evidence")
    if not nonempty_string(handoff.get("confirmation_state_sha256")):
        errors.append("semantic_analysis handoff does not bind confirmation state")
    confirmation_path = root / ".kicad-auto" / "confirmations" / "items.json"
    if confirmation_path.is_file():
        try:
            current_confirmation_hash = confirmation_state_sha256(load(confirmation_path))
        except (OSError, ValueError, json.JSONDecodeError):
            errors.append("semantic_analysis confirmation queue is unreadable")
        else:
            if handoff.get("confirmation_state_sha256") != current_confirmation_hash:
                errors.append("semantic_analysis confirmation state is stale")
    artifacts = handoff.get("artifacts", [])
    if not isinstance(artifacts, list):
        errors.append("semantic_analysis artifacts must be an array")
        artifacts = []
    present_kinds = {artifact.get("kind") for artifact in artifacts if isinstance(artifact, dict)}
    missing_kinds = sorted(SEMANTIC_ARTIFACT_KINDS - present_kinds)
    if missing_kinds:
        errors.append(f"semantic_analysis handoff missing required artifacts: {', '.join(missing_kinds)}")
    for artifact in artifacts:
        if not isinstance(artifact, dict) or not nonempty_string(artifact.get("path")):
            errors.append("semantic_analysis artifact reference is invalid")
            continue
        artifact_value = Path(artifact["path"])
        if artifact_value.is_absolute():
            errors.append(f"semantic_analysis artifact is missing or unsafe: {artifact.get('kind')}")
            continue
        candidates = [(handoff_path.parent / artifact_value).resolve(), (root / artifact_value).resolve()]
        path = next((candidate for candidate in candidates if under(candidate, root) and candidate.is_file()), None)
        if path is None:
            errors.append(f"semantic_analysis artifact is missing or unsafe: {artifact.get('kind')}")
        elif sha256(path) != artifact.get("sha256"):
            errors.append(f"semantic_analysis artifact hash mismatch: {artifact.get('kind')}")
    return errors


def validate_object_binding_receipt(manifest: dict, staging: Path, schematic_hash: str) -> list[str]:
    """Validate the post-presentation object rebinding against the final serialized file."""
    errors: list[str] = []
    semantic = manifest.get("semantic_analysis")
    if not isinstance(semantic, dict):
        return ["semantic_analysis handoff reference is required before final object binding"]
    relative = semantic.get("object_binding_receipt_path")
    if not nonempty_string(relative):
        return ["final object_binding_receipt is required"]
    path = (staging / relative).resolve()
    if not under(path, staging) or not path.is_file():
        return ["final object_binding_receipt is missing or unsafe"]
    if sha256(path) != semantic.get("object_binding_receipt_sha256"):
        errors.append("final object_binding_receipt hash mismatch")
        return errors
    receipt = load(path)
    if receipt.get("schema_version") != "object_binding_receipt.v1":
        errors.append("unsupported final object binding receipt schema")
    if receipt.get("analysis_id") != semantic.get("analysis_id"):
        errors.append("final object binding receipt analysis_id mismatch")
    if receipt.get("semantic_handoff_sha256") != semantic.get("handoff_sha256"):
        errors.append("final object binding receipt semantic handoff hash mismatch")
    if receipt.get("schematic_sha256") != schematic_hash:
        errors.append("final object binding receipt is stale for the schematic snapshot")
    bindings = receipt.get("bindings")
    if not isinstance(bindings, list):
        errors.append("final object binding receipt bindings must be an array")
    else:
        identifiers: set[str] = set()
        for index, binding in enumerate(bindings):
            if not isinstance(binding, dict) or not nonempty_string(binding.get("object_ref_id")):
                errors.append(f"final object binding receipt bindings[{index}] is invalid")
                continue
            identifier = binding["object_ref_id"]
            if identifier in identifiers:
                errors.append(f"final object binding receipt has duplicate binding: {identifier}")
            identifiers.add(identifier)
            if binding.get("binding_status") != "unique" or not (binding.get("mcp_ref") or binding.get("uuid")):
                errors.append(f"final object binding is not unique: {identifier}")
        handoff_path = (staging.parents[2] / semantic.get("handoff_path", "")).resolve()
        if handoff_path.is_file():
            handoff = load(handoff_path)
            referenced: set[str] = set()
            def collect(value: object) -> None:
                if isinstance(value, dict):
                    for key, child in value.items():
                        if key in {"object_ref_id", "component_ref"} and isinstance(child, str):
                            referenced.add(child)
                        elif key in {"object_refs", "member_object_refs", "objects"} and isinstance(child, list):
                            referenced.update(entry for entry in child if isinstance(entry, str))
                            for entry in child: collect(entry)
                        else: collect(child)
                elif isinstance(value, list):
                    for child in value: collect(child)
            for artifact in handoff.get("artifacts", []):
                if not isinstance(artifact, dict) or artifact.get("kind") not in {
                    "semantic_manifest", "constraint_set", "footprint_assignment", "pcb_guidance"
                }:
                    continue
                artifact_path = (handoff_path.parent / str(artifact.get("path", ""))).resolve()
                if artifact_path.is_file(): collect(load(artifact_path))
            for missing in sorted(referenced - identifiers):
                errors.append(f"final object binding receipt does not cover semantic object: {missing}")
    return errors


def validate_semantic_manifest(data: dict, object_ids: set[str], source_ids: set[str]) -> list[str]:
    """Validate semantic items and their nested object/source reference closure."""
    errors: list[str] = []
    if data.get("power_tree") is not None:
        power_tree = data.get("power_tree")
        errors.extend(
            f"semantic_manifest.json: {item['json_pointer']}: {item['message']}"
            for item in validate_power_tree(power_tree)
        )
        for rail_index, rail in enumerate(power_tree.get("rails", [])
                                           if isinstance(power_tree, dict) else []):
            refs = rail.get("evidence_refs", []) if isinstance(rail, dict) else []
            for ref in refs:
                if isinstance(ref, str) and ref.startswith("source.") and ref not in source_ids:
                    errors.append(
                        f"semantic_manifest.json: power_tree rail {rail_index} has unresolved source ref {ref}"
                    )
        for bridge_index, bridge in enumerate(power_tree.get("forbidden_bridges", [])
                                               if isinstance(power_tree, dict) else []):
            refs = bridge.get("evidence_refs", []) if isinstance(bridge, dict) else []
            for ref in refs:
                if isinstance(ref, str) and ref.startswith("source.") and ref not in source_ids:
                    errors.append(
                        f"semantic_manifest.json: power_tree forbidden bridge {bridge_index} has unresolved source ref {ref}"
                    )
    seen_ids: set[str] = set()
    relation_ids: set[str] = set()
    block_relation_refs: list[tuple[str, str]] = []
    blocks: list[tuple[str, dict]] = []

    for index, item in enumerate(data.get("items", [])):
        label = f"semantic_manifest.json: items[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{label} must be an object")
            continue
        # semantic_bundle.v1 block records are allowed to omit the legacy
        # generation-only ``kind`` discriminator.  Such records are still
        # unambiguously functional blocks because they carry block_id,
        # anchor_object_ref, and rigid_scope.  Treat the omitted discriminator
        # as the generic MCU/module block for compatibility validation rather
        # than rejecting an otherwise valid semantic handoff.
        kind = item.get("kind")
        if kind is None and nonempty_string(item.get("block_id")):
            kind = "mcu_minimum_system"
        if kind == "decoupling_service":
            relation_id = item.get("relation_id")
            if not nonempty_string(relation_id) or not relation_id.startswith("relation."):
                errors.append(f"{label}: invalid relation_id")
            elif relation_id in seen_ids:
                errors.append(f"{label}: duplicate semantic id {relation_id}")
            else:
                seen_ids.add(relation_id)
                relation_ids.add(relation_id)

            provider = item.get("provider")
            consumer = item.get("consumer")
            if not isinstance(provider, dict):
                errors.append(f"{label}: provider must be an object")
                provider = {}
            if not isinstance(consumer, dict):
                errors.append(f"{label}: consumer must be an object")
                consumer = {}
            provider_ref = provider.get("component_ref")
            consumer_ref = consumer.get("component_ref")
            for field, ref in (("provider.component_ref", provider_ref), ("consumer.component_ref", consumer_ref)):
                if not nonempty_string(ref) or not ref.startswith("object."):
                    errors.append(f"{label}: invalid {field}")
                elif ref not in object_ids:
                    errors.append(f"{label}: unresolved object ref {ref}")
            if provider_ref == consumer_ref and nonempty_string(provider_ref):
                errors.append(f"{label}: provider and consumer must be different components")
            for field in ("power_pin", "ground_pin"):
                if not nonempty_string(provider.get(field)):
                    errors.append(f"{label}: provider.{field} must be a non-empty string")
            power_pins = consumer.get("power_pins")
            if (not isinstance(power_pins, list) or not power_pins or
                    any(not nonempty_string(pin) for pin in power_pins) or len(set(power_pins)) != len(power_pins)):
                errors.append(f"{label}: consumer.power_pins must be a non-empty unique string array")
            if not nonempty_string(item.get("rail")):
                errors.append(f"{label}: rail must be a non-empty string")
            if item.get("provenance") not in DECOUPLING_PROVENANCE:
                errors.append(f"{label}: invalid provenance")
            if item.get("confidence") not in CONFIDENCE_LEVELS:
                errors.append(f"{label}: invalid confidence")
            if not nonempty_string(item.get("constraint_profile_id")):
                errors.append(f"{label}: constraint_profile_id must be a non-empty string")
            evidence_refs = item.get("evidence_refs")
            if (not isinstance(evidence_refs, list) or not evidence_refs or
                    any(not nonempty_string(ref) for ref in evidence_refs) or
                    len(set(evidence_refs)) != len(evidence_refs)):
                errors.append(f"{label}: evidence_refs must be a non-empty unique string array")
            deferred = item.get("deferred_to_pcb")
            if (not isinstance(deferred, list) or any(not isinstance(value, str) for value in deferred) or
                    len(set(deferred)) != len(deferred) or set(deferred) != set(DECOUPLING_DEFERRED_CHECKS)):
                errors.append(f"{label}: deferred_to_pcb must contain all decoupling PCB checks exactly once")
            item_source_refs = item.get("source_refs", [])
            if not isinstance(item_source_refs, list):
                errors.append(f"{label}: source_refs must be an array")
            else:
                if len(set(ref for ref in item_source_refs if isinstance(ref, str))) != len(item_source_refs):
                    errors.append(f"{label}: source_refs must be unique strings")
                for ref in item_source_refs:
                    if not nonempty_string(ref) or not ref.startswith("source."):
                        errors.append(f"{label}: invalid source ref {ref}")
                    elif ref not in source_ids:
                        errors.append(f"{label}: unresolved source ref {ref}")
        elif kind in SEMANTIC_BLOCK_KINDS:
            block_id = item.get("block_id")
            if not nonempty_string(block_id):
                errors.append(f"{label}: block_id must be a non-empty string")
            elif block_id in seen_ids:
                errors.append(f"{label}: duplicate semantic id {block_id}")
            else:
                seen_ids.add(block_id)
                blocks.append((block_id, item))
            members = item.get("member_object_refs")
            if (not isinstance(members, list) or not members or
                    any(not nonempty_string(ref) for ref in members) or len(set(members)) != len(members)):
                errors.append(f"{label}: member_object_refs must be a non-empty unique string array")
            else:
                for ref in members:
                    if not ref.startswith("object."):
                        errors.append(f"{label}: invalid object ref {ref}")
                    elif ref not in object_ids:
                        errors.append(f"{label}: unresolved object ref {ref}")
            scope = item.get("rigid_scope")
            if not isinstance(scope, dict) or scope.get("schema_version") != "rigid_block_scope.v1":
                errors.append(f"{label}: rigid_scope.v1 is required")
            else:
                scope_kinds = ("movable_symbols", "owned_power_symbols", "owned_wires",
                               "owned_labels", "owned_junctions", "owned_no_connects",
                               "owned_texts")
                owned_uuids: set[str] = set()
                for scope_kind in scope_kinds:
                    values = scope.get(scope_kind)
                    if not isinstance(values, list):
                        errors.append(f"{label}: rigid_scope.{scope_kind} must be an array")
                        continue
                    for value in values:
                        if not isinstance(value, dict) or not nonempty_string(value.get("uuid")) or not isinstance(value.get("mcp_ref"), dict):
                            errors.append(f"{label}: rigid_scope.{scope_kind} requires UUID and mcp_ref")
                            continue
                        if value["uuid"] in owned_uuids:
                            errors.append(f"{label}: rigid_scope duplicates UUID {value['uuid']}")
                        owned_uuids.add(value["uuid"])
                for boundary_kind in ("boundary_ports", "boundary_nets"):
                    if not isinstance(scope.get(boundary_kind), list):
                        errors.append(f"{label}: rigid_scope.{boundary_kind} must be an array")
                if not isinstance(scope.get("provenance"), dict):
                    errors.append(f"{label}: rigid_scope.provenance must be an object")
            if item.get("confidence") not in CONFIDENCE_LEVELS:
                errors.append(f"{label}: invalid confidence")
            item_source_refs = item.get("source_refs", [])
            if not isinstance(item_source_refs, list):
                errors.append(f"{label}: source_refs must be an array")
            else:
                if len(set(ref for ref in item_source_refs if isinstance(ref, str))) != len(item_source_refs):
                    errors.append(f"{label}: source_refs must be unique strings")
                for ref in item_source_refs:
                    if not nonempty_string(ref) or not ref.startswith("source."):
                        errors.append(f"{label}: invalid source ref {ref}")
                    elif ref not in source_ids:
                        errors.append(f"{label}: unresolved source ref {ref}")
            relation_refs = item.get("relation_refs", [])
            if not isinstance(relation_refs, list):
                errors.append(f"{label}: relation_refs must be an array")
            else:
                if len(set(ref for ref in relation_refs if isinstance(ref, str))) != len(relation_refs):
                    errors.append(f"{label}: relation_refs must be unique strings")
                for ref in relation_refs:
                    block_relation_refs.append((label, ref))
            anchor = item.get("anchor_object_ref")
            anchor_kind = item.get("anchor_kind")
            block_level = item.get("block_level")
            parent = item.get("parent_block_id")
            if not nonempty_string(anchor) or not anchor.startswith("object."):
                errors.append(f"{label}: anchor_object_ref must be a non-empty object ref")
            elif anchor not in object_ids:
                errors.append(f"{label}: unresolved anchor_object_ref {anchor}")
            elif (isinstance(members, list) and anchor not in members
                  and item.get("block_level") != "subfunction"):
                errors.append(f"{label}: anchor_object_ref must be a block member")
            if anchor_kind not in PRIMARY_ANCHOR_KINDS:
                errors.append(f"{label}: invalid anchor_kind")
            if block_level not in BLOCK_LEVELS:
                errors.append(f"{label}: block_level must be top_level or subfunction")
            if block_level == "top_level" and parent is not None:
                errors.append(f"{label}: top_level block must have parent_block_id=null")
            if block_level == "subfunction" and not nonempty_string(parent):
                errors.append(f"{label}: subfunction requires parent_block_id")
            confirmed = item.get("user_confirmed")
            if anchor_kind == "user_confirmed":
                if not isinstance(confirmed, dict) or not nonempty_string(confirmed.get("reason")):
                    errors.append(f"{label}: user_confirmed anchor requires a non-empty reason")
            elif confirmed is not None and not isinstance(confirmed, dict):
                errors.append(f"{label}: user_confirmed must be an object when present")
            services = item.get("service_relations")
            if not isinstance(services, list):
                errors.append(f"{label}: service_relations must be an array")
            else:
                for service_index, service in enumerate(services):
                    service_label = f"{label}: service_relations[{service_index}]"
                    if not isinstance(service, dict) or not nonempty_string(service.get("kind")):
                        errors.append(f"{service_label} must contain kind")
                        continue
                    served = service.get("served_object_ref") or service.get("protected_object_ref")
                    if served is not None and (not nonempty_string(served) or served not in object_ids):
                        errors.append(f"{service_label}: served/protected object must resolve")
                    providers = service.get("provider_object_refs", [])
                    if not isinstance(providers, list) or any(ref not in object_ids for ref in providers):
                        errors.append(f"{service_label}: provider_object_refs must resolve")
        else:
            errors.append(f"{label}: unsupported semantic kind {kind!r}")

    for label, ref in block_relation_refs:
        if not nonempty_string(ref) or ref not in relation_ids:
            errors.append(f"{label}: unresolved semantic relation ref {ref}")
    block_by_id = {block_id: item for block_id, item in blocks}
    for label, item in blocks:
        if item.get("block_level") == "subfunction":
            parent = item.get("parent_block_id")
            parent_item = block_by_id.get(parent)
            if parent_item is None:
                errors.append(f"semantic block {label}: parent_block_id does not resolve")
            elif parent_item.get("block_level") != "top_level":
                errors.append(f"semantic block {label}: parent_block_id must name a top_level block")
            elif parent_item.get("anchor_object_ref") != item.get("anchor_object_ref"):
                errors.append(f"semantic block {label}: subfunction anchor must equal parent anchor")
    return errors


def init(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    schematic = Path(args.schematic).expanduser()
    if not schematic.is_absolute():
        schematic = root / schematic
    schematic = schematic.resolve()
    if not under(schematic, root):
        raise ValueError("schematic must be inside project root")
    generation_id = validate_generation_id(
        args.generation_id
        or f"gen-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    )
    staging = root / ".kicad-auto" / "staging" / generation_id
    staging.mkdir(parents=True, exist_ok=False)
    for kind, version in ARTIFACTS.items():
        if kind == "topology_spec":
            # Only build_topology_write_receipt writes it, from the applied snapshot; an empty
            # placeholder would fail its own schema at every Stage 1-3 validate-artifact.
            continue
        base = {"schema_version": version, "generation_id": generation_id, "items": []}
        if kind == "generation_report":
            base.update({"state": "draft", "summary": "", "artifact_refs": []})
        elif kind == "placement_analysis_evidence":
            base.update({
                "consumer": "sch-semantic-analysis", "authority": "analysis_evidence_only",
                "coverage": {"status": "degraded", "covered_refs": [], "degraded_refs": [],
                             "blocked_refs": [], "gaps": [{
                                 "gap_id": "placement.not_collected", "reference": "project",
                                 "scope": "pcb_placement.all", "severity": "degraded",
                                 "reason": "placement evidence has not been collected",
                             }]},
                "input_hashes": {},
            })
        write_json_atomic(artifact_path(staging, kind), base)
    manifest = {
        "schema_version": "sch_generation_handoff.v1",
        "handoff_id": generation_id,
        "generation_id": generation_id,
        "state": "draft",
        "created_at": now(),
        "producer": {"name": "kicad-auto-sch-generation", "version": "1", "kicad_version": "", "mcp_versions": {}},
        "project": {
            "project_root": "../../..",
            "schematic_path": str(schematic.relative_to(root)),
            "schematic_sha256": "",
            "schematic_snapshot_path": "schematic_snapshot.kicad_sch",
            "schematic_snapshot_sha256": "",
            "topology_fingerprint": "",
        },
        "artifacts": [],
        "generation_checks": {key: False for key in CHECKS},
        "verification_evidence": {
            "disk_snapshot_sha256": "", "cli_erc_clean": False,
            "library_resolution_clean": False, "gui_reload_verified": False,
            "gui_editor_diagnostics_clean": None,
        },
        "confirmation_decision_refs": [],
        "required_check_hints_ref": None,
        "debug_artifact_refs": [],
        "semantic_analysis": None,
    }
    write_json_atomic(staging / "handoff_manifest.json", manifest)
    # Keep a usable report from the first moment of a generation.  Later stage
    # calls rebuild the same two views from the newer hash-bound artifacts.
    build_report(staging, "draft")
    print(staging)
    return 0


def prepare(staging: Path, state: str, phase_token: str | None = None,
            enforce_workflow_phase: bool = True,
            materialize_snapshot: bool = True) -> tuple[dict, list[str]]:
    manifest_path = staging / "handoff_manifest.json"
    manifest = load(manifest_path)
    errors: list[str] = []
    if manifest.get("schema_version") != "sch_generation_handoff.v1":
        errors.append("unsupported handoff schema_version")
    generation_id = manifest.get("generation_id")
    if not generation_id or generation_id != staging.name:
        errors.append("generation_id must equal staging directory name")
    project_root_value = manifest.get("project", {}).get("project_root", "")
    root = (staging / project_root_value).expanduser().resolve()
    schematic_rel = manifest.get("project", {}).get("schematic_path", "")
    schematic = (root / schematic_rel).resolve()
    if not under(schematic, root):
        errors.append("unsafe schematic path")
    artifacts = []
    required = set(ARTIFACTS)
    if state == "failed":
        required = {"generation_report", "generation_errors"}
    elif state == "blocked":
        required = {"generation_report", "project_spec", "generation_errors", "source_refs"}
    elif state == "partial":
        required = set(ARTIFACTS)
    for kind, version in ARTIFACTS.items():
        path = artifact_path(staging, kind)
        if not path.exists():
            if kind in required:
                errors.append(f"missing required artifact: {path.name}")
            continue
        try:
            data = load(path)
            if data.get("schema_version") != version:
                errors.append(f"{path.name}: expected schema_version {version}")
            if data.get("generation_id") != generation_id:
                errors.append(f"{path.name}: generation_id mismatch")
            if "items" not in data or not isinstance(data["items"], list):
                errors.append(f"{path.name}: items must be an array")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            errors.append(str(exc))
            continue
        artifacts.append({
            "artifact_id": f"artifact.{kind}", "kind": kind, "path": path.name,
            "sha256": sha256(path), "schema_version": version, "required": kind in required,
            "authoritative": kind not in {"generation_report", "placement_analysis_evidence"},
        })
    report_markdown = staging / "generation_report.md"
    if report_markdown.is_file():
        artifacts.append({
            "artifact_id": "artifact.generation_report_markdown",
            "kind": "generation_report_markdown",
            "path": report_markdown.name,
            "sha256": sha256(report_markdown),
            "schema_version": "sch_generation_report_markdown.v1",
            "required": state != "draft",
            "authoritative": False,
        })
    def item_ids(kind: str, key: str) -> set[str]:
        path = artifact_path(staging, kind)
        if not path.exists(): return set()
        return {x[key] for x in load(path).get("items", []) if isinstance(x, dict) and isinstance(x.get(key), str)}
    source_ids = item_ids("source_refs", "source_id")
    object_ids = item_ids("object_refs", "object_ref_id")
    semantic_path = artifact_path(staging, "semantic_manifest")
    if semantic_path.exists():
        errors.extend(validate_semantic_manifest(load(semantic_path), object_ids, source_ids))
    placement_path = artifact_path(staging, "placement_analysis_evidence")
    if placement_path.exists():
        placement_data = load(placement_path)
        coverage = placement_data.get("coverage")
        if not isinstance(coverage, dict) or coverage.get("status") not in {"complete", "degraded", "blocked"}:
            errors.append("placement_analysis_evidence.json: invalid coverage status")
        for index, item in enumerate(placement_data.get("items", [])):
            if not isinstance(item, dict):
                errors.append(f"placement_analysis_evidence.json: items[{index}] must be an object")
                continue
            for evidence in item.get("source_evidence", []):
                source_ref = evidence.get("source_ref") if isinstance(evidence, dict) else None
                if not nonempty_string(source_ref) or source_ref not in source_ids:
                    errors.append(f"placement_analysis_evidence.json: unresolved source ref {source_ref}")
    for kind in ("semantic_manifest", "footprint_assignment", "parameter_results", "confidence_annotations", "generation_errors"):
        path = artifact_path(staging, kind)
        if not path.exists(): continue
        for item in load(path).get("items", []):
            if not isinstance(item, dict): continue
            refs = []
            for key in ("source_refs", "evidence_refs"):
                if isinstance(item.get(key), list): refs.extend(item[key])
            for ref in refs:
                if isinstance(ref, str) and ref.startswith("source.") and ref not in source_ids:
                    errors.append(f"{path.name}: unresolved source ref {ref}")
            refs = []
            for key in ("object_refs", "objects", "member_object_refs"):
                if isinstance(item.get(key), list): refs.extend(item[key])
            if isinstance(item.get("object_ref_id"), str): refs.append(item["object_ref_id"])
            for ref in refs:
                if isinstance(ref, str) and ref.startswith("object.") and ref not in object_ids:
                    errors.append(f"{path.name}: unresolved object ref {ref}")
    errors.extend(validate_footprint_assignment_artifact(staging))
    source_path = artifact_path(staging, "source_refs")
    if source_path.exists():
        for item in load(source_path).get("items", []):
            if not isinstance(item, dict) or not item.get("local_path"): continue
            local = valid_persisted_source_path(root, item["local_path"])
            if local is None:
                errors.append(f"invalid persisted source path: {item.get('source_id')}")
            elif item.get("sha256") and sha256(local) != item["sha256"]: errors.append(f"persisted source hash mismatch: {item.get('source_id')}")
    current_hash = ""
    if state in {"candidate_ready", "partial", "blocked"}:
        if not schematic.is_file():
            errors.append("schematic does not exist")
        else:
            snapshot = staging / "schematic_snapshot.kicad_sch"
            current_hash = sha256(schematic)
            if materialize_snapshot:
                shutil.copy2(schematic, snapshot)
                snapshot_hash = sha256(snapshot)
            else:
                snapshot_hash = current_hash
            manifest["project"]["schematic_sha256"] = current_hash
            manifest["project"]["schematic_snapshot_sha256"] = snapshot_hash
            evidence = manifest.get("verification_evidence", {})
            if evidence.get("disk_snapshot_sha256") and evidence.get("disk_snapshot_sha256") != current_hash:
                errors.append("verification evidence disk snapshot hash mismatch")
            if current_hash != snapshot_hash:
                errors.append("schematic snapshot hash mismatch")
            artifacts.append({"artifact_id": "artifact.schematic_snapshot", "kind": "schematic_snapshot",
                "path": snapshot.name, "sha256": snapshot_hash, "schema_version": "kicad_schematic",
                "required": True, "authoritative": True})
    if state in {"candidate_ready", "partial"} and placement_path.exists():
        placement = load(placement_path)
        placement_status = placement.get("coverage", {}).get("status")
        if state == "partial" and placement_status == "blocked":
            errors.append("blocking placement evidence requires blocked generation state")
        errors.extend(validate_semantic_handoff(
            manifest, root, current_hash, sha256(placement_path), state
        ))
        errors.extend(validate_object_binding_receipt(manifest, staging, current_hash))
        receipt_path = staging / "final_object_binding_receipt.json"
        if receipt_path.is_file():
            artifacts.append({
                "artifact_id": "artifact.final_object_binding_receipt",
                "kind": "final_object_binding_receipt", "path": receipt_path.name,
                "sha256": sha256(receipt_path), "schema_version": "object_binding_receipt.v1",
                "required": True, "authoritative": True,
            })
    if state == "candidate_ready":
        semantic_hash = (
            manifest.get("semantic_analysis", {}).get("handoff_sha256")
            if isinstance(manifest.get("semantic_analysis"), dict) else None
        )
        if enforce_workflow_phase:
            _, workflow_errors = validate_publish_phase(
                schematic, phase_token, staging, semantic_hash
            )
            errors.extend(workflow_errors)
        verification_path = staging / "verification_receipt.json"
        if not verification_path.is_file():
            errors.append("candidate_ready requires verification_receipt.json; run bundle.py finalize")
        else:
            verification_receipt = load(verification_path)
            errors.extend(validate_verification_receipt(
                verification_receipt,
                current_hash,
                manifest.get("project", {}).get("topology_fingerprint", ""),
                semantic_hash or "",
            ))
            artifacts.append({
                "artifact_id": "artifact.verification_receipt",
                "kind": "verification_receipt",
                "path": verification_path.name,
                "sha256": sha256(verification_path),
                "schema_version": "verification_receipt.v1",
                "required": True,
                "authoritative": True,
            })
        for key in CHECKS:
            if manifest.get("generation_checks", {}).get(key) is not True:
                errors.append(f"generation check not passed: {key}")
        evidence = manifest.get("verification_evidence")
        if not isinstance(evidence, dict):
            errors.append("verification_evidence is required")
        else:
            if evidence.get("disk_snapshot_sha256") != current_hash:
                errors.append("candidate_ready verification evidence must bind the current disk snapshot")
            if evidence.get("cli_erc_clean") is not True:
                errors.append("candidate_ready requires clean CLI ERC evidence")
            if evidence.get("library_resolution_clean") is not True:
                errors.append("candidate_ready requires clean library-resolution evidence")
            if evidence.get("gui_editor_diagnostics_clean") is True and evidence.get("gui_reload_verified") is not True:
                errors.append("GUI diagnostics cannot be clean without reload evidence for the same snapshot")
    ids = {a["artifact_id"] for a in artifacts}
    for ref in manifest.get("confirmation_decision_refs", []):
        if not isinstance(ref, str) or not ref:
            errors.append("invalid confirmation decision reference")
    if manifest.get("required_check_hints_ref") and manifest["required_check_hints_ref"] not in ids:
        errors.append("required_check_hints_ref is outside artifact closure")
    manifest["state"] = state
    manifest["artifacts"] = artifacts
    return manifest, errors


def _prepare_semantic_attachment(args: argparse.Namespace) -> tuple[Path, dict, dict, str]:
    staging = Path(args.staging).expanduser().resolve()
    manifest_path = staging / "handoff_manifest.json"
    manifest = load(manifest_path)
    root = (staging / manifest.get("project", {}).get("project_root", "")).resolve()
    handoff_path = Path(args.handoff).expanduser().resolve()
    if not under(handoff_path, root) or not handoff_path.is_file():
        raise ValueError("semantic handoff must be an existing file inside project root")
    handoff = load(handoff_path)
    if handoff.get("schema_version") != "sch_semantic_analysis_handoff.v1":
        raise ValueError("unsupported semantic handoff schema")
    if not nonempty_string(handoff.get("analysis_id")):
        raise ValueError("semantic handoff analysis_id is missing")
    if handoff.get("state") not in {"ready", "partial", "blocked", "failed"}:
        raise ValueError("semantic handoff state is invalid")
    schematic = (root / manifest.get("project", {}).get("schematic_path", "")).resolve()
    if not under(schematic, root) or not schematic.is_file():
        raise ValueError("generation schematic is missing or unsafe")
    projection, topology = semantic_circuit_binding(schematic, handoff_path, handoff)
    existing_topology = manifest.get("project", {}).get("topology_fingerprint")
    if existing_topology and existing_topology != topology:
        raise ValueError("schematic topology changed since the generation recorded it")
    input_hashes = handoff.get("input_hashes", {})
    if handoff.get("analysis_mode") == "generated_compile":
        missing = [
            kind for kind in GENERATED_SEMANTIC_INPUTS
            if not nonempty_string(input_hashes.get(kind))
        ]
        mismatched = [
            kind for kind in GENERATED_SEMANTIC_INPUTS
            if nonempty_string(input_hashes.get(f"generation.{kind}"))
            and input_hashes.get(kind) != input_hashes.get(f"generation.{kind}")
        ]
        if missing or mismatched:
            raise ValueError(
                "generated semantic handoff input binding closure failed: "
                f"missing={missing}, mismatched={mismatched}"
            )
    placement_hash = input_hashes.get("placement_analysis_evidence")
    if not nonempty_string(placement_hash):
        raise ValueError("semantic handoff does not bind placement analysis evidence")
    # The handoff locks footprint_assignment's hash here, so its content must already be valid
    # against the object inventory finalize will persist; a later fix would break the binding.
    footprint_path = artifact_path(staging, "footprint_assignment")
    if not footprint_path.exists():
        if handoff.get("analysis_mode") == "generated_compile":
            raise ValidationErrors(["missing required artifact: footprint_assignment.json"])
    else:
        semantic = semantic_documents(handoff_path, handoff, {"object_refs", "footprint_assignment"})
        generation_objects = {
            item["object_ref_id"]: item for item in load_object_refs(staging)
            if isinstance(item, dict) and nonempty_string(item.get("object_ref_id"))
        }
        footprint_errors = validate_footprint_assignment_artifact(
            staging, merged_object_refs(generation_objects, semantic, {}),
        )
        if footprint_errors:
            raise ValidationErrors(footprint_errors)
    attachment = {
        "analysis_id": handoff.get("analysis_id"),
        "state": handoff.get("state"),
        "handoff_path": str(handoff_path.relative_to(root)),
        "handoff_sha256": sha256(handoff_path),
        "schematic_sha256": handoff.get("project", {}).get("schematic_sha256"),
        "schematic_projection_sha256": projection,
        "placement_analysis_evidence_sha256": placement_hash,
        "object_binding_receipt_path": None,
        "object_binding_receipt_sha256": None,
    }
    return manifest_path, manifest, attachment, topology


def attach_semantic(args: argparse.Namespace) -> int:
    explain_only = bool(getattr(args, "explain", False))
    try:
        manifest_path, manifest, attachment, topology = _prepare_semantic_attachment(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        if not explain_only:
            raise
        print(json.dumps({
            "ok": False,
            "command": "attach-semantic",
            "mutates": False,
            "errors": getattr(exc, "errors", None) or [str(exc)],
        }, ensure_ascii=False, indent=2))
        return 2
    if explain_only:
        print(json.dumps({
            "ok": True,
            "command": "attach-semantic",
            "mutates": False,
            "semantic_analysis": attachment,
        }, ensure_ascii=False, indent=2))
        return 0
    manifest["project"]["topology_fingerprint"] = topology
    manifest["semantic_analysis"] = attachment
    write_json_atomic(manifest_path, manifest)
    print(json.dumps(attachment, ensure_ascii=False, indent=2))
    return 0


def finalize(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    manifest_path = staging / "handoff_manifest.json"
    manifest = load(manifest_path)
    root = (staging / manifest.get("project", {}).get("project_root", "")).resolve()
    schematic = (root / manifest.get("project", {}).get("schematic_path", "")).resolve()
    if not under(schematic, root) or not schematic.is_file():
        raise ValueError("generation schematic is missing or unsafe")
    schematic_hash = sha256(schematic)

    semantic_argument = getattr(args, "semantic_handoff", None)
    verification_argument = getattr(args, "verification_receipt", None)
    binding_argument = getattr(args, "binding_receipt", None)
    handoff_path = (
        Path(semantic_argument).expanduser().resolve()
        if semantic_argument else workflow_artifact_path(
            staging, manifest, "semantic_analysis_handoff"
        )
    )
    verification_path = (
        Path(verification_argument).expanduser().resolve()
        if verification_argument else workflow_artifact_path(
            staging, manifest, "verification_receipt"
        )
    )
    binding_path = Path(binding_argument).expanduser().resolve() if binding_argument else None
    for label, path in (
        ("semantic handoff", handoff_path),
        ("verification receipt", verification_path),
        *((("binding receipt", binding_path),) if binding_path is not None else ()),
    ):
        if not under(path, root) or not path.is_file():
            raise ValueError(f"{label} must be an existing file inside project root")

    handoff = load(handoff_path)
    if handoff.get("schema_version") != "sch_semantic_analysis_handoff.v1":
        raise ValueError("unsupported semantic handoff schema")
    semantic_hash = sha256(handoff_path)
    projection, topology = semantic_circuit_binding(schematic, handoff_path, handoff)
    if binding_path is None:
        # The projection just proved the circuit unchanged, so the semantic objects bind from the
        # final snapshot itself; no rebind or bind-final is needed after presentation edits.
        binding_path = staging / "final_object_binding_receipt.json"
        write_json_atomic(binding_path, derive_object_binding_receipt(schematic, handoff_path))
    existing_topology = manifest.get("project", {}).get("topology_fingerprint")
    if existing_topology and existing_topology != topology:
        raise ValueError("schematic topology changed since the generation recorded it")
    placement_path = artifact_path(staging, "placement_analysis_evidence")
    if not placement_path.is_file():
        raise ValueError("placement_analysis_evidence.json is required")
    placement_hash = sha256(placement_path)
    if handoff.get("input_hashes", {}).get("placement_analysis_evidence") != placement_hash:
        raise ValueError("semantic handoff does not bind placement analysis evidence")

    semantic_reference = {
        "analysis_id": handoff.get("analysis_id"),
        "state": handoff.get("state"),
        "handoff_path": str(handoff_path.relative_to(root)),
        "handoff_sha256": semantic_hash,
        "schematic_sha256": handoff.get("project", {}).get("schematic_sha256"),
        "schematic_projection_sha256": projection,
        "placement_analysis_evidence_sha256": placement_hash,
        "object_binding_receipt_path": "final_object_binding_receipt.json",
        "object_binding_receipt_sha256": None,
    }
    candidate_manifest = {
        **manifest,
        "project": {**manifest.get("project", {}), "topology_fingerprint": topology},
        "semantic_analysis": semantic_reference,
    }
    semantic_errors = validate_semantic_handoff(
        candidate_manifest, root, schematic_hash, placement_hash, "candidate_ready"
    )
    if semantic_errors:
        raise ValueError("; ".join(semantic_errors))

    binding_destination = staging / "final_object_binding_receipt.json"
    if binding_path != binding_destination.resolve():
        shutil.copy2(binding_path, binding_destination)
    binding = load(binding_destination)
    candidate_manifest["semantic_analysis"]["object_binding_receipt_sha256"] = sha256(
        binding_destination)
    binding_errors = validate_object_binding_receipt(candidate_manifest, staging, schematic_hash)
    if binding_errors:
        raise ValueError("; ".join(binding_errors))

    verification = load(verification_path)
    verification_errors = validate_verification_receipt(
        verification, schematic_hash, topology, semantic_hash
    )
    if verification_errors:
        raise ValueError("; ".join(verification_errors))

    normalized = normalize_semantic_compatibility(
        staging, handoff_path, handoff, binding, ARTIFACTS,
        SEMANTIC_ARTIFACT_KINDS, project_root=root,
    )
    for kind, document in normalized.items():
        write_json_atomic(artifact_path(staging, kind), document)
    verification_destination = staging / "verification_receipt.json"
    if verification_path != verification_destination.resolve():
        shutil.copy2(verification_path, verification_destination)

    receipt_checks = verification["generation_checks"]
    candidate_manifest["generation_checks"] = {
        key: (True if key == "object_remap_ok" else receipt_checks.get(key) is True)
        for key in CHECKS
    }
    candidate_manifest["verification_evidence"] = verification["verification_evidence"]
    write_json_atomic(manifest_path, candidate_manifest)
    build_report(staging, "candidate_ready")

    prepared, errors = prepare(
        staging, "candidate_ready", enforce_workflow_phase=False
    )
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, ensure_ascii=False, indent=2),
              file=sys.stderr)
        return 2
    write_json_atomic(manifest_path, prepared)
    print(json.dumps({
        "ok": True,
        "staging": str(staging),
        "state": "candidate_ready",
        "semantic_handoff_sha256": semantic_hash,
        "verification_receipt_sha256": sha256(verification_destination),
        "binding_receipt_sha256": sha256(binding_destination),
    }, ensure_ascii=False, indent=2))
    return 0


def finalize_and_publish(args: argparse.Namespace) -> int:
    """Run receipt binding, finalization, validation and atomic publication in one command."""
    staging = Path(args.staging).expanduser().resolve()
    initial_manifest = load(staging / "handoff_manifest.json")
    project_root = (staging / initial_manifest["project"]["project_root"]).resolve()
    schematic = project_root / initial_manifest["project"]["schematic_path"]
    if not generation_workflow_path(schematic).is_file():
        raise ValueError(
            "finalize-and-publish requires an active hard-state workflow so it can return a "
            "terminal receipt"
        )
    finalize_args = argparse.Namespace(
        staging=args.staging,
        semantic_handoff=args.semantic_handoff,
        binding_receipt=args.binding_receipt,
        verification_receipt=args.verification_receipt,
    )
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        result = finalize(finalize_args)
    if result != 0:
        return result
    publish_args = argparse.Namespace(
        staging=args.staging,
        state="candidate_ready",
        phase_token=args.phase_token,
    )
    with contextlib.redirect_stdout(captured):
        result = publish(publish_args)
    if result != 0:
        return result
    # Publication has renamed staging, so derive the immutable destination from its former name.
    root = staging.parents[2]
    destination = root / ".kicad-auto" / "generations" / staging.name
    published_manifest = destination / "handoff_manifest.json"
    published = load(published_manifest)
    schematic = root / published["project"]["schematic_path"]
    workflow = load(generation_workflow_path(schematic))
    terminal_receipt = workflow["receipts"][-1]
    exported = (export_reports(root, published["generation_id"])
                if getattr(args, "export_reports", False) else None)
    print(json.dumps({
        "ok": True,
        "command": "finalize-and-publish",
        "state": "candidate_ready",
        **git_location(root),
        "published_handoff": str(published_manifest),
        "exported_reports": exported,
        "workflow_status": workflow["status"],
        "terminal_receipt": {
            "schema_version": terminal_receipt["schema_version"],
            "phase": terminal_receipt["phase"],
            "sequence": terminal_receipt["sequence"],
            "status": terminal_receipt["status"],
            "receipt_sha256": terminal_receipt["receipt_sha256"],
            "output_snapshot": terminal_receipt["output_snapshot"],
        },
        "receipts": {
            "semantic_handoff": args.semantic_handoff,
            "binding_receipt": args.binding_receipt,
            "verification_receipt": args.verification_receipt,
        },
    }, ensure_ascii=False, indent=2))
    return 0


def export_reports_command(args: argparse.Namespace) -> int:
    result = export_reports(args.project_root, args.generation_id, args.review_id,
                            commit=not args.no_commit)
    print(json.dumps({"ok": True, "command": "export-reports", **result},
                     ensure_ascii=False, indent=2))
    return 0


def validate(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    manifest, errors = prepare(staging, args.state, getattr(args, "phase_token", None))
    result = {"ok": not errors, "errors": errors, "manifest": manifest}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not errors else 2


def schema(args: argparse.Namespace) -> int:
    print(json.dumps(load_schema(args.artifact, ARTIFACTS), ensure_ascii=False, indent=2))
    return 0


def validate_artifact(args: argparse.Namespace) -> int:
    from artifact_validate import validate_artifacts

    staging = Path(args.staging).expanduser().resolve()
    path = Path(args.path).expanduser().resolve() if args.path else None
    result = validate_artifacts(staging, args.artifact, path, ARTIFACTS)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 2


def contract(args: argparse.Namespace) -> int:
    print(json.dumps(public_contract(ARTIFACTS, CHECKS), ensure_ascii=False, indent=2))
    return 0


def report(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    document = build_report(staging, args.state, include_assets=not args.no_assets)
    print(json.dumps({
        "ok": True,
        "generation_id": document.get("generation_id"),
        "state": document.get("state"),
        "report": document.get("report_files"),
        "source_count": len(document.get("sources", [])),
        "evidence_count": len(document.get("evidence", [])),
        "unresolved_count": len(document.get("unresolved", [])),
    }, ensure_ascii=False, indent=2))
    return 0


def explain(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    try:
        manifest, errors = prepare(
            staging,
            args.state,
            getattr(args, "phase_token", None),
            materialize_snapshot=False,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        manifest, errors = {}, [str(exc)]
    result = build_explanation(staging, args.state, manifest, errors)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not errors else 2


def publish(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    build_report(staging, args.state)
    manifest, errors = prepare(staging, args.state, getattr(args, "phase_token", None))
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    write_json_atomic(staging / "handoff_manifest.json", manifest)
    root = (staging / manifest["project"]["project_root"]).resolve()
    destination = root / ".kicad-auto" / "generations" / manifest["generation_id"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"published bundle already exists: {destination}")
    os.replace(staging, destination)
    state_path = root / ".kicad-auto" / "state.json"
    state = load(state_path) if state_path.exists() else {"schema_version": "kicad_auto_state.v1"}
    state["active_generation"] = {
        "generation_id": manifest["generation_id"],
        "handoff_path": str((destination / "handoff_manifest.json").relative_to(root)),
        "state": args.state,
        "updated_at": now(),
    }
    write_json_atomic(state_path, state)
    schematic = root / manifest["project"]["schematic_path"]
    if generation_workflow_path(schematic).exists() and args.state == "candidate_ready":
        # The workflow owns its receipt chain; hand-writing the final receipt here once left
        # every published workflow classified as corrupt.
        complete_phase(schematic, getattr(args, "phase_token", None) or "", [
            {"kind": "published_handoff", "path": str(destination / "handoff_manifest.json")},
        ])
    print(destination)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create, inspect, validate, finalize, and atomically publish generation bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("schema", help="print the public JSON Schema for one artifact")
    p.add_argument("--artifact", required=True, choices=("handoff_manifest", *sorted(ARTIFACTS)))
    p.set_defaults(func=schema)
    p = sub.add_parser(
        "validate-artifact",
        help="read-only: validate staging artifacts against their public schemas",
        description=(
            "Validate each --artifact (default: every known artifact present in staging) against "
            "the schema printed by `schema --artifact`. Run before completing the phase that "
            "wrote it. Exit 0 when all pass, 2 with JSON errors otherwise."
        ),
    )
    p.add_argument("--staging", required=True, help="generation staging directory")
    p.add_argument(
        "--artifact", action="append",
        help="artifact kind; repeatable (connectivity_contract is accepted too)",
    )
    p.add_argument("--path", help="artifact file outside staging root; needs one --artifact")
    p.set_defaults(func=validate_artifact)
    p = sub.add_parser("contract", help="print command effects, transitions, and exit statuses")
    p.set_defaults(func=contract)
    p = sub.add_parser(
        "report",
        help="compile the hash-bound JSON and Markdown technical report",
    )
    p.add_argument("--staging", required=True, help="generation staging directory")
    p.add_argument(
        "--state", choices=("draft", "candidate_ready", "partial", "blocked", "failed"),
        help="report state; defaults to the state in handoff_manifest.json",
    )
    p.add_argument(
        "--no-assets", action="store_true",
        help="do not materialize PDF page screenshots; keep source/page references",
    )
    p.set_defaults(func=report)
    p = sub.add_parser(
        "explain",
        help="read-only structured readiness diagnostics for a target state",
        description=(
            "Evaluate a target state without changing staging. Prints gaps, source receipts, "
            "and suggested actions as JSON."
        ),
    )
    p.add_argument("--staging", required=True, help="existing generation staging directory")
    p.add_argument(
        "--state", required=True,
        choices=("candidate_ready", "partial", "blocked", "failed"),
        help="state whose requirements should be explained",
    )
    p.add_argument(
        "--phase-token",
        help="fresh immutable_publish token when an active hard-state workflow requires it",
    )
    p.set_defaults(func=explain)
    p = sub.add_parser("init", help="create a new draft staging bundle")
    p.add_argument("--project-root", required=True)
    p.add_argument("--schematic", required=True)
    p.add_argument("--generation-id")
    p.set_defaults(func=init)
    p = sub.add_parser(
        "attach-semantic",
        help="reference (do not copy) a semantic handoff from the project",
    )
    p.add_argument("--staging", required=True, help="generation staging directory")
    p.add_argument(
        "--handoff", required=True,
        help="existing semantic handoff inside the project root; stored by relative path and hash",
    )
    p.add_argument(
        "--explain", action="store_true",
        help="validate attachment closure and print structured diagnostics without changing staging",
    )
    p.set_defaults(func=attach_semantic)
    add_assign_footprint_parser(sub)
    p = sub.add_parser(
        "finalize",
        help="prepare candidate_ready evidence without publishing",
        description=(
            "Validate fresh semantic, binding, and verification receipts; normalize generation-owned "
            "compatibility artifacts; consume omitted receipts from the bound workflow artifact "
            "chain; and prepare candidate_ready. This command does not publish."
        ),
    )
    p.add_argument("--staging", required=True, help="generation staging directory")
    p.add_argument(
        "--verification-receipt",
        help="fresh verification_receipt.v1; defaults to the bound workflow artifact chain",
    )
    p.add_argument(
        "--semantic-handoff",
        help="fresh semantic handoff; defaults to the bound workflow artifact chain",
    )
    p.add_argument(
        "--binding-receipt",
        help="object_binding_receipt.v1 for the final schematic; derived from it when omitted",
    )
    p.set_defaults(func=finalize)
    p = sub.add_parser(
        "finalize-and-publish",
        help="atomically finalize candidate_ready receipts and publish the generation bundle",
        description=(
            "Bind explicit semantic, object-binding, and verification receipts; finalize and "
            "validate candidate_ready; then atomically publish with one immutable_publish token."
        ),
    )
    p.add_argument("--staging", required=True, help="generation staging directory")
    p.add_argument("--semantic-handoff", required=True)
    p.add_argument(
        "--binding-receipt",
        help="object_binding_receipt.v1 for the final schematic; derived from it when omitted",
    )
    p.add_argument("--verification-receipt", required=True)
    p.add_argument("--phase-token", required=True)
    p.add_argument(
        "--export-reports", action="store_true",
        help="after publishing, copy generation_report.md to <project>/reports/<generation-id>/ "
             "and commit it (see export-reports)",
    )
    p.set_defaults(func=finalize_and_publish)
    p = sub.add_parser(
        "export-reports",
        help="copy published reports to the committed, visible <project>/reports/<generation-id>/",
        description=(
            "Copy the published bundle's generation_report.md, and with --review-id a "
            "review_summary.md rendered from .kicad-auto/reviews/<review-id>/sch_review.json, "
            "to <project-root>/reports/<generation-id>/, then commit exactly those files when "
            "the project is in a Git worktree. Prints project_root, git_branch, files and "
            "git_checkpoint as JSON. Re-running with --review-id after sch-review adds the "
            "review summary."
        ),
    )
    p.add_argument("--project-root", required=True)
    p.add_argument("--generation-id", required=True)
    p.add_argument("--review-id", help="published sch-review id to summarize")
    p.add_argument("--no-commit", action="store_true", help="write the files without committing")
    p.set_defaults(func=export_reports_command)
    for name, func in (("validate", validate), ("publish", publish)):
        p = sub.add_parser(name)
        p.add_argument("--staging", required=True)
        p.add_argument("--state", required=True, choices=("candidate_ready", "partial", "blocked", "failed"))
        p.add_argument("--phase-token")
        p.set_defaults(func=func)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
