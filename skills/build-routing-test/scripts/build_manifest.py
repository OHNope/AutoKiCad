#!/usr/bin/env python3
"""Build template-manifest.json for a routing-test template.

Usage: build_manifest.py <template_dir> <facts.json>

Computes every file/input hash, reads the derived inputs (net-inventory, pad-distance report,
placement-gate, entry DRC) and the .kicad_pro netclasses to fill entry_state and design_rules.
The semantic handoff and routing-test semantic closure are produced by build_semantic.py from a
published sch-semantic-analysis handoff; facts.json carries only board-specific routing prose +
scope + invariants (see references/semantic-facts.md).
"""
import json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    file_sha256 as sha, _board_design_rules, _default_netclass, _netclasses,
)

DST = sys.argv[1]
FACTS_PATH = sys.argv[2] if len(sys.argv) > 2 else f"{DST}/facts.json"
facts = json.load(open(FACTS_PATH))
AID = facts["analysis_id"]
BASE = facts["board_basename"]


def fsha(name):
    return sha(f"{DST}/{name}")

def input_sha(name):
    return sha(f"{DST}/inputs/{name}")

def sem_sha(name):
    return sha(f"{DST}/.kicad-auto/design-data/semantics/{AID}/{name}")

semantic_handoff = json.load(open(f"{DST}/.kicad-auto/design-data/semantics/{AID}/handoff.json"))
semantic_closure = json.load(open(f"{DST}/inputs/semantic-handoff-closure.json"))

def special_inputs():
    paths = ["special-routing-plan.json", "special-routing-planner-results.json"]
    paths.extend(os.path.basename(dp["profile_path"])
                 for dp in facts.get("diff_pairs", []) if dp.get("profile_path"))
    result = []
    for name in paths:
        path = f"{DST}/inputs/{name}"
        if os.path.exists(path):
            result.append({
                "path": f"inputs/{name}",
                "role": "special_route_pad_groups" if name == "special-routing-plan.json"
                        else "persisted_special_route_planner_results" if name == "special-routing-planner-results.json"
                        else "evidence_bound_special_routing_profile",
                "schema_version": "routing_template_special_routes.v1" if name == "special-routing-plan.json"
                                  else "routing_template_special_route_planner_results.v1" if name == "special-routing-planner-results.json"
                                  else "special_routing_profile.v1",
                "sha256": input_sha(name),
            })
    manual_reference = f"{DST}/inputs/manual-reference.kicad_pcb"
    if os.path.exists(manual_reference):
        result.append({
            "path": "inputs/manual-reference.kicad_pcb",
            "role": "hash_bound_manual_reference_for_special_route_feasibility_floor",
            "sha256": sha(manual_reference),
        })
    return result

# ---- entry_state from derived inputs ----
ni = json.load(open(f"{DST}/inputs/net-inventory.json"))
pdr = json.load(open(f"{DST}/inputs/pad-distance-report.json"))
gate = json.load(open(f"{DST}/inputs/placement-gate.json"))
try:
    drc = json.load(open(f"{DST}/inputs/entry-drc-report.json"))
    drc_violations = drc.get("violation_count", 0)
    drc_by_type = drc.get("by_type", {})
    drc_unconnected = drc.get("unconnected_count", 0)
    drc_note = drc.get("note", "")
except Exception:
    drc_violations, drc_by_type, drc_unconnected, drc_note = 0, {}, 0, ""

project_file = Path(f"{DST}/{BASE}.kicad_pro")
default_nc = _default_netclass(_netclasses(project_file)) or {}
board_rules = _board_design_rules(project_file)

gate_block = {
    "tool": "validate_pcb_placement",
    "scope": gate.get("scope", {}).get("requested", "board"),
    "clearance_mm": gate.get("scope", {}).get("clearance_mm", 0.2),
    "passed": gate["gate"]["passed"],
    "blocking_finding_count": gate["gate"]["blocking_finding_count"],
    "envelope_collision_count": gate["gate"]["envelope_collision_count"],
    "keepout_collision_count": gate["gate"]["keepout_collision_count"],
    "containment_failure_count": gate["gate"]["containment_failure_count"],
    "hard_constraint_violation_count": gate["gate"]["hard_constraint_violation_count"],
    "fanout_sealed_count": gate["gate"]["fanout_sealed_count"],
    "note": facts.get("placement_gate_note", ""),
    "board_sha256": fsha(f"{BASE}.kicad_pcb"),
    "artifact": "inputs/placement-gate.json"
}

manifest = {
  "schema_version": "pcb_routing_template.v1",
  "template_id": facts["template_id"],
  "state": "immutable_source_template",
  "created_at": facts.get("created_at", "YYYY-MM-DD"),
  "purpose": facts["purpose"],
  "provenance": facts.get("provenance", {}),
  "files": [
    {"path": f"{BASE}.kicad_pcb", "role": "immutable_placed_unrouted_pcb_snapshot", "sha256": fsha(f"{BASE}.kicad_pcb"), "mutation_policy": "read_only"},
    {"path": f"{BASE}.kicad_pro", "role": "project_rules_snapshot", "sha256": fsha(f"{BASE}.kicad_pro"), "mutation_policy": "read_only"},
    {"path": f"{BASE}.kicad_prl", "role": "project_local_settings_snapshot", "sha256": fsha(f"{BASE}.kicad_prl"), "mutation_policy": "read_only"},
    {"path": f"{BASE}.kicad_sch", "role": "immutable_schematic_snapshot", "sha256": fsha(f"{BASE}.kicad_sch"), "mutation_policy": "read_only"}
  ],
  "inputs": [
    {"path": "inputs/placed-pcb-graph.json", "role": "pcb_graph_of_placed_board", "schema_version": "pcb_graph.v1", "sha256": input_sha("placed-pcb-graph.json")},
    {"path": "inputs/pad-distance-report.json", "role": "pad_to_pad_connection_and_owed_bridge_report", "schema_version": "pcb_pad_distance_report.v1", "sha256": input_sha("pad-distance-report.json")},
    {"path": "inputs/placement-gate.json", "role": "placement_gate_result_for_this_board", "schema_version": "pcb_placement_validation.v1", "sha256": input_sha("placement-gate.json")},
    {"path": "inputs/placement-summary.json", "role": "derived_footprint_pose_and_bbox_summary", "schema_version": "routing_template_placement_summary.v1", "sha256": input_sha("placement-summary.json")},
    {"path": "inputs/net-inventory.json", "role": "derived_net_and_pad_inventory_for_routing", "schema_version": "routing_template_net_inventory.v1", "sha256": input_sha("net-inventory.json")},
    {"path": "inputs/placement-constraints.json", "role": "design_intent_constraints", "schema_version": "placement_constraints.v1", "sha256": input_sha("placement-constraints.json")},
    {"path": "inputs/routing-entry-input-closure.json", "role": "generation_workspace_input_closure", "schema_version": "pcb_generation_input.v2", "sha256": input_sha("routing-entry-input-closure.json")},
    {"path": "inputs/entry-workspace.json", "role": "entry_workspace_validation_receipt", "schema_version": "pcb_generation_workspace.v2", "sha256": input_sha("entry-workspace.json")},
    {"path": "inputs/schematic-review-evidence.v1.json", "role": "one_shot_schematic_review_evidence", "schema_version": "schematic_review_evidence.v1", "sha256": input_sha("schematic-review-evidence.v1.json")},
    {"path": "inputs/semantic-handoff-closure.json", "role": "sch_semantic_analysis_closure_for_routing_test", "schema_version": "routing_test_semantic_closure.v1", "sha256": input_sha("semantic-handoff-closure.json")},
    {"path": "inputs/entry-drc-report.json", "role": "entry_board_drc_baseline", "schema_version": "pcb_drc_report.v1", "sha256": input_sha("entry-drc-report.json")}
  ] + special_inputs(),
  "semantic": {
    "analysis_id": AID,
    "handoff_path": f".kicad-auto/design-data/semantics/{AID}/handoff.json",
    "handoff_sha256": sem_sha("handoff.json"),
    "closure_path": "inputs/semantic-handoff-closure.json",
    "closure_sha256": input_sha("semantic-handoff-closure.json"),
    "state": semantic_handoff.get("state", "partial"),
    "freshness_basis": "semantic_core_snapshot",
    "schematic_sha256": facts["schematic_sha256"],
    "schematic_projection_sha256": semantic_closure["schematic_projection_sha256"],
    "reuse_rule": "The handoff is authored and published by sch-semantic-analysis, then consumed by this fixed routing template. It is bound to the schematic hash and its schematic projection; rerun schematic analysis when the circuit changes.",
    "special_net_classification": facts.get("diff_pairs", []),
    "plane_candidates": facts.get("plane_nets", []),
    "decoupling_service": semantic_closure.get("decoupling_service", {}),
    "power_tree": semantic_closure.get("power_tree", {})
  },
  "design_rules": {
    "source": f"{BASE}.kicad_pro",
    "netclass_count": len(_netclasses(project_file)["classes"]),
    "default_netclass": {
      "name": default_nc["name"],
      "clearance_mm": default_nc["clearance"],
      "track_width_mm": default_nc["track_width"],
      "via_diameter_mm": default_nc["via_diameter"],
      "via_drill_mm": default_nc["via_drill"],
      "diff_pair_width_mm": default_nc["diff_pair_width"],
      "diff_pair_gap_mm": default_nc["diff_pair_gap"],
      "microvia_diameter_mm": default_nc["microvia_diameter"],
      "microvia_drill_mm": default_nc["microvia_drill"]
    },
    "board_rules": {
      "min_track_width_mm": board_rules.get("min_track_width", 0),
      "min_via_diameter_mm": board_rules.get("min_via_diameter", 0.5),
      "min_through_hole_diameter_mm": board_rules.get("min_through_hole_diameter", 0.3),
      "min_hole_clearance_mm": board_rules.get("min_hole_clearance", 0.25),
      "min_hole_to_hole_mm": board_rules.get("min_hole_to_hole", 0.25),
      "min_copper_edge_clearance_mm": board_rules.get("min_copper_edge_clearance", 0.5),
      "min_via_annular_width_mm": board_rules.get("min_via_annular_width", 0.1)
    },
    "pair_clearance_mm": default_nc["diff_pair_gap"],
    "diff_pair_edge_gap_mm": default_nc["diff_pair_gap"],
    "diff_pair_center_spacing_mm": round(default_nc["diff_pair_width"] + default_nc["diff_pair_gap"], 4),
    "note": facts.get("design_rules_note", "")
  },
  "entry_state": {
    "copper_layers": ["F.Cu", "B.Cu"],
    "footprints": None,  # filled from placed-pcb-graph below
    "pad_distance_summary": pdr["summary"],
    "placement_gate": gate_block,
    "drc_baseline": {
      "tool": "kicad-cli pcb drc",
      "shorting_items": drc_by_type.get("shorting_items", 0),
      "violations_total": drc_violations,
      "unconnected": drc_unconnected,
      "by_type": drc_by_type,
      "note": drc_note or facts.get("drc_baseline_note", "")
    }
  },
  "scope": facts.get("scope", {}),
  "invariants": facts.get("invariants", []),
  "revisions": facts.get("revisions", []),
  "future_work": facts.get("future_work", [])
}

# fill the counts that live in net-inventory (keep this block out of the placeholder above)
manifest["entry_state"]["footprints"] = None
try:
    g = json.load(open(f"{DST}/inputs/placed-pcb-graph.json"))
    c = g["board"]["counts"]
    manifest["entry_state"]["footprints"] = c.get("footprints")
    manifest["entry_state"]["pads"] = c.get("pads")
    manifest["entry_state"]["nets"] = c.get("nets")
    manifest["entry_state"]["tracks"] = c.get("tracks", 0)
    manifest["entry_state"]["vias"] = c.get("vias", 0)
    manifest["entry_state"]["zones"] = c.get("zones", 0)
    manifest["entry_state"]["board_edges"] = c.get("board_edges", 0)
    manifest["entry_state"]["outline_bbox"] = g["board"].get("outline_bbox")
    manifest["entry_state"]["outline_geometry"] = g["board"].get("outline_geometry")
except Exception:
    pass
manifest["entry_state"]["routable_nets"] = ni["counts"]["routable_nets"]
manifest["entry_state"]["unconnected_single_pad_nets"] = ni["counts"]["unconnected_single_pad_nets"]
manifest["entry_state"]["owed_on_footprint_bridge_groups"] = ni["counts"]["owed_bridge_groups"]
manifest["entry_state"]["collapsed_pads"] = ni["counts"]["collapsed_pads"]

out = f"{DST}/template-manifest.json"
with open(out, "w") as f:
    json.dump(manifest, f, ensure_ascii=False, indent=2)
print("wrote", out)
print("entry board sha:", fsha(f"{BASE}.kicad_pcb"))
print("handoff sha:", sem_sha("handoff.json"))
