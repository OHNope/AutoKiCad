from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


SKILL = Path(__file__).parents[1]
BUNDLE_SCRIPT = SKILL / "scripts" / "review_bundle.py"
RUNNER_SCRIPT = SKILL / "scripts" / "review_runner.py"
SPEC = importlib.util.spec_from_file_location("pcb_review_bundle_runner_test", BUNDLE_SCRIPT)
bundle = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(bundle)

RUNNER_SPEC = importlib.util.spec_from_file_location("pcb_review_runner_status_test", RUNNER_SCRIPT)
runner = importlib.util.module_from_spec(RUNNER_SPEC)
assert RUNNER_SPEC.loader is not None
RUNNER_SPEC.loader.exec_module(runner)


def with_cli(cli: Path) -> dict[str, str]:
    """The environment that puts ``cli`` first on PATH, where the kicad-cli adapter looks."""
    return {**os.environ, "PATH": f"{Path(cli).parent}{os.pathsep}{os.environ.get('PATH', '')}"}


def review_project(tmp_path: Path, *, project_file: bool = True,
                   drc: dict | None = None) -> tuple[Path, Path, Path]:
    root = tmp_path / "project"
    root.mkdir()
    board = root / "board.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (generator pcbnew))\n", encoding="utf-8")
    if project_file:
        board.with_suffix(".kicad_pro").write_text('{"board": {"design_settings": {}}}\n',
                                                   encoding="utf-8")
    fake = tmp_path / "kicad-cli"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if sys.argv[1] in ('version', '--version'): print('10.0.4'); raise SystemExit(0)\n"
        "out = sys.argv[sys.argv.index('--output') + 1]\n"
        f"json.dump({drc or {'violations': [], 'unconnected_items': []}!r}, open(out, 'w'))\n",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | 0o111)
    return root, board, fake


def run_review(root: Path, board: Path, fake: Path, review_id: str) -> Path:
    # One role record per footprint, as the semantic stage would publish them.
    roles = root / f"{review_id}-component_roles.json"
    roles.write_text(json.dumps({"schema_version": "component_roles.v1", "analysis_id": "sem-x",
                                 "items": [{"reference": ref, "object_ref_id": f"object.{ref}",
                                            "role": "passive", "description": "test part",
                                            "sources": [{"kind": "ai_judgement",
                                                         "reasoning": "fixture"}]}
                                           for ref in sorted(set(re.findall(
                                               r'\(property "Reference" "([^"]+)"',
                                               board.read_text())))]}))
    init = subprocess.run(
        [sys.executable, str(BUNDLE_SCRIPT), "init", "--project-root", str(root),
         "--board", str(board), "--review-id", review_id, "--component-roles", str(roles)],
        capture_output=True, text=True, check=True,
    )
    staging = Path(init.stdout.strip())
    subprocess.run([sys.executable, str(RUNNER_SCRIPT), "--staging", str(staging)],
                   capture_output=True, text=True, check=True, env=with_cli(fake))
    return staging


def test_runner_captures_drc_and_populates_inputs(tmp_path: Path) -> None:
    root, board, fake = review_project(tmp_path)
    staging = run_review(root, board, fake, "pcb-review-runner")
    inputs = bundle.load(staging / "review_inputs.json")
    # The review policy owns the required set; parity joins only with a bound schematic.
    assert inputs["required_checks"] == bundle.required_checks(False)
    statuses = {item["check_id"]: item["status"] for item in inputs["check_results"]}
    # No schematic beside the board: parity is legitimately absent, with its reason.
    assert statuses["pcb.schematic.parity"] == "not_applicable"
    assert {statuses[check_id] for check_id in runner.CORE_CHECKS} == {"pass"}
    # No semantic handoff: the signal-path checks have no declared path to measure.
    assert statuses["pcb.signal_path.series_termination"] == "not_applicable"
    triage = bundle.load(staging / runner.TRIAGE_ARTIFACT)
    assert triage["schema_version"] == "pcb_review_triage.v1"
    assert len(triage["regions"]) <= triage["top_k"]
    assert (staging / "drc.raw.json").is_file()
    assert (staging / "pcb_graph.json").is_file()
    assert (staging / "pcb_connectivity.json").is_file()
    assert (staging / "provider_results" / "kicad_cli" / "pcb_drc.json").is_file()
    envelope = bundle.load(staging / "provider_results" / "kicad_cli" / "pcb_drc.json")
    assert "--severity-all" in envelope["command"]
    assert inputs["tooling"]["design_rules_source"] == "project"


def test_preflight_is_read_only_json() -> None:
    proc = subprocess.run(
        [sys.executable, str(SKILL / "scripts" / "provider_preflight.py")],
        capture_output=True, text=True, check=True,
    )
    report = json.loads(proc.stdout)
    assert report["schema_version"] == "pcb_review_provider_preflight.v1"
    assert "kicad_cli" in report


def test_default_design_rules_cannot_qualify_the_drc_check(tmp_path: Path) -> None:
    root, board, fake = review_project(tmp_path, project_file=False)
    staging = run_review(root, board, fake, "pcb-review-default-rules")
    inputs = bundle.load(staging / "review_inputs.json")
    drc = next(item for item in inputs["check_results"] if item["check_id"] == "pcb.drc.clean")
    assert drc["status"] == "unknown" and drc["provider_mode"] == "shadow"
    assert drc["coverage_claims"] == [] and drc["assumptions"]
    report, errors = bundle.compile_report(staging)
    assert not errors
    assert report["gate_result"]["status"] == "fail"
    assert not report["gate_result"]["release_allowed"]
    assert any("pcb.drc.clean" in reason for reason in report["gate_result"]["reasons"])
    assert report["drc"]["design_rules_source"] == "kicad_defaults"


def test_custom_rules_kicad_drops_cannot_qualify_the_drc_check(tmp_path: Path) -> None:
    """kicad-cli exits 0 with a clean-looking report after dropping a misspelled .kicad_dru."""
    from kicad_auto_mcp.api import DrcCustomRulesError, verify_drc_custom_rules

    valid = "(version 1)\n(rule \"keep\"\n  (constraint clearance (min 0.2mm)))\n"
    root, board, fake = review_project(tmp_path)
    real_cli = shutil.which("kicad-cli")
    if real_cli is None:
        pytest.skip("real kicad-cli is unavailable")
    fake.write_text(fake.read_text(encoding="utf-8").replace(
        "import json, sys\n",
        "import json, os, sys\n"
        f"if sys.argv[1] in ('version', '--version', 'api-server'): os.execv({real_cli!r}, [{real_cli!r}, *sys.argv[1:]])\n"),
        encoding="utf-8")
    dru = board.with_suffix(".kicad_dru")
    dru.write_text(valid, encoding="utf-8")
    try:
        verify_drc_custom_rules(board)
    except DrcCustomRulesError as exc:
        pytest.skip(f"KiCad's rule loader is unavailable: {exc}")
    dru.write_text(valid.replace("clearance", "clearnce"), encoding="utf-8")

    staging = run_review(root, board, fake, "pcb-review-dropped-rules")
    inputs = bundle.load(staging / "review_inputs.json")
    drc = next(item for item in inputs["check_results"] if item["check_id"] == "pcb.drc.clean")
    assert drc["status"] == "unknown" and drc["provider_mode"] == "shadow"
    assert drc["coverage_claims"] == []
    rules = inputs["tooling"]["drc_custom_rules"]
    assert rules["status"] == "not_loaded" and rules["parse_error"]["line"] == 3
    report, errors = bundle.compile_report(staging)
    assert not errors and report["gate_result"]["status"] == "fail"
    assert any(item["review_id"] == "pcb.drc.custom_rules_not_loaded"
               and item["blocking_level"] == "blocks_release" for item in report["review_items"])

    dru.write_text(valid, encoding="utf-8")
    staging = run_review(root, board, fake, "pcb-review-loaded-rules")
    inputs = bundle.load(staging / "review_inputs.json")
    drc = next(item for item in inputs["check_results"] if item["check_id"] == "pcb.drc.clean")
    assert (drc["status"], drc["provider_mode"]) == ("pass", "qualified")
    assert inputs["tooling"]["drc_custom_rules"]["status"] == "loaded"


def test_review_binds_the_rules_fingerprint_not_project_bytes(tmp_path: Path) -> None:
    root, board, fake = review_project(tmp_path)
    staging = run_review(root, board, fake, "pcb-review-rules-fingerprint")
    project = board.with_suffix(".kicad_pro")
    project.write_text('{"meta": {"version": 3}, "board": {"design_settings": {}}}\n',
                       encoding="utf-8")  # KiCad rewrote it on open; the rules are the same
    report, errors = bundle.compile_report(staging)
    assert not errors and report["gate_result"]["status"] == "pass"
    assert (report["gate_result"]["dependencies"]["inputs"]["design_rules"]
            == bundle.review_dependencies(board)["inputs"]["design_rules"])
    board.with_suffix(".kicad_dru").write_text("(version 1)\n", encoding="utf-8")
    report, errors = bundle.compile_report(staging)
    assert report["gate_result"]["status"] == "stale"
    assert report["gate_result"]["reasons"][0].endswith("changed after initialization: design_rules")

    # A real design-rule change in the project file is stale too.
    board.with_suffix(".kicad_dru").unlink()
    project.write_text('{"board": {"design_settings": {"x": 1}}}\n', encoding="utf-8")
    report, errors = bundle.compile_report(staging)
    assert not errors
    assert report["gate_result"]["status"] == "stale"
    assert report["gate_result"]["reasons"][0].endswith("changed after initialization: design_rules")


def test_kicad_qualifies_zone_nets_the_analyzer_cannot_read() -> None:
    """A filled GND zone leaves the analyzer unknown; KiCad's verdict covers it."""
    zone_unknown = {"status": "unknown", "disconnected_nets": []}
    status, assumptions = runner.connectivity_verdict(True, [], zone_unknown)
    assert status == "pass" and assumptions


def test_kicad_unconnected_items_outrank_a_clean_analyzer_run() -> None:
    status, _ = runner.connectivity_verdict(True, [{"description": "Missing connection"}],
                                            {"status": "pass", "disconnected_nets": []})
    assert status == "fail"


def test_provider_disagreement_is_a_conflict_not_a_pass() -> None:
    report = {"status": "fail", "disconnected_nets": [{"net_code": 7, "net_name": "SIG",
                                                       "island_count": 2, "islands": []}]}
    status, assumptions = runner.connectivity_verdict(True, [], report)
    assert status == "conflict"
    assert any("disconnected islands" in item for item in assumptions)
    item = runner.connectivity_conflict_item(report, "pcb_connectivity.json")
    assert item["blocking_level"] == "blocks_release" and "SIG" in item["message"]


def test_without_project_rules_kicad_cannot_qualify_connectivity() -> None:
    status, assumptions = runner.connectivity_verdict(False, [], {"status": "unknown",
                                                                  "disconnected_nets": []})
    assert status == "unknown"
    assert any("default rules" in item for item in assumptions)


def test_connectivity_failure_emits_blocker_and_repair_intent() -> None:
    report = {"disconnected_nets": [{"net_code": 7, "net_name": "SIG",
                                      "island_count": 2, "islands": [["pad:a"], ["pad:b"]]}]}
    items = runner.connectivity_review_items(report, "pcb_connectivity.json")
    repairs = runner.connectivity_repair_intents(report)
    assert items[0]["blocking_level"] == "blocks_release"
    assert repairs[0]["operation"] == "reroute"
    assert repairs[0]["requires_recheck"] == ["pcb.connectivity.complete", "pcb.drc.clean"]


def _silk(kind: str, x: float) -> dict:
    return {"type": kind, "severity": "warning", "description": f"{kind} finding",
            "items": [{"description": "Reference field of J2", "pos": {"x": x, "y": 57.0},
                       "uuid": f"uuid-{kind}-{x}"}]}


def test_warning_only_drc_is_clean_and_reported_non_blocking(tmp_path: Path) -> None:
    warnings = [_silk("silk_over_copper", 1.0), _silk("silk_over_copper", 2.0),
                _silk("silk_edge_clearance", 3.0),
                {"type": "lib_footprint_issues", "severity": "warning",
                 "description": "library not in table", "items": []}]
    root, board, fake = review_project(
        tmp_path, drc={"violations": warnings, "unconnected_items": []})
    staging = run_review(root, board, fake, "pcb-review-warnings")
    inputs = bundle.load(staging / "review_inputs.json")
    drc = next(item for item in inputs["check_results"] if item["check_id"] == "pcb.drc.clean")
    assert drc["status"] == "pass" and drc["findings"] == []
    report, errors = bundle.compile_report(staging)
    assert not errors
    assert report["gate_result"]["status"] == "pass"
    assert report["drc"]["clean"] is True
    assert (report["drc"]["error_count"], report["drc"]["warning_count"]) == (0, 4)
    assert {"type": "silk_over_copper", "severity": "warning", "count": 2} in report["drc"]["by_type"]
    drc_items = {item["review_id"]: item for item in report["review_items"]
                 if item["category"] == "drc"}
    assert set(drc_items) == {"pcb.drc.warning.silk_over_copper",
                              "pcb.drc.warning.silk_edge_clearance",
                              "pcb.drc.warning.lib_footprint_issues"}
    assert {item["blocking_level"] for item in drc_items.values()} == {"non_blocking"}
    silk = drc_items["pcb.drc.warning.silk_over_copper"]
    assert len(silk["evidence"]["raw_refs"]) == 2 and len(silk["objects"]) == 2
    schema_dir = Path(__file__).parents[3] / "docs" / "contracts" / "pcb-review" / "schemas"
    import jsonschema
    jsonschema.Draft202012Validator(json.loads(
        (schema_dir / "pcb_review.v1.schema.json").read_text(encoding="utf-8"))).validate(report)


def test_one_error_or_missing_severity_fails_drc(tmp_path: Path) -> None:
    violations = [_silk("silk_overlap", 1.0), {"type": "clearance", "description": "no severity"}]
    root, board, fake = review_project(
        tmp_path, drc={"violations": violations, "unconnected_items": []})
    staging = run_review(root, board, fake, "pcb-review-one-error")
    inputs = bundle.load(staging / "review_inputs.json")
    drc = next(item for item in inputs["check_results"] if item["check_id"] == "pcb.drc.clean")
    assert drc["status"] == "fail" and drc["findings"] == ["clearance"]
    report, errors = bundle.compile_report(staging)
    assert not errors
    assert report["gate_result"]["status"] == "fail"
    assert report["drc"]["clean"] is False
    assert (report["drc"]["error_count"], report["drc"]["warning_count"]) == (1, 1)
    levels = {item["review_id"].split(".")[2]: item["blocking_level"]
              for item in report["review_items"] if item["category"] == "drc"}
    assert levels == {"clearance": "blocks_release", "warning": "non_blocking"}


def test_collinear_overlap_reports_union_length_without_joining_the_gate(tmp_path: Path) -> None:
    # sc035hgs /CSI_DATA1N: dad47bff covers 7a6e2b29 and dd67baaa.
    root, board, fake = review_project(tmp_path)
    segments = "".join(
        f'(segment (start 129.2855 {a}) (end 129.2855 {b}) (width 0.2258) (layer "F.Cu") '
        f'(net 9) (uuid "{uuid}"))'
        for uuid, a, b in (("dad47bff", 84.2, 59.96775), ("7a6e2b29", 83.858523, 59.96775),
                           ("dd67baaa", 84.2, 83.858523)))
    board.write_text('(kicad_pcb (version 20240108) (generator pcbnew) (net 0 "") '
                     f'(net 9 "/CSI_DATA1N") {segments})\n', encoding="utf-8")
    staging = run_review(root, board, fake, "pcb-review-overlap")
    inputs = bundle.load(staging / "review_inputs.json")
    assert inputs["required_checks"] == bundle.required_checks(False)
    check = next(item for item in inputs["check_results"]
                 if item["check_id"] == "pcb.routing.collinear_overlap")
    assert check["status"] == "fail" and check["findings"] == ["/CSI_DATA1N"]
    report = bundle.load(staging / "pcb_track_overlap.json")
    assert report["nets"][0]["summed_length_mm"] == 48.4645
    assert report["nets"][0]["union_length_mm"] == 24.23225
    item = next(item for item in inputs["review_items"]
                if item["review_id"].startswith("pcb.routing.collinear_overlap."))
    assert item["blocking_level"] == "non_blocking" and "24.23225" in item["message"]
    intent = next(item for item in inputs["repair_intents"]
                  if item["operation"] == "merge_collinear_tracks")
    assert intent["parameters"]["net_name"] == "/CSI_DATA1N"


def test_footprint_wrap_is_a_non_blocking_agent_decision_item(tmp_path: Path) -> None:
    root, board, fake = review_project(tmp_path)
    board.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": {"classes": [
        {"name": "Default", "clearance": 0.127, "track_width": 0.127}]}}), encoding="utf-8")
    pads = "".join(
        f'(pad "{n}" smd rect (at {x} 0) (size 0.508 0.508) (layers "F.Cu") (net 2 "SIG") '
        f'(uuid "p{n}"))' for n, x in (("1", -0.508), ("2", 0.508)))
    hug = "".join(
        f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.127) (layer "F.Cu") '
        f'(net 1) (uuid "t{i}"))'
        for i, (a, b) in enumerate(zip([(28.5, 7.47), (30.87, 7.47), (30.97, 7.37)],
                                       [(30.87, 7.47), (30.97, 7.37), (30.97, 6.0)])))
    board.write_text('(kicad_pcb (version 20240108) (generator pcbnew) '
                     '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (net 0 "") (net 1 "X") '
                     '(net 2 "SIG") (footprint "T:R" (layer "F.Cu") (uuid "fp-r1") (at 30 7) '
                     f'(property "Reference" "R1") {pads}) {hug})\n', encoding="utf-8")
    staging = run_review(root, board, fake, "pcb-review-wrap")
    inputs = bundle.load(staging / "review_inputs.json")
    item = next(item for item in inputs["review_items"]
                if item["review_id"].startswith(runner.WRAP_PREFIX))
    assert item["review_id"] == "pcb.routing.footprint_wrap.R1.net-1"
    assert item["blocking_level"] == "non_blocking" and item["object_scope"] == "footprint"
    assert any(entry["provider"] == "pcb_footprint_wrap" for entry in inputs["provider_results"])
    assert bundle.load(staging / "pcb_footprint_wrap.json")["wrap_count"] == 1


def test_component_roles_block_release_for_prefix_sc035hgs_board(tmp_path: Path) -> None:
    fixtures = SKILL.parents[1] / "kicad-auto-mcp" / "tests" / "fixtures" / "connector_access"
    root, board, fake = review_project(tmp_path)
    board.write_text((fixtures / "camera-adapter-connectors.kicad_pcb").read_text())
    judged = [{"kind": "ai_judgement", "reasoning": "FPC connector from the footprint geometry"}]
    records = [{"reference": ref, "object_ref_id": f"object.{ref}", "role": "connector",
                "description": "camera connector", "sources": judged,
                "connector": {"mounting": mounting, "mating_face": face, "edge_access": "required",
                              "access_edge": edge, "opening_direction": opening}}
               for ref, mounting, face, edge, opening in (
                   ("J1", "right_angle", "+y", "bottom", "outward"),
                   ("J2", "right_angle", "+y", "top", "outward"))]
    records[1]["needs_user"] = "Does the J2 cable enter from the top edge?"
    roles = root / "component_roles.json"
    roles.write_text(json.dumps({"schema_version": "component_roles.v1", "analysis_id": "sem-x",
                                 "items": records}))
    init = subprocess.run(
        [sys.executable, str(BUNDLE_SCRIPT), "init", "--project-root", str(root),
         "--board", str(board), "--review-id", "component-roles", "--component-roles", str(roles)],
        capture_output=True, text=True, check=True)
    staging = Path(init.stdout.strip())
    run = subprocess.run([sys.executable, str(RUNNER_SCRIPT), "--staging", str(staging)],
                         capture_output=True, text=True, check=True, env=with_cli(fake))
    assert "J2: Does the J2 cable" in json.loads(run.stdout)["user_question"]
    inputs = json.loads((staging / "review_inputs.json").read_text())
    check = next(item for item in inputs["check_results"]
                 if item["check_id"] == "pcb.placement.component_roles")
    assert check["status"] == "fail"
    # J3 has no record; J1 and J2 open toward the board interior; J2 waits for the user.
    assert sorted(check["findings"]) == ["J1:connector_opening_misoriented",
                                         "J2:component_role_needs_user",
                                         "J2:connector_opening_misoriented",
                                         "J3:component_role_missing"]
    blockers = [item for item in inputs["review_items"]
                if item["review_id"].startswith("pcb.placement.component_roles.")]
    assert {item["blocking_level"] for item in blockers} == {"blocks_release"}
    [question] = inputs["open_confirmations"]
    assert question["status"] == "open" and "J2" in question["question"]
    report, _ = bundle.compile_report(staging)
    assert report["gate_result"]["release_allowed"] is False


def _sot23_5(reference: str, y: float) -> str:
    """Camera_Sub:SOT23-5: courtyard on the pad box, the 2.9 mm body drawn only on silk."""
    silk = "".join(
        f'(fp_line (start {a}) (end {b}) (stroke (width 0.1016) (type default)) (layer "F.SilkS"))'
        for a, b in (("-0.875 -1.525", "-0.875 1.525"), ("-0.875 1.525", "0.875 1.525"),
                     ("0.875 -1.525", "-0.875 -1.525"), ("0.875 1.525", "0.875 -1.525")))
    pads = "".join(f'(pad "{n}" smd oval (at {x} {py} 90) (size 0.5 1) (layers "F.Cu") '
                   f'(uuid "{reference}-p{n}"))'
                   for n, x, py in (("1", -1.5751, -0.95), ("2", -1.5751, 0), ("3", -1.5751, 0.95),
                                    ("4", 1.5751, 0.95), ("5", 1.5751, -0.95)))
    return (f'(footprint "Camera_Sub:SOT23-5" (layer "F.Cu") (uuid "fp-{reference}") (at 30 {y}) '
            f'(property "Reference" "{reference}") (attr smd) {silk} '
            '(fp_rect (start -2.0749 1.1999) (end 2.0749 -1.1999) (stroke (width 0.1) '
            f'(type default)) (fill no) (layer "F.CrtYd")) {pads})')


def _silk_overlap(first: str, second: str, tag: str) -> dict:
    return {"type": "silk_overlap", "severity": "warning", "description": "Silkscreen clearance",
            "items": [{"description": f"Segment of {first} on F.Silkscreen", "uuid": f"{tag}-a"},
                      {"description": f"Segment of {second} on F.Silkscreen", "uuid": f"{tag}-b"}]}


def test_touching_bodies_block_release_and_their_silk_overlap_is_not_cosmetic(
        tmp_path: Path) -> None:
    # SC035HGS v0.9.1: U2/U3 at 2.9 mm pitch, KiCad DRC clean apart from silk_overlap warnings,
    # and JLCPCB rejected the PCBA order for touching bodies.
    warnings = [_silk_overlap("U2", "U3", "w1"), _silk_overlap("U3", "U2", "w2"),
                _silk_overlap("U3", "U9", "w3")]
    root, board, fake = review_project(
        tmp_path, drc={"violations": warnings, "unconnected_items": []})
    board.write_text('(kicad_pcb (version 20240108) (generator pcbnew) '
                     '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) '
                     f'{_sot23_5("U2", 20)} {_sot23_5("U3", 22.9)} {_sot23_5("U9", 40)})\n',
                     encoding="utf-8")
    staging = run_review(root, board, fake, "pcb-review-body-spacing")
    inputs = bundle.load(staging / "review_inputs.json")
    checks = {item["check_id"]: item for item in inputs["check_results"]}
    spacing = checks["pcb.assembly.body_spacing"]
    assert spacing["status"] == "fail" and spacing["findings"] == ["U2-U3 overlap 0.150 mm"]
    courtyard = checks["pcb.footprint.courtyard_sanity"]
    assert courtyard["status"] == "fail"
    assert sorted(courtyard["findings"]) == ["Camera_Sub:SOT23-5:courtyard_excludes_silk_outline",
                                             "Camera_Sub:SOT23-5:courtyard_hugs_pads"]
    items = {item["review_id"]: item for item in inputs["review_items"]}
    blocker = items["pcb.assembly.body_spacing.U2-U3"]
    assert blocker["blocking_level"] == "blocks_release"
    assert blocker["evidence"]["gap_mm"] == -0.15
    assert blocker["evidence"]["body_sources"] == ["silk_outline", "silk_outline"]
    assert items["pcb.footprint.courtyard.Camera_Sub:SOT23-5"]["blocking_level"] == "non_blocking"

    report, errors = bundle.compile_report(staging)
    assert not errors
    assert report["gate_result"]["status"] == "fail"
    assert report["drc"]["clean"] is True
    drc_items = {item["review_id"]: item for item in report["review_items"]
                 if item["category"] == "drc"}
    promoted = drc_items["pcb.drc.warning.silk_overlap.U2-U3"]
    assert promoted["blocking_level"] == "blocks_release"
    assert promoted["suggested_fix_kind"] == "footprint_move"
    assert len(promoted["evidence"]["raw_refs"]) == 2
    # U3/U9 are 17 mm apart: that overlap stays a cosmetic warning.
    cosmetic = drc_items["pcb.drc.warning.silk_overlap"]
    assert cosmetic["blocking_level"] == "non_blocking"
    assert len(cosmetic["evidence"]["raw_refs"]) == 1
    assert "assembly_bodies" in report["gate_result"]["input_hashes"]
    schema_dir = Path(__file__).parents[3] / "docs" / "contracts" / "pcb-review" / "schemas"
    import jsonschema
    jsonschema.Draft202012Validator(json.loads(
        (schema_dir / "pcb_review.v1.schema.json").read_text(encoding="utf-8"))).validate(report)


def _lga_board(board: Path, library_id: str = "Package_LGA:LGA-16") -> None:
    """A 4x4 0.5 mm LGA U2 whose sixteen nets each also reach U1."""
    nets = '(net 0 "")' + "".join(f' (net {index + 1} "B{index}")' for index in range(16))
    lga = "".join(f'(pad "{index + 1}" smd rect (at {(index % 4 - 1.5) * 0.5} '
                  f'{(index // 4 - 1.5) * 0.5}) (size 0.3 0.3) (layers "F.Cu") '
                  f'(net {index + 1} "B{index}"))' for index in range(16))
    partner = "".join(f'(pad "{index + 1}" smd rect (at {(index - 8) * 1.5} 0) (size 1 1) '
                      f'(layers "F.Cu") (net {index + 1} "B{index}"))' for index in range(16))
    board.write_text('(kicad_pcb (version 20240108) (generator pcbnew) '
                     '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) '
                     f'{nets} (footprint "{library_id}" (layer "F.Cu") (uuid "fp-u2") '
                     f'(at 20 20) (property "Reference" "U2") {lga}) '
                     '(footprint "Test:U1" (layer "F.Cu") (uuid "fp-u1") (at 20 10) '
                     f'(property "Reference" "U1") {partner}))\n', encoding="utf-8")


def _array_item(staging: Path) -> tuple[dict, dict]:
    report, errors = bundle.compile_report(staging)
    assert not errors
    [item] = [item for item in report["review_items"]
              if item["review_id"] == "pcb.placement.pin_field_escape.U2"]
    return report, item


def test_an_unaccepted_pad_array_blocks_release_in_review(tmp_path: Path) -> None:
    # Reaching review without the placement gate (imported board) must not pass it silently.
    root, board, fake = review_project(tmp_path)
    _lga_board(board)

    report, item = _array_item(run_review(root, board, fake, "pin-field-open"))
    assert (item["level"], item["blocking_level"]) == ("must", "blocks_release")
    assert "confirm_pcb_pin_field_escape" in item["suggested_action"]
    assert not report["gate_result"]["release_allowed"]


def test_an_accepted_pad_array_is_a_non_blocking_residual_risk(tmp_path: Path) -> None:
    from kicad_auto_mcp.api import record_pin_field_confirmation

    root, board, fake = review_project(tmp_path)
    _lga_board(board)
    record_pin_field_confirmation(board, "U2", "user: fan-out proven with via-in-pad")

    report, item = _array_item(run_review(root, board, fake, "pin-field-accepted"))
    assert item["blocking_level"] == "non_blocking"
    [risk] = [risk for risk in report["residual_risks"] if risk.startswith("U2 ")]
    assert "Package_LGA:LGA-16" in risk and "via-in-pad" in risk


def test_a_changed_footprint_invalidates_the_acceptance(tmp_path: Path) -> None:
    from kicad_auto_mcp.api import record_pin_field_confirmation

    root, board, fake = review_project(tmp_path)
    _lga_board(board)
    record_pin_field_confirmation(board, "U2", "user: fan-out proven with via-in-pad")
    _lga_board(board, library_id="Package_LGA:LGA-16_Other")

    report, item = _array_item(run_review(root, board, fake, "pin-field-swapped"))
    assert item["blocking_level"] == "blocks_release"
    assert item["evidence"]["pin_field_escape"]["confirmation_invalidated"]["changed"] == [
        "library_id"]
    assert not any(risk.startswith("U2 ") for risk in report["residual_risks"])
