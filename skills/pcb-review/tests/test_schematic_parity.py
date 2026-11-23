"""Board/schematic parity in the PCB review gate (`pcb.schematic.parity`).

The two real-KiCad tests run the one-resistor fixture through kicad-cli: matched attributes pass,
and a DNP set only on the board fails release. The rest use a fake kicad-cli for the fail-closed
paths: no schematic, a stale schematic, and a parity run that left no console proof.
"""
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
from kicad_auto_mcp.api import (PARITY_CHECK_ID, discover_parity, kicad_available,
                                parity_freshness, stage_parity)

needs_kicad = pytest.mark.skipif(not kicad_available(), reason="needs KiCad")

SKILL = Path(__file__).parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "parity"
BUNDLE_SCRIPT = SKILL / "scripts" / "review_bundle.py"
RUNNER_SCRIPT = SKILL / "scripts" / "review_runner.py"
SPEC = importlib.util.spec_from_file_location("pcb_review_bundle_parity_test", BUNDLE_SCRIPT)
bundle = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(bundle)
KICAD_CLI = shutil.which("kicad-cli-nightly") or shutil.which("kicad-cli")
real_kicad = pytest.mark.skipif(KICAD_CLI is None, reason="kicad-cli is not installed")
PROJECT = '{"board": {"design_settings": {}}}\n'
DNP_MISMATCH = {"type": "footprint_symbol_mismatch", "severity": "warning",
                "description": "Footprint attributes don't match symbol: 'Do not populate' "
                               "settings differ",
                "items": [{"description": "Footprint R1", "uuid": "fp-r1"}]}
FIELD_MISMATCH = {"type": "footprint_symbol_field_mismatch", "severity": "warning",
                  "description": "Field 'Description' differs", "items": []}


def fake_cli(tmp_path: Path, entries: list[dict] | None = None, *, marker: bool = True) -> Path:
    """Mimics kicad-cli: parity needs `<board>.kicad_sch` beside the board it is given."""
    fake = tmp_path / "kicad-cli"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1] in ('version', '--version'): print('10.0.5'); raise SystemExit(0)\n"
        "out = sys.argv[sys.argv.index('--output') + 1]\n"
        "found = '--schematic-parity' in sys.argv and "
        "Path(sys.argv[-1]).with_suffix('.kicad_sch').is_file()\n"
        f"entries = {entries or []!r} if found else []\n"
        "json.dump({'violations': [], 'unconnected_items': [], 'schematic_parity': entries}, "
        "open(out, 'w'))\n"
        f"if found and {marker!r}: print(f'Found {{len(entries)}} schematic parity issues')\n"
        "elif '--schematic-parity' in sys.argv: "
        "print('Failed to fetch schematic netlist for parity tests.')\n",
        encoding="utf-8")
    fake.chmod(fake.stat().st_mode | 0o111)
    # The adapter prefers kicad-cli-nightly, so the fake answers to both names.
    (fake.parent / "kicad-cli-nightly").symlink_to(fake)
    return fake


def project(tmp_path: Path, *, dnp: bool = False, schematic: bool = True) -> tuple[Path, Path]:
    root = tmp_path / "project"
    root.mkdir()
    board = root / "parity.kicad_pcb"
    text = (FIXTURE / "parity.kicad_pcb").read_text(encoding="utf-8")
    board.write_text(text.replace("(attr smd)", "(attr smd dnp)") if dnp else text,
                     encoding="utf-8")
    board.with_suffix(".kicad_pro").write_text(PROJECT, encoding="utf-8")
    if schematic:
        shutil.copyfile(FIXTURE / "parity.kicad_sch", root / "parity.kicad_sch")
    return root, board


def workspace(root: Path, source_board: Path, closure: dict | None) -> Path:
    """A generation workspace candidate beside its manifest, as create_workspace lays it out."""
    directory = root / ".kicad-auto" / "pcb-generation" / "gen-1"
    directory.mkdir(parents=True)
    candidate = directory / "candidate.kicad_pcb"
    shutil.copyfile(source_board, candidate)
    candidate.with_suffix(".kicad_pro").write_text(PROJECT, encoding="utf-8")
    manifest = {"schema_version": "pcb_generation_workspace.v2",
                "candidate_board": {"path": candidate.name, "sha256": bundle.sha256(candidate)}}
    if closure is not None:
        # create_workspace writes the closure file and points the manifest record at it.
        (directory / "input_closure.json").write_text(json.dumps(
            {"schema_version": "pcb_generation_manual_input_closure.v1"}), encoding="utf-8")
        manifest["input_closure"] = {"path": "input_closure.json", **closure}
    (directory / "workspace.json").write_text(json.dumps(manifest), encoding="utf-8")
    return candidate


def init(root: Path, board: Path, review_id: str) -> Path:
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
    proc = subprocess.run([sys.executable, str(BUNDLE_SCRIPT), "init", "--project-root", str(root),
                           "--board", str(board), "--review-id", review_id,
                           "--component-roles", str(roles)],
                          capture_output=True, text=True, check=True)
    return Path(proc.stdout.strip())


def run_runner(staging: Path, cli: Path | str) -> None:
    """Run the review with ``cli`` first on PATH, where the kicad-cli adapter looks."""
    env = {**os.environ, "PATH": f"{Path(cli).parent}{os.pathsep}{os.environ.get('PATH', '')}"}
    subprocess.run([sys.executable, str(RUNNER_SCRIPT), "--staging", str(staging)],
                   capture_output=True, text=True, check=True, env=env)


def parity_result(staging: Path) -> dict:
    inputs = bundle.load(staging / "review_inputs.json")
    return next(item for item in inputs["check_results"] if item["check_id"] == PARITY_CHECK_ID)


def required(staging: Path) -> list[str]:
    return list(bundle.load(staging / bundle.REGISTRY_FILE)["required_checks"])


@real_kicad
def test_matched_attributes_pass_the_parity_gate(tmp_path: Path) -> None:
    root, board = project(tmp_path)
    staging = init(root, board, "parity-matched")
    assert PARITY_CHECK_ID in required(staging)
    assert bundle.load(staging / "review_config.json")["schematic_source"] == "board_sibling"
    run_runner(staging, KICAD_CLI)
    result = parity_result(staging)
    assert (result["status"], result["provider_mode"]) == ("pass", "qualified"), result.get("findings")
    envelope = bundle.load(staging / "provider_results" / "kicad_cli" / "pcb_drc.json")
    assert "--schematic-parity" in envelope["command"]
    assert not (staging / "drc-scratch").exists()
    report, errors = bundle.compile_report(staging)
    assert not errors
    assert report["gate_result"]["status"] == "pass", report["gate_result"]["reasons"]
    assert report["gate_result"]["input_hashes"]["schematic"] == bundle.sha256(root / "parity.kicad_sch")


@real_kicad
def test_dnp_on_the_workspace_candidate_only_fails_release(tmp_path: Path) -> None:
    """The candidate has no schematic beside it; the review stages the workspace's bound one."""
    root, active = project(tmp_path, dnp=True)
    schematic = root / "parity.kicad_sch"
    candidate = workspace(root, active, {"schematic_path": str(schematic),
                                         "schematic_sha256": bundle.sha256(schematic)})
    staging = init(root, candidate, "parity-dnp")
    assert bundle.load(staging / "review_config.json")["schematic_source"] == "workspace_input_closure"
    run_runner(staging, KICAD_CLI)
    result = parity_result(staging)
    assert result["status"] == "fail" and "Do not populate" in result["findings"][0], result["findings"]
    report, errors = bundle.compile_report(staging)
    assert not errors
    gate = report["gate_result"]
    assert gate["status"] == "fail" and gate["release_allowed"] is False
    assert any(PARITY_CHECK_ID in reason for reason in gate["reasons"])
    item = next(item for item in report["review_items"]
                if item["review_id"].startswith(f"{PARITY_CHECK_ID}.footprint_symbol_mismatch."))
    # KiCad grades the mismatch `warning`; the release gate does not.
    assert item["evidence"]["kicad_severity"] == "warning"
    assert item["blocking_level"] == "blocks_release"
    assert report["drc"]["clean"] is True and report["drc"]["schematic_parity_count"] == 1, \
        result["findings"]


def test_board_only_workspace_reports_parity_not_applicable(tmp_path: Path) -> None:
    root, active = project(tmp_path)
    candidate = workspace(root, active, None)
    staging = init(root, candidate, "parity-board-only")
    assert PARITY_CHECK_ID not in required(staging)
    run_runner(staging, fake_cli(tmp_path, [DNP_MISMATCH]))
    result = parity_result(staging)
    assert (result["status"], result["provider_mode"]) == ("not_applicable", "shadow")
    assert "board-only generation workspace" in result["reason"]
    envelope = bundle.load(staging / "provider_results" / "kicad_cli" / "pcb_drc.json")
    assert "--schematic-parity" not in envelope["command"]
    report, _ = bundle.compile_report(staging)
    assert any("parity was not checked" in risk for risk in report["residual_risks"])
    gap = next(item for item in report["review_items"]
               if item["review_id"] == f"{PARITY_CHECK_ID}.unavailable")
    assert gap["blocking_level"] == "non_blocking"


def test_schematic_edit_makes_the_review_stale(tmp_path: Path) -> None:
    root, board = project(tmp_path)
    staging = init(root, board, "parity-stale")
    run_runner(staging, fake_cli(tmp_path))
    assert parity_result(staging)["status"] == "pass"
    schematic = root / "parity.kicad_sch"
    schematic.write_text(schematic.read_text(encoding="utf-8").replace('"10k"', '"1k"'),
                         encoding="utf-8")
    report, _ = bundle.compile_report(staging)
    assert report["gate_result"]["status"] == "stale"
    assert report["gate_result"]["reasons"] == ["schematic circuit changed after review initialization"]


def test_workspace_schematic_changed_since_entry_is_stale_not_checked(tmp_path: Path) -> None:
    root, active = project(tmp_path)
    candidate = workspace(root, active, {"schematic_path": str(root / "parity.kicad_sch"),
                                         "schematic_sha256": "sha256:" + "0" * 64})
    staging = init(root, candidate, "parity-workspace-stale")
    run_runner(staging, fake_cli(tmp_path))
    assert parity_result(staging)["status"] == "unknown"
    assert parity_result(staging)["level"] == "must"
    report, _ = bundle.compile_report(staging)
    assert report["gate_result"]["status"] == "stale"
    assert "workspace bound it" in report["gate_result"]["reasons"][0]


def test_parity_without_console_proof_is_an_error_not_a_pass(tmp_path: Path) -> None:
    root, board = project(tmp_path)
    staging = init(root, board, "parity-no-proof")
    run_runner(staging, fake_cli(tmp_path, marker=False))
    result = parity_result(staging)
    assert (result["status"], result["provider_mode"]) == ("unknown", "shadow")
    assert "no schematic parity result" in result["reason"]
    report, _ = bundle.compile_report(staging)
    assert report["gate_result"]["status"] == "fail"
    assert any("lack qualified evidence: " + PARITY_CHECK_ID in reason
               for reason in report["gate_result"]["reasons"])


def test_project_ignoring_a_blocking_parity_type_cannot_pass(tmp_path: Path) -> None:
    root, board = project(tmp_path)
    board.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {
        "rule_severities": {"footprint_symbol_mismatch": "ignore"}}}}), encoding="utf-8")
    staging = init(root, board, "parity-ignored")
    run_runner(staging, fake_cli(tmp_path))
    assert parity_result(staging)["status"] == "unknown"
    report, _ = bundle.compile_report(staging)
    assert report["gate_result"]["release_allowed"] is False
    gap = next(item for item in report["review_items"]
               if item["review_id"] == f"{PARITY_CHECK_ID}.ignored_rules")
    assert gap["blocking_level"] == "blocks_release" and "footprint_symbol_mismatch" in gap["message"]


def test_field_text_is_non_blocking_but_attribute_mismatch_blocks(tmp_path: Path) -> None:
    root, board = project(tmp_path)
    staging = init(root, board, "parity-classes")
    run_runner(staging, fake_cli(tmp_path, [FIELD_MISMATCH, DNP_MISMATCH]))
    levels = {item["review_id"].split(".")[3]: item["blocking_level"]
              for item in bundle.load(staging / "review_inputs.json")["review_items"]
              if item["review_id"].startswith(PARITY_CHECK_ID + ".")}
    assert levels == {"footprint_symbol_field_mismatch": "non_blocking",
                      "footprint_symbol_mismatch": "blocks_release"}
    report, _ = bundle.compile_report(staging)
    assert report["drc"]["warning_count"] == 0 and report["drc"]["schematic_parity_count"] == 2


@needs_kicad
def test_sub_sheets_are_bound_and_staged_at_their_relative_path(tmp_path: Path) -> None:
    root = tmp_path / "project"
    (root / "sheets").mkdir(parents=True)
    child = root / "sheets" / "child.kicad_sch"
    shutil.copyfile(FIXTURE / "parity.kicad_sch", child)
    top = root / "top.kicad_sch"
    # Real UUIDs: KiCad gives a sheet with an invalid one a random path on every export.
    top.write_text('(kicad_sch (version 20260306) (generator "eeschema") '
                   '(uuid "11111111-1111-4111-8111-111111111111") (lib_symbols) '
                   '(sheet (at 20 20) (size 20 10) (uuid "22222222-2222-4222-8222-222222222222") '
                   '(property "Sheetname" "child") '
                   '(property "Sheetfile" "sheets/child.kicad_sch")))\n', encoding="utf-8")
    board = root / "top.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (generator pcbnew))\n", encoding="utf-8")
    config = discover_parity(root, board)
    assert config["schematic_sheets"] == [{"path": "sheets/child.kicad_sch",
                                           "sha256": bundle.sha256(child)}]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    receipts, problems = stage_parity(root, config, scratch, "candidate")
    assert not problems
    assert [item["staged_as"] for item in receipts] == ["candidate.kicad_sch", "sheets/child.kicad_sch"]
    # A re-saved sub-sheet is the same circuit; a changed part value is not.
    child.write_text(child.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert parity_freshness(root, config) == (True, "")
    child.write_text(child.read_text(encoding="utf-8").replace('"10k"', '"1k"'), encoding="utf-8")
    assert parity_freshness(root, config) == (
        False, "schematic circuit changed after review initialization")


def test_sch_review_gate_override_is_reported_as_a_residual_risk(tmp_path: Path) -> None:
    """A schematic admitted past a skipped semantic review must never read as a clean pass."""
    root, active = project(tmp_path)
    override = root / ".kicad-auto" / "confirmations" / "sch-review-gate-overrides" / "o1.json"
    override.parent.mkdir(parents=True)
    override.write_text(json.dumps({
        "schema_version": "sch_review_gate_override.v3", "override_id": "o1",
        "reason": "不需要复核直接开始",
        "scope": {"check_id": "semantic.design_intent",
                  "reason_code": "semantic_review_declined_by_user"}}), encoding="utf-8")
    schematic = root / "parity.kicad_sch"
    candidate = workspace(root, active, {"schematic_path": str(schematic),
                                         "schematic_sha256": bundle.sha256(schematic),
                                         "sch_review_gate_override_path": str(override)})
    staging = init(root, candidate, "parity-override")
    run_runner(staging, fake_cli(tmp_path))
    report, _ = bundle.compile_report(staging)
    risks = [risk for risk in report["residual_risks"] if "o1" in risk]
    assert len(risks) == 1
    assert "semantic_review_declined_by_user" in risks[0] and "不需要复核直接开始" in risks[0]
