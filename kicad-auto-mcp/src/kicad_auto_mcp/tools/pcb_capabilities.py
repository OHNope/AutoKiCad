"""The PCB generation capability manifest: every workspace entry, mutation, gate and evidence
surface an agent can discover before touching a board.

Only facts the code cannot answer about itself are written down here (algorithm names, checks,
metric names, phase order).  Everything that names tools is derived when the manifest is built:

* tool lists ("which tools accept ``copper_mode``", "which applies replay a ``plan_id``") come
  from the live FastMCP registry's input schemas;
* planner -> apply pairs come from :data:`pcb_plan_apply.PLAN_BINDINGS`, the table the apply
  tools themselves enforce;
* the ``tools`` section is :data:`toolsets.GROUPS` restricted to the PCB groups;
* supported operations come from the patch-operation unions.

Adding or reshaping a tool therefore never requires editing this module.
"""

from __future__ import annotations

import importlib
from typing import Any

from .. import __version__
from ..runtime import toolsets
from ..core.cli import KiCadCliError, pcbnew_python
from ..runtime.mcp_responses import TOOL_VISIBILITY
from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_board import ALLOWED_OPERATIONS as PCB_M0_OPERATIONS, ZONE_PAD_CONNECTIONS
from ..pcb.pcb_contracts import PcbWorkspacePatchOperation, patch_operation_names
from ..pcb.pcb_design_rules import ROUTING_BUILTIN_DEFAULTS
from ..pcb.pcb_displacement import (
    DEFAULT_CONGESTION_GRID_MM, DEFAULT_CONGESTION_RADIUS_MM, LENGTH_BUCKET_MM,
)
from ..pcb.pcb_layout import DEFAULT_CANDIDATE_COUNT, MAX_CANDIDATE_COUNT
from ..pcb.pcb_netclass_rules import (ANNULAR_FLOOR as NETCLASS_ANNULAR_FLOOR,
                                      FIELD_FLOORS as NETCLASS_FIELD_FLOORS)
from ..pcb.pcb_patch_macros import MACRO_OPERATIONS
from ..pcb.pcb_plan_apply import PLAN_BINDINGS
from ..pcb.pcb_routing_review import (DIFF_PAIR_SCHEMA, DIFF_PAIR_TIERS, PARALLEL_CRITERIA,
                                      ROUTE_QUALITY_SCHEMA)
from ..pcb.pcb_routing_policy import select_capability_sections
from ..pcb.pcb_special_routing import SPECIAL_KINDS
from ..pcb.pcb_style import (
    COMPILED_SCHEMA, FACTORS, HARD_CONSTRAINT_FIELDS, PROFILE_SCHEMA, REGISTRY_VERSION,
    TIERS as STYLE_TIERS,
)
from ..pcb.pcb_workspace_helpers import (capability_code_fingerprint, template_manifest_lookup,
                                         template_manifest_store)
from ..pcb.response_profiles import LargeResponseProfile, validate_large_response_options

_WORKSPACE_PATCH_OPERATIONS = patch_operation_names(PcbWorkspacePatchOperation)
#: Toolset groups the PCB manifest describes.
_PCB_GROUPS = tuple(name for name in toolsets.GROUPS if name.startswith("pcb"))


# --------------------------------------------------------------------------- derivation


def _registry() -> dict[str, dict[str, Any]]:
    """Every registered tool's input schema, independent of the active profile/phase filter."""
    importlib.import_module("kicad_auto_mcp.tool_registry")  # importing it registers every tool
    return {name: TOOL_VISIBILITY.get_any_tool(name).parameters
            for name in sorted(TOOL_VISIBILITY.all_tool_names())}


def _fields(schema: dict[str, Any]) -> set[str]:
    """Argument names a tool accepts, including fields of its structured arguments."""
    names = set(schema.get("properties", {}))
    for model in (schema.get("$defs") or {}).values():
        names |= set(model.get("properties", {}))
    return names


def _accepting(registry: dict[str, dict[str, Any]], tools: frozenset[str], field: str) -> list[str]:
    return sorted(name for name in tools if field in _fields(registry[name]))


def _pair(apply_tool: str) -> dict[str, str]:
    return {"planner": PLAN_BINDINGS[apply_tool].planner, "workspace_apply": apply_tool}


def _derived(registry: dict[str, dict[str, Any]]) -> dict[str, Any]:
    pcb_tools = frozenset().union(*(toolsets.GROUPS[name] for name in _PCB_GROUPS)) \
        & frozenset(registry)

    def defaults_to(name: str, field: str, value: Any) -> bool:
        spec = registry[name].get("properties", {}).get(field)
        return isinstance(spec, dict) and spec.get("default") == value

    layout_apply = registry["layout_pcb_workspace"]
    return {
        "tools": {group: sorted(toolsets.GROUPS[group] & frozenset(registry))
                  for group in _PCB_GROUPS},
        "plan_apply": {
            "contract": "plan tool owns every planning argument and persists a hash-bound plan; "
                        "the apply takes only plan_id plus apply-time arguments and replays it",
            "pairs": {apply: binding.planner for apply, binding in PLAN_BINDINGS.items()},
            "apply_arguments": {apply: sorted(registry[apply].get("properties", {}))
                                for apply in PLAN_BINDINGS if apply in registry},
        },
        "copper_mode": _accepting(registry, pcb_tools, "copper_mode"),
        "pin_access_reservation": _accepting(registry, pcb_tools, "pin_access_reservation"),
        "thermal_spoke_reservation": _accepting(registry, pcb_tools, "thermal_spoke_reservation"),
        "style_profile": _accepting(registry, pcb_tools, "style_profile"),
        "plan_id": _accepting(registry, pcb_tools, "plan_id"),
        "ordinary_signal_defaults": sorted(
            name for name in pcb_tools
            if defaults_to(name, "layer", "auto") and defaults_to(name, "allow_vias", True)),
        "layout_apply_requires": [name for name in layout_apply.get("required", [])
                                  if name != "workspace_path"],
    }


# --------------------------------------------------------------------------- manifest


def _manifest(supported_operations: set[str], zone_fill: dict[str, Any],
              unsupported: list[str]) -> dict[str, Any]:
    derived = _derived(_registry())
    return {
        "success": True,
        "schema_version": "pcb_generation_capabilities.v1",
        "milestone": "pcb_generation_mvp_extended",
        "execution_modes": ["headless"],
        "supported_layers": "board_declared_copper_layers",
        "via_types": ["through", "blind_buried", "microvia"],
        "operations": sorted(supported_operations),
        # Server-expanded macros: accepted by apply_pcb_workspace_patch only, never by the
        # bare-board apply_pcb_generation_patch.
        "workspace_patch_only_operations": sorted(MACRO_OPERATIONS & supported_operations),
        "dry_run": True,
        "transactional_candidate_write": True,
        "roundtrip_reread": True,
        "drc": True,
        "active_board_isolation_audit": True,
        "response_contract": {
            "profiles": ["compact", "summary", "full"], "default": "compact",
            "artifact_backed_default": True,
            "compact_fields": ["success", "changed", "before_after_sha256", "counts",
                               "acceptance_or_gate", "patch_artifact", "graph_artifact",
                               "active_board_isolation_audit", "artifact_id",
                               "schema_version", "workspace_relative_path"],
            "graph_slice_tool": "read_pcb_generation_graph_slice",
            "region_slice_tool": "read_pcb_region_slice",
            "artifact_tools": ["list_pcb_generation_artifacts", "read_pcb_generation_artifact"],
        },
        "generation_input": {
            "schema": "pcb_generation_input.v1",
            "workspace_manifest_field": "generation_input",
            "plan_field": "generation_input_artifact_ref",
            "fields": ["board_boundary", "required_components", "component_blocks",
                       "source_rotation_operations", "netlist", "pad_bridging",
                       "pad_distance_priority", "safe_center_range_hints",
                       "allowed_rotation_codes", "placement_constraints", "previous_context",
                       "solver_parameters"],
            "hash_bound_to": ["pcb_graph", "placement_constraints", "base_board"],
        },
        "lifecycle": {
            "inspect": "inspect_pcb_generation_workspace",
            "resume": "resume_pcb_generation_workspace",
            "resume_rebase_argument": "rebase_active_changes",
            "checkpoint": "checkpoint_pcb_generation_workspace",
            "bundle_publish": "publish_pcb_generation_bundle",
            "active_publish": "publish_pcb_candidate_to_active",
            "active_publish_confirmation": "confirm_pcb_active_publication",
            "pin_field_escape_acceptance": {
                "tool": "confirm_pcb_pin_field_escape",
                "accepts": "pin_field_escape_unchecked",
                "binding": ["reference", "library_id", "pad_geometry_sha256"],
                "effect": "non_blocking_finding_and_review_residual_risk",
            },
            "active_publish_requires": ["release_allowed_review", "review_board_hash_binding",
                                        "candidate_hash", "active_hash",
                                        "persisted_confirmation_id", "post_publish_drc"],
            "review_manifest_schema": "pcb_review.v1",
            "sch_review_gate_override": {
                "tool": "confirm_sch_review_gate_override",
                "schema": "sch_review_gate_override.v3",
                "entry_tool_argument": "sch_review_gate_override_path",
                "allowed_scope": "every blocker comes from the semantic.design_intent preflight scope: "
                                 "a failed, partial or unknown worker result, or a user decline",
                "refused_scope": ["erc", "static", "library", "grid", "netlist", "roundtrip",
                                  "semantic_findings_with_verdict", "incomplete_coverage",
                                  "open_confirmations"],
                "user_skips_semantic_review": [
                    "sch-review --stage decline-preflight --scope-kind semantic_review "
                    "--reason <user's verbatim words>",
                    "sch-review --stage publish",
                    "confirm_sch_review_gate_override(reason=<user's verbatim words>)",
                    "create_pcb_generation_workspace_from_manual_update("
                    "sch_review_gate_override_path=<override path>)",
                ],
                "residual_risk_surface": "sch_review residual_risks and pcb_review residual_risks",
                "requires_exact_schematic_and_review_hashes": True,
                "separate_from_sch_review_manifest": True,
            },
            "operation_control": {
                "operation_id": True, "max_runtime_ms": True,
                "cancel": "cancel_pcb_generation_operation",
                "status": "get_pcb_generation_operation_status",
                "receipt_schema": "pcb_generation_operation.v1",
                "timeout_cleanup": "atomic_candidate_and_manifest_restore",
            },
        },
        "plan_apply": derived["plan_apply"],
        "tools": derived["tools"],
        "schematic_to_board": {"mode": "manual", "mcp_tool": None,
                               "workspace_entry_after_manual_update": "create_pcb_generation_workspace",
                               "verified_workspace_entry":
                               "create_pcb_generation_workspace_from_manual_update",
                               "preboard_workspace_entry":
                               "create_pcb_generation_preboard_workspace",
                               "preboard_entry_requires": [
                                   "fresh_semantic_handoff", "schematic_board_correspondence",
                                   "isolated_workspace_only", "no_board_outline_required",
                               ],
                               "verified_entry_requires": ["sch_review_pass_sch2pcb_allowed",
                                                           "sch_review_schematic_equivalence",
                                                           "circuit_fresh_semantic_core",
                                                           "final_object_binding_receipt_when_presentation_sha_changed",
                                                           "reference_pin_pad_net_correspondence"],
                               "verified_entry_override_tool": "confirm_sch_review_gate_override",
                               "sch_review_schema": "sch_review.v1"},
        "layout": {"deterministic_seed": True,
                   "legalization": ["closed_straight_courtyard_multipolygon",
                                    "bbox_broad_phase_polygon_exact_narrow_phase",
                                    "fab_polygon_fallback", "pad_envelope_fallback",
                                    "protruding_pad_and_silk_extension",
                                    "single_closed_straight_outline_polygon", "footprint_keepout_polygon",
                                    "edge_anchor", "antenna_edge_anchor_controlled_overhang",
                                    "functional_block", "proximity", "hard_relative_placement",
                                    "served_pad_proximity", "edge_access", "mirror_pair"],
                   "relative_constraints": sorted([
                       "left_of", "right_of", "above", "below", "preferred_side_of", "align_x",
                       "align_y", "edge_access", "orientation_toward", "served_pad_proximity",
                       "ordered_group", "mirror_pair"]),
                   "routability_metrics": ["cross_net_straight_mst_crossings",
                                           "congestion_utilization_proxy"],
                   "net_aware_objective": True, "board_aware_initialization": True,
                   "candidate_search": {
                       "supported": True,
                       "strategy": "deterministic_macro_corridor_multistart",
                       "default_candidate_count": DEFAULT_CANDIDATE_COUNT,
                       "max_candidate_count": MAX_CANDIDATE_COUNT,
                       "selection_order": ["success", "hard_constraints", "overlap", "objective"],
                   },
                   "automatic_graph_inference": {
                       "supported": True,
                       "source": ["footprint_roles", "non_power_net_graph", "pad_geometry"],
                       "strength": "soft_only",
                       "evidence_provenance": "ai_inference",
                   },
                   "preboard_global_layout": {
                       "supported": True,
                       "outline_required": False,
                       "containment": "deferred_until_board_outline",
                       "search_window": "derived_from_current_footprint_envelopes_and_pads",
                       "checks": ["courtyard_or_fab_or_pad_envelope_collision",
                                  "footprint_keepout", "semantic_relative_constraints",
                                  "semantic_block_anchor_reference", "locked_and_anchored_freeze"],
                   },
                   "lazy_legalization_candidates": True, "acceptance_report": True,
                   "annealing": True, "default_anneal_iterations": 300,
                   "operations": ["move_footprint", "rotate_footprint"],
                   "local_repair": "feedback_scoped_trust_region_displacement",
                   "joint_repair": ["joint_translate", "joint_rotate", "position_swap"],
                   "preboard_relative_displacement": {
                       "supported": True,
                       "outline_required": False,
                       "containment": "deferred_until_board_outline",
                       "checks": ["courtyard_or_fab_or_pad_envelope_collision",
                                  "footprint_keepout", "semantic_relative_constraints",
                                  "locked_and_anchored_freeze"],
                       "edge_access_and_antenna_anchors_require_outline": True,
                   },
                   "repair_loop": {
                       **_pair("repair_pcb_workspace_placement_loop"),
                       "schema": "pcb_placement_repair_loop.v1",
                       "escalation": ["local_trust_region", "blocking_cluster_joint"],
                       "termination": ["routable", "no_improvement",
                                       "no_improving_candidate", "round_budget_exhausted"],
                       "best_snapshot_rollback": True,
                   },
                   "plan_reuse": {
                       **_pair("layout_pcb_workspace"),
                       "plan_schema": "pcb_layout_plan.v1",
                       "apply_requires": derived["layout_apply_requires"],
                       "replays_operations_without_relegalization": True,
                   },
                   "constraints": {
                       "sources": ["workspace_bound", "explicit", "graph_inferred", "none"],
                       "artifact_ref_input": "constraints_artifact_ref",
                       "inline_constraints_optional": True,
                   },
                   "clearance_resolution": ["explicit", "project_netclass", "kicad_default"],
                   "validation_scopes": ["preboard_placement", "board_aware_placement"],
                   "curved_envelope_legalization": "bounded_polygonization"},
        "pad_distance_displacement": {
            "stage": "after_agent_placement_before_routing",
            "owned_by_skill": "pcb-displacement",
            "report_tool": "report_pcb_pad_connection_distances",
            "bridge_tool": "report_pcb_pad_bridge_groups",
            **_pair("refine_pcb_workspace_pad_distance"),
            "schemas": {"bridge": "pcb_pad_bridge_groups.v1",
                        "report": "pcb_pad_distance_report.v1",
                        "refinement": "pcb_pad_distance_refinement.v1"},
            "pad_bridging": "same_footprint_same_net_shared_copper_layer",
            "ordering": "signal_nets_by_descending_pad_to_pad_distance_then_plane_candidates",
            "topology": "per_net_euclidean_minimum_spanning_tree_over_bridge_groups",
            "baseline": "agent_placement_preserved_unless_a_legal_move_shortens_it",
            "checks_per_candidate": ["envelope_collision", "footprint_keepout",
                                     "board_containment_when_outline_exists",
                                     "hard_relative_constraints",
                                     "placement_constraint_score_not_worsened"],
            # Shared by the gate, preview and every placement planner.
            "placement_envelope": {
                "base": ["courtyard", "fab", "pad_envelope"],
                "extended_by": ["protruding_pads", "protruding_fab_body",
                                "protruding_silk_graphics"],
                "silk_extension_flag": "include_silk_extent",
                "silk_extension_default": True,
                "diagnostics": ["courtyard_smaller_than_pads", "courtyard_smaller_than_fab",
                                "courtyard_smaller_than_silk", "courtyard_hugs_pads"],
                "finding_basis": ["base_envelope", "pad_extension", "fab_extension",
                                  "silk_extension"],
                "kicad_courtyard_semantics_field": "kicad_courtyard_overlap",
            },
            "requires_board_outline": False,
            "copper_ripup": False,
            "refuses_footprints_with_incident_copper": True,
            "routing_feedback_required": False,
            "congestion_term": {
                "role": "pure_tie_break_soft_term",
                "grid_mm_default": DEFAULT_CONGESTION_GRID_MM,
                "radius_mm_default": DEFAULT_CONGESTION_RADIUS_MM,
                "length_bucket_mm": LENGTH_BUCKET_MM,
                "static_grid_round_start": True,
                "never_trades_wire_length": "bounded_sub_bucket_only",
                "calls_no_sidecar": True,
            },
        },
        "routing": {"ordinary_two_pad_signal": True,
                    "layers": "explicit_board_copper_layer_set",
                    "moves": ["cardinal", "diagonal_45_degree"],
                    "ordinary_multi_pad_signal": ["euclidean_mst", "routed_cost_mst",
                                                  "source_rooted_tree"],
                    "multi_pad_default_strategy":
                        "per_net_source_rooted_tree_from_source_pad_ids_power_tree_source_or_"
                        "single_power_out_pad_else_euclidean_mst",
                    "copper_mode": {
                        "values": ["incremental", "replace"], "default": "incremental",
                        "incremental": "keep_existing_net_copper_route_missing_connections",
                        "replace": "reroute_whole_net",
                        "accepted_by": derived["copper_mode"],
                    },
                    "pin_access_reservation": {
                        "default": True,
                        "effect": "keeps_unrouted_pads_escapable_during_negotiation",
                        "accepted_by": derived["pin_access_reservation"],
                    },
                    "thermal_spoke_reservation": {
                        "default": True,
                        "effect": "keeps_min_resolved_spokes_thermal_spokes_of_other_nets_zone_pads",
                        "accepted_by": derived["thermal_spoke_reservation"],
                    },
                    "plane_fanout": {
                        **_pair("fanout_pcb_workspace_plane_vias"),
                        "tool": "fanout_pcb_workspace_plane_vias",
                        "stage": "after_inner_plane_zones_before_ordinary_signals",
                        "applies_to": "nets_owning_a_zone_on_a_plane_layer",
                        "negotiated_router_refuses_plane_nets": "plane_net_use_fanout",
                    },
                    "stitching_vias": _pair("stitch_pcb_workspace_vias"),
                    "local_clearance_rule": {
                        "patch_op": "add_local_clearance_rule",
                        "patch_tool": "apply_pcb_workspace_patch",
                        "scope": "footprint_courtyard",
                        "persisted_in": "candidate_kicad_dru",
                        "read_back": "read_pcb_design_rules.local_clearance_rules",
                        "forwarded_to_router": True,
                    },
                    "fine_via_tier": {
                        "patch_op": "assign_fine_vias",
                        "patch_tool": "apply_pcb_workspace_patch",
                        "decided_by": "placement_gate.via_tier_assignment",
                        "persisted_in": "candidate_kicad_dru",
                        "forwarded_to_router": True,
                        "via_plans_refused_until_settled": ["fine_via_assignment_pending",
                                                            "fine_via_assignment_unverified"],
                    },
                    "netclass_rules": {
                        "patch_op": "set_netclass_fields",
                        "patch_tool": "apply_pcb_workspace_patch",
                        "persisted_in": "candidate_kicad_pro",
                        "fields": sorted(NETCLASS_FIELD_FLOORS),
                        "refused_below": sorted({*NETCLASS_FIELD_FLOORS.values(),
                                                 NETCLASS_ANNULAR_FLOOR}),
                        "read_back": "read_pcb_design_rules.netclasses",
                        "published_by": "publish_pcb_candidate_to_active"
                                        "(include_project_rules=true)",
                    },
                    "via_layer_transition": True,
                    "global_planning": "deterministic_pathfinder_coarse_grid",
                    "global_capacity_model": "geometry_sampled_channel_and_pad_escape",
                    "global_planning_output": ["corridors", "congestion_hotspots", "detailed_route_order"],
                    "routing_obstacles": ["footprint_envelope", "pad_drill",
                                          "straight_edge_cuts_cutout", "circular_edge_cuts_hole",
                                          "sampled_curved_edge_cuts"],
                    "pad_escape_model": "directional_layer_aware_capacity",
                    "layout_feedback_schema": "pcb_layout_feedback.v1",
                    "negotiated_multi_net_routing": "pathfinder_negotiation",
                    "pilot_budget": {"gate": "required_above_3_nets",
                                     "recommendation_tool": "recommend_pcb_pilot_budget",
                                     "adaptive_retry": "one_controlled_attempt"},
                    "preboard_search_window": {
                        "supported": True,
                        "outline_required": False,
                        "derived_from": ["footprint_envelope", "pad", "track", "via", "keepout"],
                        "purpose": "bounded_path_search_only",
                        "not_a_mechanical_outline": True,
                    },
                    "ripup_scope": "candidate_owned_or_exact_uuid_selected_net_copper",
                    "deterministic": True,
                    "design_rule_resolution": {
                        "resolved_parameters": sorted(ROUTING_BUILTIN_DEFAULTS),
                        "tiers": ["explicit", "project_netclass", "builtin_default"],
                        "netclass_source": "kicad_pro net_settings Default class",
                        "explicit_always_wins": True,
                        "reported_as": "design_rules.sources",
                        "builtin_defaults": dict(ROUTING_BUILTIN_DEFAULTS),
                        "grid_mm_has_no_netclass_source": True,
                    },
                    "ordinary_signal_defaults": {"layer": "auto", "allow_vias": True,
                                                 "unified_across": derived["ordinary_signal_defaults"]},
                    "plan_id_binding": derived["plan_id"],
                    "routed_connections_is_not_connectivity": True,
                    "connectivity_check": "straight_track_and_declared_via_span_geometry"},
        "style_profile": {
            "registry_tool": "pcb_routing_style_registry",
            "compile_tool": "compile_pcb_style_profile",
            "registry_version": REGISTRY_VERSION,
            "profile_schema": PROFILE_SCHEMA, "compiled_schema": COMPILED_SCHEMA,
            "tiers": list(STYLE_TIERS),
            "accepted_by": derived["style_profile"],
            "hard_constraints_locked": sorted(HARD_CONSTRAINT_FIELDS),
            "local_routing_cost_terms": sorted(
                name for name, factor in FACTORS.items()
                if factor.tier == "local_routing_cost"),
        },
        "route_quality": {
            "tool": "evaluate_pcb_route_quality", "schema": ROUTE_QUALITY_SCHEMA,
            "metrics": ["length_mm", "via_count", "bends_by_angle", "right_angle_count",
                        "non_octilinear_segment_count",
                        "fragment_count", "parallel_risk_count",
                        "parallel_exempt_diff_pair_count",
                        "layer_direction_conflict_mm", "detour_net_count"],
            "review_reason_factor_mapping": True,
            # The score still never gates. `routing_style_gate` does, and it is the
            # only pass/fail verdict this tool emits: emitted copper must be
            # octilinear (0/45/90/135), and a 90-degree corner fails because the
            # 45-degree chamfer that replaces it is never worse.
            "participates_in_gate": False,
            "routing_style_gate": {
                "required_geometry": "octilinear_0_45_90_135",
                "fails_on": ["non_octilinear_track", "right_angle_bend"],
                "blocking_review_level": "must",
            },
            "parallel_run_proxy": {
                "criteria": list(PARALLEL_CRITERIA),
                "default": "fixed",
                "stackup_relative_source": "kicad_pcb setup stackup dielectric thickness",
                "differential_pair_exemption": True,
                "is_coupling_model": False,
            },
            "footprint_wraps": {
                "option": "include_footprint_wraps", "default": True,
                "schema": "pcb_footprint_wrap.v1",
                "rule": "hug >= 1/3 of the pad-hull clearance ring and turns >= 85 deg",
                "participates_in_gate": False, "requires_agent_decision": True,
            },
        },
        "differential_pairs": {
            "tool": "evaluate_pcb_differential_pairs", "schema": DIFF_PAIR_SCHEMA,
            "identification_tiers": list(DIFF_PAIR_TIERS),
            "declared_sources": ["special_routing_profile.v1", "kicad_dru"],
            "netclass_source": "kicad_pro net_settings",
            "name_convention_source": "BOARD::MatchDpSuffix",
            "power_net_exclusion": True,
            "metrics": ["length_mismatch_mm", "coupled_length_mm", "uncoupled_length_mm",
                        "longest_uncoupled_span_mm", "gap_mm", "symmetry"],
            "blocking_requires_declared_tolerance": True,
            "complements_kicad_diff_pair_drc": True,
            "participates_in_gate": False,
        },
        "special_routing": {
            **_pair("route_pcb_workspace_special"),
            "kinds": sorted(SPECIAL_KINDS),
            "contract": "evidence_bound_candidate_with_post_route_constraint_validation",
        },
        "power_implementation": {
            "planner": "plan_pcb_power_implementation",
            "input_schema": "power_tree.v1",
            "output_schema": "pcb_power_implementation_plan.v1",
            "physical_carriers": ["track", "zone", "mixed"],
            "scope_gate": "adjudicate_pcb_connectivity",
        },
        "connectivity_adjudication": {
            "tool": "adjudicate_pcb_connectivity",
            "output_schema": "pcb_connectivity_adjudication.v1",
            "scopes": ["signal", "power", "all"],
            "distinguishes": ["selected_scope_open", "out_of_scope_plane_open",
                              "checker_false_positive"],
        },
        "multilayer_routing": {
            **_pair("route_pcb_workspace_multilayer_signal"),
            "layer_selection": "explicit", "via_types": ["through", "blind_buried", "microvia"],
            "via_type_auto": "per-transition legal class: outer-outer through, "
                             "outer-adjacent microvia, otherwise blind_buried",
            "layer_roles": {
                "default_new_board": "F.Cu signal, In1.Cu power_plane, In2.Cu ground_plane, "
                                     "B.Cu signal",
                "plane_source": "KiCad power-typed inner layers; zone nets override",
                "reservation": "plane layers carry only their power/ground nets unless the "
                               "route is special; omitted selected_layers auto-targets the "
                               "plane for single-role power or ground batches",
                "existing_board_migration": "migrate_pcb_to_default_four_layer",
            },
        },
        "board_outline": {"closed_straight_polygon": True, "arc_segments": True,
                          "curve_geometry": "bounded_polygonization", "layer": "Edge.Cuts",
                          "replace_exact_uuid_edges": True,
                          "authoritative_sources": [
                              "existing_saved_edge_cuts", "project_mechanical_spec",
                              "imported_enclosure_constraint", "user_confirmed_dimensions",
                          ],
                          "size_decision": {
                              "file": "pcb-board-outline.json",
                              "modes": ["fixed", "max_envelope"],
                              "record_tool": "record_pcb_board_outline_intent",
                              "check_tool": "check_pcb_board_outline_intent",
                              "publication_gate": "fail_closed_without_decision_or_on_violation",
                          }},
        "zones": {"add": True, "update_exact_uuid": True, "remove_exact_uuid": True,
                  "layers": "board_declared_copper_layers",
                  "default_phase": "plane_layers_after_placement_outer_pours_after_routing",
                  "phase_order": ["inner_plane_zones_after_placement",
                                  "plane_fanout_vias", "ordinary_signal_routing",
                                  "outer_layer_pours_after_routing"],
                  "ordinary_routing_feedback": False,
                  "gnd_workspace_tool": "create_pcb_workspace_gnd_zone",
                  "pad_connection_modes": sorted(ZONE_PAD_CONNECTIONS),
                  "pad_connection_settable_on": ["add_zone", "update_zone",
                                                 "create_pcb_workspace_gnd_zone",
                                                 "update_pcb_workspace_zone"],
                  "min_thermal_spokes": "board_level_min_resolved_spokes_not_a_zone_property",
                  "fill": zone_fill, "filled_polygon_geometry_extraction": True,
                  "postfill_analysis": {
                      "tool": "analyze_pcb_postfill",
                      "checks": ["island", "minimum_neck", "pad_membership",
                                 "sampled_return_path"],
                      "pad_membership_is_not_connectivity": True,
                  }},
        "unsupported": unsupported,
    }


def _compact(manifest: dict[str, Any]) -> dict[str, Any]:
    layout = manifest["layout"]
    routing = manifest["routing"]
    zones = manifest["zones"]
    compact = {
        key: manifest[key] for key in (
            "success", "schema_version", "milestone", "execution_modes", "supported_layers",
            "via_types", "operations", "workspace_patch_only_operations", "dry_run",
            "transactional_candidate_write",
            "roundtrip_reread", "drc", "active_board_isolation_audit", "lifecycle",
            "schematic_to_board", "unsupported",
        )
    }
    compact["response_profile"] = "compact"
    compact["response_contract"] = {
        "profiles": ["compact", "summary", "full"], "default": "compact",
        "compact_fields": ["placement_receipt", "artifact_refs"],
        "graph_slice_tool": "read_pcb_generation_graph_slice",
        "region_slice_tool": "read_pcb_region_slice",
        "artifact_tools": ["list_pcb_generation_artifacts", "read_pcb_generation_artifact",
                           "read_pcb_generation_artifact_slices"],
    }
    compact["plan_apply"] = {key: manifest["plan_apply"][key] for key in ("contract", "pairs")}
    compact["layout"] = {
        key: layout[key] for key in (
            "legalization", "relative_constraints", "routability_metrics", "net_aware_objective",
            "candidate_search", "automatic_graph_inference",
            "preboard_global_layout", "preboard_relative_displacement", "operations",
            "lazy_legalization_candidates", "acceptance_report", "annealing", "default_anneal_iterations",
            "repair_loop", "plan_reuse", "constraints", "clearance_resolution",
            "validation_scopes", "curved_envelope_legalization",
        ) if key in layout
    }
    compact["routing"] = {
        key: routing[key] for key in (
            "ordinary_two_pad_signal", "layers", "moves", "ordinary_multi_pad_signal",
            "via_layer_transition", "global_planning", "global_capacity_model",
            "global_planning_output", "routing_obstacles",
            "pad_escape_model", "layout_feedback_schema",
            "negotiated_multi_net_routing", "preboard_search_window", "ripup_scope",
            "deterministic", "connectivity_check",
            "multi_pad_default_strategy",
        ) if key in routing
    }
    compact["routing"]["copper_mode"] = {
        key: routing["copper_mode"][key] for key in ("values", "default")}
    compact["routing"]["pin_access_reservation"] = {
        "default": routing["pin_access_reservation"]["default"]}
    compact["routing"]["plane_fanout_tool"] = routing["plane_fanout"]["tool"]
    compact["routing"]["local_clearance_rule_op"] = routing["local_clearance_rule"]["patch_op"]
    compact["pad_distance_displacement"] = manifest["pad_distance_displacement"]
    compact["board_outline"] = manifest["board_outline"]
    compact["zones"] = {
        key: zones[key] for key in (
            "add", "update_exact_uuid", "remove_exact_uuid", "layers", "default_phase",
            "ordinary_routing_feedback", "fill", "filled_polygon_geometry_extraction", "postfill_analysis",
        ) if key in zones
    }
    compact["extensions"] = {
        "style_profile": manifest["style_profile"]["registry_tool"],
        "route_quality": manifest["route_quality"]["tool"],
        "differential_pairs": manifest["differential_pairs"]["tool"],
        "special_routing": manifest["special_routing"]["planner"],
        "multilayer_routing": manifest["multilayer_routing"]["planner"],
    }
    return compact


@mcp.tool()
def pcb_generation_capabilities(response_profile: LargeResponseProfile = "compact",
                                sections: list[str] | None = None) -> dict[str, Any]:
    """Return a compact capability projection; request ``full`` only for explicit debugging.

    Pass ``sections`` with the top-level keys the call actually needs (for example
    ``["pad_distance_displacement"]``) to skip the rest of the tree; the response then also lists
    ``available_sections`` so the next call can name a different one without reading the whole
    manifest first.  ``plan_apply.pairs`` maps every apply tool to the planner whose
    ``plan_id`` it replays.

    The manifest is a pure function of the MCP server version, a sha256 over the server's Python
    sources and the KiCad pcbnew version, so it is cached across runs in ``template-manifest.json``
    (``~/.kicad-auto/cache`` by default, overridable with ``KICAD_AUTO_TEMPLATE_MANIFEST``) and is
    rebuilt only when one of those changes.  ``sections`` and ``response_profile`` still project against the cached full tree.
    """
    try:
        validate_large_response_options(response_profile, True)
        _, zone_fill_version = pcbnew_python()
        zone_fill = {"supported": True, "provider": "pcbnew", "kicad_version": zone_fill_version}
        supported_operations = PCB_M0_OPERATIONS | _WORKSPACE_PATCH_OPERATIONS
        unsupported = ["analytic_exact_curved_placement", "automatic_meander_synthesis",
                       "three_dimensional_mechanical_access"]
        stamp = {"server_version": __version__, "kicad_version": zone_fill_version,
                 "code_fingerprint": capability_code_fingerprint()}
    except KiCadCliError as exc:
        zone_fill = {"supported": False, "provider": None, "reason": str(exc)}
        supported_operations = (PCB_M0_OPERATIONS | _WORKSPACE_PATCH_OPERATIONS) - {"fill_zones"}
        unsupported = ["zone_fill", "analytic_exact_curved_placement",
                       "automatic_meander_synthesis", "three_dimensional_mechanical_access"]
        # A cache written from a KiCad-present run is refused here: the live probe raised, so the
        # cached zone_fill/fill_zones fields would describe an install that no longer exists.
        stamp = {"server_version": __version__, "kicad_version": None,
                 "code_fingerprint": capability_code_fingerprint()}

    manifest = template_manifest_lookup(stamp)
    if manifest is None:
        manifest = _manifest(supported_operations, zone_fill, unsupported)
        template_manifest_store(stamp, manifest)

    if response_profile == "full":
        manifest["response_profile"] = "full"
        return select_capability_sections(manifest, sections)
    return select_capability_sections(_compact(manifest), sections)


__all__ = ["pcb_generation_capabilities"]
