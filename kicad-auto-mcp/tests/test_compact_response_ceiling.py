"""Exercise the default MCP response through the same projection a stdio client sees."""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from board_fixtures import blocked_escape_board, workspace_candidate
from test_pcb_placement_loop import SIGNAL_GROUP
from test_gap_a_fanout_zones import _j1
from test_pcb_stitching_vias import _gnd_pour_board
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.app.sch_workflow import record_failure
from generation_workflow_support import _typed_manifest
from response_ceiling_project import build_project, editing_schematics, phase_context
from test_jlcpcb_order_tools import _board as order_board, offline_vendor
from test_pcb_generation import semantic_handoff
from test_pcb_generation_extended import review_manifest
from test_pcb_fabrication_profile_tools import _files as fabrication_board, _profile as fabrication_profile
from test_sch_review_gate_override import _review as blocked_review
from kicad_auto_mcp.pcb.pcb_style import default_profile

from kicad_auto_mcp import server
from kicad_auto_mcp.core.hash_utils import file_sha256, sha256_hex
from kicad_auto_mcp.pcb import jlcpcb_vendor
from kicad_auto_mcp.pcb.jlcpcb_vendor import search_parts as search_cached_parts
from kicad_auto_mcp.pcb.project_init import initialize_project_git_repository
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.runtime.response_contracts import (
    COMPACT_RESPONSE_CEILING_BYTES, DISCOVERY_RESPONSE_CEILING_BYTES, DISCOVERY_TOOLS,
    compact_response_bytes,
)


UNSWEPT = {
    "calculate_jlcpcb_l1_differential_pair": "external network",
}

FOOTPRINT = "Resistor_SMD:R_0603_1608Metric"
SYMBOL = "Device:R"
PAIR = {"start_pad_id": "R1.1", "end_pad_id": "R2.1"}
REGION = [0, 0, 90, 30]
RULES = {"track_width_mm": 0.25, "clearance_mm": 0.2}
MOVE = [{"op": "move_footprint", "target": {"reference": "R1"},
         "arguments": {"position": [8, 9]}}]


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return build_project(tmp_path_factory.mktemp("response-ceiling"))


def cases():
    """Each row's arguments bind paths or prior wire responses at call time."""
    table = {}

    def add(name, base=None, *, refusal=None, **arguments):
        assert name not in table, name
        table[name] = ({**(base or {}), **arguments}, refusal)

    pcb = {"board_path": "$board"}
    ws = {"workspace_path": "$workspace"}
    sch = {"schematic_path": "$schematic"}
    proj = {"project_dir": "$project"}
    review = {"semantic_analysis_handoff_path": "$handoff", "sch_review_path": "$review"}
    entry = {"active_board_path": "$active", "workspace_root": "$runs"}
    add("server_info")
    add("apply_topology_preserving_local_routing_transaction", {
        "schematic_path": "$local_routing.schematic", "phase_token": "$local_routing.token"},
        expected_snapshot_ref="$routing_snapshot", block_ids=["block.local"])
    add("pcb_generation_capabilities")
    add("pcb_routing_style_registry")
    add("get_tool_input_schema", api_id="server_info")
    add("initialize_kicad_project", project_path="$new_project")
    add("initialize_project_git_repository", project_path="$project_file")
    add("export_project_sources", project_root="$project", dry_run=True)
    add("export_project_release", project_root="$project", target_repo="$release", dry_run=True)
    add("record_pcb_board_outline_intent", board_path="$active", mode="fixed", width_mm=90,
        height_mm=30, decided_by="user_specified")
    add("plan_pcb_update_from_schematic", sch, board_path="$active", **review)
    add("apply_pcb_update_from_schematic", plan_id="$plan_pcb_update_from_schematic.plan_id")
    add("create_pcb_generation_workspace_from_schematic_update", workspace_root="$runs",
        receipt_path="$apply_pcb_update_from_schematic.receipt.path", generation_id="native",
        semantic_analysis_handoff_path="$handoff")
    add("create_pcb_generation_workspace_from_manual_update", entry, **sch, **review, generation_id="manual")
    add("create_pcb_generation_workspace", entry, generation_id="board-only")
    add("create_pcb_workspace_from_board", board_path="$active", workspace_root="$runs", generation_id="stripped")
    add("create_pcb_generation_preboard_workspace", entry, **sch, semantic_analysis_handoff_path="$handoff",
        generation_id="preboard", require_confirmation_state=False)
    add("confirm_sch_review_gate_override", sch, sch_review_path="$blocked_review",
        expected_schematic_sha256="$sch_hash", expected_sch_review_sha256="$blocked_review_hash",
        reason="Use the reviewed fixture for placement experiments.")
    add("inspect_pcb_generation_workspace", ws)
    add("check_pcb_workspace", ws)
    add("resume_pcb_generation_workspace", ws)
    add("check_pcb_board_outline_intent", ws)
    add("read_pcb_generation_graph", pcb)
    add("read_pcb_design_rules", pcb)
    add("read_pcb_drc_report", pcb)
    add("read_pcb_generation_graph_slice", pcb, kinds=["footprints"], projection="placement_envelope_compact")
    add("read_pcb_region_slice", pcb, region_mm=REGION)
    add("resolve_pcb_pad_refs", pcb, refs=["R1.1", "R2.1"])
    add("check_pcb_target_pad_connectivity", pcb, **PAIR)
    add("explain_pcb_connection_spatial_context", pcb, **PAIR)
    add("explore_pcb_local_channels", pcb, **PAIR)
    add("explain_pcb_obstacle", pcb, object_id="R1.1")
    add("classify_pcb_nets", pcb)
    add("report_pcb_open_connections", pcb)
    add("report_pcb_congestion_region", pcb)
    add("adjudicate_pcb_connectivity", pcb)
    add("report_pcb_pad_bridge_groups", pcb)
    add("report_pcb_pad_connection_distances", pcb)
    add("evaluate_pcb_track_overlaps", pcb)
    add("evaluate_pcb_acid_angles", pcb)
    add("evaluate_pcb_differential_pairs", pcb)
    add("evaluate_pcb_route_quality", pcb)
    add("recommend_pcb_pilot_budget", pcb)
    add("analyze_pcb_postfill", board_path="$stitch_board")
    add("review_pcb_component_roles", pcb, component_roles_path="$roles")
    add("validate_pcb_placement", pcb, clearance_mm=0.25)
    add("confirm_pcb_pin_field_escape", pcb, reference="R1", reason="Both pads have an open side.")
    add("confirm_pcb_fine_via_use", pcb, refusal="invalid_request", reference="R1",
        reason="The user approved fine vias on R1.")
    add("preview_pcb_placement", pcb, operations=MOVE, clearance_mm=0.25)
    add("apply_pcb_placement_patch", ws, operations=MOVE, validate_placement_clearance_mm=0.25,
        dry_run=False)
    add("apply_pcb_workspace_patch", ws, operations=MOVE)
    add("list_pcb_generation_artifacts", ws)
    add("read_pcb_generation_artifact", ws, artifact_id="$apply_pcb_placement_patch.detail_artifact",
        json_pointer="/detail/placement_validation/gate")
    add("read_pcb_generation_artifact_slices", ws, artifact_id="$apply_pcb_placement_patch.detail_artifact",
        queries=[{"json_pointer": "/detail/placement_validation/gate"}])
    add("diff_pcb_boards", pcb, before_board_path="$active")
    add("export_pcb_fabrication_profile", pcb)
    add("migrate_pcb_to_default_four_layer", pcb)
    add("apply_pcb_fabrication_profile", {"board_path": "$fabrication_board"}, profile=fabrication_profile())
    add("plan_pcb_initial_layout", pcb, board_outline_source="existing_saved_edge_cuts", clearance_mm=0.25,
        search={"force_iterations": 0, "anneal_iterations": 0})
    add("get_pcb_generation_operation_status",
        operation_id="$plan_pcb_initial_layout.operation_id", **ws)
    add("cancel_pcb_generation_operation",
        operation_id="$plan_pcb_initial_layout.operation_id", **ws)
    add("layout_pcb_workspace", ws, plan_id="$plan_pcb_initial_layout.plan_id")
    add("plan_pcb_pad_distance_refinement", pcb, clearance_mm=0.25, footprint_ids=["R1"])
    add("refine_pcb_workspace_pad_distance", ws, plan_id="$plan_pcb_pad_distance_refinement.plan.plan_id")
    add("compile_pcb_style_profile", style_profile=default_profile())
    add("plan_pcb_global_routes", pcb, nets=["/A0"], allow_vias=False)
    add("plan_pcb_placement_repair_loop", {"board_path": "$escape_board"}, net_pad_groups=SIGNAL_GROUP,
        search={"trust_region_mm": 4, "max_candidates": 80, "max_rounds": 4},
        reroute={"allow_diagonal": False}, rules={**RULES, "clearance_mm": 0.35},
        allow_vias=False)
    add("repair_pcb_workspace_placement_loop", {"workspace_path": "$escape_workspace"}, plan_id="$plan_pcb_placement_repair_loop.plan.plan_id")
    add("plan_pcb_local_displacement", pcb, nets=["/A0", "/B0"], rules=RULES, footprint_ids=["$r1"],
        placement_constraints="$proximity", allow_vias=False, layout_feedback={
        "schema_version": "pcb_layout_feedback.v1", "required": False, "congested_regions": []})
    add("repair_pcb_workspace_local_displacement", ws, plan_id="$plan_pcb_local_displacement.plan.plan_id")
    add("plan_pcb_joint_displacement", pcb, footprint_ids=["$r1", "$r2"], placement_constraints="$proximity", nets=["/A0", "/B0"], allow_vias=False, rules=RULES)
    add("repair_pcb_workspace_joint_displacement", ws, plan_id="$plan_pcb_joint_displacement.plan.plan_id")
    add("plan_pcb_signal_route", pcb, **PAIR, rules=RULES, allow_vias=False)
    add("route_pcb_workspace_signal", ws, plan_id="$plan_pcb_signal_route.plan.plan_id")
    add("plan_pcb_multilayer_signal_route", pcb, **PAIR, selected_layers=["F.Cu", "B.Cu"], rules=RULES)
    add("route_pcb_workspace_multilayer_signal", ws, plan_id="$plan_pcb_multilayer_signal_route.plan.plan_id")
    add("plan_pcb_multi_pad_route", pcb, pad_ids=list(PAIR.values()), allow_vias=False, rules=RULES)
    add("route_pcb_workspace_net", ws, plan_id="$plan_pcb_multi_pad_route.plan.plan_id")
    add("plan_pcb_special_routes", pcb, profile={
        "schema_version": "special_routing_profile.v1", "profile_id": "fixture-rf", "kind": "rf", "maximum_length_mm": 100, "maximum_vias": 2,
        "evidence_refs": [{"source": "fixture"}]}, net_pad_groups=[list(PAIR.values())], allow_vias=False, **RULES)
    add("route_pcb_workspace_special", ws, plan_id="$plan_pcb_special_routes.plan.plan_id")
    add("plan_pcb_negotiated_routes", pcb, nets=["/A0"], allow_vias=False, rules=RULES)
    add("route_pcb_workspace_negotiated", ws, plan_id="$plan_pcb_negotiated_routes.plan.plan_id",
        dry_run=False)
    add("plan_pcb_length_tuning", pcb)
    add("tune_pcb_workspace_length", ws, plan_id="$plan_pcb_length_tuning.plan.plan_id")
    add("render_pcb_region", board_path="$escape_board", region_mm=[0, 0, 20, 10], output_dir="$renders", output_format="svg")
    add("record_pcb_manual_copper_justification", {"workspace_path": "$escape_workspace"},
        nets=["SIG"], region_mm=[0, 0, 20, 10], intent="other",
        evidence=[{"kind": "routing_plan", "plan_id": "$failed_route"}],
        geometry_facts=["Four NPTH holes surround the J1 pad."], render_path="$render_pcb_region.output.svg",
        reason="The pad exit is obstructed.", judgement="A local copper repair is required.")
    add("list_pcb_manual_copper", {"workspace_path": "$escape_workspace"},
        justification_id="$record_pcb_manual_copper_justification.justification_id")
    add("plan_pcb_power_distribution", pcb, rails=[{"net_name": "/A0", "continuous_current_a": 0.1,
        "worst_case_length_mm": 10, "max_voltage_drop_mv": 100, "current_basis": "user_confirmed",
        "evidence_refs": ["fixture load"]}])
    add("apply_pcb_power_distribution_rules", pcb, plan_id="$plan_pcb_power_distribution.plan.plan_id")
    add("plan_pcb_power_implementation", pcb, power_tree={"schema_version": "power_tree.v1",
        "ground_net": "/B0", "status": "confirmed", "forbidden_bridges": [], "rails": [{
            "net": "/A0", "rail_id": "load", "direction": "mixed",
            "source_pins": [{"reference": "R1", "pin": "1", "role": "power_out"}],
            "sink_pins": [{"reference": "R2", "pin": "1", "role": "power_in"}],
            "evidence_refs": [{"source": "schematic"}]}]})
    outline = [[1, 1], [89, 1], [89, 29], [1, 29]]
    add("draw_pcb_workspace_board_outline", ws, outline=[[0, 0], [90, 0], [90, 30], [0, 30]], replace_existing=True)
    add("add_pcb_workspace_board_outline_arc", ws, start=[3, 0], mid=[2, 0.25], end=[1, 2])
    add("create_pcb_workspace_zones", ws, zones=[{"net_name": "/B0", "layer": "B.Cu", "outline": outline}],
        fill=True, run_drc=False, dry_run=False)
    add("update_pcb_workspace_zone", ws, target={"object_id": "zone:/B0:B.Cu:1"},
        parameters={"clearance_mm": 0.3}, refill=False)
    add("create_pcb_workspace_gnd_zone", {"workspace_path": "$stitch_workspace"}, layer="F.Cu",
        outline=[[0, 0], [20, 0], [20, 10], [0, 10]], fill=False, run_drc=False)
    add("plan_pcb_plane_fanout", {"board_path": "$fanout_board"}, net_name="GND")
    add("plan_pcb_stitching_vias", {"board_path": "$stitch_board"}, net_name="GND", spacing_mm=4)
    add("stitch_pcb_workspace_vias", {"workspace_path": "$stitch_workspace"}, plan_id="$plan_pcb_stitching_vias.plan.plan_id")
    add("fanout_pcb_workspace_plane_vias", {"workspace_path": "$fanout_workspace"}, plan_id="$plan_pcb_plane_fanout.plan.plan_id")
    add("cleanup_pcb_workspace_track_overlaps", ws)
    add("checkpoint_pcb_generation_workspace", ws)
    add("plan_pcb_silkscreen_cleanup", pcb)
    add("plan_pcb_silkscreen_labels", pcb, texts=[{"text": "TASK-ID"}])
    add("publish_pcb_generation_bundle", ws, review_manifest_path="$pcb_review", dry_run=True)
    add("confirm_pcb_active_publication", ws, review_manifest_path="$pcb_review", reason="Fixture publication.")
    add("publish_pcb_candidate_to_active", ws, review_manifest_path="$pcb_review",
        confirmation_id="$confirm_pcb_active_publication.confirmation_id", dry_run=True)
    add("inspect_kicad_auto_records", project_root="$project")
    add("clean_kicad_auto_records", project_root="$project")
    add("reset_kicad_auto_history", project_root="$project")
    add("search_jlcpcb_parts", queries=["C7829"], offline=True)
    add("record_jlcpcb_order_decisions", project_dir="$order", decisions=[
        {"op": "set_order", "fields": {"pcb_quantity": 5, "assembly_quantity": 2}}])
    add("plan_jlcpcb_order", project_dir="$order", offline=True)
    add("fit_jlcpcb_placement", project_dir="$order", offline=True)
    add("build_jlcpcb_order_package", project_dir="$order", plan_id="$plan_jlcpcb_order.plan.plan_id")

    schematic_cases(add, sch, proj)
    return table


def schematic_cases(add, sch, proj):
    project = {"project_path": "$project_file"}
    ids = {"symbol_lib_id": SYMBOL, "footprint_lib_id": FOOTPRINT}
    intent = {"candidate_lib_ids": [FOOTPRINT]}
    add("inspect_schematic_editor_state", sch)
    add("read_schematic_summary", sch)
    add("read_schematic_graph", sch)
    add("list_schematic_refs", sch)
    add("read_schematic_components", sch)
    add("get_schematic_pin_locations", sch)
    add("collect_schematic_review_evidence", sch)
    add("run_schematic_static_checks", sch)
    add("run_schematic_presentation_lint", sch)
    add("check_footprint_pad_nets", sch)
    add("generate_netlist", sch)
    add("roundtrip_schematic", sch)
    add("run_erc", sch)
    add("read_schematic_slice", sch, scope={"kind": "reference", "value": "R1"})
    add("read_schematic_slices", sch, queries=[{"references": ["R1"]}])
    add("diff_schematic_files", sch, before_schematic_path="$schematic")
    add("resolve_effective_library_tables", project)
    add("refresh_symbol_index", project, lib_ids=[SYMBOL])
    add("refresh_footprint_index", project, lib_ids=[FOOTPRINT])
    add("search_symbols", project, query=SYMBOL)
    add("search_footprints", project, query=FOOTPRINT)
    add("get_symbol_info", project, lib_id=SYMBOL)
    add("get_footprint_info", project, lib_id=FOOTPRINT)
    add("validate_symbol_footprint_contract", **ids)
    add("resolve_footprint_candidates", project, symbol_lib_id=SYMBOL, intent=intent)
    add("resolve_footprints_batch", project, components=[{"symbol_lib_id": SYMBOL, "intent": intent}])
    add("resolve_component_preferences", proj, needs=[{"category": "resistor", "need_id": f"R{i}"}
                                                      for i in range(1, 17)])
    add("record_component_preferences", proj, scope="project", expected_snapshot_ref=None,
        operations=[{"op": "add", "entry": {"category": "resistor", "parts": [{"mpn": "RC0603"}],
                     "source": "user_request", "statement": "Use the fixture resistor."}}])
    add("create_project_symbol_from_pin_table", proj, library_nickname="Fixture", symbol_name="Load",
        pins=[{"number": str(i), "name": "~", "electrical_type": "passive"} for i in (1, 2)],
        footprint_lib_id=FOOTPRINT, vendor_source="$vendor_source", user_lock_id="lock.fixture",
        dry_run=False)
    add("derive_library_symbol", library_path="$symbol_library", base_symbol="Load", symbol_name="Load2")
    add("schematic_generation_preflight", project, **sch)
    add("create_schematic", schematic_path="$new_schematic")
    target = "$target"
    add("delete_schematic_symbol", sch, target=target)
    add("move_schematic_symbol", sch, target=target, position=[50.8, 50.8])
    add("rotate_schematic_symbol", {"schematic_path": "$free"}, target="$free_target", angle=90)
    add("set_schematic_symbol_attributes", sch, target=target, dnp=True)
    add("set_schematic_field_position", sch, target=target, field="Value", position=[50.8, 50.8])
    add("create_footprint_resolution_receipt", project, **ids, datasheet_evidence_hash="$sch_hash")
    add("assign_validated_footprint", sch, target=target,
        resolution_id="$create_footprint_resolution_receipt.receipt.resolution_id")
    text_op = [{"op": "add_text", "arguments": {"text": "Fixture", "position": [30.48, 30.48]}}]
    add("apply_schematic_patch", sch, operations=text_op)
    add("apply_atomic_schematic_patch", sch, operations=text_op, expected_snapshot_ref="$sch_hash",
        request_id="response-ceiling")
    add("annotate_schematic", sch)
    add("validate_schematic_milestone", sch, milestone="initial_topology")
    add("validate_connectivity_contract", sch, manifest=_typed_manifest())

    def phase(name):
        return {"schematic_path": f"${name}.schematic", "phase_token": f"${name}.token"}

    requirements = {"schematic_path": "$start.schematic"}
    add("begin_schematic_generation_workflow", requirements, generation_id="gen-ceiling",
        generation_staging="$start.staging")
    add("inspect_schematic_generation_workflow", requirements)
    add("inspect_and_classify_generation_state", requirements)
    add("get_generation_phase_contract", requirements)
    add("resume_generation_workflow", requirements)
    token = {"phase_token": "$resume_generation_workflow.phase_token"}
    add("record_schematic_generation_compile_failure", requirements, **token,
        failure_class="routing", input_digest="batch-a", diagnostics={"open": 2})
    add("resume_schematic_generation_after_batch_diagnosis", requirements, **token,
        failure_class="routing", changed_input_digest="batch-b", diagnostic_artifact="$diagnostic")
    add("build_requirements_receipt", requirements, **token)
    add("complete_schematic_generation_phase", requirements, **token,
        output_artifacts="$build_requirements_receipt.output_artifacts")
    add("validate_source_evidence_closure", sch, semantic_handoff_path="$handoff")
    rows = [{"reference": f"R{i}", **ids, "variant_status": "generic", "locked_exact_footprint": True}
            for i in range(1, 17)]
    add("build_footprint_assignment", phase("library_contract"), rows=rows)
    topo = phase("topology_write")
    symbol = {"lib_id": SYMBOL, "reference": "R17",
              "value": "10k", "footprint": FOOTPRINT, "locked_exact_footprint": True}
    add("add_schematic_symbol", topo, lib_id="power:PWR_FLAG",
        anchor={"kind": "pin", "locator": {"reference": "R1", "pin_number": "1"}},
        power_flag_intent={"rail": "A0", "source_kind": "external_supply", "reason": "Load input",
                           "source_objects": [{"reference": "R1", "pin": "1"}]})
    add("preflight_batch_symbol_layout", schematic_path="$topology_write.schematic", symbols=[{
        **symbol,
        "placement_intent": {"block_id": "load", "row": 0, "order": 0, "member_order": 0,
                             "flow": "left_to_right"}}])
    add("batch_add_schematic_symbols", topo, plan_id="$preflight_batch_symbol_layout.plan_id")
    add("apply_schematic_edit_transaction", {"schematic_path": "$free"}, base_snapshot="$free_hash",
        operations=[{"kind": "add_no_connect", "position": "$free_pin"}])
    add("batch_delete_schematic_symbols", topo, targets=["$topology_target"])
    add("delete_schematic_objects", topo, targets=["$topology_label"])
    add("edit_schematic_symbol_properties", topo, target="$topology_target", properties={"Value": "22k"})
    add("set_schematic_field_visibility", topo, target="$topology_target", field="Value", visible=True)
    add("add_schematic_wire", topo, start=[25.4, 101.6], end=[30.48, 101.6])
    pin = {"kind": "pin", "schematic_path": "$topology_write.schematic",
           "locator": {"reference": "R1", "pin_number": "1"}}
    label = {"text": "A0", "anchor": pin}
    add("resolve_net_label_anchors", schematic_path="$topology_write.schematic", labels=[label])
    free_label = {"text": "INPUT", "anchor": {**pin, "schematic_path": "$free"}}
    add("batch_add_schematic_net_labels", {"schematic_path": "$free"}, labels=[free_label])
    add("add_schematic_net_label", {"schematic_path": "$free"}, **free_label)
    power = {"rail": "GND", "position": [25.4, 101.6]}
    add("add_standard_power_symbol", topo, **power)
    add("batch_add_standard_power_symbols", topo, symbols=[power])
    add("add_no_connect", topo, position=[25.4, 101.6])
    add("add_no_connects_to_unused_pins", topo, references=["R1"])
    add("experimental_normalize_schematic_text_orientation", topo)
    add("experimental_deduplicate_schematic_net_labels", topo)
    add("experimental_chip_centric_logical_reflow", topo)
    add("experimental_reflow_owner_local_decoupling", {"schematic_path": "$cap"}, ownership=[{
        "reference": "C1", "owner": {"reference": "U1", "pin": "1"}, "rail": "VCC",
        "connection_mode": "direct_local"}])
    add("place_block_attached_parts", topo, requests=[
        {"part": "R2", "owner_pin": {"reference": "R1", "pin": "1"}, "role": "series"}])
    add("join_block_local_labels", topo, requests=[{"block_members": ["R1", "R2"], "net": "A0"}])
    add("build_topology_write_receipt", topo)
    add("validate_schematic_functional_block_connectivity", topo, block_id="block.load",
        manifest={**_typed_manifest(), "functional_blocks": [{"block_id": "block.load", "kind": "connector", "member_references": ["R1", "R2"],
        "assertions": [{"kind": "pin_set", "net": "A0", "exact_scoped": True,
                        "pins": [{"reference": ref, "pin": "1"} for ref in ("R1", "R2")]}]}]})
    connect = phase("connectivity_contract")
    add("refresh_library_contract_artifacts", connect, rows=rows, reason="Bind the placed resistor array.")
    add("prepare_connectivity_contract", schematic_path=connect["schematic_path"],
        contract_path="$contract", contract_sha256="$contract_hash")
    receipt = {"receipt_id": "$prepare_connectivity_contract.receipt_id"}
    add("commit_connectivity_gate", {"schematic_path": connect["schematic_path"],
        "phase_token": "$refresh_library_contract_artifacts.phase_token"}, **receipt)
    power_phase = {**connect, "phase_token": "$commit_connectivity_gate.phase_token"}
    add("precheck_power_flags", power_phase, **receipt)
    add("close_power_flags", power_phase, **receipt)
    add("apply_safe_erc_fix", sch, fix={"kind": "no_connects", "references": ["R1"]})
    add("validate_existing_semantic_handoff", sch, semantic_handoff_path="$handoff")
    add("rebind_semantic_handoff", previous_handoff="$previous_handoff", current_schematic="$reformatted_schematic")
    add("validate_and_publish_semantic_handoff", phase("semantic_analysis"), semantic_handoff_path="$handoff")
    present = phase("presentation")
    group = {"block_id": "block.usb", "title": "Load array", "members": ["R1", "R2"]}
    add("resolve_schematic_block_scope", sch, block_id="block.usb", members=group["members"])
    add("preflight_presentation", present, **group)
    add("validate_schematic_block_layout", present, blocks=[group])
    frame = {**group, "anchor_reference": "R1", "anchor_kind": "user_confirmed", "style": "group_only",
             "layout_receipt": "$validate_schematic_block_layout.layout_receipt"}
    add("create_schematic_block", present, **frame)
    add("create_schematic_block_from_scope", present, **frame)
    add("fit_block_frame", present, **frame)
    add("compile_semantic_presentation_transaction", present)
    add("apply_presentation_transaction", present, plan_id="$compile_semantic_presentation_transaction.plan_id")
    add("validate_semantic_presentation_coverage", present)
    add("autoplace_schematic_fields", present, references=["R1"])
    add("move_schematic_block", present, block_id=group["block_id"], members=group["members"], delta=[2.54, 0])
    add("reflow_schematic_blocks", present, blocks=[group])
    add("route_block_internal_nets", present, wires=[{"start": [25.4, 101.6], "end": [30.48, 101.6]}],
        refusal="tool_not_allowed_in_phase")
    add("layout_and_route_semantic_blocks", present, refusal="tool_not_allowed_in_phase")
    add("layout_and_route_functional_block", present, anchor={"reference": "R1"}, placement_intents=[], local_nets=[],
        refusal="tool_not_allowed_in_phase")
    add("layout_schematic_block", {"schematic_path": "$free"}, members=group["members"])
    add("align_schematic_items", {"schematic_path": "$free"}, members=["R1", "R2", "R3"], axis="x")
    add("distribute_schematic_items", {"schematic_path": "$free"}, members=["R1", "R2", "R3"], axis="x")
    add("reroute_schematic_net", present, net="A0", scope={"wires": ["$wire"]}, refusal="tool_not_allowed_in_phase")
    final = phase("erc_static_roundtrip")
    add("audit_generation_evidence_closure", final, semantic_handoff_path="$handoff")
    add("finalize_schematic_verification", final, contract_receipt_id="$final_receipt",
        semantic_handoff_path="$handoff")
    add("reopen_generation_phase", present, phase="topology_write", reason="Review the load topology.")


def bind(value, context):
    if isinstance(value, dict):
        return {key: bind(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [bind(item, context) for item in value]
    if isinstance(value, str) and value.startswith("$"):
        result = context
        for part in value[1:].split("."):
            result = result[part]
        return result
    return value


def largest_fields(document):
    sizes = {}
    for key, value in document.items():
        sizes[key] = compact_response_bytes(value)
        if isinstance(value, dict):
            sizes.update({f"{key}.{field}": compact_response_bytes(item) for field, item in value.items()})
    return sorted(sizes.items(), key=lambda item: -item[1])[:5]


@pytest.mark.kicad
def test_default_response_ceiling(project, monkeypatch, offline_vendor):
    table = cases()
    assert set(table).isdisjoint(UNSWEPT)
    assert set(table) | set(UNSWEPT) == set(server.mcp.tools)
    assert set(UNSWEPT.values()) <= {"external network", "running KiCad GUI/IPC", "unredirectable global state"}
    root = Path(project["project"])
    # Keep plan locators local without changing Git or KiCad's installation discovery.
    home = root / "home"
    home.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Fixture")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Fixture")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "fixture@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "fixture@example.invalid")
    # The parity seed already matches the netlist. Only KiCad's interactive import is
    # substituted. Native resave, correspondence, DRC, plan and receipt binding stay live.
    monkeypatch.setattr("kicad_auto_mcp.app.pcb_schematic_update.import_netlist",
                        lambda *a, **kw: {"error_count": 0, "warning_count": 0,
                                          "report": "Matched component and pads.\n" * 1024})
    monkeypatch.setattr(jlcpcb_vendor, "search_parts", search_cached_parts)
    search_cache = jlcpcb_vendor.cache_root() / "jlcpcb/search"
    search_cache.mkdir(parents=True)
    part = jlcpcb_vendor.lookup_part("C7829", offline=True)
    (search_cache / f"{sha256_hex('C7829|8')}.json").write_text(json.dumps({
        "keyword": "C7829", "total": 1, "fetched_at": part["fetched_at"], "parts": [part]}))
    order = root / "order"
    order.mkdir()
    order_board(order)
    blocked = root / "blocked-review"
    blocked.mkdir()
    blocked_path, blocked_doc = blocked_review(blocked, Path(project["schematic"]), "declined")
    blocked_path.write_text(json.dumps(blocked_doc))
    contract = root / "connectivity_contract.json"
    contract.write_text(json.dumps(_typed_manifest()))
    vendor = root / "pin-table.txt"
    vendor.write_text("1 passive\n2 passive\n")
    empty = root / "empty"
    empty.mkdir()
    release = root.parent / "release-target"
    release.mkdir()
    (release / "README.md").write_text("Fixture release target.\n")
    initialize_project_git_repository(release)
    context = {**project, **editing_schematics(root), "new_project": str(empty / "load.kicad_pro"),
               "project_file": str(Path(project["schematic"]).with_suffix(".kicad_pro")), "release": str(release),
               "new_schematic": str(empty / "second.kicad_sch"), "order": str(order),
               "blocked_review": str(blocked_path), "blocked_review_hash": file_sha256(blocked_path),
               "contract": str(contract), "contract_hash": file_sha256(contract),
               "sch_hash": file_sha256(Path(project["schematic"])),
               "roles": str(Path(project["handoff"]).with_name("component_roles.json")),
               "renders": str(root / "renders"), "symbol_library": str(root / "libraries/Fixture.kicad_sym"),
               "vendor_source": {"source_id": "source.fixture", "sha256": file_sha256(vendor),
                                 "local_path": vendor.name}}
    for phase in ("start", "library_contract", "topology_write", "connectivity_contract",
                  "semantic_analysis", "presentation", "erc_static_roundtrip"):
        context[phase] = phase_context(project, phase)
    context["local_routing"] = phase_context(project, "presentation", local_routing=True)
    context["routing_snapshot"] = file_sha256(Path(context["local_routing"]["schematic"]))
    for key, schematic in (("free_target", context["free"]), ("target", project["schematic"]),
                           ("topology_target", context["topology_write"]["schematic"])):
        graph = read_graph(Path(schematic))
        context[key] = next(row["mcp_ref"] for row in graph["symbols"] if row["reference"] == "R1")
        if key == "topology_target":
            context["wire"] = {key: graph["wires"][0][key] for key in ("start", "end")}
            context["topology_label"] = graph["labels"][0]["mcp_ref"]
    diagnostic = Path(context["start"]["staging"]) / "diagnosis.json"
    diagnostic.write_text(json.dumps({"endpoint_collisions": [], "provider_errors": []}))
    context["diagnostic"] = {"kind": "batch_diagnostic", "path": str(diagnostic), "sha256": file_sha256(diagnostic)}
    scenarios = root / "boards"
    scenarios.mkdir()
    context["fabrication_board"] = str(fabrication_board(scenarios)[0])
    escape = scenarios / "escape.kicad_pcb"
    escape.write_text(blocked_escape_board())
    escape.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {
        "rules": {"min_hole_clearance": 0.25}}}}))
    stitch = scenarios / "stitch.kicad_pcb"
    stitch.write_text(_gnd_pour_board())
    for key, active in (("escape", escape), ("stitch", stitch), ("fanout", _j1(scenarios))):
        workspace = Path(create_workspace(active, scenarios / "runs", key)["workspace"])
        context[f"{key}_workspace"] = str(workspace)
        context[f"{key}_board"] = str(workspace_candidate(workspace))
    bound_contract = Path(context["connectivity_contract"]["schematic"]).with_name(contract.name)
    bound_contract.write_bytes(contract.read_bytes())
    context["contract"] = str(bound_contract)
    reformatted = root / "reformatted" / "parity.kicad_sch"
    reformatted.parent.mkdir()
    reformatted.write_bytes(Path(project["schematic"]).read_bytes())
    reformatted.with_suffix(".kicad_pro").write_bytes(Path(context["project_file"]).read_bytes())
    context["previous_handoff"] = str(semantic_handoff(reformatted.parent, reformatted))
    with reformatted.open("ab") as stream:
        stream.write(b"\n")
    context["reformatted_schematic"] = str(reformatted)
    final_sch = Path(context["erc_static_roundtrip"]["schematic"])
    final_contract = final_sch.with_name(contract.name)
    final_contract.write_bytes(contract.read_bytes())
    prepared = asyncio.run(server.mcp.call_tool_as_client("prepare_connectivity_contract", {
        "schematic_path": str(final_sch), "contract_path": str(final_contract),
        "contract_sha256": file_sha256(final_contract)}))
    if prepared.structuredContent:
        context["final_receipt"] = prepared.structuredContent.get("receipt_id")
    failures = []
    for name, (template, refusal) in table.items():
        try:
            arguments = bind(template, context)
        except KeyError as exc:
            failures.append(f"{name}: missing scenario binding {exc} in {template}")
            continue
        assert "response_profile" not in arguments
        response = asyncio.run(server.mcp.call_tool_as_client(name, arguments))
        # Protocol errors carry the projected error envelope in text rather than structuredContent.
        try:
            doc = response.structuredContent or json.loads(response.content[0].text)
        except (IndexError, json.JSONDecodeError):
            failures.append(f"{name}: invalid client response {response.content}")
            continue
        context[name] = doc
        size = compact_response_bytes(doc)
        ceiling = DISCOVERY_RESPONSE_CEILING_BYTES if name in DISCOVERY_TOOLS else COMPACT_RESPONSE_CEILING_BYTES
        failed = response.isError or doc.get("success") is False
        expected = (failed and doc.get("error_code") == refusal) if refusal else not failed
        if name == "finalize_schematic_verification":
            expected = expected and doc.get("validation", {}).get("verdict") == "verified"
        if size > ceiling or not expected:
            failures.append(f"{name}: {size}/{ceiling} bytes, largest={largest_fields(doc)}, "
                            f"error={doc.get('error_code')}, message={doc.get('message')}, "
                            f"details={str({key: val for key, val in doc.items() if key in ('status','reason','blockers','blocking_reasons','failure_reasons','details','findings','validation')})[:1200]}")
        if name == "create_pcb_generation_workspace_from_schematic_update" and not failed:
            workspace = Path(doc["workspace"])
            candidate = workspace_candidate(workspace)
            context.update(workspace=str(workspace), board=str(candidate))
            ids = {fp["reference"]: fp["object_id"] for fp in read_pcb_graph(candidate)["objects"]["footprints"]}
            context.update(r1=ids["R1"], r2=ids["R2"], proximity=[{
                "kind": "proximity", "constraint_id": "close-load", "source_object_id": ids["R1"],
                "target_object_id": ids["R3"], "target_distance_mm": 2, "weight": 1}])
        if name == "render_pcb_region" and not failed:
            blocked_route = asyncio.run(server.mcp.call_tool_as_client("plan_pcb_negotiated_routes", {
                "board_path": context["escape_board"], "nets": ["SIG"], "allow_vias": False,
                "rules": RULES}))
            context["failed_route"] = blocked_route.structuredContent["plan"]["plan_id"]
        if name == "resume_generation_workflow" and not failed:
            record_failure(Path(context["start"]["schematic"]), doc["phase_token"], "routing",
                           "first-attempt", {"open": 2})
        if name == "checkpoint_pcb_generation_workspace" and "board" in context:
            candidate = Path(context["board"])
            review = root / "pcb_review.json"
            review.write_text(json.dumps(review_manifest(file_sha256(candidate), candidate)))
            context["pcb_review"] = str(review)
    assert not failures, "\n" + "\n".join(failures)
