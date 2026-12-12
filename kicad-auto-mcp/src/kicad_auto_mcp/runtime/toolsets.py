"""Declarative toolset classification for startup profiles and phase visibility.

The server's tool surface is classified into startup profiles and workflow phases.
Its exact size is derived from the live registry rather than duplicated here.
Two independent axes reduce the schemas exposed to a client:

``profile``
    A startup shard.  ``sch`` and ``pcb`` sessions never need each other's write
    tools, so the process registers only one area's tools.  This axis is static,
    needs no protocol support, and works on every MCP client.

``phase``
    Runtime visibility inside the schematic generation state machine.  The
    workflow already publishes ``allowed_api_ids`` per phase; this module expands
    those capability IDs into concrete tool names so the same table can drive tool
    visibility and not just documentation.  Clients that honour
    ``notifications/tools/list_changed`` see only the current phase's tools.

Both axes are advisory to the client and authoritative on the server: the call
gate in :mod:`mcp_dispatch` rejects an out-of-phase call regardless of whether the
client ever refreshed its tool list.

Every registered tool must appear in exactly one group.  ``test_toolsets.py``
asserts that partition against the live registry, so a newly added tool fails the
suite until it is classified here rather than silently defaulting into or out of
a profile.
"""

from __future__ import annotations

import os
from fnmatch import fnmatchcase
from typing import Any, Iterable


DEFAULT_PROFILE = "all"
PROFILE_ENV_VAR = "KICAD_AUTO_MCP_PROFILE"


# --- Groups -----------------------------------------------------------------
#
# Navigational and diagnostic entry points.  These stay visible under every
# profile and in every workflow phase: a model that has lost its place must
# always be able to ask where it is, and a phase gate that hides the tool
# explaining the phase gate is a trap.
CORE = frozenset({
    "server_info",
    "get_tool_input_schema",
    "get_generation_phase_contract",
    "initialize_kicad_project",
    "initialize_project_git_repository",
    "export_project_sources",
    "inspect_and_classify_generation_state",
    "inspect_schematic_generation_workflow",
    "inspect_schematic_editor_state",
    "schematic_generation_preflight",
    "begin_schematic_generation_workflow",
    "resume_generation_workflow",
    "record_schematic_generation_compile_failure",
    "resume_schematic_generation_after_batch_diagnosis",
})

SCH_READ = frozenset({
    "read_schematic_graph",
    "read_schematic_slice",
    "read_schematic_slices",
    "read_schematic_summary",
    "diff_schematic_files",
    "list_schematic_refs",
    "get_schematic_pin_locations",
    "read_schematic_components",
    "collect_schematic_review_evidence",
})

# The user's component preference tables (project + global).  Part of LIBRARY, but
# addressed by its own capability ID: choosing a part consults them in phases that
# never re-resolve the library (``requirements``, ``topology_write``).
COMPONENT_PREFERENCES = frozenset({
    "resolve_component_preferences",
    "record_component_preferences",
})

# Symbol and footprint resolution.  Deliberately separate from SCH_READ: the
# generation workflow grants plain reads during ``topology_write`` but withholds
# library resolution there, so the two must be independently addressable.
LIBRARY = COMPONENT_PREFERENCES | frozenset({
    "search_symbols",
    "search_footprints",
    "get_symbol_info",
    "get_footprint_info",
    "resolve_footprint_candidates",
    "resolve_footprints_batch",
    "resolve_effective_library_tables",
    "refresh_symbol_index",
    "refresh_footprint_index",
    "create_footprint_resolution_receipt",
    "validate_symbol_footprint_contract",
    "assign_validated_footprint",
})

# The bounded fixes ``sch-review`` may apply once the user explicitly authorizes
# them (see that skill's stable route).  Split out of SCH_WRITE so the review
# profile can honour its documented fix route without also registering symbol
# creation, deletion and bulk authoring it must never perform.  Still phase
# governed: generation grants each of these only in the phase that owns it.
SCH_FIX = frozenset({
    "add_no_connect",
    "add_schematic_net_label",
    "apply_atomic_schematic_patch",
    "autoplace_schematic_fields",
    "edit_schematic_symbol_properties",
})

SCH_WRITE = frozenset({
    "apply_schematic_edit_transaction",
    "create_schematic",
    "create_project_symbol_from_pin_table",
    "add_schematic_symbol",
    "batch_add_schematic_symbols",
    "delete_schematic_symbol",
    "batch_delete_schematic_symbols",
    "preflight_batch_symbol_layout",
    "add_schematic_wire",
    "batch_add_schematic_net_labels",
    "add_standard_power_symbol",
    "batch_add_standard_power_symbols",
    "annotate_schematic",
    "apply_schematic_patch",
    "apply_safe_erc_fix",
    "delete_schematic_objects",
    "derive_library_symbol",
    "join_block_local_labels",
    "move_schematic_symbol",
    "place_block_attached_parts",
    "rotate_schematic_symbol",
    "resolve_net_label_anchors",
    "set_schematic_field_position",
    "set_schematic_field_visibility",
    "set_schematic_symbol_attributes",
})

SCH_PRESENTATION = frozenset({
    "add_no_connects_to_unused_pins",
    "align_schematic_items",
    "apply_presentation_transaction",
    "apply_topology_preserving_local_routing_transaction",
    "compile_semantic_presentation_transaction",
    "create_schematic_block",
    "create_schematic_block_from_scope",
    "distribute_schematic_items",
    "fit_block_frame",
    "layout_and_route_functional_block",
    "layout_and_route_semantic_blocks",
    "layout_schematic_block",
    "move_schematic_block",
    "preflight_presentation",
    "reflow_schematic_blocks",
    "resolve_schematic_block_scope",
    "route_block_internal_nets",
    "validate_schematic_block_layout",
    "validate_semantic_presentation_coverage",
})

# Kept out of normal ``sch`` and every generation phase.  This intentionally
# narrow surface exists only for copied-schematic experiments until its policy
# has been proven on real designs.
SCH_EXPERIMENTAL = frozenset({
    "experimental_chip_centric_logical_reflow",
    "experimental_normalize_schematic_text_orientation",
    "experimental_deduplicate_schematic_net_labels",
    "experimental_reflow_owner_local_decoupling",
})

SCH_VERIFY = frozenset({
    "audit_generation_evidence_closure",
    "check_footprint_pad_nets",
    "close_power_flags",
    "commit_connectivity_gate",
    "finalize_schematic_verification",
    "generate_netlist",
    "precheck_power_flags",
    "prepare_connectivity_contract",
    "reroute_schematic_net",
    "roundtrip_schematic",
    "run_erc",
    "run_schematic_presentation_lint",
    "run_schematic_static_checks",
    "validate_connectivity_contract",
    "validate_schematic_functional_block_connectivity",
    "validate_schematic_milestone",
})

SCH_WORKFLOW = frozenset({
    "build_footprint_assignment",
    "build_requirements_receipt",
    "build_topology_write_receipt",
    "refresh_library_contract_artifacts",
    "complete_schematic_generation_phase",
    "reopen_generation_phase",
    "rebind_semantic_handoff",
    "validate_source_evidence_closure",
    "validate_and_publish_semantic_handoff",
    "validate_existing_semantic_handoff",
})

# Planning and inspection only; nothing here mutates a board or a workspace, so
# the review profiles can expose them.
PCB_READ = frozenset({
    "list_pcb_manual_copper",
    "check_pcb_workspace",
    "analyze_pcb_postfill",
    "check_pcb_target_pad_connectivity",
    "compile_pcb_style_profile",
    "diff_pcb_boards",
    "evaluate_pcb_acid_angles",
    "evaluate_pcb_track_overlaps",
    "evaluate_pcb_differential_pairs",
    "evaluate_pcb_route_quality",
    "calculate_jlcpcb_l1_differential_pair",
    "export_pcb_fabrication_profile",
    "check_pcb_board_outline_intent",
    "adjudicate_pcb_connectivity",
    "explain_pcb_connection_spatial_context",
    "explain_pcb_obstacle",
    "explore_pcb_local_channels",
    "inspect_kicad_auto_records",
    "inspect_pcb_generation_workspace",
    "get_pcb_generation_operation_status",
    "list_pcb_generation_artifacts",
    "pcb_generation_capabilities",
    "pcb_routing_style_registry",
    "plan_pcb_global_routes",
    "plan_pcb_power_implementation",
    "plan_pcb_power_distribution",
    "plan_pcb_silkscreen_cleanup",
    "plan_pcb_silkscreen_labels",
    "recommend_pcb_pilot_budget",
    "plan_pcb_initial_layout",
    "plan_pcb_joint_displacement",
    "plan_pcb_length_tuning",
    "plan_pcb_local_displacement",
    "plan_pcb_multi_pad_route",
    "plan_pcb_multilayer_signal_route",
    "plan_pcb_negotiated_routes",
    "plan_pcb_pad_distance_refinement",
    "plan_pcb_placement_repair_loop",
    "plan_pcb_plane_fanout",
    "plan_pcb_signal_route",
    "plan_pcb_special_routes",
    "plan_pcb_stitching_vias",
    "preview_pcb_placement",
    "read_pcb_drc_report",
    "read_pcb_design_rules",
    "read_pcb_generation_graph",
    "resolve_pcb_pad_refs",
    "read_pcb_generation_graph_slice",
    "read_pcb_region_slice",
    "read_pcb_generation_artifact",
    "read_pcb_generation_artifact_slices",
    "report_pcb_congestion_region",
    "report_pcb_open_connections",
    "classify_pcb_nets",
    "report_pcb_pad_bridge_groups",
    "report_pcb_pad_connection_distances",
    "render_pcb_region",
    "validate_pcb_placement",
    "review_pcb_component_roles",
})

PCB_WRITE = frozenset({
    "plan_pcb_update_from_schematic",
    "apply_pcb_update_from_schematic",
    "create_pcb_generation_workspace_from_schematic_update",
    "apply_pcb_fabrication_profile",
    "record_pcb_board_outline_intent",
    "migrate_pcb_to_default_four_layer",
    "apply_pcb_power_distribution_rules",
    "add_pcb_workspace_board_outline_arc",
    "apply_pcb_placement_patch",
    "apply_pcb_workspace_patch",
    "checkpoint_pcb_generation_workspace",
    "cancel_pcb_generation_operation",
    "clean_kicad_auto_records",
    "cleanup_pcb_workspace_track_overlaps",
    "create_pcb_generation_workspace",
    "create_pcb_generation_workspace_from_manual_update",
    "create_pcb_generation_preboard_workspace",
    "confirm_pcb_active_publication",
    "confirm_pcb_pin_field_escape",
    "confirm_pcb_fine_via_use",
    "confirm_sch_review_gate_override",
    "create_pcb_workspace_from_board",
    "create_pcb_workspace_gnd_zone",
    "create_pcb_workspace_zones",
    "draw_pcb_workspace_board_outline",
    "layout_pcb_workspace",
    "publish_pcb_candidate_to_active",
    "publish_pcb_generation_bundle",
    "record_pcb_manual_copper_justification",
    "refine_pcb_workspace_pad_distance",
    "repair_pcb_workspace_joint_displacement",
    "repair_pcb_workspace_local_displacement",
    "repair_pcb_workspace_placement_loop",
    "reset_kicad_auto_history",
    "resume_pcb_generation_workspace",
    "route_pcb_workspace_multilayer_signal",
    "route_pcb_workspace_negotiated",
    "route_pcb_workspace_net",
    "route_pcb_workspace_signal",
    "route_pcb_workspace_special",
    "stitch_pcb_workspace_vias",
    "tune_pcb_workspace_length",
    "fanout_pcb_workspace_plane_vias",
    "update_pcb_workspace_zone",
})

# Preparing a manufacturer order from a finished board, and publishing the
# finished project.  Reads the board and the vendor's parts library, writes only
# the project's order file, the global library's placement corrections, the
# order package under output/ and the release export's target checkout.
PCB_ORDER = frozenset({
    "search_jlcpcb_parts",
    "plan_jlcpcb_order",
    "record_jlcpcb_order_decisions",
    "fit_jlcpcb_placement",
    "build_jlcpcb_order_package",
    "export_project_release",
})

GROUPS: dict[str, frozenset[str]] = {
    "core": CORE,
    "sch_read": SCH_READ,
    "library": LIBRARY,
    "sch_fix": SCH_FIX,
    "sch_write": SCH_WRITE,
    "sch_presentation": SCH_PRESENTATION,
    "sch_experimental": SCH_EXPERIMENTAL,
    "sch_verify": SCH_VERIFY,
    "sch_workflow": SCH_WORKFLOW,
    "pcb_read": PCB_READ,
    "pcb_write": PCB_WRITE,
    "pcb_order": PCB_ORDER,
}


# --- Startup profiles -------------------------------------------------------
#
# One profile per skill entry point.  ``all`` preserves the historical single
# registration for callers that have not opted in.
PROFILE_GROUPS: dict[str, tuple[str, ...]] = {
    "all": tuple(GROUPS),
    "sch": ("core", "sch_read", "library", "sch_fix", "sch_write",
            "sch_presentation", "sch_verify", "sch_workflow"),
    "pcb": ("core", "sch_read", "library", "pcb_read", "pcb_write", "pcb_order"),
    # Review is read-only by default, but its documented route may apply bounded
    # fixes once the user explicitly authorizes them, then re-verify by round-trip.
    "sch-review": ("core", "sch_read", "library", "sch_fix", "sch_verify"),
    "pcb-review": ("core", "sch_read", "library", "pcb_read"),
}
PROFILES = tuple(PROFILE_GROUPS)


# --- Phase capability expansion ---------------------------------------------
#
# ``generation_workflow.ALLOWED_API_IDS`` is a published contract that mixes MCP
# tool names with coarse capability IDs, some of which are skill scripts rather
# than tools (``source_acquisition`` and ``bundle_publish`` are ``bundle.py``
# entry points).  Expanding here keeps that contract's wording stable while
# giving the visibility layer concrete tool names.
CAPABILITY_TOOLS: dict[str, frozenset[str]] = {
    "read": SCH_READ,
    "library_resolution": LIBRARY - COMPONENT_PREFERENCES,
    "component_preferences": COMPONENT_PREFERENCES,
    "erc": frozenset({"run_erc"}),
    "static": frozenset({"run_schematic_static_checks", "check_footprint_pad_nets"}),
    "roundtrip": frozenset({"roundtrip_schematic", "generate_netlist"}),
    "semantic_presentation_coverage": frozenset({"validate_semantic_presentation_coverage"}),
    # Terminal publish and datasheet acquisition run as skill scripts outside the
    # MCP surface; they expand to nothing rather than being treated as unknown.
    "source_acquisition": frozenset(),
    "bundle_publish": frozenset(),
}

# Tools the schematic generation state machine governs.  A tool outside this set
# (a PCB tool, a core entry point) is never hidden by a phase, so an active
# schematic workflow does not blank out an unrelated area of the server.
PHASE_GOVERNED = (SCH_READ | LIBRARY | SCH_FIX | SCH_WRITE | SCH_PRESENTATION | SCH_EXPERIMENTAL
                  | SCH_VERIFY | SCH_WORKFLOW)

ALL_TOOLS = frozenset().union(*GROUPS.values())


class ProfileError(ValueError):
    """Raised for an unknown startup profile name."""


def normalize_profile(profile: str | None) -> str:
    """Resolve a profile name, accepting ``sch_review`` for ``sch-review``."""
    if profile is None:
        return DEFAULT_PROFILE
    candidate = profile.strip().lower().replace("_", "-")
    if candidate not in PROFILE_GROUPS:
        raise ProfileError(
            f"unknown profile {profile!r}; expected one of {', '.join(PROFILES)}"
        )
    return candidate


def configured_profile() -> str:
    """Return the profile requested through the environment."""
    return normalize_profile(os.environ.get(PROFILE_ENV_VAR) or None)


def profile_tools(profile: str) -> frozenset[str]:
    """Return every tool name a profile registers."""
    groups = PROFILE_GROUPS[normalize_profile(profile)]
    return frozenset().union(*(GROUPS[name] for name in groups))


def expand_capabilities(api_ids: Iterable[str]) -> frozenset[str]:
    """Expand published ``allowed_api_ids`` into concrete tool names."""
    names: set[str] = set()
    for api_id in api_ids:
        names.update(CAPABILITY_TOOLS.get(api_id, frozenset({api_id})))
    return frozenset(names)


def phase_tools(phase: str, allowed_api_ids: Iterable[str]) -> frozenset[str]:
    """Return the tools a phase exposes, including the always-visible core."""
    return CORE | expand_capabilities(allowed_api_ids)


def visible_tools(registered: Iterable[str], phase: str | None,
                  allowed_api_ids: Iterable[str] | None) -> frozenset[str]:
    """Intersect the registered profile with the active phase's grant.

    Only :data:`PHASE_GOVERNED` tools can be hidden by a phase; everything else
    the profile registered stays visible.  With no active workflow the profile
    alone decides.
    """
    registered = frozenset(registered)
    if phase is None or allowed_api_ids is None:
        return registered
    granted = phase_tools(phase, allowed_api_ids)
    return registered - (PHASE_GOVERNED - granted)


def unclassified(registered: Iterable[str]) -> frozenset[str]:
    """Return registered tools that no group claims."""
    return frozenset(registered) - ALL_TOOLS


def duplicated() -> dict[str, list[str]]:
    """Return tools claimed by more than one group."""
    owners: dict[str, list[str]] = {}
    for group, names in GROUPS.items():
        for name in names:
            owners.setdefault(name, []).append(group)
    return {name: sorted(groups) for name, groups in owners.items() if len(groups) > 1}


def describe(registered: Iterable[str], profile: str) -> dict[str, Any]:
    """Summarize the active toolset for ``server_info``."""
    registered = frozenset(registered)
    return {
        "profile": profile,
        "available_profiles": list(PROFILES),
        "registered_tool_count": len(registered),
        "group_tool_counts": {name: len(names & registered) for name, names in GROUPS.items()
                              if names & registered},
    }


# --- Server instructions ----------------------------------------------------
#
# Clients that defer tool schemas (Claude Code lists names only until a tool is
# loaded) search the surface by keyword, so the initialize-time instructions name
# the stems each area's tools share.  A family is listed only when the active
# profile registers at least one tool it matches.
SKILLS = ("sch-generation", "sch-review", "sch-semantic-analysis", "datasheets",
          "pcb-generation", "pcb-review", "pcb-order-jlcpcb")

TOOL_FAMILIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("schematic reads", ("read_schematic_*", "list_schematic_refs")),
    ("schematic verification", ("run_erc", "run_schematic_static_checks", "roundtrip_schematic")),
    ("symbols, footprints, part preferences",
     ("search_symbols", "search_footprints", "resolve_footprint*", "resolve_component_preferences")),
    ("schematic generation workflow",
     ("begin_schematic_generation_workflow", "get_generation_phase_contract")),
    ("PCB reads and diagnosis", ("read_pcb_*", "report_pcb_*", "evaluate_pcb_*", "explain_pcb_*")),
    ("PCB mutation (plan_pcb_* returns a plan_id; the apply takes only that)",
     ("plan_pcb_*", "route_pcb_workspace_*", "repair_pcb_workspace_*", "layout_pcb_workspace")),
    ("JLCPCB ordering", ("*_jlcpcb_*",)),
)


def server_instructions(profile: str) -> str:
    """Return the MCP ``instructions`` a client receives for one startup profile."""
    profile = normalize_profile(profile)
    tools = profile_tools(profile)
    lines = [
        f"kicad-auto: KiCad schematic and PCB automation. Startup profile {profile!r} "
        f"registers {len(tools)} tools; server_info reports the active toolset.",
        "Multi-step work (generate, review, place, route, order) follows a kicad-auto skill: "
        + ", ".join(SKILLS) + ". Load the skill before chaining tools.",
        "Tool names share these stems; search by them:",
    ]
    for label, patterns in TOOL_FAMILIES:
        present = [pattern for pattern in patterns
                   if any(fnmatchcase(name, pattern) for name in tools)]
        if present:
            lines.append(f"- {label}: " + ", ".join(present))
    lines.append(
        "A loaded tool definition already carries the complete input schema. Call "
        "get_tool_input_schema only for a tool the profile or the active workflow phase hides; "
        "a rejected call returns a recovery_action."
    )
    return "\n".join(lines) + "\n"
