"""Persistent, hash-bound phase control for schematic generation.

The store is deliberately independent of the MCP transport so the same guards can be used by
CLI publishers and unit tests.  Tokens are opaque, single-phase capabilities: every successful
transition rotates the token and invalidates the previous one.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import secrets
from pathlib import Path
from typing import Any, Callable, Iterable

from ..core.errors import KicadAutoError, as_typed
from ..sch.confirmation_projection import confirmation_queue_path
from ..sch.confirmation_rules import (check_cited_confirmations, cited_confirmation_ids,
                                      claims_user_confirmation, load_confirmation_queue)
from ..sch.generation_artifact_schemas import (PublicSchemaUnavailable,
                                               UnsupportedSemanticArtifact,
                                               footprint_assignment_content_errors,
                                               load_public_schema, public_schema_path,
                                               schema_errors, semantic_artifact_schema_errors,
                                               summarize_errors)
from ..core.build_identity import capture_build, executed_code_differs
from ..sch.schematic_projection import topology_spec_document
from ..core.schematic_files import schematic_snapshot_sha256
from ..core.hash_utils import digest_hex, file_sha256, sha256_ref
from ..core.fileio import is_within, json_text, write_bytes_atomic, write_json_atomic
from ..pcb.project_init import create_git_checkpoint
from .context import RequestContext, bind_target


SCHEMA_VERSION = "schematic_generation_workflow.v1"
PHASES = (
    "requirements",
    "source_mpn_evidence",
    "library_contract",
    "topology_write",
    "connectivity_contract",
    "power_flags",
    "semantic_analysis",
    "presentation",
    "erc_static_roundtrip",
    "immutable_publish",
)
REOPENABLE_PHASES = (
    "library_contract", "topology_write", "connectivity_contract", "power_flags",
    "erc_static_roundtrip",
)
REQUIRED_OUTPUT_KINDS = {
    "requirements": {"requirements_receipt"},
    "source_mpn_evidence": {"source_mpn_evidence_receipt"},
    "library_contract": {"library_contract_receipt"},
    "topology_write": {"topology_write_receipt", "topology_spec"},
    "connectivity_contract": {"connectivity_contract_receipt"},
    "power_flags": {"power_flag_receipt"},
    "semantic_analysis": {"semantic_analysis_handoff"},
    "presentation": {"presentation_receipt"},
    "erc_static_roundtrip": {"verification_receipt", "evidence_closure_receipt"},
    "immutable_publish": {"published_handoff"},
}
POST_PUBLISH_FIELD_EDIT_API_IDS = frozenset({
    "edit_schematic_symbol_properties", "set_schematic_symbol_attributes",
    "assign_validated_footprint", "create_footprint_resolution_receipt",
})


ALLOWED_API_IDS = {
    # ``component_preferences``: the user's part preferences are recorded from the prompt in
    # requirements and consulted wherever a part is chosen, up to functional-block passives.
    "requirements": {"read", "get_generation_phase_contract", "component_preferences",
                     "build_requirements_receipt", "complete_schematic_generation_phase"},
    "source_mpn_evidence": {"read", "get_generation_phase_contract", "source_acquisition",
                            "component_preferences", "validate_source_evidence_closure",
                            "complete_schematic_generation_phase"},
    # A user-locked part with no vendor KiCad symbol gets its project symbol here, before the
    # footprint assignment binds it.
    "library_contract": {"read", "get_generation_phase_contract", "library_resolution",
                         "component_preferences", "build_footprint_assignment",
                         "create_project_symbol_from_pin_table",
                         "complete_schematic_generation_phase"},
    "topology_write": {
        "read", "get_generation_phase_contract", "build_topology_write_receipt",
        "component_preferences",
        "reflow_schematic_blocks",
        # Topology-preserving pin-side local reflow is the non-rigid counterpart
        # to the audited block translation above.  It is allowed only here so
        # every candidate still passes the topology/netlist milestone gate and
        # is bound into the topology-write receipt.
        "experimental_chip_centric_logical_reflow",
        "experimental_normalize_schematic_text_orientation",
        "experimental_deduplicate_schematic_net_labels",
        "experimental_reflow_owner_local_decoupling",
        # Plans a block's declared pin-attached parts (decoupling, pull-up/pull-down, shunt, series,
        # chains) together, moves each beside its exact owner pin and draws the wire; an
        # unplaceable part keeps its labels as an advisory.  Nets must not change.
        "place_block_attached_parts",
        # Joins a block's same-net pins that meet only through repeated local labels with drawn
        # wires and keeps one label; KiCad netlist membership must stay identical.
        "join_block_local_labels",
        # Value/field edits on an existing symbol (a revised capacitance, dielectric or voltage
        # rating).  Without it a reopened revision cannot change a part parameter at all.
        "edit_schematic_symbol_properties",
        "apply_schematic_edit_transaction",
        "add_schematic_symbol", "preflight_batch_symbol_layout", "batch_add_schematic_symbols",
        "delete_schematic_objects",
        # Removing a symbol (for example a power symbol on the wrong connector pin) is part of a
        # topology correction; the replacement is added through the normal add/transaction APIs.
        "batch_delete_schematic_symbols",
        "add_schematic_wire",
        "add_schematic_net_label", "batch_add_schematic_net_labels",
        "add_standard_power_symbol", "batch_add_standard_power_symbols", "add_no_connect",
        "add_no_connects_to_unused_pins",
        "set_schematic_field_visibility",
        "validate_schematic_functional_block_connectivity",
        "resolve_net_label_anchors", "complete_schematic_generation_phase",
    },
    "connectivity_contract": {
        "read", "get_generation_phase_contract", "prepare_connectivity_contract",
        "commit_connectivity_gate",
        "apply_schematic_edit_transaction",
    },
    "power_flags": {"read", "get_generation_phase_contract", "add_schematic_symbol",
                    "apply_schematic_edit_transaction",
                    "set_schematic_field_visibility",
                    "apply_safe_erc_fix",
                    "precheck_power_flags", "close_power_flags"},
    "semantic_analysis": {"read", "get_generation_phase_contract",
                          "complete_schematic_generation_phase",
                          "validate_source_evidence_closure",
                          "validate_existing_semantic_handoff", "rebind_semantic_handoff",
                          "validate_and_publish_semantic_handoff"},
    "presentation": {
        "read", "get_generation_phase_contract",
        "validate_existing_semantic_handoff", "rebind_semantic_handoff",
        "create_schematic_block", "preflight_presentation",
        "validate_schematic_block_layout", "move_schematic_block", "reflow_schematic_blocks",
        "compile_semantic_presentation_transaction", "apply_presentation_transaction",
        "semantic_presentation_coverage",
        "apply_topology_preserving_local_routing_transaction",
        "join_block_local_labels",
        # Stage 6 exits on lint plus coverage, and the compiled transaction emits only
        # group operations, so field auto-placement has no route through it.  Both are
        # ordinary stage-6 work rather than an escape hatch.
        "run_schematic_presentation_lint", "autoplace_schematic_fields",
        "complete_schematic_generation_phase",
    },
    "erc_static_roundtrip": {
        "read", "get_generation_phase_contract", "add_no_connects_to_unused_pins",
        "apply_safe_erc_fix", "erc", "static", "roundtrip",
        # A presentation-late or ERC-fix schematic change leaves the handoff ``rebind_needed``.
        # The rebind writes only a new semantic staging bundle, never the schematic or a receipt.
        "rebind_semantic_handoff",
        "audit_generation_evidence_closure", "finalize_schematic_verification",
    },
    "immutable_publish": {"read", "get_generation_phase_contract", "bundle_publish"},
}
for _phase_api_ids in ALLOWED_API_IDS.values():
    _phase_api_ids.update({
        "record_schematic_generation_compile_failure",
        "resume_schematic_generation_after_batch_diagnosis",
    })
for _phase in PHASES[PHASES.index("library_contract"):]:
    ALLOWED_API_IDS[_phase].add("reopen_generation_phase")
# Library-contract artifacts may be refreshed in place once a topology_write receipt binds the
# topology the refresh must leave unchanged; before that, reopen ``library_contract`` instead.
LIBRARY_CONTRACT_REFRESH_PHASES = PHASES[PHASES.index("connectivity_contract"):]
for _phase in LIBRARY_CONTRACT_REFRESH_PHASES:
    ALLOWED_API_IDS[_phase].add("refresh_library_contract_artifacts")
# The semantic handoff binds footprint_assignment.json's hash (compile-generated input hashes and
# attach-semantic), so this receipt and every later one depend on the library-contract content.
LIBRARY_CONTRACT_DEPENDENT_PHASE = "semantic_analysis"
MAX_SAME_CLASS_FAILURES = 2

ARTIFACT_BINDING_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "path"],
    "properties": {
        "kind": {"type": "string", "minLength": 1},
        "path": {"type": "string", "minLength": 1},
        "sha256": {"type": "string", "pattern": r"^sha256:[0-9a-f]{64}$"},
    },
}
TOPOLOGY_WRITE_RECEIPT_SCHEMA = {
    "$id": "https://kicad-auto.local/schemas/topology_write_receipt.v1",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version", "workflow_id", "generation_id", "phase", "schematic_sha256",
        "topology_spec", "status", "created_at",
    ],
    "properties": {
        "schema_version": {"const": "topology_write_receipt.v1"},
        "workflow_id": {"type": "string", "minLength": 1},
        "generation_id": {"type": "string", "minLength": 1},
        "phase": {"const": "topology_write"},
        "schematic_sha256": {"type": "string", "pattern": r"^sha256:[0-9a-f]{64}$"},
        "topology_spec": ARTIFACT_BINDING_SCHEMA,
        "status": {"const": "passed"},
        "created_at": {"type": "string", "format": "date-time"},
    },
}
REQUIREMENTS_RECEIPT_SCHEMA = {
    "$id": "https://kicad-auto.local/schemas/requirements_receipt.v2",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version", "workflow_id", "generation_id", "phase", "project_spec",
        "requirements", "signal_intent", "interface_intent", "status", "created_at",
    ],
    "properties": {
        "schema_version": {"const": "requirements_receipt.v2"},
        "workflow_id": {"type": "string", "minLength": 1},
        "generation_id": {"type": "string", "minLength": 1},
        "phase": {"const": "requirements"},
        "project_spec": ARTIFACT_BINDING_SCHEMA,
        "requirements": {
            "type": "object",
            "description": "Frozen copy of project_spec.json at requirements completion.",
        },
        "signal_intent": ARTIFACT_BINDING_SCHEMA,
        "interface_intent": {
            "type": "object",
            "description": "Frozen copy of signal_intent.json (signal_intent.v1): the interface "
                           "intent Stage 4 consumes and Stage 5 resolves into signal paths.",
        },
        "status": {"const": "passed"},
        "created_at": {"type": "string", "format": "date-time"},
    },
}
SOURCE_MPN_EVIDENCE_RECEIPT_SCHEMA = {
    "$id": "https://kicad-auto.local/schemas/source_mpn_evidence_receipt.v1",
    "type": "object",
    "additionalProperties": True,
    "required": ["schema_version", "status", "gate_passed"],
    "properties": {
        "schema_version": {"const": "source_evidence_closure.v1"},
        "status": {"const": "passed"},
        "gate_passed": {"const": True},
    },
}
ARTIFACT_CONTENT_SCHEMAS = {
    "requirements_receipt": REQUIREMENTS_RECEIPT_SCHEMA,
    "source_mpn_evidence_receipt": SOURCE_MPN_EVIDENCE_RECEIPT_SCHEMA,
    "topology_write_receipt": TOPOLOGY_WRITE_RECEIPT_SCHEMA,
}
# Artifact kinds whose content is a sch-generation public schema, by schema ``$id``.
ARTIFACT_PUBLIC_SCHEMAS = {
    "library_contract_receipt": "footprint_assignment.v1",
    "topology_spec": "topology_spec.v1",
}
# Rules beyond the JSON schema for a public schema; the rules include the schema itself.
_PUBLIC_CONTENT_RULES = {
    "footprint_assignment.v1": footprint_assignment_content_errors,
}
ARTIFACT_PRODUCERS = {
    "requirements_receipt": "build_requirements_receipt",
    "source_mpn_evidence_receipt": "validate_source_evidence_closure",
    "library_contract_receipt": "build_footprint_assignment",
    "topology_write_receipt": "build_topology_write_receipt",
    "connectivity_contract_receipt": "commit_connectivity_gate",
    "power_flag_receipt": "close_power_flags",
    "semantic_analysis_handoff": "validate_and_publish_semantic_handoff",
    "presentation_receipt": "validate_semantic_presentation_coverage",
    "evidence_closure_receipt": "audit_generation_evidence_closure",
    "verification_receipt": "finalize_schematic_verification",
}
DEDICATED_COMPLETION_TOOLS = {
    "connectivity_contract": "commit_connectivity_gate",
    "power_flags": "close_power_flags",
    "semantic_analysis": "validate_and_publish_semantic_handoff",
    "erc_static_roundtrip": "finalize_schematic_verification",
    "immutable_publish": "bundle_publish",
}


class WorkflowGateError(KicadAutoError, ValueError):
    """The generation workflow refuses this operation now."""

    def __init__(self, message: str, code: str = "workflow_gate_refused") -> None:
        super().__init__(code, message)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def phase_token_sha256(token: str) -> str:
    return sha256_ref(token.encode())


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def workflow_state_path(schematic: Path) -> Path:
    """Where a schematic's generation workflow state lives: beside the schematic, keyed by path."""
    schematic = schematic.resolve()
    identity = hashlib.sha256(str(schematic).encode()).hexdigest()[:20]
    return schematic.parent / ".kicad-auto" / "generation-workflows" / f"{identity}.json"


def validate_generation_id(value: str) -> str:
    generation_id = value.strip()
    suffix = generation_id.removeprefix("gen-")
    if (not generation_id.startswith("gen-") or not suffix
            or not (suffix[0].isascii() and suffix[0].isalnum())
            or any(
                not (character.isascii() and (character.isalnum() or character in "._-"))
                for character in suffix
            )):
        raise WorkflowGateError("generation_id must use the canonical gen-<id> naming rule")
    return generation_id


def canonical_generation_staging(schematic: Path, generation_id: str) -> Path:
    """Return the only unpublished bundle directory allowed for a generation workflow."""
    generation_id = validate_generation_id(generation_id)
    return (
        schematic.resolve().parent / ".kicad-auto" / "staging" / generation_id
    ).resolve()


def _validate_generation_staging(
    schematic: Path, generation_id: str, staging: Path,
) -> dict[str, Any]:
    canonical = staging.expanduser().resolve()
    manifest_path = canonical / "handoff_manifest.json"
    if not manifest_path.is_file():
        raise WorkflowGateError(
            "canonical generation staging is not initialized; run bundle.py init first"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise WorkflowGateError(f"generation staging manifest is invalid: {exc}") from exc
    if manifest.get("schema_version") != "sch_generation_handoff.v1":
        raise WorkflowGateError("generation staging has an unsupported handoff schema")
    if manifest.get("generation_id") != generation_id:
        raise WorkflowGateError("generation staging ID does not match the workflow")
    project = manifest.get("project")
    if not isinstance(project, dict):
        raise WorkflowGateError("generation staging project binding is missing")
    project_root = (canonical / str(project.get("project_root", ""))).resolve()
    expected_staging = (
        project_root / ".kicad-auto" / "staging" / generation_id
    ).resolve()
    if canonical != expected_staging:
        raise WorkflowGateError(
            f"generation staging must be the canonical directory: {expected_staging}"
        )
    staged_schematic = (project_root / str(project.get("schematic_path", ""))).resolve()
    if staged_schematic != schematic.resolve():
        raise WorkflowGateError("generation staging schematic binding mismatch")
    return manifest


# Observers learn every workflow state this process persists.  Tool visibility
# subscribes here instead of enumerating the tools that advance a phase: every
# transition below funnels through ``_write_state``, so a new transition cannot
# forget to announce itself.  ``adopt`` marks begin/resume/complete/reopen, the
# transitions that make a workflow the one this process gates; reads announce
# nothing, so inspecting another schematic never moves the gate.
_STATE_OBSERVERS: list[Callable[[dict[str, Any], bool], None]] = []


def register_state_observer(callback: Callable[[dict[str, Any], bool], None]) -> None:
    """Subscribe to persisted workflow states.  Observers must not raise."""
    _STATE_OBSERVERS.append(callback)


def _write_state(state_path: Path, state: dict[str, Any], *, adopt: bool = False) -> None:
    """Persist workflow state and announce it."""
    write_json_atomic(state_path, state)
    for callback in _STATE_OBSERVERS:
        try:
            callback(state, adopt)
        except Exception:
            # A presentation concern must never break a persisted state machine.
            pass


def _load(schematic: Path) -> tuple[Path, dict[str, Any]]:
    state_path = workflow_state_path(schematic)
    if not state_path.is_file():
        raise WorkflowGateError("no active schematic generation workflow", "workflow_not_found")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if state.get("schema_version") != SCHEMA_VERSION:
        raise WorkflowGateError("unsupported schematic generation workflow state")
    if state.get("schematic_path") != str(schematic.resolve()):
        raise WorkflowGateError("workflow schematic binding mismatch")
    return state_path, state


def _public(state: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    result = {key: value for key, value in state.items() if key != "phase_token_sha256"}
    if state.get("status") == "complete":
        result["allowed_api_ids"] = sorted(POST_PUBLISH_FIELD_EDIT_API_IDS)
    if token is not None:
        result["phase_token"] = token
    return result


def begin_workflow(
    schematic: Path, generation_id: str, generation_staging: Path | None = None,
) -> dict[str, Any]:
    schematic = schematic.resolve()
    if not schematic.is_file():
        # Every phase gates create_schematic, so a workflow begun on a missing sheet could
        # never write its topology.
        raise WorkflowGateError(f"schematic_missing: {schematic} does not exist; create it with "
                                "create_schematic before beginning the workflow")
    generation_id = generation_id.strip()
    staging = generation_staging or canonical_generation_staging(schematic, generation_id)
    _validate_generation_staging(schematic, generation_id, staging)
    state_path = workflow_state_path(schematic)
    if state_path.exists():
        existing = json.loads(state_path.read_text(encoding="utf-8"))
        if existing.get("status") in {"active", "diagnosis_required"}:
            raise WorkflowGateError("an active schematic generation workflow already exists")
    token = secrets.token_urlsafe(32)
    state = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": f"workflow-{secrets.token_hex(12)}",
        "generation_id": generation_id,
        "generation_staging": str(staging.resolve()),
        "staging_manifest_sha256_at_begin": file_sha256(
            staging.resolve() / "handoff_manifest.json"
        ),
        "schematic_path": str(schematic),
        "phase": PHASES[0],
        "allowed_api_ids": sorted(ALLOWED_API_IDS[PHASES[0]]),
        "sequence": 0,
        "status": "active",
        "phase_token_sha256": phase_token_sha256(token),
        "phase_input": _snapshot(schematic, []),
        "receipts": [],
        "failure_budget": {"maximum": MAX_SAME_CLASS_FAILURES, "classes": {}},
        "build": _build_record(),
        "created_at": _now(),
        "updated_at": _now(),
    }
    _write_state(state_path, state, adopt=True)
    return _public(state, token)


def _build_record() -> dict[str, Any]:
    build = capture_build()
    return {"git_sha": build.get("git_sha"), "dirty": build.get("dirty"), "recorded_at": _now()}


def build_change(state: dict[str, Any]) -> dict[str, Any] | None:
    """How this process's build differs from the one the workflow was begun or acknowledged on.

    Only executed code counts (see ``build_identity.EXECUTED_PATHS``): a commit that moved docs or
    skills is the same build.  A process with uncommitted executed edits differs from a clean
    recorded build even at the same commit.  ``None`` when the builds match or are unknown.
    """
    recorded = state.get("build") or {}
    current = capture_build()
    recorded_sha, current_sha = recorded.get("git_sha"), current.get("git_sha")
    if not recorded_sha or not current_sha:
        return None
    became_dirty = bool(current.get("dirty")) and not recorded.get("dirty")
    if not became_dirty and not executed_code_differs(recorded_sha, current_sha):
        return None
    return {"recorded_git_sha": recorded_sha, "recorded_dirty": recorded.get("dirty"),
            "current_git_sha": current_sha, "current_dirty": current.get("dirty")}


def _require_same_build(state: dict[str, Any]) -> None:
    change = build_change(state)
    if change is not None:
        raise WorkflowGateError(
            f"build_changed: the workflow was begun on kicad-auto build "
            f"{change['recorded_git_sha']} (dirty={change['recorded_dirty']}) but this process "
            f"runs {change['current_git_sha']} (dirty={change['current_dirty']}) with different "
            "executed code; review the change, then call resume_generation_workflow with "
            f"acknowledge_build={change['current_git_sha']} to continue on it", "build_changed"
        )


def inspect_workflow(schematic: Path) -> dict[str, Any]:
    _, state = _load(schematic.resolve())
    return _public(state)


def phase_contract(schematic: Path) -> dict[str, Any]:
    """Return the executable public contract for the current workflow phase."""
    _, state = _load(schematic.resolve())
    phase = str(state["phase"])
    phase_index = PHASES.index(phase)
    reopenable_phases = [
        candidate for candidate in REOPENABLE_PHASES
        if PHASES.index(candidate) <= phase_index
    ]
    artifacts = [
        {
            "kind": kind,
            "producer_api": ARTIFACT_PRODUCERS.get(kind),
            "artifact_schema": ARTIFACT_BINDING_SCHEMA,
            "binding_schema": ARTIFACT_BINDING_SCHEMA,
            **_content_contract(kind),
        }
        for kind in sorted(REQUIRED_OUTPUT_KINDS[phase])
    ]
    return {
        "schema_version": "schematic_generation_phase_contract.v1",
        "workflow_id": state["workflow_id"],
        "generation_id": state["generation_id"],
        "schematic_path": state["schematic_path"],
        "phase": phase,
        "sequence": state["sequence"],
        "status": state["status"],
        "allowed_api_ids": sorted(POST_PUBLISH_FIELD_EDIT_API_IDS if state["status"] == "complete"
                                  else ALLOWED_API_IDS[phase]),
        "required_artifact_kinds": sorted(REQUIRED_OUTPUT_KINDS[phase]),
        "output_artifact_binding_schema": ARTIFACT_BINDING_SCHEMA,
        "required_artifacts": artifacts,
        "transition_rules": {
            "completion_api": DEDICATED_COMPLETION_TOOLS.get(
                phase, "complete_schematic_generation_phase",
            ),
            "requires_current_phase_token": True,
            "all_required_artifact_kinds_must_be_present": True,
            "artifact_files_must_exist_and_match_sha256": True,
            "token_rotates_on_success": phase_index < len(PHASES) - 1,
            "stale_tokens_are_rejected": True,
            "next_phase": PHASES[phase_index + 1] if phase_index + 1 < len(PHASES) else None,
            "terminal_status": "complete" if phase_index == len(PHASES) - 1 else "active",
            "reopen_api": "reopen_generation_phase" if reopenable_phases else None,
            "reopenable_phases": reopenable_phases,
            "library_contract_reopen_requires_unchanged_schematic": True,
            "library_contract_refresh_api": (
                "refresh_library_contract_artifacts"
                if phase in LIBRARY_CONTRACT_REFRESH_PHASES else None
            ),
            "artifact_content_validated_at_gate": True,
        },
    }


def _content_contract(kind: str) -> dict[str, Any]:
    """How the phase gate checks one artifact kind's content, for the public phase contract."""
    if kind in ARTIFACT_CONTENT_SCHEMAS:
        return {"content_schema": ARTIFACT_CONTENT_SCHEMAS[kind],
                "content_validation": "jsonschema_at_phase_gate"}
    if kind in ARTIFACT_PUBLIC_SCHEMAS:
        schema_id = ARTIFACT_PUBLIC_SCHEMAS[kind]
        return {"content_schema_id": schema_id,
                "content_schema_path": public_schema_path(schema_id),
                "content_validation": "jsonschema_at_phase_gate"}
    return {"content_contract": {
        "owner": "producer_api",
        "phase_gate_validation": ["kind", "path_exists", "sha256_matches"],
    }}


def artifact_content_errors(kind: str, document: Any, state: dict[str, Any]) -> list[str]:
    """Content violations of one phase artifact against its registered schema.

    Kinds without a registered schema are owned by their dedicated producer and checked there.
    """
    if kind in ARTIFACT_PUBLIC_SCHEMAS:
        schema_id = ARTIFACT_PUBLIC_SCHEMAS[kind]
        rules = _PUBLIC_CONTENT_RULES.get(schema_id)
        errors = (rules(document, str(state["generation_id"])) if rules is not None
                  else schema_errors(document, load_public_schema(schema_id)))
    elif kind in ARTIFACT_CONTENT_SCHEMAS:
        errors = schema_errors(document, ARTIFACT_CONTENT_SCHEMAS[kind])
    else:
        return []
    if isinstance(document, dict):
        if "generation_id" in document and document["generation_id"] != state.get("generation_id"):
            errors.append("generation_id: does not match the generation workflow")
        if "workflow_id" in document and document["workflow_id"] != state.get("workflow_id"):
            errors.append("workflow_id: does not match the generation workflow")
    return [f"{kind}: {error}" for error in dict.fromkeys(errors)]


def _check_artifact_content(artifacts: list[dict[str, Any]], state: dict[str, Any]) -> None:
    errors: list[str] = []
    for artifact in artifacts:
        kind = str(artifact.get("kind"))
        if kind not in ARTIFACT_PUBLIC_SCHEMAS and kind not in ARTIFACT_CONTENT_SCHEMAS:
            continue
        try:
            document = json.loads(Path(artifact["path"]).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{kind}: not a readable JSON document: {exc}")
            continue
        try:
            errors.extend(artifact_content_errors(kind, document, state))
        except PublicSchemaUnavailable as exc:
            errors.append(f"{kind}: {exc}")
    if errors:
        producers = sorted({ARTIFACT_PRODUCERS[kind] for kind in
                            {str(item.get("kind")) for item in artifacts}
                            if kind in ARTIFACT_PRODUCERS})
        raise WorkflowGateError(
            "phase artifact content does not match its registered schema: "
            + summarize_errors(errors)
            + (f"; regenerate with {', '.join(producers)}" if producers else "")
        )


def create_topology_write_receipt(
    schematic: Path, phase_token: str, output_path: Path | None = None,
) -> dict[str, Any]:
    """Write the as-built ``topology_spec.json`` from the snapshot and bind it in the receipt."""
    schematic = schematic.resolve()
    state = _check_phase(
        schematic, phase_token, "build_topology_write_receipt", {"topology_write"},
    )
    topology_spec_path = Path(state["generation_staging"]) / "topology_spec.json"
    topology_spec = topology_spec_document(schematic, str(state["generation_id"]))
    errors = artifact_content_errors("topology_spec", topology_spec, state)
    if errors:
        raise WorkflowGateError("as-built topology_spec does not match topology_spec.v1: "
                                + summarize_errors(errors))
    write_json_atomic(topology_spec_path, topology_spec)
    topology_binding = {
        "kind": "topology_spec",
        "path": str(topology_spec_path),
        "sha256": file_sha256(topology_spec_path),
    }
    receipt = {
        "schema_version": "topology_write_receipt.v1",
        "workflow_id": state["workflow_id"],
        "generation_id": state["generation_id"],
        "phase": "topology_write",
        "schematic_sha256": schematic_snapshot_sha256(schematic),
        "topology_spec": topology_binding,
        "status": "passed",
        "created_at": _now(),
    }
    target = (
        output_path.expanduser().resolve() if output_path is not None
        else Path(state["generation_staging"]) / "workflow-artifacts" /
        f"{state['workflow_id']}-topology-write-receipt.json"
    )
    write_json_atomic(target, receipt)
    receipt_binding = {
        "kind": "topology_write_receipt",
        "path": str(target),
        "sha256": file_sha256(target),
    }
    return {
        "schema_version": "topology_write_receipt_build.v1",
        "receipt": receipt,
        "output_artifacts": [receipt_binding, topology_binding],
    }


def create_requirements_receipt(schematic: Path, phase_token: str) -> dict[str, Any]:
    """Freeze staging ``project_spec.json`` and ``signal_intent.json`` into the requirements receipt.

    ``project_spec.json`` keeps evolving through Stage 2 (core parts, ``board_spec.py``), so the
    receipt is a separate file holding a copy of its content; later edits never break the chain.
    """
    schematic = schematic.resolve()
    state = _check_phase(schematic, phase_token, "build_requirements_receipt", {"requirements"})
    spec_path = Path(state["generation_staging"]) / "project_spec.json"
    if not spec_path.is_file():
        raise WorkflowGateError(f"project_spec.json is missing from generation staging: {spec_path}")
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise WorkflowGateError(f"project_spec.json is not valid JSON: {exc}") from exc
    try:
        errors = schema_errors(spec, load_public_schema("project_spec.v1"))
    except PublicSchemaUnavailable as exc:
        raise WorkflowGateError(str(exc)) from exc
    if isinstance(spec, dict) and spec.get("generation_id") != state["generation_id"]:
        errors.append("generation_id: does not match the generation workflow")
    if errors:
        raise WorkflowGateError("project_spec.json does not match project_spec.v1: "
                                + summarize_errors(errors))
    # Interface intent is written before topology: Stage 4 assigns declared series parts from it.
    intent_path = Path(state["generation_staging"]) / "signal_intent.json"
    if not intent_path.is_file():
        raise WorkflowGateError(f"signal_intent.json is missing from generation staging: {intent_path}")
    try:
        intent = json.loads(intent_path.read_text(encoding="utf-8"))
        intent_errors = semantic_artifact_schema_errors("signal_intent", intent)
    except (PublicSchemaUnavailable, UnsupportedSemanticArtifact) as exc:
        raise WorkflowGateError(str(exc)) from exc
    except Exception as exc:
        raise WorkflowGateError(f"signal_intent.json is not valid JSON: {exc}") from exc
    if intent.get("generation_id") != state["generation_id"]:
        intent_errors.append("generation_id: does not match the generation workflow")
    if intent_errors:
        raise WorkflowGateError("signal_intent.json does not match signal_intent.v1: "
                                + summarize_errors(intent_errors))
    receipt = {
        "schema_version": "requirements_receipt.v2",
        "workflow_id": state["workflow_id"],
        "generation_id": state["generation_id"],
        "phase": "requirements",
        "project_spec": {"kind": "project_spec", "path": str(spec_path),
                         "sha256": file_sha256(spec_path)},
        "requirements": spec,
        "signal_intent": {"kind": "signal_intent", "path": str(intent_path),
                          "sha256": file_sha256(intent_path)},
        "interface_intent": intent,
        "status": "passed",
        "created_at": _now(),
    }
    target = (Path(state["generation_staging"]) / "workflow-artifacts" /
              f"{state['workflow_id']}-requirements-receipt.json")
    write_json_atomic(target, receipt)
    return {
        "schema_version": "requirements_receipt_build.v1",
        "receipt": receipt,
        "output_artifacts": [{"kind": "requirements_receipt", "path": str(target),
                              "sha256": file_sha256(target)}],
    }


def _validate_snapshot(snapshot: Any, *, label: str,
                       moved: tuple[Path, Path] | None = None) -> list[str]:
    """Check a receipt snapshot's artifacts and digest.

    ``moved`` is ``(staging, published)`` for a completed workflow: publishing renames the staging
    directory into the published generation, so a staged artifact is looked up there.  The digest
    still binds the recorded path.
    """
    errors: list[str] = []
    if not isinstance(snapshot, dict):
        return [f"{label} is not an object"]
    artifacts = snapshot.get("artifacts")
    if not isinstance(artifacts, list):
        return [f"{label}.artifacts is not an array"]
    normalized: list[dict[str, str]] = []
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict):
            errors.append(f"{label}.artifacts[{index}] is not an object")
            continue
        kind, path_value, expected = (artifact.get("kind"), artifact.get("path"),
                                      artifact.get("sha256"))
        if not all(isinstance(value, str) and value for value in (kind, path_value, expected)):
            errors.append(f"{label}.artifacts[{index}] has an invalid binding")
            continue
        path = recorded = Path(path_value).expanduser().resolve()
        if moved is not None and is_within(recorded, moved[0]):
            path = moved[1] / recorded.relative_to(moved[0].resolve())
        if not path.is_file():
            errors.append(f"{label} artifact is missing: {kind}")
        elif file_sha256(path) != expected:
            errors.append(f"{label} artifact hash mismatch: {kind}")
        normalized.append({"kind": kind, "path": str(recorded), "sha256": expected})
    normalized.sort(key=lambda item: (item["kind"], item["path"]))
    payload = {"schematic_sha256": snapshot.get("schematic_sha256"),
               "artifacts": normalized}
    if snapshot.get("input_digest") != sha256_ref(_canonical(payload)):
        errors.append(f"{label}.input_digest mismatch")
    return errors


def _published_move(state: dict[str, Any]) -> tuple[Path, Path] | None:
    """``(staging, published generation)`` once the final receipt published the staging bundle."""
    staging = state.get("generation_staging")
    for receipt in reversed(state.get("receipts") or []):
        if not isinstance(receipt, dict) or receipt.get("phase") != "immutable_publish":
            continue
        for artifact in (receipt.get("output_snapshot") or {}).get("artifacts") or []:
            if isinstance(artifact, dict) and artifact.get("kind") == "published_handoff" and staging:
                return Path(staging).expanduser().resolve(), Path(str(artifact["path"])).resolve().parent
    return None


def classify_workflow_state(schematic: Path) -> dict[str, Any]:
    """Revalidate persisted workflow state without disclosing or rotating its token."""
    schematic = schematic.resolve()
    try:
        _, state = _load(schematic)
    except Exception as exc:
        return {"classification": "corrupt", "resumable": False,
                "errors": [str(exc)], "schematic_path": str(schematic)}
    errors: list[str] = []
    if state.get("status") != "complete":
        try:
            staging_value = state.get("generation_staging")
            if not isinstance(staging_value, str) or not staging_value:
                raise WorkflowGateError("workflow generation staging binding is missing")
            _validate_generation_staging(
                schematic, str(state.get("generation_id", "")), Path(staging_value),
            )
        except Exception as exc:
            errors.append(str(exc))
    moved = _published_move(state) if state.get("status") == "complete" else None
    errors.extend(_receipt_chain_errors(state, moved))
    status = state.get("status")
    if status not in {"active", "diagnosis_required", "complete"}:
        errors.append(f"unsupported workflow status: {status}")
    current_hash = schematic_snapshot_sha256(schematic) if schematic.is_file() else None
    phase_input_hash = (state.get("phase_input") or {}).get("schematic_sha256")
    classification = ("corrupt" if errors else
                      "complete" if status == "complete" else
                      "diagnosis_required" if status == "diagnosis_required" else
                      "resumable")
    return {**_public(state), "classification": classification,
            "resumable": not errors and status in {"active", "diagnosis_required"},
            "chain_valid": not errors, "errors": errors,
            "build_change": build_change(state),
            "current_schematic_sha256": current_hash,
            "phase_input_schematic_sha256": phase_input_hash,
            "current_snapshot_matches_phase_input": current_hash == phase_input_hash}


def _receipt_chain_errors(state: dict[str, Any],
                          moved: tuple[Path, Path] | None = None) -> list[str]:
    """Every break in the receipt chain: hashes, links, sequence and each bound artifact's bytes."""
    errors: list[str] = []
    receipts = state.get("receipts")
    if not isinstance(receipts, list):
        errors.append("receipts is not an array")
        receipts = []
    previous_hash = None
    previous_output = None
    for index, receipt in enumerate(receipts):
        label = f"receipts[{index}]"
        if not isinstance(receipt, dict):
            errors.append(f"{label} is not an object")
            continue
        hashed = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
        if receipt.get("receipt_sha256") != sha256_ref(_canonical(hashed)):
            errors.append(f"{label}.receipt_sha256 mismatch")
        if receipt.get("previous_receipt_sha256") != previous_hash:
            errors.append(f"{label}.previous_receipt_sha256 mismatch")
        if receipt.get("workflow_id") != state.get("workflow_id") or receipt.get(
                "generation_id") != state.get("generation_id"):
            errors.append(f"{label} workflow binding mismatch")
        if index >= len(PHASES) or receipt.get("phase") != PHASES[index] or receipt.get(
                "sequence") != index:
            errors.append(f"{label} phase/sequence mismatch")
        errors.extend(_validate_snapshot(receipt.get("input_snapshot"),
                                         label=f"{label}.input_snapshot", moved=moved))
        errors.extend(_validate_snapshot(receipt.get("output_snapshot"),
                                         label=f"{label}.output_snapshot", moved=moved))
        if previous_output is not None and receipt.get("input_snapshot") != previous_output:
            errors.append(f"{label}.input_snapshot does not continue the receipt chain")
        previous_hash = receipt.get("receipt_sha256")
        previous_output = receipt.get("output_snapshot")
    status = state.get("status")
    expected_phase_index = min(len(receipts), len(PHASES) - 1)
    if state.get("phase") != PHASES[expected_phase_index] or state.get("sequence") != expected_phase_index:
        errors.append("active phase/sequence does not follow the receipt chain")
    if (status != "complete" and previous_output is not None and
            state.get("phase_input") != previous_output):
        errors.append("phase_input does not match the latest receipt output")
    errors.extend(_validate_snapshot(state.get("phase_input"), label="phase_input", moved=moved))
    return errors


def resume_workflow(schematic: Path, acknowledge_build: str | None = None) -> dict[str, Any]:
    """Rotate and return a token only after the complete persisted chain revalidates.

    ``acknowledge_build`` must name this process's build git SHA when it differs from the
    workflow's recorded build (``build_change``); the workflow then continues on that build and
    keeps the earlier one in ``build_history``.
    """
    schematic = schematic.resolve()
    state_path, state = _load(schematic)
    if state.get("checkpoint_pending"):
        checkpoint = retry_pending_checkpoint(schematic)
        if state.get("status") == "complete":
            # A completed workflow has no next governed call to clear a pending checkpoint; this
            # path only takes it, without rotating a token or touching any other state.
            _state_path, state = _load(schematic)
            return {**_public(state), "classification": "complete", "chain_valid": True,
                    "git_checkpoint": checkpoint}
    classification = classify_workflow_state(schematic)
    if not classification.get("resumable"):
        raise WorkflowGateError(
            f"workflow cannot be resumed: {classification.get('classification')}: "
            f"{classification.get('errors', [])}"
        )
    state_path, state = _load(schematic)
    current_sha = capture_build().get("git_sha")
    if acknowledge_build is not None and acknowledge_build != current_sha:
        raise WorkflowGateError(
            f"acknowledge_build must be this process's build git SHA {current_sha}"
        )
    change = build_change(state)
    if change is not None and acknowledge_build is None:
        _require_same_build(state)
    if change is not None or "build" not in state:
        if "build" in state:
            state["build_history"] = [*state.get("build_history", []), state["build"]]
        state["build"] = _build_record()
    token = secrets.token_urlsafe(32)
    state.update({
        "phase_token_sha256": phase_token_sha256(token),
        "resume_count": int(state.get("resume_count", 0)) + 1,
        "last_resume_snapshot": {
            "schematic_sha256": classification["current_schematic_sha256"],
            "phase_input_digest": state["phase_input"]["input_digest"],
            "receipt_head_sha256": (state["receipts"][-1]["receipt_sha256"]
                                    if state["receipts"] else None),
        },
        "updated_at": _now(),
    })
    _write_state(state_path, state, adopt=True)
    return {**_public(state, token), "classification": classification["classification"],
            "chain_valid": True}


def check_reopen_citations(schematic: Path, reason: str,
                           confirmation_ids: Iterable[str] | None = None) -> list[str]:
    """Return the confirmations a reopen reason relies on, rejecting unusable authority.

    A reason that claims a user confirmation must cite it (``conf.*`` in the text or
    ``confirmation_ids``).  Each cited item must be decided, not superseded, and free of
    transcribed tables that were never checked against the cited source: the decision binds the
    source, so a model transcription cannot justify rewriting connectivity.
    """
    cited = sorted({*cited_confirmation_ids(reason), *(str(value) for value in confirmation_ids or [])})
    if not cited and claims_user_confirmation(reason):
        raise WorkflowGateError(
            "reopen reason invokes a user confirmation but cites no confirmation_id; pass "
            "confirmation_ids (or name the conf.* id) so its supersession and source "
            "verification can be checked, or cite the hash-bound source evidence instead"
        )
    if not cited:
        return []
    try:
        queue = load_confirmation_queue(confirmation_queue_path(schematic))
        problems = check_cited_confirmations(queue, cited)
    except ValueError as exc:
        raise WorkflowGateError(f"cited confirmations cannot be checked: {exc}") from exc
    if problems:
        raise WorkflowGateError("reopen cites unusable confirmation(s): "
                                + "; ".join(problem["message"] for problem in problems))
    return cited


def reopen_phase(schematic: Path, phase_token: str, phase: str, reason: str,
                 confirmation_ids: Iterable[str] | None = None) -> dict[str, Any]:
    """Safely rewind to a bounded repair phase, discarding only downstream receipts.

    Library-contract recovery is allowed only while the schematic still matches that phase's
    original input.  This supports refreshing expired resolution receipts without attributing
    partial topology edits to library resolution.  The caller must still hold the currently active
    token, so an old report cannot reopen a newer workflow.  Confirmations the reason relies on
    are checked by ``check_reopen_citations``.
    """
    schematic = schematic.resolve()
    state_path, state = _load(schematic)
    if state.get("status") != "active":
        raise WorkflowGateError("only an active workflow can be reopened")
    if not phase_token or phase_token_sha256(phase_token) != state.get("phase_token_sha256"):
        raise WorkflowGateError("missing, stale or invalid generation phase token",
                                "phase_token_invalid")
    _require_same_build(state)
    allowed = set(REOPENABLE_PHASES)
    if phase not in allowed:
        raise WorkflowGateError(f"reopen phase must be one of {sorted(allowed)}")
    if not reason.strip():
        raise WorkflowGateError("reopen reason is required")
    cited = check_reopen_citations(schematic, reason, confirmation_ids)
    target_index = PHASES.index(phase)
    current_index = PHASES.index(str(state.get("phase")))
    if target_index > current_index:
        raise WorkflowGateError("cannot reopen a future generation phase")
    receipts = list(state.get("receipts", []))
    retained = [item for item in receipts if PHASES.index(str(item.get("phase"))) < target_index]
    phase_input = (retained[-1]["output_snapshot"] if retained else _snapshot(schematic, []))
    if phase == "library_contract":
        current_hash = schematic_snapshot_sha256(schematic) if schematic.is_file() else None
        expected_hash = phase_input.get("schematic_sha256")
        if current_hash != expected_hash:
            raise WorkflowGateError(
                "cannot reopen library_contract after schematic changes; restore the schematic "
                "to the library-contract input snapshot or use topology_write recovery"
            )
    failure_classes = dict(state.get("failure_budget", {}).get("classes", {}))
    retained_failures: dict[str, Any] = {}
    for failure_class, record in failure_classes.items():
        failure_phase = str(record.get("phase") or "") if isinstance(record, dict) else ""
        if failure_phase in PHASES and PHASES.index(failure_phase) < target_index:
            retained_failures[failure_class] = record
    token = secrets.token_urlsafe(32)
    state.update({
        "phase": phase,
        "allowed_api_ids": sorted(ALLOWED_API_IDS[phase]),
        "sequence": target_index,
        "receipts": retained,
        "phase_input": phase_input,
        "phase_token_sha256": phase_token_sha256(token),
        "reopened": {"phase": phase, "reason": reason, "at": _now(),
                     "cited_confirmation_ids": cited,
                     "discarded_receipt_count": len(receipts) - len(retained),
                     "discarded_failure_class_count": len(failure_classes) - len(retained_failures)},
        "updated_at": _now(),
    })
    state.setdefault("failure_budget", {"maximum": MAX_SAME_CLASS_FAILURES, "classes": {}})
    state["failure_budget"]["classes"] = retained_failures
    _write_state(state_path, state, adopt=True)
    return _public(state, token)


def _rebound_snapshot(snapshot: dict[str, Any], kind: str, path: Path) -> dict[str, Any]:
    """``snapshot`` with one artifact kind rebound to ``path``; its schematic hash is kept."""
    artifacts = []
    for item in snapshot.get("artifacts") or []:
        if item.get("kind") == kind:
            item = {"kind": kind, "path": str(path), "sha256": file_sha256(path)}
        artifacts.append(dict(item))
    artifacts.sort(key=lambda item: (item["kind"], item["path"]))
    payload = {"schematic_sha256": snapshot.get("schematic_sha256"), "artifacts": artifacts}
    return {**payload, "input_digest": sha256_ref(_canonical(payload))}


def _bound_topology(schematic: Path, receipts: list[dict[str, Any]],
                    topology_fingerprint: Callable[[Path], str]) -> dict[str, Any]:
    """Prove the schematic's topology is still the one the workflow receipts bound.

    The connectivity contract receipt records the normalized netlist fingerprint, which
    presentation edits preserve.  Before that receipt exists, the topology_write receipt's
    schematic bytes are the only binding, so the schematic must be byte-identical to them.
    """
    by_phase = {receipt.get("phase"): receipt for receipt in receipts}
    if "topology_write" not in by_phase:
        raise WorkflowGateError("library-contract refresh requires a completed topology_write "
                                "receipt; reopen library_contract before topology is written")
    current_sha = schematic_snapshot_sha256(schematic)
    connectivity = by_phase.get("connectivity_contract")
    for artifact in ((connectivity or {}).get("output_snapshot") or {}).get("artifacts") or []:
        if artifact.get("kind") != "connectivity_contract_receipt":
            continue
        bound = json.loads(Path(artifact["path"]).read_text(encoding="utf-8")).get(
            "topology_fingerprint")
        current = topology_fingerprint(schematic)
        if not bound or current != bound:
            raise WorkflowGateError(
                "schematic topology changed since the connectivity contract receipt; a "
                "library-contract refresh must leave topology unchanged (reopen topology_write)"
            )
        return {"basis": "connectivity_contract_topology_fingerprint",
                "topology_fingerprint": current, "schematic_sha256": current_sha}
    expected = (by_phase["topology_write"].get("output_snapshot") or {}).get("schematic_sha256")
    if current_sha != expected:
        raise WorkflowGateError(
            "schematic changed since the topology_write receipt and no connectivity contract "
            "binds its topology yet; restore it or reopen topology_write"
        )
    return {"basis": "topology_write_schematic_sha256", "schematic_sha256": current_sha}


def refresh_library_contract(
    schematic: Path, phase_token: str, document: dict[str, Any], reason: str, *,
    topology_fingerprint: Callable[[Path], str],
) -> dict[str, Any]:
    """Replace the library-contract artifact in place after topology was written.

    Guards: an active workflow at or after ``connectivity_contract``, the current token, an
    intact receipt chain, unchanged bound topology (``_bound_topology``) and a ``document`` that
    passes the library_contract_receipt content gate.  The superseded artifact is kept under
    ``workflow-artifacts``.  The library_contract receipt's output snapshot and the
    topology_write receipt's input snapshot are rebound to the new file, retained receipts are
    re-chained, and receipts from ``LIBRARY_CONTRACT_DEPENDENT_PHASE`` on, which bind the old
    content through the semantic handoff, are discarded.  The token rotates.
    """
    schematic = schematic.resolve()
    state_path, state = _load(schematic)
    _check_phase(schematic, phase_token, "refresh_library_contract_artifacts",
              set(LIBRARY_CONTRACT_REFRESH_PHASES))
    if not reason.strip():
        raise WorkflowGateError("refresh reason is required")
    classification = classify_workflow_state(schematic)
    if not classification.get("chain_valid"):
        raise WorkflowGateError(
            f"workflow receipt chain is not intact: {classification.get('errors')}"
        )
    content_errors = artifact_content_errors("library_contract_receipt", document, state)
    if content_errors:
        raise WorkflowGateError("refreshed library contract does not match its registered "
                                "schema: " + summarize_errors(content_errors))
    receipts = [dict(receipt) for receipt in state["receipts"]]
    topology = _bound_topology(schematic, receipts, topology_fingerprint)
    library_index = next(index for index, receipt in enumerate(receipts)
                         if receipt.get("phase") == "library_contract")
    old_output = receipts[library_index]["output_snapshot"]
    bound = [item for item in old_output.get("artifacts") or []
             if item.get("kind") == "library_contract_receipt"]
    if len(bound) != 1:
        raise WorkflowGateError("library_contract receipt must bind exactly one "
                                "library_contract_receipt artifact")
    staging = Path(state["generation_staging"])
    target = Path(bound[0]["path"])
    if not is_within(target, staging):
        raise WorkflowGateError("bound library_contract_receipt is outside generation staging")

    superseded = (staging / "workflow-artifacts" /
                  f"library_contract_receipt.superseded-{bound[0]['sha256'][7:19]}.json")
    superseded.parent.mkdir(parents=True, exist_ok=True)
    previous_bytes = target.read_bytes()
    superseded.write_bytes(previous_bytes)
    write_json_atomic(target, document)
    try:
        return _commit_library_contract_refresh(
            state_path, state, receipts, library_index, bound[0], target, superseded,
            topology, reason,
        )
    except BaseException:
        # Leave the old chain verifiable if the state could not be rewritten.
        target.write_bytes(previous_bytes)
        raise


def _commit_library_contract_refresh(
    state_path: Path, state: dict[str, Any], receipts: list[dict[str, Any]],
    library_index: int, before: dict[str, Any], target: Path, superseded: Path,
    topology: dict[str, Any], reason: str,
) -> dict[str, Any]:
    old_output = receipts[library_index]["output_snapshot"]
    new_output = _rebound_snapshot(old_output, "library_contract_receipt", target)
    dependent_index = PHASES.index(LIBRARY_CONTRACT_DEPENDENT_PHASE)
    retained = [receipt for receipt in receipts
                if PHASES.index(str(receipt.get("phase"))) < dependent_index]
    refresh = {
        "schema_version": "library_contract_refresh.v1",
        "reason": reason,
        "at": _now(),
        "from_phase": state["phase"],
        "before_artifact": before,
        "after_artifact": next(item for item in new_output["artifacts"]
                               if item.get("kind") == "library_contract_receipt"),
        "superseded_copy": str(superseded),
        "topology": topology,
        "discarded_receipt_count": len(receipts) - len(retained),
    }
    previous_hash = None
    for index, receipt in enumerate(retained):
        if index == library_index:
            receipt["output_snapshot"] = new_output
            receipt["library_contract_refreshes"] = [
                *receipt.get("library_contract_refreshes", []), refresh,
            ]
        elif index == library_index + 1:
            receipt["input_snapshot"] = new_output
        receipt["previous_receipt_sha256"] = previous_hash
        receipt.pop("receipt_sha256", None)
        receipt["receipt_sha256"] = sha256_ref(_canonical(receipt))
        previous_hash = receipt["receipt_sha256"]

    rewound = len(retained) < len(receipts)
    phase = PHASES[len(retained)] if rewound else str(state["phase"])
    failure_classes = dict(state.get("failure_budget", {}).get("classes", {}))
    kept_failures = {
        name: record for name, record in failure_classes.items()
        if not rewound or (isinstance(record, dict) and record.get("phase") in PHASES
                           and PHASES.index(str(record["phase"])) < PHASES.index(phase))
    }
    token = secrets.token_urlsafe(32)
    state.update({
        "phase": phase,
        "allowed_api_ids": sorted(ALLOWED_API_IDS[phase]),
        "sequence": PHASES.index(phase),
        "receipts": retained,
        "phase_input": retained[-1]["output_snapshot"],
        "phase_token_sha256": phase_token_sha256(token),
        "library_contract_refresh": {key: refresh[key] for key in (
            "reason", "at", "from_phase", "discarded_receipt_count")},
        "updated_at": _now(),
    })
    state.setdefault("failure_budget", {"maximum": MAX_SAME_CLASS_FAILURES, "classes": {}})
    state["failure_budget"]["classes"] = kept_failures
    _write_state(state_path, state)
    return {**_public(state, token), "refresh": refresh}


def _snapshot(
    schematic: Path, artifacts: list[dict[str, Any]], *, artifact_root: Path | None = None,
) -> dict[str, Any]:
    normalized: list[dict[str, str]] = []
    for artifact in artifacts:
        kind = str(artifact.get("kind", "")).strip()
        path_value = str(artifact.get("path", "")).strip()
        expected = str(artifact.get("sha256") or "").strip()
        if not kind or not path_value:
            raise WorkflowGateError("each phase artifact requires kind and path")
        path = Path(path_value).expanduser().resolve()
        if artifact_root is not None and kind not in {
            "semantic_analysis_handoff", "published_handoff",
        }:
            try:
                path.relative_to(artifact_root.resolve())
            except ValueError as exc:
                raise WorkflowGateError(
                    f"phase artifact must stay inside canonical generation staging: {kind}"
                ) from exc
        if not path.is_file():
            raise WorkflowGateError(f"phase artifact is missing: {kind}")
        actual = file_sha256(path)
        if expected and actual != expected:
            raise WorkflowGateError(f"phase artifact is missing or hash-mismatched: {kind}")
        normalized.append({"kind": kind, "path": str(path), "sha256": actual})
    normalized.sort(key=lambda item: (item["kind"], item["path"]))
    schematic_hash = schematic_snapshot_sha256(schematic) if schematic.is_file() else None
    payload = {"schematic_sha256": schematic_hash, "artifacts": normalized}
    return {**payload, "input_digest": sha256_ref(_canonical(payload))}


def authorize(ctx: RequestContext, schematic: Path, phase_token: str, operation: str,
              allowed_phases: set[str]) -> dict[str, Any]:
    """The one phase gate every governed operation calls at its own entry.

    The tool list and the dispatch gate only report early; this check is the boundary, and it
    also refuses a schematic outside the project the request is bound to.
    """
    bind_target(ctx, schematic.resolve().parent)
    retry_pending_checkpoint(schematic.resolve())
    return _check_phase(schematic, phase_token, operation, allowed_phases)


def authorize_if_governed(ctx: RequestContext, schematic: Path, phase_token: str | None,
                          operation: str, allowed_phases: set[str]) -> dict[str, Any] | None:
    """``authorize`` when the schematic has a generation workflow; a schematic without one is
    ungoverned and passes."""
    if not workflow_state_path(schematic).is_file():
        bind_target(ctx, schematic.resolve().parent)
        return None
    return authorize(ctx, schematic, phase_token or "", operation, allowed_phases)


def authorize_published_field_edit(ctx: RequestContext, schematic: Path, operation: str) -> bool:
    """Apply the terminal grant to field tools whose ordinary calls do not take a phase token."""
    if not workflow_state_path(schematic).is_file() or inspect_workflow(schematic)["status"] != "complete":
        return False
    authorize(ctx, schematic, "", operation, set())
    return True


def _check_phase(schematic: Path, phase_token: str, operation: str,
                 allowed_phases: set[str]) -> dict[str, Any]:
    _, state = _load(schematic.resolve())
    if state.get("status") == "complete":
        if operation in POST_PUBLISH_FIELD_EDIT_API_IDS:
            return _public(state)
        raise WorkflowGateError("generation workflow is complete; allowed field edits: "
                                + ", ".join(sorted(POST_PUBLISH_FIELD_EDIT_API_IDS)),
                                "tool_not_allowed_in_phase")
    if state.get("status") != "active":
        raise WorkflowGateError(
            f"generation workflow is {state.get('status')}; batch diagnosis or closure is required"
        )
    if not phase_token or phase_token_sha256(phase_token) != state.get("phase_token_sha256"):
        raise WorkflowGateError("missing, stale or invalid generation phase token",
                                "phase_token_invalid")
    _require_same_build(state)
    if state.get("phase") not in allowed_phases:
        raise WorkflowGateError(
            f"operation {operation} is not allowed in phase {state.get('phase')}; "
            f"allowed phases: {sorted(allowed_phases)}", "tool_not_allowed_in_phase"
        )
    if (operation not in {"complete_phase", "record_failure"}
            and operation not in ALLOWED_API_IDS[str(state["phase"])]):
        raise WorkflowGateError(
            f"operation {operation} is not present in the allowed API contract "
            f"for phase {state.get('phase')}", "tool_not_allowed_in_phase"
        )
    return _public(state)


def record_topology_write_presentation_reflow(
    schematic: Path, phase_token: str, audit: dict[str, Any],
) -> dict[str, Any]:
    """Persist the single topology-preserving sheet reflow allowed before authoring resumes."""
    schematic = schematic.resolve()
    state_path, state = _load(schematic)
    _check_phase(schematic, phase_token, "reflow_schematic_blocks", {"topology_write"})
    if state.get("topology_write_presentation_reflow"):
        raise WorkflowGateError(
            "topology_write permits only one presentation reflow; continue topology authoring"
        )
    state["topology_write_presentation_reflow"] = {"schema_version": "topology_write_reflow.v1",
                                                     "recorded_at": _now(), **audit}
    state["updated_at"] = _now()
    _write_state(state_path, state)
    return _public(state)


def rebind_phase_artifact(
    schematic: Path, phase_token: str, artifact: dict[str, Any],
) -> dict[str, Any]:
    """Rebind the presentation phase to a newly published semantic handoff.

    Presentation is allowed to change the schematic bytes while preserving the authoritative
    topology.  The semantic-analysis receipt is therefore the one workflow snapshot that must be
    refreshed after a successful semantic rebind.  This updates only that receipt's output
    snapshot and records the before/after digest; it does not rewrite any prior phase input or
    silently rotate the caller's token.
    """
    schematic = schematic.resolve()
    state_path, state = _load(schematic)
    _check_phase(schematic, phase_token, "rebind_semantic_handoff", {"presentation"})
    receipts = state.get("receipts")
    if not isinstance(receipts, list):
        raise WorkflowGateError("workflow receipts are missing")
    semantic_indices = [
        index for index, receipt in enumerate(receipts)
        if isinstance(receipt, dict) and receipt.get("phase") == "semantic_analysis"
    ]
    if len(semantic_indices) != 1 or semantic_indices[0] != len(receipts) - 1:
        raise WorkflowGateError(
            "semantic rebind is allowed only before the presentation phase is completed"
        )
    if not isinstance(artifact, dict) or artifact.get("kind") != "semantic_analysis_handoff":
        raise WorkflowGateError(
            "rebind_semantic_handoff requires one semantic_analysis_handoff artifact"
        )

    receipt_index = semantic_indices[0]
    receipt = dict(receipts[receipt_index])
    old_snapshot = receipt.get("output_snapshot")
    if not isinstance(old_snapshot, dict):
        raise WorkflowGateError("semantic_analysis receipt output_snapshot is missing")
    old_artifacts = old_snapshot.get("artifacts")
    if not isinstance(old_artifacts, list):
        raise WorkflowGateError("semantic_analysis receipt artifact snapshot is invalid")
    matching = [item for item in old_artifacts
                if isinstance(item, dict) and item.get("kind") == "semantic_analysis_handoff"]
    if len(matching) != 1:
        raise WorkflowGateError(
            "semantic_analysis receipt must contain exactly one semantic_analysis_handoff"
        )
    updated_artifacts = [
        dict(artifact) if isinstance(item, dict)
        and item.get("kind") == "semantic_analysis_handoff" else item
        for item in old_artifacts
    ]
    rebound_snapshot = _snapshot(
        schematic, updated_artifacts, artifact_root=Path(state["generation_staging"]),
    )
    old_schematic = old_snapshot.get("schematic_sha256")
    receipt["output_snapshot"] = rebound_snapshot
    receipt["rebind_provenance"] = {
        "schema_version": "semantic_handoff_workflow_rebind.v1",
        "before_snapshot": old_schematic,
        "after_snapshot": rebound_snapshot.get("schematic_sha256"),
        "artifact": rebound_snapshot["artifacts"][
            next(index for index, item in enumerate(rebound_snapshot["artifacts"])
                 if item.get("kind") == "semantic_analysis_handoff")
        ],
        "at": _now(),
    }
    receipt_without_hash = {key: value for key, value in receipt.items()
                            if key != "receipt_sha256"}
    receipt["receipt_sha256"] = sha256_ref(_canonical(receipt_without_hash))
    state["receipts"][receipt_index] = receipt
    state["phase_input"] = rebound_snapshot
    state["updated_at"] = _now()
    _write_state(state_path, state)
    return {
        "schema_version": "semantic_handoff_workflow_rebind.v1",
        "success": True,
        "before_snapshot": old_schematic,
        "after_snapshot": rebound_snapshot.get("schematic_sha256"),
        "receipt_sha256": receipt["receipt_sha256"],
        "workflow": _public(state),
    }


def _publish_move(state: dict[str, Any],
                  snapshot: dict[str, Any]) -> tuple[Path, Path] | None:
    """``(staging, published)`` while the publish step completes: staging has been renamed."""
    staging = Path(str(state.get("generation_staging") or "")).expanduser().resolve()
    for artifact in snapshot.get("artifacts") or []:
        if artifact.get("kind") == "published_handoff" and not staging.exists():
            return staging, Path(artifact["path"]).resolve().parent
    return None


def complete_phase(schematic: Path, phase_token: str, output_artifacts: list[dict[str, Any]],
                   *, gate_passed: bool = True) -> dict[str, Any]:
    schematic = schematic.resolve()
    state_path, state = _load(schematic)
    _check_phase(schematic, phase_token, "complete_phase", {state["phase"]})
    if not gate_passed:
        raise WorkflowGateError("phase exit condition is not satisfied")
    phase = state["phase"]
    snapshot = _snapshot(
        schematic, output_artifacts, artifact_root=Path(state["generation_staging"]),
    )
    present = {item["kind"] for item in snapshot["artifacts"]}
    missing = sorted(REQUIRED_OUTPUT_KINDS[phase] - present)
    if missing:
        raise WorkflowGateError(f"phase {phase} missing required output artifacts: {missing}")
    _check_artifact_content(snapshot["artifacts"], state)
    # Every completion re-proves the whole chain, so an artifact rewritten after its phase was
    # bound fails here rather than at the next inspect/refresh several phases later.
    chain_errors = _receipt_chain_errors(state, _publish_move(state, snapshot))
    if chain_errors:
        raise WorkflowGateError(
            "workflow receipt chain is broken: " + "; ".join(chain_errors[:8])
            + "; a bound artifact must never be rewritten in place: restore it, or reopen or "
            "refresh the phase that owns it"
        )
    receipt = {
        "schema_version": "schematic_generation_phase_receipt.v1",
        "workflow_id": state["workflow_id"],
        "generation_id": state["generation_id"],
        "phase": phase,
        "sequence": state["sequence"],
        "status": "passed",
        "input_snapshot": state["phase_input"],
        "output_snapshot": snapshot,
        "previous_receipt_sha256": (
            state["receipts"][-1]["receipt_sha256"] if state["receipts"] else None
        ),
        "completed_at": _now(),
    }
    receipt["receipt_sha256"] = sha256_ref(_canonical(receipt))
    state["receipts"].append(receipt)
    index = PHASES.index(phase)
    if index == len(PHASES) - 1:
        state.update({"status": "complete", "updated_at": _now()})
        _write_state(state_path, state, adopt=True)
        return _public(state)
    token = secrets.token_urlsafe(32)
    state.update({
        "phase": PHASES[index + 1],
        "allowed_api_ids": sorted(ALLOWED_API_IDS[PHASES[index + 1]]),
        "sequence": state["sequence"] + 1,
        "phase_token_sha256": phase_token_sha256(token),
        "phase_input": snapshot,
        "status": "active",
        "updated_at": _now(),
    })
    _write_state(state_path, state, adopt=True)
    return _public(state, token)


def record_failure(schematic: Path, phase_token: str, failure_class: str,
                   input_digest: str, diagnostics: dict[str, Any]) -> dict[str, Any]:
    schematic = schematic.resolve()
    state_path, state = _load(schematic)
    _check_phase(
        schematic, phase_token, "record_schematic_generation_compile_failure",
        {state["phase"]},
    )
    if not failure_class.strip() or not input_digest.strip():
        raise WorkflowGateError("failure_class and input_digest are required")
    # The budget counts failures per class within one phase, whatever their input digests: a
    # retry with tweaked input is exactly the blind retry the two-failure stop exists to end.
    classes = state["failure_budget"]["classes"]
    record = classes.get(failure_class)
    if not isinstance(record, dict) or record.get("phase") != state["phase"]:
        record = classes[failure_class] = {"count": 0, "phase": state["phase"],
                                           "input_digests": []}
    record["count"] += 1
    record["input_digests"] = [*record.get("input_digests", []), input_digest]
    record.update({"input_digest": input_digest, "diagnostics": diagnostics,
                   "updated_at": _now()})
    if record["count"] >= MAX_SAME_CLASS_FAILURES:
        state["status"] = "diagnosis_required"
        state["batch_diagnostic"] = {
            "schema_version": "schematic_generation_batch_diagnostic.v1",
            "failure_class": failure_class,
            "input_digest": input_digest,
            "input_digests": record["input_digests"],
            "attempt_count": record["count"],
            "categories": [
                "endpoint_collisions", "grid_or_bounds", "missing_or_duplicate_terminals",
                "constraint_failures", "provider_errors",
            ],
            "diagnostics": diagnostics,
        }
    state["updated_at"] = _now()
    _write_state(state_path, state)
    return _public(state)


def resume_after_diagnosis(schematic: Path, phase_token: str, failure_class: str,
                           changed_input_digest: str,
                           diagnostic_artifact: dict[str, Any]) -> dict[str, Any]:
    schematic = schematic.resolve()
    state_path, state = _load(schematic)
    if not phase_token or phase_token_sha256(phase_token) != state.get("phase_token_sha256"):
        raise WorkflowGateError("missing, stale or invalid generation phase token",
                                "phase_token_invalid")
    if state.get("status") != "diagnosis_required":
        raise WorkflowGateError("workflow does not require batch diagnosis")
    record = state["failure_budget"]["classes"].get(failure_class)
    if not record or changed_input_digest in record.get("input_digests", []):
        raise WorkflowGateError("batch diagnosis must produce a materially changed input digest")
    snapshot = _snapshot(
        schematic, [diagnostic_artifact], artifact_root=Path(state["generation_staging"]),
    )
    if snapshot["artifacts"][0]["kind"] != "batch_diagnostic":
        raise WorkflowGateError("diagnostic artifact kind must be batch_diagnostic")
    record.update({"input_digest": changed_input_digest, "count": 0, "input_digests": [],
                   "diagnostic_artifact": snapshot["artifacts"][0], "updated_at": _now()})
    state.pop("batch_diagnostic", None)
    state.update({"status": "active", "updated_at": _now()})
    _write_state(state_path, state)
    return _public(state)


_PHASE_GIT_MESSAGES = {
    "requirements": "sch: confirm requirements",
    "source_mpn_evidence": "sch: confirm component selection",
    "library_contract": "sch: resolve symbols and footprints",
    "topology_write": "sch: add schematic symbols and topology",
    "connectivity_contract": "sch: verify schematic connectivity",
    "power_flags": "sch: validate power flags",
    "semantic_analysis": "sch: publish semantic analysis",
    "presentation": "sch: complete schematic presentation",
    "erc_static_roundtrip": "sch: verify ERC and round-trip",
    "immutable_publish": "sch: publish schematic handoff",
}


def complete_phase_with_git_checkpoint(
    schematic: Path, phase_token: str, output_artifacts: list[dict[str, Any]], *,
    phase: str | None = None,
) -> dict[str, Any]:
    """Advance one workflow phase, then take its Git checkpoint.

    The phase completion is final: a failed checkpoint never undoes it.  It is recorded as
    ``checkpoint_pending`` in the workflow state, and only the checkpoint is retried -- by the
    next governed call or by ``resume_generation_workflow``.
    """
    phase = phase or str(inspect_workflow(schematic).get("phase"))
    transition = complete_phase(schematic, phase_token, output_artifacts)
    message = _PHASE_GIT_MESSAGES.get(phase, f"sch: complete {phase}")
    try:
        checkpoint = create_git_checkpoint(schematic.parent, message)
    except Exception as exc:
        typed = as_typed(exc)
        state_path, state = _load(schematic.resolve())
        state["checkpoint_pending"] = {"phase": phase, "message": message,
                                       "pathspec": str(schematic.parent),
                                       "reason": {"error_code": typed.code,
                                                  "message": typed.message}}
        _write_state(state_path, state)
        checkpoint = {"committed": False, "pending": True, **state["checkpoint_pending"]}
    return {**transition, "git_checkpoint": checkpoint}


def retry_pending_checkpoint(schematic: Path) -> dict[str, Any] | None:
    """Retry a pending Git checkpoint, and only it; None when nothing is pending.

    Success clears the pending record; failure raises ``checkpoint_pending`` and changes nothing.
    """
    state_path = workflow_state_path(schematic)
    if not state_path.is_file():
        return None
    state = json.loads(state_path.read_text(encoding="utf-8"))
    pending = state.get("checkpoint_pending")
    if not pending:
        return None
    try:
        checkpoint = create_git_checkpoint(schematic.parent, pending["message"])
    except Exception as exc:
        typed = as_typed(exc)
        raise KicadAutoError("checkpoint_pending", "the Git checkpoint of phase "
                             f"{pending['phase']} is still pending: {typed.message}",
                             phase=pending["phase"], cause=typed.code) from exc
    state.pop("checkpoint_pending")
    _write_state(state_path, state)
    return checkpoint


def generation_artifact_root(path: Path) -> Path:
    """Resolve machine-produced evidence into the workflow's canonical staging."""
    try:
        workflow = inspect_workflow(path.resolve())
    except Exception:
        workflow = {}
    bound_staging = workflow.get("generation_staging")
    return (
        Path(bound_staging).resolve() / "workflow-artifacts"
        if isinstance(bound_staging, str) and bound_staging
        else path.parent / ".kicad-auto" / "generation-workflows" / "artifacts"
    )


def persist_generation_artifact(path: Path, kind: str, payload: dict[str, Any]) -> dict[str, str]:
    """Persist machine-produced workflow evidence and return its on-disk byte hash."""
    encoded = json_text(payload).encode()
    digest = sha256_ref(encoded)
    target = generation_artifact_root(path) / f"{kind}-{digest_hex(digest)[:20]}.json"
    if not target.exists():
        write_bytes_atomic(target, encoded)
    return {"kind": kind, "path": str(target), "sha256": digest}


def publish_gate_errors(ctx: RequestContext, schematic: Path, phase_token: str | None,
                        staging: Path | None = None,
                        semantic_handoff_sha256: str | None = None) -> list[str]:
    """Why a candidate_ready generation bundle may not be published now; empty when it may.

    The workflow must be active at immutable_publish with its current token, its receipt chain
    complete, and its final verification and evidence-closure receipts bound to the current
    schematic and to this semantic handoff.
    """
    bind_target(ctx, schematic.resolve().parent)
    path = workflow_state_path(schematic)
    if not path.exists():
        return ["candidate_ready publication requires the schematic generation workflow"]
    errors: list[str] = []
    workflow = json.loads(path.read_text(encoding="utf-8"))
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
    current_hash = schematic_snapshot_sha256(schematic) if schematic.is_file() else None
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
            if not receipt_path.is_file() or file_sha256(receipt_path) != matches[0].get("sha256"):
                errors.append("workflow verification_receipt artifact is missing or stale")
            else:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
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
                    or file_sha256(closure_path) != closure_matches[0].get("sha256")):
                errors.append("workflow evidence_closure_receipt artifact is missing or stale")
            else:
                closure = json.loads(closure_path.read_text(encoding="utf-8"))
                if closure.get("status") != "passed" or closure.get("gate_passed") is not True:
                    errors.append("workflow evidence closure did not pass")
                semantic_binding = closure.get("semantic_handoff", {})
                if (not isinstance(semantic_binding, dict)
                        or semantic_binding.get("sha256") != semantic_handoff_sha256):
                    errors.append("evidence closure semantic handoff hash mismatch")
                if closure.get("schematic_sha256") != current_hash:
                    errors.append("evidence closure schematic snapshot is stale")
    return errors
