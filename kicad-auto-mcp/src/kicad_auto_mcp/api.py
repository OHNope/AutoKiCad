"""The Python-level public surface for skill scripts.

Skill scripts and their tests import ``kicad_auto_mcp`` only through this module; every other
module is internal. This file re-exports and adds no logic. ``tests/test_public_api.py`` keeps
``__all__`` equal to what skills import and fails on any skill import that bypasses it.
"""

# A system python3 lacks this package's dependencies; re-run the calling script under uv instead.
from ._skill_runtime import ensure_skill_runtime as _ensure_skill_runtime

_ensure_skill_runtime()

# Files and digests
from .core.fileio import (
    is_within, load_project_document, read_json_object, resolve_within, write_bytes_atomic,
    write_json_atomic, write_text_atomic,
)
from .core.schematic_files import schematic_snapshot_sha256
from .core.hash_utils import (component_binding_key, digest_hex, file_sha256, non_mpn_reason,
                              same_mpn, sha256_hex, sha256_ref)

# KiCad S-expressions and geometry
from .core.sexpr_lite import atom, child, children, parse_sexpr

# Schematic, netlist and circuit projection
from .core.cli import generate_netlist, kicad_version, run_erc
from .core.git import git_location, git_paths_changed
from .core.http_fetch import http_download
from .core.kicad_install import KiCadCliError, executable as kicad_cli_executable, kicad_available
from .sch.field_reads import read_fingerprint
from .sch.schematic_projection import (
    ELECTRICAL_LAYERS, PROJECTION_FILE, diff_schematic_projections, projection_bytes, schematic_projection,
)

# Schematic review evidence and profiling
from .core.profiling import append_profile
from .sch.review import (cached_review_evidence, erc_violation_fingerprint,
                         erc_violation_identity, review_evidence_summary)

# Confirmation queue
from .sch.confirmation_projection import (
    CONFIRMATION_PROJECTION_SCHEMA, SEMANTIC_CONFIRMATION_PARTITIONS,
    confirmation_partition_dependencies, confirmation_projection_sha256, confirmation_queue_path,
    confirmation_state_projection, confirmation_state_sha256,
)
from .sch.confirmation_rules import (
    TRANSCRIPTION_MISMATCH, TRANSCRIPTION_UNVERIFIED, TRANSCRIPTION_VERIFIED, compare_transcription,
    confirmation_decision_view, load_confirmation_queue, supersession_index, transcribed_table_keys,
    unverified_transcriptions, value_sha256,
)

# Schematic generation workflow and power tree
from .app.context import new_context
from .app.sch_workflow import (
    complete_phase, publish_gate_errors, validate_generation_id, workflow_state_path,
)
from .sch.power_tree import validate_power_tree
from .sch.connectivity import validate_contract
from .sch.generation_artifact_schemas import (footprint_assignment_content_errors,
                                              semantic_artifact_schema_errors)

# Project git checkpoints
from .pcb.project_init import commit_project_paths

# Datasheet sources and evidence closure
from .sch.source_evidence import validate_source_evidence_closure_file

# Global source, extraction, symbol and footprint library
from .sch.global_library import (
    GlobalBindingRetiredError, cache_pdf_assets, find_extraction, find_kicad_bindings, find_sources, import_paths,
    library_root as global_library_root, load_config as load_global_library_config,
    main as global_library_main, materialize_component_reference, materialize_component_sources,
    materialize_datasheet_resources, materialize_extraction, materialize_source,
    pdf_page_text, publish_extraction, publish_extraction_data, publish_kicad_binding,
    publish_kicad_resource, publish_source_directory, reinstate_kicad_binding,
    resolve_datasheet_resources, retire_kicad_binding, retired_binding_exclusions,
    SOURCE_KINDS, source_acquisition_preflight, source_cache_key,
)

# Reusable design rules
from .sch.design_rule_files import design_rule_brief, rule_file_problems
from .sch.design_rule_report import design_rule_summary, schematic_design_rules

# Semantic handoff, component role records, placement semantics and connector access
from .sch.component_roles import component_facts, component_role_closure, schematic_components
from .sch.object_binding import (
    collect_object_ids, object_binding_receipt, object_ref_id_for_reference, snapshot_object_refs,
)
from .pcb.pcb_semantic_inputs import (derive_object_binding_receipt, handoff_circuit_status,
                                      inspect_semantic_analysis_handoff)
from .pcb.semantic_placement import recover_pcb_placement_semantics, validate_pcb_guidance
from .sch.semantic_presentation import (
    compile_semantic_presentation_contract, semantic_block_rigid_scope,
    settle_shared_free_graphics, stage4_block_partition,
)

# Footprint resolution evidence and the footprint_assignment.v1 item producer
from .sch.footprint_assignment_builder import footprint_assignment_item
from .sch.library import footprint_assignment_evidence

# Net names and footprint pad roles
from .sch.footprint_pad_roles import FOOTPRINT_PAD_ROLE_CODES
from .core.net_names import is_ground_net_name, is_rail_net_name

# PCB graph, design rules, DRC and layout checks
from .core.drc_custom_rules import DrcCustomRulesError, verify_drc_custom_rules
from .core.drc_normalization import (drc_entries, footprint_intrinsic_reference, group_drc_warnings,
                                     split_drc_violations, violation_rule)
from .pcb.pcb_body_spacing import DEFAULT_MIN_BODY_GAP_MM, describe_pair
from .pcb.pcb_design_rules import (
    board_design_rules as _board_design_rules, default_netclass_of as _default_netclass,
    project_net_settings, read_netclasses as _netclasses,
)
from .pcb.pcb_drc_phase import drc_severity_summary
from .pcb.pcb_fine_via_confirmations import fine_via_confirmations
from .pcb.pcb_via_tiers import fine_via_assignment
from .pcb.pcb_pin_field_confirmations import record_pin_field_confirmation
from .app.pcb_manual_copper import manual_copper_spans
from .pcb.pcb_review_policy import (CHECK_STATUSES, dependency_drift, required_checks,
                                    review_dependencies)
from .app.pcb_checks import PcbCheckInputs, run_pcb_checks
from .pcb.pcb_check_report import must_items
from .pcb.pcb_review_checks import FIX_KIND
from .pcb.pcb_schematic_parity import (
    CHECK_ID as PARITY_CHECK_ID, discover as discover_parity, freshness as parity_freshness,
    input_hashes as parity_input_hashes, is_bound as parity_is_bound, stage as stage_parity,
    sch_review_gate_overrides, gate_override_risk, is_blocking as parity_entry_blocks,
)
from .pcb.pcb_review_triage import read_route_confidence, render_triage, triage_regions

# Semantics v3: the artifact registry, its fail-closed reader and signal path closure
from .core.errors import KicadAutoError, SemanticBindingInvalid
from .sch.generation_artifact_schemas import (SEMANTIC_ARTIFACT_REGISTRY,
                                              SEMANTIC_HANDOFF_ARTIFACTS, read_semantic_artifact,
                                              read_semantic_document)
from .sch.functional_verification import functional_erc_context, verify_functional_constraints
from .sch.signal_paths import power_tree_nets, projection_pin_nets, signal_path_closure
from .sch.component_preferences import (load_global as load_global_component_preferences,
                                        load_project as load_project_component_preferences)

__all__ = [
    # Files and digests
    "is_within", "read_json_object", "resolve_within", "write_bytes_atomic", "write_json_atomic",
    "write_text_atomic",
    "component_binding_key", "digest_hex",
    "same_mpn",
    "file_sha256", "schematic_snapshot_sha256", "non_mpn_reason", "sha256_hex", "sha256_ref",
    # KiCad S-expressions and geometry
    "atom", "child", "children", "parse_sexpr",
    # Schematic, netlist and circuit projection
    "KiCadCliError", "generate_netlist", "run_erc", "kicad_available", "kicad_cli_executable",
    "ELECTRICAL_LAYERS", "read_fingerprint", "PROJECTION_FILE", "diff_schematic_projections", "projection_bytes", "schematic_projection",
    # Schematic review evidence and profiling
    "append_profile",
    "erc_violation_fingerprint", "erc_violation_identity", "review_evidence_summary", "cached_review_evidence",
    # Confirmation queue
    "CONFIRMATION_PROJECTION_SCHEMA", "SEMANTIC_CONFIRMATION_PARTITIONS",
    "confirmation_partition_dependencies", "confirmation_projection_sha256",
    "confirmation_queue_path", "confirmation_state_projection", "confirmation_state_sha256",
    "TRANSCRIPTION_MISMATCH", "TRANSCRIPTION_UNVERIFIED", "TRANSCRIPTION_VERIFIED",
    "compare_transcription", "confirmation_decision_view", "load_confirmation_queue",
    "supersession_index", "transcribed_table_keys", "unverified_transcriptions", "value_sha256",
    # Schematic generation workflow and power tree
    "complete_phase", "new_context", "publish_gate_errors", "validate_generation_id",
    "workflow_state_path",
    "validate_power_tree",
    "validate_contract", "footprint_assignment_content_errors",
    # Project git checkpoints
    "commit_project_paths",
    # Datasheet sources and evidence closure
    "validate_source_evidence_closure_file",
    # Global source, extraction, symbol and footprint library
    "GlobalBindingRetiredError", "cache_pdf_assets", "find_extraction", "find_kicad_bindings", "find_sources",
    "import_paths", "global_library_root", "load_global_library_config", "global_library_main",
    "materialize_component_reference", "materialize_component_sources",
    "materialize_datasheet_resources", "materialize_extraction", "materialize_source",
    "pdf_page_text", "publish_extraction", "publish_extraction_data",
    "publish_kicad_binding", "publish_kicad_resource", "publish_source_directory",
    "reinstate_kicad_binding", "resolve_datasheet_resources", "retire_kicad_binding",
    "retired_binding_exclusions", "SOURCE_KINDS", "source_acquisition_preflight", "source_cache_key",
    # Reusable design rules
    "design_rule_brief", "rule_file_problems", "design_rule_summary", "schematic_design_rules",
    # Semantic handoff, component role records, placement semantics and connector access
    "component_facts", "component_role_closure",
    "schematic_components",
    "collect_object_ids", "object_binding_receipt", "object_ref_id_for_reference",
    "snapshot_object_refs",
    "derive_object_binding_receipt", "handoff_circuit_status", "inspect_semantic_analysis_handoff",
    "recover_pcb_placement_semantics", "validate_pcb_guidance",
    "compile_semantic_presentation_contract", "semantic_block_rigid_scope",
    "settle_shared_free_graphics",
    "stage4_block_partition", "semantic_artifact_schema_errors",
    # Footprint resolution evidence and the footprint_assignment.v1 item producer
    "footprint_assignment_evidence", "footprint_assignment_item",
    # Net names and footprint pad roles
    "FOOTPRINT_PAD_ROLE_CODES",
    "is_ground_net_name", "is_rail_net_name",
    # PCB graph, design rules, DRC and layout checks
    "DrcCustomRulesError", "verify_drc_custom_rules",
    "footprint_intrinsic_reference",
    "DEFAULT_MIN_BODY_GAP_MM", "describe_pair",
    # The three underscore helpers are private in pcb_design_rules; rename them there.
    "_board_design_rules", "_default_netclass", "_netclasses",
    "load_project_document", "project_net_settings",
    "drc_severity_summary",
    "record_pin_field_confirmation",
    "fine_via_confirmations", "fine_via_assignment",
    "manual_copper_spans",
    "kicad_version",
    "git_location",
    "git_paths_changed",
    "http_download",
    "KicadAutoError", "SemanticBindingInvalid", "SEMANTIC_ARTIFACT_REGISTRY", "SEMANTIC_HANDOFF_ARTIFACTS",
    "read_semantic_artifact", "read_semantic_document", "power_tree_nets", "projection_pin_nets", "signal_path_closure",
    "functional_erc_context", "verify_functional_constraints",
    "load_global_component_preferences", "load_project_component_preferences",
    # PCB review policy, dependency fingerprint and the signal-path/reference-plane checks
    "CHECK_STATUSES", "dependency_drift", "required_checks", "review_dependencies",
    "PcbCheckInputs", "run_pcb_checks", "must_items", "FIX_KIND", "PARITY_CHECK_ID",
    "group_drc_warnings", "violation_rule", "drc_entries", "split_drc_violations", "discover_parity", "parity_freshness", "parity_input_hashes",
    "parity_is_bound", "stage_parity", "sch_review_gate_overrides", "gate_override_risk", "parity_entry_blocks",
    "read_route_confidence", "render_triage", "triage_regions",
]

# route-api-data stream (global library per-resource retirement).
from .sch.global_library import reinstate_kicad_resource, retire_kicad_resource  # noqa: E402

__all__ += ["reinstate_kicad_resource", "retire_kicad_resource"]

# route-api-data stream (generation dataset store).
from .core.dataset_store import (  # noqa: E402
    draft_files as dataset_draft_files, main as dataset_main, validate_case as validate_dataset_case,
)

__all__ += ["dataset_draft_files", "dataset_main", "validate_dataset_case"]

# Demo video recording and rendering.
from .pcb.demo_video import demo_main as demo_video_main  # noqa: E402

__all__ += ["demo_video_main"]
