"""Typed errors: a stable code from one closed registry, a message for people, a structured reason.

The code is the contract.  Nothing reads the message to decide anything: the application layer,
which knows the project state, attaches the recovery action, and transports map the code and the
reason to their own representation.
"""

from __future__ import annotations

from typing import Any, Literal

ErrorCategory = Literal["input", "stale", "conflict", "gate", "provider", "internal"]

#: Every top-level error code the package raises, with its category.  A code not listed is a bug.
ERROR_CODES: dict[str, ErrorCategory] = {
    # input: the caller's request is wrong
    "invalid_tool_input": "input",
    "invalid_request": "input",
    "recursive_sheet": "input",
    "sheet_file_missing": "input",
    "artifact_slice_too_large": "input",
    "workspace_not_found": "input",
    "sch_review_would_go_stale": "input",
    "semantic_handoff_missing": "input",
    "unknown_match_group": "input",
    "no_such_track": "input",
    "invalid_dataset_case": "input",
    "dataset_case_not_found": "input",
    "dataset_dependency_missing": "input",
    "demo_recording_project_ambiguous": "input",
    "demo_recording_exists": "input",
    "demo_recording_missing": "input",
    "invalid_demo_storyboard": "input",
    "engine_capability_missing": "provider",
    "project_library_not_global": "input",
    "invalid_special_routing_profile": "input",
    "invalid_batch_item": "input",
    "batch_preflight_failed": "input",
    "target_outside_project": "input",
    "plan_not_found": "input",
    "manual_copper_justification_required": "input",
    "invalid_manual_copper_justification": "input",
    "manual_copper_outside_justification": "input",
    "footprint_unresolved": "input",
    "tool_not_in_profile": "input",
    "unknown_api_id": "input",
    "ambiguous_pad": "input",
    "ambiguous_object_reference": "input",
    "no_footprint_on_board": "input",
    "no_such_object": "input",
    "no_such_pad": "input",
    "not_a_zone": "input",
    "unknown_object_reference": "input",
    "unknown_pad_reference": "input",
    "invalid_layer": "input",
    "footprint_not_found": "input",
    "ambiguous_footprint": "input",
    "net_not_found": "input",
    "invalid_part": "input",
    "invalid_role": "input",
    "requests_required": "input",
    "member_not_found": "input",
    "overlapping_requests": "input",
    "symbol_not_found": "input",
    "pins_not_axial": "input",
    "source_pad_ambiguous": "input",
    "source_pad_not_in_selected_nets": "input",
    "source_rooted_tree_without_source": "input",
    "time_budget_exceeds_transport_timeout": "input",
    "plane_net_use_fanout": "input",
    "plane_layer_reserved": "input",
    "netclass_exists": "input",
    "netclass_not_found": "input",
    "netclass_field_unsupported": "input",
    "candidate_project_missing": "input",
    "not_a_candidate_project": "input",
    "duplicate_preference_scope": "input",
    "invalid_filter": "input",
    "invalid_need": "input",
    "invalid_preference": "input",
    "invalid_preference_table": "input",
    "invalid_response_profile": "input",
    "invalid_scope": "input",
    "invalid_source": "input",
    "project_dir_required": "input",
    "unknown_category": "input",
    "unknown_preference": "input",
    "unregistered_attribute": "input",
    "connectivity_contract_not_object": "input",
    "connectivity_contract_property_not_array": "input",
    "connectivity_contract_required_property_missing": "input",
    "connectivity_contract_schema_version_invalid": "input",
    "ground_net_invalid": "input",
    "ground_net_missing": "input",
    "ground_net_power_rail_conflict": "input",
    "local_connection_requirements_not_array": "input",
    "power_rails_empty": "input",
    "power_rails_not_array": "input",
    "duplicate_power_rail": "input",
    "connectivity_contract_cites_unusable_confirmation": "input",
    "footprint_assignment_rows_rejected": "input",
    "board_outline_source_missing": "input",
    "semantic_handoff_coverage_mismatch": "input",
    "scope_required": "input",
    "invalid_object_kinds": "input",
    "invalid_target": "input",
    "invalid_rotation": "input",
    "invalid_topology_mode": "input",
    "pwr_flag_policy_required": "input",
    "standard_power_symbol_required": "input",
    "zero_length_wire": "input",
    "stable_target_required": "input",
    "unsupported_target": "input",
    "validated_high_level_tool_required": "input",
    "net_label_anchor_unresolvable": "input",
    # stale: the state the request was built on moved
    "artifact_format_outdated": "stale",
    "plan_stale": "stale",
    "stale_scope": "stale",
    "workspace_stale": "stale",
    "stale_snapshot": "stale",
    "review_stale": "stale",
    "footprint_resolution_receipt_refused": "stale",
    "semantic_binding_invalid": "stale",
    "semantic_handoff_invalid": "stale",
    "artifact_corrupt": "stale",
    # conflict: someone else holds or changed what this needs
    "writer_busy": "conflict",
    "workspace_recovery_required": "conflict",
    "kicad_project_open": "conflict",
    "release_source_dirty": "conflict",
    "release_target_dirty": "conflict",
    "gui_state_conflict": "conflict",
    "project_rules_conflict": "conflict",
    "global_binding_retired": "conflict",
    "project_library_conflict": "conflict",
    "plan_locator_conflict": "conflict",
    # gate: a rule refuses the operation
    "plan_not_applicable": "gate",
    "rules_model_divergence": "gate",
    "special_route_endpoint_contract_failed": "gate",
    "validation_rejected": "gate",
    "global_binding_exists": "gate",
    "release_trace_remaining": "gate",
    "release_format_unsupported": "gate",
    "schematic_board_mismatch": "gate",
    "sch_review_gate": "gate",
    "validation_unavailable": "gate",
    "topology_changed": "gate",
    "incidental_junction_risk": "gate",
    "unroutable_request": "gate",
    "label_on_collinear_wire_joint": "gate",
    "geometry_readback_mismatch": "gate",
    "new_text_overlap": "gate",
    "operation_canceled": "gate",
    "operation_timeout": "gate",
    "tool_not_allowed_in_phase": "gate",
    "workflow_gate_refused": "gate",
    "workflow_not_found": "gate",
    "phase_token_invalid": "gate",
    "build_changed": "gate",
    "build_mismatch": "gate",
    "checkpoint_pending": "gate",
    "pilot_pass_required": "gate",
    "fine_via_assignment_pending": "gate",
    "fine_via_assignment_unverified": "gate",
    "publication_confirmation_invalid": "gate",
    "post_publication_drc_failed": "gate",
    "drc_custom_rules_not_loaded": "gate",
    "drc_custom_rules_unverified": "gate",
    "netclass_below_fab_floor": "gate",
    "netclass_floor_unknown": "gate",
    "kicad_dru_unparseable": "gate",
    "local_clearance_below_fab_floor": "gate",
    "local_clearance_floor_unknown": "gate",
    "local_clearance_no_courtyard": "gate",
    "local_clearance_rule_unscoped": "gate",
    "global_library_disabled": "gate",
    "global_library_unavailable": "gate",
    "global_preference_requires_user_confirmation": "gate",
    "user_confirmation_required": "gate",
    "order_blocked": "gate",
    "board_outline_intent_missing": "gate",
    "board_outline_missing": "gate",
    "outline_exceeds_max_envelope": "gate",
    "outline_dimensions_mismatch": "gate",
    "mounting_hole_mismatch": "gate",
    "chain_owner_not_series_far_pin": "gate",
    "far_pin_shared": "gate",
    "far_power_mismatch": "gate",
    "near_pin_shared": "gate",
    "no_connect_on_part": "gate",
    "owner_net_mismatch": "gate",
    "owner_pin_not_cardinal": "gate",
    "owner_pin_not_found": "gate",
    "owner_pin_on_power_net": "gate",
    "part_pins_hidden": "gate",
    "pwr_flag_on_part": "gate",
    "rail_net_mismatch": "gate",
    "rehome_previous_owner_power_no_slot": "gate",
    "series_far_side_not_label": "gate",
    "pin_outward_angle_not_cardinal": "gate",
    "pin_power_attachment_conflict": "gate",
    "power_attachment_empty": "gate",
    "power_attachment_no_clear_slot": "gate",
    "public_schema_unavailable": "gate",
    # provider: an external program or service could not answer
    "provider_unavailable": "provider",
    "provider_failed": "provider",
    "native_update_failed": "provider",
    "provider_rejected": "provider",
    "routing_binary_stale": "provider",
    "vendor_bad_response": "provider",
    "vendor_cache_miss": "provider",
    "vendor_footprint_missing": "provider",
    "vendor_http_error": "provider",
    "vendor_rate_limited": "provider",
    "vendor_unreachable": "provider",
    # internal
    "demo_layers_mismatch": "internal",
    "commit_failed": "internal",
    "internal_error": "internal",
    "response_contract_violation": "internal",
}


class KicadAutoError(Exception):
    """An error with a registered ``code`` and a structured ``reason``."""

    def __init__(self, code: str, message: str, **reason: Any) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unregistered error code {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason

    @property
    def category(self) -> ErrorCategory:
        return ERROR_CODES[self.code]


class ProviderUnavailable(KicadAutoError):
    """An external program or service could not produce its answer: missing, crashed, timed out
    or returned no usable report.  Never read as an empty answer."""

    def __init__(self, provider: str, message: str, **reason: Any) -> None:
        self.provider = provider
        super().__init__("provider_unavailable", message, provider=provider, **reason)


class SemanticBindingInvalid(KicadAutoError):
    """A semantic handoff is bound but cannot be used: stale, missing, an unsupported schema
    version or a schema violation.  Never read as "no semantics"; regenerate the handoff."""

    def __init__(self, message: str, **reason: Any) -> None:
        super().__init__("semantic_binding_invalid", message, **reason)


class ProviderRejected(KicadAutoError):
    """An external program refused the request with its own stable code."""

    def __init__(self, provider: str, provider_code: str, message: str, **reason: Any) -> None:
        self.provider = provider
        self.provider_code = provider_code
        super().__init__("provider_rejected", message, provider=provider,
                         provider_code=provider_code, **reason)


#: Provider codes that are caller-input errors under a package code of their own.
PROVIDER_INPUT_CODES = {"unknown_pad": "no_such_pad", "ambiguous_pad": "ambiguous_pad",
                        "no_such_track": "no_such_track",
                        "invalid_request": "invalid_request", "invalid_grid": "invalid_request",
                        "invalid_budget": "invalid_request", "invalid_deadline": "invalid_request"}


def provider_error(provider: str, provider_code: str, message: str) -> KicadAutoError:
    """The typed error for a provider's coded refusal."""
    code = PROVIDER_INPUT_CODES.get(provider_code)
    if code is not None:
        return KicadAutoError(code, message, provider=provider, provider_code=provider_code)
    return ProviderRejected(provider, provider_code, message)


def as_typed(exc: BaseException) -> KicadAutoError:
    """``exc`` as a typed error.  A plain ``ValueError`` is the domain's generic refusal of the
    request (``invalid_request``); anything else untyped is a defect (``internal_error``)."""
    if isinstance(exc, KicadAutoError):
        return exc
    if isinstance(exc, ValueError):
        return KicadAutoError("invalid_request", str(exc))
    return KicadAutoError("internal_error", str(exc) or type(exc).__name__,
                          exception=type(exc).__name__)


def error_code_of(exc: BaseException) -> str:
    return as_typed(exc).code
