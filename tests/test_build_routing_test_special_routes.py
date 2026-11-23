import importlib.util
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import jsonschema
from kicad_auto_mcp.api import kicad_available


SCRIPT = Path(__file__).parents[1] / "skills/build-routing-test/scripts/build_special_routes.py"
NATIVE_SCHEMATIC = Path(__file__).parents[1] / "kicad-auto-mcp/tests/fixtures/native_kicad10.kicad_sch"
SPEC = importlib.util.spec_from_file_location("build_special_routes", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _fixture(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir(parents=True)
    pads = []
    for net, prefix, y in (("P", "p", 0.0), ("N", "n", 0.45)):
        for index in (1, 2):
            pads.append({"object_id": f"pad:{prefix}{index}", "net_name": net,
                         "position": {"x_mm": float(index), "y_mm": y}})
    (inputs / "placed-pcb-graph.json").write_text(json.dumps({"objects": {"pads": pads}}))
    profile = {
        "schema_version": "special_routing_profile.v1",
        "profile_id": "dp",
        "kind": "differential_pair",
        "evidence_refs": [{"source": "project", "ref": "sha256:abc"}],
        "skew": {"timing": {"basis": "bit_rate", "bit_rate_mbps": 1.0,
                            "internal_skew": {"ps": 0, "note": "fixture"}}},
        "target_spacing_mm": 0.45,
        "spacing_tolerance_mm": 0.05,
        "trace_width_mm": 0.2,
        "coupling": "continuous",
    }
    facts = {
        "entry_board_sha256": "sha256:" + "0" * 64,
        "diff_pairs": [{
            "pair_id": "pair",
            "positive_net": "P",
            "negative_net": "N",
            "profile_path": "inputs/special-routing-profile-pair.json",
            "routing_profile": profile,
            "route_groups": [{
                "group_id": "main",
                "net_pad_groups": [["pad:p1", "pad:p2"], ["pad:n1", "pad:n2"]],
            }],
        }],
    }
    return facts


def test_build_special_routes_emits_profile_and_pad_bound_plan(tmp_path):
    facts = _fixture(tmp_path)
    generated = MODULE.build_special_routes(tmp_path, facts)

    assert generated == [
        "inputs/special-routing-profile-pair.json",
        "inputs/special-routing-plan.json",
    ]
    plan = json.loads((tmp_path / "inputs/special-routing-plan.json").read_text())
    assert plan["ready_pairs"][0]["route_groups"][0]["net_pad_groups"][0] == [
        "pad:p1", "pad:p2"
    ]


def test_build_special_routes_fails_closed_on_missing_profile(tmp_path):
    facts = _fixture(tmp_path)
    facts["diff_pairs"][0].pop("routing_profile")

    with pytest.raises(ValueError, match="information is incomplete"):
        MODULE.build_special_routes(tmp_path, facts)


def test_build_special_routes_rejects_pad_on_wrong_polarity(tmp_path):
    facts = _fixture(tmp_path)
    facts["diff_pairs"][0]["route_groups"][0]["net_pad_groups"][0][0] = "pad:n1"

    with pytest.raises(ValueError, match="expected 'P'"):
        MODULE.build_special_routes(tmp_path, facts)


def test_build_special_routes_requires_escape_for_out_of_band_pad_pitch(tmp_path):
    facts = _fixture(tmp_path)
    graph_path = tmp_path / "inputs/placed-pcb-graph.json"
    graph = json.loads(graph_path.read_text())
    next(pad for pad in graph["objects"]["pads"] if pad["object_id"] == "pad:n2")["position"]["y_mm"] = 1.27
    graph_path.write_text(json.dumps(graph))

    with pytest.raises(ValueError, match="endpoint pad pitch leaves the coupled spacing band"):
        MODULE.build_special_routes(tmp_path, facts)

    profile = facts["diff_pairs"][0]["routing_profile"]
    profile["escape_radius_mm"] = 1.5
    profile["minimum_track_width_mm"] = profile["trace_width_mm"]
    MODULE.build_special_routes(tmp_path, facts)


def test_build_semantic_requires_sch_semantic_handoff(tmp_path):
    facts_path = tmp_path / "facts.json"
    facts_path.write_text(json.dumps({"analysis_id": "sem-missing"}))
    result = subprocess.run([
        sys.executable, str(SCRIPT.parent / "build_semantic.py"),
        str(tmp_path), str(facts_path),
    ], check=False, capture_output=True, text=True)

    assert result.returncode != 0
    assert "fresh sch-semantic-analysis handoff is required" in result.stderr


def test_build_inventory_requires_hash_bound_semantic_closure(tmp_path):
    (tmp_path / "board.kicad_pcb").write_text("(kicad_pcb)")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "placed-pcb-graph.json").write_text(json.dumps({
        "source": {"sha256": "sha256:" + "1" * 64},
        "objects": {"footprints": [], "pads": [], "nets": []},
    }))
    (inputs / "pad-distance-report.json").write_text(json.dumps({}))
    result = subprocess.run([
        sys.executable, str(SCRIPT.parent / "build_inventory.py"), str(tmp_path),
    ], check=False, capture_output=True, text=True)

    assert result.returncode != 0
    assert "semantic-handoff-closure.json" in result.stderr


@pytest.mark.skipif(not kicad_available(),
                    reason="semantic publication projects the schematic through kicad-cli")
def test_semantic_and_manifest_include_special_route_closure(tmp_path):
    base = "board"
    analysis_id = "sem-board"
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    pair_facts = _fixture(tmp_path.parent / "pair-fixture")["diff_pairs"]
    # Move the graph created by _fixture into this integration template.
    pair_graph = tmp_path.parent / "pair-fixture/inputs/placed-pcb-graph.json"
    (inputs / "placed-pcb-graph.json").write_text(pair_graph.read_text())
    facts = {
        "template_id": "routing-test-board",
        "board_basename": base,
        "analysis_id": analysis_id,
        "schematic_sha256": "",
        "entry_board_sha256": "sha256:" + "3" * 64,
        "purpose": "test",
        "diff_pairs": pair_facts,
    }
    facts_path = tmp_path / "facts.json"
    facts_path.write_text(json.dumps(facts))
    for suffix in ("kicad_pcb", "kicad_prl"):
        (tmp_path / f"{base}.{suffix}").write_text(suffix)
    shutil.copyfile(NATIVE_SCHEMATIC, tmp_path / f"{base}.kicad_sch")
    datasheet = tmp_path / "datasheets/U1.pdf"
    datasheet.parent.mkdir()
    datasheet.write_bytes(b"%PDF-1.4 U1")
    facts["schematic_sha256"] = "sha256:" + hashlib.sha256(
        (tmp_path / f"{base}.kicad_sch").read_bytes()
    ).hexdigest()
    project = {
        "net_settings": {"classes": [{
            "name": "Default", "clearance": 0.2, "track_width": 0.2,
            "via_diameter": 0.6, "via_drill": 0.3, "diff_pair_width": 0.2,
            "diff_pair_gap": 0.25, "microvia_diameter": 0.3, "microvia_drill": 0.1,
        }]},
        "board": {"design_settings": {"rules": {}}},
    }
    (tmp_path / f"{base}.kicad_pro").write_text(json.dumps(project))
    for name in (
        "pad-distance-report.json", "placement-gate.json", "placement-summary.json",
        "net-inventory.json", "placement-constraints.json", "routing-entry-input-closure.json",
        "schematic-review-evidence.v1.json", "entry-drc-report.json", "entry-workspace.json",
    ):
        (inputs / name).write_text("{}")
    (inputs / "pad-distance-report.json").write_text(json.dumps({"summary": {}}))
    (inputs / "placement-gate.json").write_text(json.dumps({
        "scope": {},
        "gate": {"passed": True, "blocking_finding_count": 0, "envelope_collision_count": 0,
                 "keepout_collision_count": 0, "containment_failure_count": 0,
                 "hard_constraint_violation_count": 0, "fanout_sealed_count": 0},
    }))
    (inputs / "net-inventory.json").write_text(json.dumps({"counts": {
        "routable_nets": 1, "unconnected_single_pad_nets": 0,
        "owed_bridge_groups": 0, "collapsed_pads": 0,
    }}))
    graph = json.loads((inputs / "placed-pcb-graph.json").read_text())
    graph["board"] = {"counts": {"footprints": 2, "pads": 4, "nets": 2}}
    (inputs / "placed-pcb-graph.json").write_text(json.dumps(graph))

    semantic_cli = SCRIPT.parent.parent.parent / "sch-semantic-analysis/scripts/semantic_bundle.py"
    init = subprocess.run([
        sys.executable, str(semantic_cli), "init",
        "--project-root", str(tmp_path), "--schematic", f"{base}.kicad_sch",
        "--analysis-id", analysis_id, "--mode", "imported",
        "--confirmation-state-sha256", "sha256:" + "4" * 64,
    ], check=False, capture_output=True, text=True)
    assert init.returncode == 0, init.stderr
    semantic_staging = tmp_path / ".kicad-auto/semantic-staging" / analysis_id
    power_tree = {
        "schema_version": "power_tree.v1", "status": "partial", "ground_net": "GND",
        "rails": [{
            "rail_id": "rail.test_3v3", "net": "P", "nominal_voltage": 3.3,
            "direction": "mixed",
            "source_pins": [{"reference": "U1", "pin": "OUT", "role": "user_confirmed_source"}],
            "sink_pins": [{"reference": "U1", "pin": "VDD", "role": "power_in"}],
            "decoupling": [{"reference": "C5", "power_pin": "1", "ground_pin": "2"}],
            "evidence_refs": ["source.datasheet.U1"],
        }],
        "forbidden_bridges": [],
    }
    manifest_path = semantic_staging / "semantic_manifest.json"
    semantic_manifest = json.loads(manifest_path.read_text())
    semantic_manifest["power_tree"] = power_tree
    semantic_manifest["items"] = [{
        "relation_id": "relation.C5_to_U1", "kind": "decoupling_service",
        "provider": {"component_ref": "object.C5", "power_pin": "1", "ground_pin": "2"},
        "consumer": {"component_ref": "object.U1", "power_pins": ["VDD"]},
        "rail": "P", "provenance": "import_inferred",
        "source_refs": ["source.datasheet.U1"], "evidence_refs": ["source.datasheet.U1"],
        "confidence": "high", "constraint_profile_id": "decoupling.default.v1",
        "deferred_to_pcb": ["distance", "loop_area", "layer", "ground_via", "return_path"],
    }]
    manifest_path.write_text(json.dumps(semantic_manifest))
    object_refs_path = semantic_staging / "object_refs.json"
    object_refs = json.loads(object_refs_path.read_text())
    object_refs["items"] = [{"object_ref_id": "object.C5"}, {"object_ref_id": "object.U1"}]
    object_refs_path.write_text(json.dumps(object_refs))
    source_refs_path = semantic_staging / "source_refs.json"
    source_refs = json.loads(source_refs_path.read_text())
    source_refs["items"] = [{
        "source_id": "source.datasheet.U1", "local_path": "datasheets/U1.pdf",
        "sha256": "sha256:" + hashlib.sha256(datasheet.read_bytes()).hexdigest(),
    }]
    source_refs_path.write_text(json.dumps(source_refs))
    (semantic_staging / "signal_intent.json").write_text(json.dumps({
        "schema_version": "signal_intent.v1", "analysis_id": analysis_id, "interfaces": []}))
    coverage_path = semantic_staging / "coverage.json"
    coverage = json.loads(coverage_path.read_text())
    coverage["readiness"] = {
        "schematic_ready": True, "pcb_ready": False,
        "schematic_blockers": [], "pcb_blockers": ["pcb.mechanical.board_outline"],
    }
    coverage_path.write_text(json.dumps(coverage))
    facts["power_tree"] = power_tree
    facts["required_service_relation_ids"] = ["relation.C5_to_U1"]
    facts_path.write_text(json.dumps(facts))

    MODULE.build_special_routes(tmp_path, facts)
    semantic = subprocess.run([sys.executable, str(SCRIPT.parent / "build_semantic.py"),
                               str(tmp_path), str(facts_path), "--semantic-staging", str(semantic_staging)],
                              check=False, capture_output=True, text=True)
    assert semantic.returncode == 0, semantic.stderr
    built = subprocess.run([sys.executable, str(SCRIPT.parent / "build_manifest.py"),
                            str(tmp_path), str(facts_path)], check=False, capture_output=True, text=True)
    assert built.returncode == 0, built.stderr

    semantic_dir = tmp_path / ".kicad-auto/design-data/semantics" / analysis_id
    coverage = json.loads((semantic_dir / "coverage.json").read_text())
    closure = json.loads((inputs / "semantic-handoff-closure.json").read_text())
    closure_schema = json.loads((SCRIPT.parent.parent / "references/schemas/routing_test_semantic_closure.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(closure_schema).validate(closure)
    manifest = json.loads((tmp_path / "template-manifest.json").read_text())
    assert closure["source_workflow"] == "sch-semantic-analysis"
    assert closure["decoupling_service"]["relation_ids"] == ["relation.C5_to_U1"]
    assert json.loads((semantic_dir / "semantic_manifest.json").read_text())["power_tree"] == power_tree
    assert coverage["readiness"]["schematic_ready"] is True
    assert manifest["semantic"]["decoupling_service"]["relation_ids"] == ["relation.C5_to_U1"]
    assert manifest["semantic"]["power_tree"]["authority"] == "semantic_manifest"
    assert "inputs/special-routing-profile-pair.json" in [item["path"] for item in manifest["inputs"]]
    assert "inputs/semantic-handoff-closure.json" in [item["path"] for item in manifest["inputs"]]
    assert manifest["design_rules"]["diff_pair_edge_gap_mm"] == 0.25
    assert manifest["design_rules"]["diff_pair_center_spacing_mm"] == 0.45
