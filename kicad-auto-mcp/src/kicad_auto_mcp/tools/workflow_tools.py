from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from .. import __version__
from ..core.cli import executable, kicad_version, schematic_format_version
from ..sch.confirmation_projection import (SEMANTIC_CONFIRMATION_PARTITIONS,
                                           confirmation_partition_dependencies,
                                           confirmation_queue_path, confirmation_state_projection,
                                           confirmation_state_sha256)
from .semantic_rebind import create_rebound_semantic_handoff
from ..sch.source_evidence import validate_source_evidence_closure_file
from ..app.sch_preflight import run_schematic_generation_preflight
from ..app.sch_workflow import (
    WorkflowGateError, authorize as authorize_phase,
    begin_workflow as begin_generation_workflow,
    classify_workflow_state as classify_generation_workflow_state, create_requirements_receipt,
    create_topology_write_receipt, inspect_workflow as inspect_generation_workflow,
    phase_contract as generation_phase_contract,
    rebind_phase_artifact as rebind_generation_phase_artifact,
    record_failure as record_generation_failure, reopen_phase as reopen_generation_phase_state,
    resume_after_diagnosis as resume_generation_after_diagnosis,
    resume_workflow as resume_generation_workflow_state,
)
from ..core.schematic_files import schematic_snapshot_sha256
from ..core.hash_utils import file_sha256
from ..app.context import new_context
from ..core.read_artifacts import validate_large_response_options
from ..runtime.mcp_responses import TOOL_VISIBILITY
from ..runtime.mcp_runtime import mcp
from ..runtime.response_contracts import response_fields, response_schema
from ..core.models import GenerationArtifactBinding
from ..pcb.pcb_board import ALLOWED_OPERATIONS as PCB_M0_OPERATIONS
from ..core.fileio import is_within
from ..pcb.pcb_semantic_inputs import handoff_circuit_status, inspect_semantic_analysis_handoff
from ..pcb.project_init import (
    ensure_local_state_excluded, initialize_kicad_project as create_kicad_project,
    initialize_project_git_repository as create_project_git_repository,
)
from ..core.project_sources import export_project_sources as run_project_source_export
from ..app.project_release import export_project_release as run_project_release_export
from ..sch.schematic_projection import component_uuids
from ..sch.sch_write_checks import MILESTONE_REASONS, schematic_editor_state
from ..core.build_identity import capture_build
from ..core.errors import KicadAutoError
from ..pcb.pcb_routing_engine import binary_freshness, binary_path
from ..pcb.pcb_routing_review import review_binary_path
from ..app.sch_workflow import complete_phase_with_git_checkpoint, persist_generation_artifact
from ..runtime.toolsets import expand_capabilities
from ..runtime.server_core import (build_git_sha, error_response, resolve_schematic_path,
                                   response_artifact_fields, runtime_contract)


def _confirmation_binding(schematic: Path, handoff_path: Path, handoff: dict[str, Any]) -> dict[str, Any] | None:
    queue_path = confirmation_queue_path(schematic.resolve())
    if not queue_path.is_file():
        return None
    try:
        queue = json.loads(queue_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"confirmation queue is unreadable: {queue_path}") from exc
    if not isinstance(queue, dict) or not isinstance(queue.get("items"), list):
        raise ValueError("confirmation queue must contain an items array")
    projection = confirmation_state_projection(queue)
    current_hash = confirmation_state_sha256(queue)
    bound_hash = str(handoff.get("confirmation_state_sha256") or "")
    if current_hash == bound_hash:
        return {
            "status": "fresh",
            "current_sha256": current_hash,
            "bound_sha256": bound_hash,
            "changed_confirmation_ids": [],
            "affected_partitions": [],
            "partition_dependencies": handoff.get("confirmation_partition_dependencies"),
        }

    old_projection = handoff.get("confirmation_state_projection")
    old_items = old_projection.get("items", []) if isinstance(old_projection, dict) else []
    old_by_id = {
        item.get("confirmation_id"): item for item in old_items
        if isinstance(item, dict) and isinstance(item.get("confirmation_id"), str)
    }
    current_items = projection["items"]
    current_by_id = {item["confirmation_id"]: item for item in current_items}
    changed_ids = sorted({*old_by_id, *current_by_id} - {
        identifier for identifier in set(old_by_id) & set(current_by_id)
        if old_by_id[identifier] == current_by_id[identifier]
    })
    dependencies = handoff.get("confirmation_partition_dependencies")
    partitions = dependencies.get("partitions") if isinstance(dependencies, dict) else None
    explicit_unassigned: set[str] = set()
    if not isinstance(partitions, dict):
        affected = list(SEMANTIC_CONFIRMATION_PARTITIONS)
    else:
        affected = [partition for partition in SEMANTIC_CONFIRMATION_PARTITIONS
                    if not isinstance(partitions.get(partition), dict)
                    or set(changed_ids) & set(partitions[partition].get("confirmation_ids", []))]
        declared_ids = {
            identifier for value in partitions.values() if isinstance(value, dict)
            for identifier in value.get("confirmation_ids", [])
            if isinstance(identifier, str)
        }
        explicit_unassigned = {
            identifier for identifier in dependencies.get("unassigned_confirmation_ids", [])
            if isinstance(identifier, str)
        }
        unknown_ids = set(changed_ids) - declared_ids - explicit_unassigned
        if unknown_ids:
            # A dependency map from an older producer may omit a changed confirmation.  Only a
            # new explicit unassigned list proves that it is independent of every partition.
            affected = list(SEMANTIC_CONFIRMATION_PARTITIONS)
    current_dependencies = confirmation_partition_dependencies(
        queue, SEMANTIC_CONFIRMATION_PARTITIONS
    )
    current_unassigned = set(current_dependencies.get("unassigned_confirmation_ids", []))
    # A changed decision that a partition consumes now is reanalysed there, even when the old
    # map recorded it as unconsumed.
    claimed = {
        partition for partition, value in current_dependencies.get("partitions", {}).items()
        if isinstance(value, dict) and set(changed_ids) & set(value.get("confirmation_ids", []))
    }
    affected = [partition for partition in SEMANTIC_CONFIRMATION_PARTITIONS
                if partition in affected or partition in claimed]
    # A decision the handoff never consumed, and that its own record still declares unconsumed
    # (``semantic_partitions: []``), cannot change any partition: an ID added after the handoff
    # (a PCB publication approval, say) or one unassigned on both sides.  When every change is
    # such a decision only a rebind is needed, whatever the old map omits.  A superseded
    # decision is consumed by no partition (its successor carries the dependency and is judged
    # on its own), so superseding one the handoff had unassigned changes nothing either.
    current_superseded = current_dependencies.get("superseded_confirmation_ids", {})
    independent = {
        identifier for identifier in changed_ids
        if (identifier in current_unassigned
            and (identifier not in old_by_id or identifier in explicit_unassigned))
        or ((identifier not in current_by_id or identifier in current_superseded)
            and identifier in explicit_unassigned)
    }
    if changed_ids and set(changed_ids) <= independent:
        affected = []
    return {
        "status": "stale",
        "current_sha256": current_hash,
        "bound_sha256": bound_hash,
        "changed_confirmation_ids": changed_ids,
        "affected_partitions": affected,
        "partition_dependencies": dependencies,
        "projection": projection,
        "dependencies_current": current_dependencies,
    }


def _workflow_result(state: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Project persistent workflow state to the fields required for the next call."""
    result = {
        "success": True,
        "phase": state.get("phase"),
        "sequence": state.get("sequence"),
        "status": state.get("status"),
        "phase_token": state.get("phase_token"),
        **extra,
    }
    return result


def _semantic_failure(exc: Exception) -> dict[str, Any]:
    """A handoff that cannot be used, classified by its error code."""
    envelope = error_response(exc)
    classification = {"stale_snapshot": "stale",
                      "semantic_handoff_missing": "missing",
                      "semantic_handoff_coverage_mismatch": "coverage_mismatch"}.get(
                          envelope["error_code"], "corrupt")
    return {**envelope, "classification": classification, "fresh": False}


def _schema_example(node: dict[str, Any], definitions: dict[str, Any],
                    seen: set[str] | None = None) -> Any:
    seen = set() if seen is None else set(seen)
    reference = node.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        name = reference.rsplit("/", 1)[-1]
        if name in seen:
            return None
        return _schema_example(definitions.get(name, {}), definitions, seen | {name})
    if "examples" in node and node["examples"]:
        return node["examples"][0]
    if "const" in node:
        return node["const"]
    if "default" in node:
        return node["default"]
    for union_key in ("anyOf", "oneOf"):
        variants = node.get(union_key)
        if isinstance(variants, list) and variants:
            non_null = [item for item in variants if item.get("type") != "null"]
            return _schema_example((non_null or variants)[0], definitions, seen)
    if node.get("type") == "object" or "properties" in node:
        required = set(node.get("required", []))
        return {
            key: _schema_example(value, definitions, seen)
            for key, value in node.get("properties", {}).items()
            if key in required or "default" in value
        }
    if node.get("type") == "array":
        item = _schema_example(node.get("items", {}), definitions, seen)
        count = max(1, int(node.get("minItems", 0))) if item is not None else 0
        return [item for _ in range(count)]
    if node.get("enum"):
        return node["enum"][0]
    pattern = str(node.get("pattern", ""))
    if node.get("type") == "string" and "{8}" in pattern and "{12}" in pattern:
        return "123e4567-e89b-12d3-a456-426614174000"
    if node.get("type") == "string" and "sha256:" in pattern:
        return "sha256:" + "0" * 64
    return {"string": "string", "integer": 0, "number": 0.0, "boolean": False}.get(
        node.get("type")
    )


def _operation_discovery(input_schema: dict[str, Any]) -> list[dict[str, Any]]:
    definitions = input_schema.get("$defs", {})
    operations = input_schema.get("properties", {}).get("operations", {})
    # A tool that also applies a stored plan_id takes ``operations`` as nullable.
    branches = [operations, *operations.get("anyOf", [])]
    pointer, items = next(
        ((f"/properties/operations{'' if index == 0 else f'/anyOf/{index - 1}'}/items",
          branch["items"]) for index, branch in enumerate(branches)
         if isinstance(branch.get("items"), dict)),
        ("/properties/operations/items", {}),
    )
    discriminator = items.get("discriminator", {})
    mapping = discriminator.get("mapping", {})
    if not isinstance(mapping, dict):
        return []
    variants = []
    for operation, reference in sorted(mapping.items()):
        name = str(reference).rsplit("/", 1)[-1]
        schema = definitions.get(name, {})
        variants.append({
            "operation": operation,
            "schema_ref": reference,
            "example": _schema_example(schema, definitions, {name}),
        })
    return [{
        "json_pointer": pointer,
        "discriminator": discriminator.get("propertyName"),
        "variants": variants,
    }] if variants else []


@mcp.tool()
def get_tool_input_schema(api_id: str) -> dict[str, Any]:
    """Return a tool's published input JSON Schema and its wire response contract.

    ``input_schema`` is the schema ``tools/list`` publishes.  ``response_schema`` is the final
    response's contract per ``response_profile`` plus the error envelope; ``response_fields``
    lists its required and optional top-level wire names.
    """
    # Resolve against the full registry, not the visible one: preparing the next
    # phase's call requires reading a schema the current phase hides.
    tool = TOOL_VISIBILITY.get_any_tool(api_id)
    if tool is None:
        return {
            "success": False,
            "schema_version": "mcp_tool_input_schema_lookup.v1",
            "api_id": api_id,
            "error_code": "unknown_api_id",
            "message": f"no deployed MCP tool is registered as {api_id!r}",
            "stop_required": True,
            "probing_allowed": False,
            "available_api_ids": sorted(TOOL_VISIBILITY.all_tool_names()),
        }
    input_schema = mcp.publish_input_schema(tool.parameters)
    schema_hash = "sha256:" + hashlib.sha256(json.dumps(
        input_schema, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    return {
        "success": True,
        "schema_version": "mcp_tool_input_schema_lookup.v1",
        "server_version": __version__,
        "build_git_sha": build_git_sha(),
        "api_id": api_id,
        "schema_hash": schema_hash,
        "input_schema": input_schema,
        "response_fields": response_fields(api_id),
        "response_schema": response_schema(api_id),
        "discovery": {
            "complete_defs": True,
            "defs_count": len(input_schema.get("$defs", {})),
            "enums_are_inline": True,
            "examples_are_generated_from_registered_schema": True,
            "operations": _operation_discovery(input_schema),
        },
    }


def routing_binaries() -> dict[str, Any]:
    """Each routing binary's freshness against the workspace sources (``missing`` when not
    built); a ``stale`` binary refuses every call until ``cargo build --release``."""
    report: dict[str, Any] = {}
    for name, binary in (("routing-engine", binary_path()), ("routing-review", review_binary_path())):
        try:
            report[name] = binary_freshness(name, binary) if binary else {"state": "missing"}
        except KicadAutoError as exc:
            report[name] = {"state": "unavailable", "binary": str(binary), "error": exc.message}
    return report


@mcp.tool()
def server_info() -> dict[str, Any]:
    """Return server identity and backend availability."""
    try:
        cli = executable()
        installed_version = kicad_version()
        format_version = schematic_format_version()
    except Exception as exc:
        return {"success": False, "server": "kicad-auto-mcp", "version": __version__,
                "server_info_schema_version": "kicad_auto_mcp_server_info.v2",
                "build_git_sha": build_git_sha(), "build_dirty": capture_build()["dirty"],
                "runtime_capabilities": runtime_contract(),
                "toolset": TOOL_VISIBILITY.describe(),
                "kicad_cli": None, "error": str(exc)}
    return {"success": True, "server": "kicad-auto-mcp", "version": __version__,
            "server_info_schema_version": "kicad_auto_mcp_server_info.v2",
            "build_git_sha": build_git_sha(), "build_dirty": capture_build()["dirty"],
            "runtime_capabilities": runtime_contract(),
            "toolset": TOOL_VISIBILITY.describe(),
            "kicad_cli": cli,
            "routing_binaries": routing_binaries(),
            "kicad_version": installed_version, "schematic_format_version": format_version,
            "legacy_server_dependency": False,
            "schematic_presentation": {"compiled_plans": True, "rigid_wired_block_move": True,
                                       "obstacle_aware_block_reflow": True,
                                       "local_label_to_wire": "explicit_terminal_bound",
                                       "local_routing_transaction": {
                                           "tool": "apply_topology_preserving_local_routing_transaction",
                                           "semantic_handoff_bound": True,
                                           "orthogonal": True,
                                           "moves_symbols": False,
                                           "creates_power_symbols": False,
                                           "creates_boundary_labels": False,
                                           "preserves_boundary_and_power_nets": True,
                                           "ai_coordinates": False,
                                       }},
            "schematic_topology": {"compiled_plans": False,
                                   "authoring": "explicit_symbol_wire_label_no_connect_operations",
                                   "initial_symbol_placement": "deterministic_semantic_intent_compiler",
                                   "initial_layout": {"layout_policy": ["adaptive", "strict"],
                                                      "allow_auto_reflow": True,
                                                      "sheet_size_policy": ["fixed", "auto_expand"],
                                                      "dynamic_row_height": True,
                                                      "caller_coordinates": False},
                                   "caller_authored_physical_symbol_coordinates": False,
                                   "caller_authored_net_label_coordinates": False,
                                   "validation": "netlist_erc_and_pin_membership"},
            "footprint_resolution": {"batch_hard_filters": [
                "candidate_lib_ids", "component_category", "library", "package_family",
                "body_size", "pitch", "pad_count", "exposed_pad", "pin_pad_contract",
            ],
                # The filter names above are not a value vocabulary; the closed FootprintIntent
                # schema is, and it documents each selector's matching rule.
                "intent_schema": {
                    "api_id": "resolve_footprints_batch",
                    "defs_name": "FootprintIntent",
                    "lookup": "get_tool_input_schema(api_id='resolve_footprints_batch')",
                    "name_selector_matching": "ordered_token_subsequence_of_footprint_lib_id",
                },
                "unresolved_blocker_codes": [
                    "intent_has_no_package_selector",
                    "no_package_selector_matched_any_footprint",
                    "no_matching_candidate_lib_id",
                    "all_shortlisted_candidates_rejected_by_hard_filter",
                ],
                "batch_returns_resolution_id": True,
                "receipt_storage": "project/.kicad-auto/footprint-resolution-receipts",
                "receipt_validation": ["project_path", "expiry", "exact_mpn", "symbol_lib_id",
                                       "footprint_lib_id", "binding_key", "datasheet_evidence_hash",
                                       "library_table_hash", "library_index_hash",
                                       "symbol_index_hash", "pin_pad_contract",
                                       "trusted_binding_contract_sha256",
                                       "trusted_symbol_resource_sha256",
                                       "trusted_footprint_resource_sha256",
                                       "global_binding_retirement"],
                "trusted_binding_fast_path": {
                    "reparse_unchanged_resources": False,
                    "full_index_required": False,
                    "fallback_on_fingerprint_change": True,
                    "excludes_retired_bindings": True,
                },
                "batch_acquisition_modes": [
                    "global_hit", "validated_symbol_default", "indexed_candidate_scan", "failed",
                ],
                "missing_default_route": (
                    "Use resolve_footprint_candidates with intent.candidate_lib_ids or a recognized "
                    "package selector; batch does not guess across the full library."
                ),
                "project_local_component_creation": False,
                "missing_component_policy": "existing_library_or_one_verified_symbol_alternative_or_fail",
                "symbol_lookup_attempt_limit": 2,
                "terminal_error": "component_library_resolution_failed"},
            "schematic_validation": {"default": "fast", "milestones": sorted(MILESTONE_REASONS),
                                     "baseline_cache_key": "schematic_validation_dependencies"},
            "schematic_generation_orchestration": {
                "enforcement": "persistent_phase_token_state_machine",
                "phases": [
                    "requirements", "source_mpn_evidence", "library_contract",
                    "topology_write", "connectivity_contract", "power_flags", "semantic_analysis",
                    "presentation", "erc_static_roundtrip", "immutable_publish",
                ],
                "connectivity_contract_tools": {
                    "prepare": "prepare_connectivity_contract",
                    "commit": "commit_connectivity_gate",
                    "power_close": "close_power_flags",
                    "manifest_transport": "path_plus_sha_then_receipt_id",
                },
                "presentation_requires_phase_token": True,
                "same_class_failure_limit": 2,
                "retry_unlock": "materially_changed_batch_diagnostic",
            },
            "pcb_generation": {"milestone": "m0", "operations": sorted(PCB_M0_OPERATIONS), "candidate_copy_required": True}}


@mcp.tool()
def schematic_generation_preflight(project_path: str, schematic_path: str) -> dict[str, Any]:
    """Fail closed before any schematic source download or component parsing."""
    try:
        return run_schematic_generation_preflight(project_path, schematic_path)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def begin_schematic_generation_workflow(
    schematic_path: str, generation_id: str, generation_staging: str | None = None,
) -> dict[str, Any]:
    """Bind initialized canonical staging and create persistent requirements-phase state."""
    try:
        staging = Path(generation_staging).expanduser() if generation_staging else None
        state = begin_generation_workflow(resolve_schematic_path(schematic_path), generation_id, staging)
        return _workflow_result(state, build=state.get("build"))
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def inspect_schematic_generation_workflow(schematic_path: str,
                                         include_history: bool = False,
                                         response_profile: Literal[
                                             "compact", "summary", "full"
                                         ] = "compact",
                                         artifact_backed: bool = True) -> dict[str, Any]:
    """Read compact workflow state; full is required to inline the receipt chain."""
    try:
        validate_large_response_options(response_profile, artifact_backed)
        state = inspect_generation_workflow(resolve_schematic_path(schematic_path))
        receipts = list(state.get("receipts", []))
        artifact = response_artifact_fields(
            "schematic-generation-workflow", state, schematic_path, artifact_backed,
        )
        recent = receipts[-1] if receipts else None
        recent_summary = None
        if recent:
            snapshot = recent.get("output_snapshot", {})
            recent_summary = {
                "phase": recent.get("phase"),
                "sequence": recent.get("sequence"),
                "artifact_count": len(snapshot.get("artifacts", [])),
                "schematic_sha256": snapshot.get("schematic_sha256"),
            }
        result = {
            "success": True,
            "response_profile": response_profile,
            "phase": state.get("phase"),
            "sequence": state.get("sequence"),
            "status": state.get("status"),
            "phase_token": None,
            "phase_token_status": "opaque_not_disclosed",
            "counts": {"receipts": len(receipts),
                       "allowed_api_ids": len(state.get("allowed_api_ids", []))},
            "recent_receipt": recent_summary,
            **artifact,
        }
        if response_profile in {"summary", "full"}:
            result["allowed_api_ids"] = state.get("allowed_api_ids", [])
        if include_history and response_profile == "summary":
            result["receipt_chain"] = [
                {"phase": item.get("phase"), "sequence": item.get("sequence")}
                for item in receipts
            ]
        if include_history and response_profile == "full":
            result["receipts"] = receipts
        if response_profile == "full":
            result["workflow"] = state
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def get_generation_phase_contract(
    schematic_path: str,
    response_profile: Literal["compact", "summary", "full"] = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Return a hash-bound phase contract; inline schemas only when full is explicit."""
    try:
        validate_large_response_options(response_profile, artifact_backed)
        contract = generation_phase_contract(resolve_schematic_path(schematic_path))
        # The callable expansion of the phase grant is a tool-surface fact.
        contract["allowed_tool_ids"] = sorted(expand_capabilities(contract["allowed_api_ids"]))
        artifact = response_artifact_fields(
            "generation-phase-contract", contract, schematic_path, artifact_backed,
        )
        result = {
            "success": True,
            "response_profile": response_profile,
            "phase": contract.get("phase"),
            "sequence": contract.get("sequence"),
            "status": contract.get("status"),
            "counts": {
                "allowed_api_ids": len(contract.get("allowed_api_ids", [])),
                "allowed_tool_ids": len(contract.get("allowed_tool_ids", [])),
                "required_artifacts": len(contract.get("required_artifacts", [])),
            },
            "required_artifact_kinds": contract.get("required_artifact_kinds", []),
            **artifact,
        }
        if response_profile == "summary":
            rules = contract.get("transition_rules", {})
            result.update({
                "allowed_api_ids": contract.get("allowed_api_ids", []),
                "allowed_tool_ids": contract.get("allowed_tool_ids", []),
                "transition": {
                    "completion_api": rules.get("completion_api"),
                    "next_phase": rules.get("next_phase"),
                    "terminal_status": rules.get("terminal_status"),
                },
                "required_artifacts": [
                    {"kind": item.get("kind"), "producer_api": item.get("producer_api")}
                    for item in contract.get("required_artifacts", [])
                ],
            })
        elif response_profile == "full":
            result.update(contract)
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def build_requirements_receipt(schematic_path: str, phase_token: str) -> dict[str, Any]:
    """requirements producer: freeze staging project_spec.json and signal_intent.json into the
    requirements receipt.

    Validates project_spec.v1 and signal_intent.v1 (same generation_id) and writes a receipt
    holding a copy of both, so Stage 2 edits to project_spec.json (core_parts, board_spec.py)
    never break the receipt chain.
    Submit the returned output_artifacts to complete_schematic_generation_phase.
    """
    try:
        result = create_requirements_receipt(resolve_schematic_path(schematic_path), phase_token)
        return {"success": True, "output_artifacts": result["output_artifacts"]}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def build_topology_write_receipt(
    schematic_path: str, phase_token: str, output_path: str | None = None,
) -> dict[str, Any]:
    """topology_write producer: write the as-built topology_spec.json and the receipt.

    Projects the current schematic (KiCad netlist export, no-connect markers, PWR_FLAG rails)
    into <staging>/topology_spec.json (topology_spec.v1: component, net, no_connect and
    power_flag items) and binds it. Submit output_artifacts to complete_schematic_generation_phase.
    """
    try:
        result = create_topology_write_receipt(
            resolve_schematic_path(schematic_path), phase_token,
            Path(output_path).expanduser().resolve() if output_path else None,
        )
        return {"success": True, **result}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def inspect_and_classify_generation_state(schematic_path: str) -> dict[str, Any]:
    """Revalidate the workflow snapshot/artifact chain and classify whether it is resumable."""
    try:
        result = classify_generation_workflow_state(resolve_schematic_path(schematic_path))
        return {"success": result.get("classification") != "corrupt", **result}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def resume_generation_workflow(
    schematic_path: str, acknowledge_build: str | None = None,
) -> dict[str, Any]:
    """Revalidate an interrupted workflow, rotate its opaque token, and return the new token.

    Gated calls fail with ``build_changed`` once the server's executed code differs from the
    build the workflow recorded at begin.  After reviewing that change, pass the server's
    current build git SHA as ``acknowledge_build`` to continue on it.
    """
    try:
        state = resume_generation_workflow_state(resolve_schematic_path(schematic_path), acknowledge_build)
        return _workflow_result(
            state,
            classification=state.get("classification"),
            chain_valid=state.get("chain_valid"),
            build=state.get("build"),
        )
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def reopen_generation_phase(schematic_path: str, phase_token: str, phase: Literal[
    "library_contract", "topology_write", "connectivity_contract", "power_flags",
    "erc_static_roundtrip",
], reason: str, confirmation_ids: list[str] | None = None) -> dict[str, Any]:
    """Reopen library resolution, topology authoring, or a bounded closure phase.

    ``library_contract`` recovery is accepted only when the schematic still matches that phase's
    input snapshot, so expired footprint receipts can be refreshed before any topology write.
    A reason relying on a user confirmation must cite it (``confirmation_ids`` or ``conf.*`` in
    the text); superseded, undecided or source-unverified transcribed confirmations are rejected.
    """
    try:
        state = reopen_generation_phase_state(
            resolve_schematic_path(schematic_path), phase_token, phase, reason, confirmation_ids,
        )
        reopened = state.get("reopened", {})
        return _workflow_result(state, reopened={
            "phase": reopened.get("phase"),
            "cited_confirmation_ids": reopened.get("cited_confirmation_ids", []),
            "discarded_receipt_count": reopened.get("discarded_receipt_count"),
            "discarded_failure_class_count": reopened.get("discarded_failure_class_count"),
        })
    except Exception as exc:
        return error_response(exc)


def _affected_object_refs(handoff: Path, document: dict[str, Any],
                          affected: dict[str, str]) -> dict[str, Any]:
    """Name the handoff objects a circuit change touches, by symbol UUID."""
    by_uuid: dict[tuple[str, str], str] = {}
    for artifact in document.get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("kind") != "object_refs":
            continue
        path = (handoff.parent / str(artifact.get("path") or "")).resolve()
        if not is_within(path, handoff.parent) or not path.is_file():
            continue
        for item in json.loads(path.read_text(encoding="utf-8")).get("items") or []:
            if not isinstance(item, dict) or not item.get("object_ref_id"):
                continue
            uuid = item.get("uuid") or (item.get("mcp_ref") or {}).get("uuid")
            if uuid:
                scope = (item.get("mcp_ref") or {}).get("sheet_path", "/")
                by_uuid[scope, str(uuid)] = str(item["object_ref_id"])
    object_refs: set[str] = set()
    unbound: set[str] = set()
    for key, reference in affected.items():
        scope = key.rpartition("/")[0] or "/"
        found = {by_uuid[scope, uuid] for uuid in component_uuids(key) if (scope, uuid) in by_uuid}
        object_refs |= found
        if not found:
            unbound.add(reference)
    return {"affected_object_refs": sorted(object_refs),
            "affected_unbound_references": sorted(unbound)}


@mcp.tool()
def validate_existing_semantic_handoff(schematic_path: str,
                                       semantic_handoff_path: str) -> dict[str, Any]:
    """Classify an existing semantic handoff against the schematic on disk.

    ``fresh``: the analysed circuit is the one on disk; ``freshness_basis`` is
    ``semantic_core_snapshot`` (same bytes) or ``field_projection`` (presentation-only edit,
    objects bound to the current snapshot automatically; no rebind). ``rebind_needed``: same
    circuit with stale bindings, including revised fields on pinless mechanical parts. ``scoped_reanalysis``: a user confirmation
    the analysis depends on changed. ``reanalysis_needed``: the circuit changed, part fields such
    as MPN included; ``circuit_diff`` and ``affected_object_refs`` say where. A handoff without a
    schematic projection always needs re-analysis.
    """
    path = resolve_schematic_path(schematic_path)
    handoff = Path(semantic_handoff_path).expanduser().resolve()
    try:
        if not handoff.is_file():
            raise KicadAutoError("semantic_handoff_missing", f"no semantic handoff at {handoff}",
                                 json_pointer="/semantic_handoff_path")
        document = json.loads(handoff.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("semantic handoff root must be an object")
        project = document.get("project") if isinstance(document.get("project"), dict) else {}
        circuit = handoff_circuit_status(path, handoff, project)
        revisions = circuit.get("mechanical_revisions")
        if revisions:
            confirmation = _confirmation_binding(path, handoff, document)
            scoped = (confirmation and confirmation.get("status") == "stale"
                      and confirmation.get("affected_partitions"))
            return {"success": True, "fresh": False,
                    "classification": "scoped_reanalysis" if scoped else circuit["classification"],
                    "mechanical_revisions": revisions, "confirmation_state": confirmation,
                    "electrical_fingerprint": circuit["electrical_fingerprint"]}
        if not circuit["equivalent"] and not circuit.get("mechanical_additions"):
            changed = {"success": True, "classification": "reanalysis_needed", "fresh": False}
            if "diff" in circuit:
                changed["circuit_diff"] = circuit["diff"]
                changed.update(_affected_object_refs(
                    handoff, document, circuit["diff"].get("affected_components") or {}))
            else:
                changed["reason"] = circuit["reason"]
            return changed
        confirmation = _confirmation_binding(path, handoff, document)
        try:
            validated = inspect_semantic_analysis_handoff(path, handoff)
            classification = "fresh"
        except ValueError as original:
            # Same circuit, other bytes: validate as if rebound to the current snapshot.
            rebound = json.loads(json.dumps(document))
            if not isinstance(rebound.get("project"), dict):
                raise original
            rebound["project"]["schematic_sha256"] = schematic_snapshot_sha256(path)
            if confirmation and confirmation.get("status") == "stale":
                rebound["confirmation_state_sha256"] = confirmation["current_sha256"]
                if confirmation.get("projection") is not None:
                    rebound["confirmation_state_projection"] = confirmation["projection"]
                if confirmation.get("dependencies_current") is not None:
                    rebound["confirmation_partition_dependencies"] = confirmation["dependencies_current"]
            validated = inspect_semantic_analysis_handoff(
                path, handoff, manifest_override=rebound,
            )
            validated.update({"path": str(handoff),
                              "sha256": file_sha256(handoff)})
            classification = "rebind_needed"
        if confirmation and confirmation.get("status") == "stale":
            classification = ("scoped_reanalysis" if confirmation.get("affected_partitions")
                              else "rebind_needed")
        return {"success": True, "classification": classification,
                "fresh": classification == "fresh",
                "freshness_basis": validated.get("freshness_basis"),
                "handoff": validated, "unread_changes": circuit.get("unread_changes", {}),
                "electrical_fingerprint": circuit["electrical_fingerprint"],
                "confirmation_state": confirmation}
    except Exception as exc:
        return _semantic_failure(exc)


def _authorize_source_closure(path: Path, phase_token: str | None) -> dict[str, Any] | None:
    """Gate the call when a workflow exists and return its state; ``None`` without one."""
    try:
        inspect_generation_workflow(path)
    except WorkflowGateError as exc:
        if exc.code == "workflow_not_found":
            return None
        raise
    state = authorize_phase(
        new_context(),        path, phase_token or "", "validate_source_evidence_closure",
        {"source_mpn_evidence", "semantic_analysis"},
    )
    return state


@mcp.tool()
def validate_source_evidence_closure(
    schematic_path: str,
    source_refs_path: str | None = None,
    semantic_handoff_path: str | None = None,
    source_refs: list[dict[str, Any]] | None = None,
    component_refs: list[dict[str, Any]] | None = None,
    phase_token: str | None = None,
) -> dict[str, Any]:
    """Validate MPN, source hashes/files, semantic source references and datasheet coverage.

    ``source_refs_path`` and ``semantic_handoff_path`` may point to the canonical JSON artifacts;
    an acquisition pipeline that has not persisted its bundle yet passes the same rows inline:
    ``source_refs`` items are ``{source_id, sha256, local_path, mpn}`` and ``component_refs``
    items are ``{object_ref_id, exact_mpn, source_refs: [source_id]}``.
    When a managed generation workflow is active, the call is phase-gated in source acquisition or
    semantic analysis and can be used as the publish preflight.  In ``source_mpn_evidence`` it is
    the phase's producer: a passed closure returns ``output_artifacts`` holding the
    ``source_mpn_evidence_receipt`` to submit to complete_schematic_generation_phase, and the
    frozen ``signal_intent.json``'s evidence refs must resolve to ``source_refs`` rows.
    """
    try:
        path = resolve_schematic_path(schematic_path)
        state = _authorize_source_closure(path, phase_token)
        phase = state["phase"] if state else None
        result = validate_source_evidence_closure_file(
            schematic_path=path,
            source_refs_path=(Path(source_refs_path).expanduser().resolve()
                              if source_refs_path else None),
            semantic_handoff_path=(Path(semantic_handoff_path).expanduser().resolve()
                                   if semantic_handoff_path else None),
            source_refs=source_refs,
            component_refs=component_refs,
            signal_intent_path=(Path(state["generation_staging"]) / "signal_intent.json"
                                if phase == "source_mpn_evidence" else None),
        )
        if phase == "source_mpn_evidence":
            receipt = persist_generation_artifact(path, "source_mpn_evidence_receipt", result)
            return {**result, "receipt": receipt,
                    **({"output_artifacts": [receipt]} if result.get("status") == "passed"
                       else {})}
        receipt = persist_generation_artifact(path, "source_evidence_closure", result)
        return {**result, "receipt": receipt}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def rebind_semantic_handoff(
    previous_handoff: str, current_schematic: str, final_object_refs: str | None = None,
    phase_token: str | None = None,
    response_profile: Literal["compact", "full"] = "compact",
) -> dict[str, Any]:
    """Create a new immutable semantic staging bundle when the circuit is unchanged.

    Qualifies: ``rebind_needed``; ``fresh`` by ``field_projection`` (re-binds it to the
    current bytes, which a presentation-only edit never requires).  A changed
    field on a pinless mechanical part refreshes its object and footprint assignment. An electrical
    part field such as MPN classifies as ``reanalysis_needed`` and is refused, so stale datasheet
    evidence is never carried forward.  ``final_object_refs`` is a ``semantic_object_refs.v1``
    document (or binding receipt) for the current schematic; omitted, every object is bound from
    the current snapshot as bind-final does.  It must bind every object ID the semantic artifacts
    name.  The new bundle
    holds ``object_binding_receipt.json`` for the rebound handoff (``object_binding_receipt_path``);
    pass it to ``bundle.py finalize-and-publish --binding-receipt`` without a second bind-final.
    ``compact`` returns the new handoff and receipt paths/hashes with binding counts (the
    bindings themselves are in that receipt); ``full`` adds the bindings, rebind receipt, validated
    handoff and workflow state inline.
    """
    if response_profile not in {"compact", "full"}:
        return error_response(ValueError("response_profile must be compact or full"))
    schematic = resolve_schematic_path(current_schematic)
    previous = Path(previous_handoff).expanduser().resolve()
    refs_path = Path(final_object_refs).expanduser().resolve() if final_object_refs else None
    try:
        workflow_state: dict[str, Any] | None = None
        try:
            workflow_state = inspect_generation_workflow(schematic)
        except WorkflowGateError as exc:
            if exc.code != "workflow_not_found":
                raise
        if workflow_state is not None and workflow_state.get("status") == "complete":
            # A finished workflow's chain is immutable; a later presentation edit rebinds into a
            # new staging bundle exactly as if no workflow had run, without touching that chain.
            workflow_state = None
        elif workflow_state is not None:
            authorize_phase(new_context(),
                schematic, phase_token or "", "rebind_semantic_handoff",
                {"semantic_analysis", "presentation", "erc_static_roundtrip"},
            )
        classification = validate_existing_semantic_handoff(
            str(schematic), str(previous),
        )
        if not classification.get("success"):
            return classification
        result = create_rebound_semantic_handoff(previous, schematic, refs_path, classification)
        if workflow_state and workflow_state.get("phase") == "presentation":
            workflow_rebind = rebind_generation_phase_artifact(
                schematic, phase_token or "", {
                    "kind": "semantic_analysis_handoff",
                    "path": result["semantic_handoff_path"],
                    "sha256": result["semantic_handoff_sha256"],
                },
            )
            result["workflow_rebind_receipt"] = workflow_rebind
        elif workflow_state and workflow_state.get("phase") == "erc_static_roundtrip":
            # The presentation receipt already follows the semantic receipt, so the chain keeps
            # the provisional handoff; the verifier binds the rebound one by path instead.
            result["workflow_rebind"] = (
                "not_recorded: pass semantic_handoff_path and object_binding_receipt_path to "
                "audit_generation_evidence_closure and finalize_schematic_verification")
        if response_profile == "full":
            return {**result, "response_profile": "full"}
        return _compact_rebind_result(result, schematic)
    except Exception as exc:
        return _semantic_failure(exc)


_REBIND_SUMMARY_KEYS = (
    "success", "classification", "previous_analysis_id", "analysis_id",
    "semantic_handoff_path", "semantic_handoff_sha256",
    "object_binding_receipt_path", "object_binding_receipt_sha256",
    "schematic_sha256", "electrical_fingerprint", "workflow_rebind", "mechanical_revisions",
)


def _compact_rebind_result(result: dict[str, Any], schematic: Path) -> dict[str, Any]:
    """Keep the rebound handoff and binding receipt locators; the rows live in that receipt."""
    compact = {key: result[key] for key in _REBIND_SUMMARY_KEYS if key in result}
    compact["response_profile"] = "compact"
    compact["counts"] = {
        "bindings": len(result.get("bindings") or []),
        "changed_refs": len(result.get("rebind_receipt", {}).get("changed_refs") or []),
    }
    workflow = result.get("workflow_rebind_receipt")
    if isinstance(workflow, dict):
        state = workflow.get("workflow") or {}
        compact["workflow_rebind_receipt"] = {
            **{key: workflow[key] for key in ("success", "before_snapshot", "after_snapshot",
                                               "receipt_sha256") if key in workflow},
            "phase": state.get("phase"), "sequence": state.get("sequence"),
        }
    compact.update(response_artifact_fields(
        "semantic-handoff-rebind", result, str(schematic), True,
    ))
    return compact


_GENERATION_SEMANTIC_BINDINGS = (
    "project_spec", "parameter_results", "connectivity_contract", "source_refs",
    "footprint_assignment", "placement_analysis_evidence",
)


def _generation_semantic_binding_gaps(handoff: dict[str, Any]) -> list[str]:
    if handoff.get("analysis_mode") != "generated_compile":
        return []
    hashes = handoff.get("input_hashes")
    if not isinstance(hashes, dict):
        return list(_GENERATION_SEMANTIC_BINDINGS)
    return [
        kind for kind in _GENERATION_SEMANTIC_BINDINGS
        if not isinstance(hashes.get(kind), str) or not hashes[kind]
    ]


def _generation_semantic_binding_mismatches(handoff: dict[str, Any]) -> list[str]:
    hashes = handoff.get("input_hashes")
    if handoff.get("analysis_mode") != "generated_compile" or not isinstance(hashes, dict):
        return []
    return [
        kind for kind in _GENERATION_SEMANTIC_BINDINGS
        if isinstance(hashes.get(f"generation.{kind}"), str)
        and hashes.get(kind) != hashes[f"generation.{kind}"]
    ]


def _validate_and_publish_semantic_handoff(
    schematic_path: str, semantic_handoff_path: str, phase_token: str,
    response_profile: str = "compact",
) -> dict[str, Any]:
    try:
        if response_profile not in {"compact", "full"}:
            raise ValueError("response_profile must be compact or full")
        path = resolve_schematic_path(schematic_path)
        authorize_phase(new_context(), path, phase_token, "validate_and_publish_semantic_handoff",
                                   {"semantic_analysis"})
        classification = validate_existing_semantic_handoff(
            schematic_path, semantic_handoff_path,
        )
        if not classification.get("success"):
            return classification
        if classification.get("classification") != "fresh":
            return {**classification, "success": False}
        handoff = Path(semantic_handoff_path).expanduser().resolve()
        handoff_document = json.loads(handoff.read_text(encoding="utf-8"))
        source_closure = validate_source_evidence_closure_file(
            schematic_path=path, semantic_handoff_path=handoff,
        )
        if not source_closure.get("gate_passed"):
            return {
                "success": False,
                "classification": "source_evidence_closure_failed",
                "fresh": True,
                "error": "WorkflowGateError",
                "error_code": "source_evidence_closure_failed",
                "message": "semantic handoff source evidence closure is incomplete",
                "json_pointer": "/artifacts/source_refs",
                "closure": source_closure,
                "suggested_correction": "Repair source refs, hashes and MPN evidence, then retry publish.",
            }
        closure_artifact = persist_generation_artifact(
            path, "source_evidence_closure", source_closure,
        )
        missing_bindings = _generation_semantic_binding_gaps(handoff_document)
        mismatched_bindings = _generation_semantic_binding_mismatches(handoff_document)
        if missing_bindings or mismatched_bindings:
            return {
                "success": False,
                "classification": "generation_attach_incompatible",
                "fresh": True,
                "error": "WorkflowGateError",
                "error_code": "semantic_handoff_generation_bindings_invalid",
                "message": "generated semantic handoff has missing or mismatched attach bindings",
                "json_pointer": "/input_hashes",
                "missing_bindings": missing_bindings,
                "mismatched_bindings": mismatched_bindings,
                "required_bindings": list(_GENERATION_SEMANTIC_BINDINGS),
                "suggested_correction": (
                    "Re-run compile-generated or bind every missing input before publication."
                ),
            }
        semantic = classification["handoff"]
        readiness = semantic.get("readiness", {})
        if readiness.get("schematic_ready") is not True:
            return {
                "success": False,
                "classification": "schematic_not_ready",
                "fresh": True,
                "error": "WorkflowGateError",
                "error_code": "semantic_handoff_schematic_not_ready",
                "message": "semantic handoff must be schematic_ready before publication",
                "json_pointer": "/coverage/readiness/schematic_ready",
                "actual": readiness.get("schematic_ready"),
                "expected": True,
            }
        validated_snapshot = str(classification["handoff"].get("schematic_sha256") or "")
        current_snapshot = schematic_snapshot_sha256(path)
        if validated_snapshot != current_snapshot:
            raise WorkflowGateError("schematic changed while semantic handoff was being published")
        artifact = {"kind": "semantic_analysis_handoff", "path": str(handoff),
                    "sha256": file_sha256(handoff)}
        transition = complete_phase_with_git_checkpoint(
            path, phase_token, [artifact, closure_artifact], phase="semantic_analysis",
        )
        published = {"success": True, "semantic_handoff": classification["handoff"],
                     "source_evidence_closure": source_closure,
                     "source_evidence_closure_receipt": closure_artifact,
                     **transition}
        if response_profile == "full":
            return {**published, "response_profile": "full"}
        return {
            **_workflow_result(transition, gate_passed=True),
            "response_profile": "compact",
            "semantic_handoff_receipt": artifact,
            "source_evidence_closure_receipt": closure_artifact,
            "git_checkpoint": transition.get("git_checkpoint"),
            "counts": {**source_closure.get("counts", {}),
                       "workflow_receipts": len(transition.get("receipts") or [])},
            **response_artifact_fields(
                "semantic-handoff-publication", published, str(path), True,
            ),
        }
    except Exception as exc:
        return _semantic_failure(exc)


@mcp.tool()
def validate_and_publish_semantic_handoff(
    schematic_path: str, semantic_handoff_path: str, phase_token: str,
    response_profile: Literal["compact", "full"] = "compact",
) -> dict[str, Any]:
    """Publish a fresh handoff once its schematic semantic scope is ready.

    ``compact`` returns the gate outcome, the next phase and token, the bound receipts, the Git
    checkpoint and closure counts; the validated handoff, closure and workflow state go to an
    artifact.  ``full`` returns them inline.
    """
    return _validate_and_publish_semantic_handoff(
        schematic_path, semantic_handoff_path, phase_token, response_profile,
    )


@mcp.tool()
def complete_schematic_generation_phase(
    schematic_path: str, phase_token: str, output_artifacts: list[GenerationArtifactBinding],
) -> dict[str, Any]:
    """Bind typed artifact paths (computing SHA-256 when omitted) and rotate the token."""
    try:
        path = resolve_schematic_path(schematic_path)
        output_artifacts = [
            item.model_dump() if hasattr(item, "model_dump") else item
            for item in output_artifacts
        ]
        state = inspect_generation_workflow(path)
        if state.get("phase") in {
            "connectivity_contract", "power_flags", "erc_static_roundtrip", "immutable_publish",
        }:
            raise WorkflowGateError(
                f"phase {state.get('phase')} requires its dedicated project-owned validator"
            )
        state = complete_phase_with_git_checkpoint(
            path, phase_token, output_artifacts,
        )
        return _workflow_result(state, git_checkpoint=state.get("git_checkpoint"))
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def record_schematic_generation_compile_failure(
    schematic_path: str, phase_token: str, failure_class: str,
    input_digest: str, diagnostics: dict[str, Any],
) -> dict[str, Any]:
    """Count same-class failures and require aggregate diagnosis after the second failure."""
    try:
        state = record_generation_failure(
            resolve_schematic_path(schematic_path), phase_token, failure_class, input_digest, diagnostics,
        )
        record = state.get("failure_budget", {}).get("classes", {}).get(failure_class, {})
        return _workflow_result(
            state,
            failure_class=failure_class,
            attempt_count=record.get("count"),
            diagnosis_required=state.get("status") == "diagnosis_required",
        )
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def resume_schematic_generation_after_batch_diagnosis(
    schematic_path: str, phase_token: str, failure_class: str,
    changed_input_digest: str, diagnostic_artifact: dict[str, Any],
) -> dict[str, Any]:
    """Unlock one batch retry only after diagnosis produces materially changed input."""
    try:
        state = resume_generation_after_diagnosis(
            resolve_schematic_path(schematic_path), phase_token, failure_class,
            changed_input_digest, diagnostic_artifact,
        )
        return _workflow_result(state, diagnosis_resolved=True)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def initialize_kicad_project(project_path: str) -> dict[str, Any]:
    """Create a new project plus a four-layer blank PCB; never overwrites existing files.

    Fresh boards default to ``F.Cu``/``B.Cu`` signal layers, with ``In1.Cu``
    reserved for ground and ``In2.Cu`` reserved for power.  Its stackup is a
    prototype only and requires a fabrication profile before ordering.
    """
    try:
        return create_kicad_project(project_path)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def initialize_project_git_repository(project_path: str) -> dict[str, Any]:
    """Create a project-local Git repository and baseline rollback checkpoint if missing."""
    try:
        project = Path(project_path).expanduser().resolve()
        if project.suffix != ".kicad_pro" or not project.is_file():
            raise ValueError("project_path must name an existing .kicad_pro")
        return create_project_git_repository(project.parent)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def export_project_sources(project_root: str, dry_run: bool = True) -> dict[str, Any]:
    """Export public sources into the project's committed, flat ``sources/`` as real files.

    ``.kicad-auto/`` stays machine-local; only sources with a public download URL are copied
    out of ``.kicad-auto/sources``.  User uploads are never exported.  One-way: hand-added
    files are reported as ``unmanaged`` and edited exports as ``conflicts``, never imported or
    overwritten.  Applying also adds ``.kicad-auto/`` to Git's ``info/exclude``.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = run_project_source_export(project_root, dry_run=dry_run)
        if not dry_run:
            result["local_state"] = ensure_local_state_excluded(project_root)
        return {**result, "applied": not dry_run}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def export_project_release(project_root: str, target_repo: str, mode: str = "plain",
                           include: list[str] | None = None, exclude: list[str] | None = None,
                           dry_run: bool = True) -> dict[str, Any]:
    """Sync the project's HEAD into a public repository checkout; no local history leaves.

    Publishes the KiCad files, ``${KIPRJMOD}`` libraries/models, exported ``sources/`` and
    root README/LICENSE; other tracked paths are listed in ``excluded`` unless in ``include``;
    ``exclude`` withholds selected ones (both globs or directories).  The target keeps its dot paths; every other file mirrors the export.  ``stealth``
    also strips kicad-auto properties, generators and rule names, and refuses while any
    kicad-auto mention remains (``traces``).  Commit and push the target yourself.

    dry_run defaults to true: preview only; check ``applied``.
    """
    try:
        result = run_project_release_export(project_root, target_repo, mode=mode,
                                            include=include, exclude=exclude,
                                            dry_run=dry_run)
        return {**result, "applied": not dry_run}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def inspect_schematic_editor_state(schematic_path: str) -> dict[str, Any]:
    """Report disk hash, KiCad lock/session risk, and deliberately unknown GUI diagnostics state."""
    try:
        return {"success": True, **schematic_editor_state(resolve_schematic_path(schematic_path))}
    except Exception as exc:
        return error_response(exc)



__all__ = [name for name in globals() if not name.startswith("__")]
