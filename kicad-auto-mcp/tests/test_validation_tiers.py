import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.core import cli
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch import review
from kicad_auto_mcp.sch.sch_write_checks import (BASELINE_CHECK_CACHE, MILESTONE_RESULT_CACHE,
                                                cached_baseline_checks)
from kicad_auto_mcp.app.sch_edits import write_schematic
from kicad_auto_mcp.tools.verification_tools import validate_schematic_milestone


def _full_checks(path: Path) -> dict:
    return {
        "graph": {"counts": {"symbols": 0, "wires": 0, "labels": 0, "junctions": 0,
                             "no_connects": 0, "texts": 0, "rectangles": 0}},
        "netlist": {"success": True, "topology_fingerprint": "topology", "topology": {"nets": []}},
        "erc": {"success": True, "report": {"sheets": []}, "mapped": {"count": 0}},
        "static_checks": {"success": True, "findings": []},
        "presentation_lint": {"success": True, "findings": [],
                              "presentation_hard_constraints_ok": True},
    }


@pytest.mark.slow
def test_fast_write_does_not_run_full_candidate_checks(tmp_path: Path) -> None:
    schematic = tmp_path / "fast.kicad_sch"
    create_schematic_file(schematic, "Fast")

    with patch("kicad_auto_mcp.sch.sch_write_checks.full_candidate_checks") as full_checks:
        result = write_schematic(schematic, [{"op": "annotate_symbols"}], dry_run=True,
                                 preserve_topology=False)

    assert result.status == "no_change"
    assert result.detail["checks"]["validation_level"] == "fast"
    full_checks.assert_not_called()


def test_milestone_write_reuses_committed_baseline_until_project_changes(
    tmp_path: Path, monkeypatch,
) -> None:
    schematic = tmp_path / "milestone.kicad_sch"
    schematic.write_text("(kicad_sch (version 20260306))", encoding="utf-8")
    project = schematic.with_suffix(".kicad_pro")
    project.write_text('{"erc": {}}', encoding="utf-8")
    monkeypatch.setenv("KICAD_VERSION", "10.99")
    monkeypatch.setattr(review, "library_index_status",
                        lambda kind, path: {"library_index_hash": kind})
    table = tmp_path / "fp-lib-table"
    table.write_text('(fp_lib_table (lib (name "Local") (type "KiCad") '
                     '(uri "${KIPRJMOD}/Local.pretty")))', encoding="utf-8")
    (tmp_path / "Local.pretty").mkdir()

    def add_wire(y):
        return write_schematic(schematic, [{"op": "add_wire", "arguments": {
            "start": [25.4, y], "end": [50.8, y],
        }}], dry_run=False, preserve_topology=False, validation_level="milestone")

    with patch("kicad_auto_mcp.sch.sch_write_checks.full_candidate_checks",
               side_effect=_full_checks), \
         patch("kicad_auto_mcp.app.sch_edits.full_candidate_checks",
               side_effect=_full_checks):
        first = add_wire(25.4)
        second = add_wire(30.48)
        project.write_text('{"erc": {"rule_severities": {"pin_not_connected": "warning"}}}',
                           encoding="utf-8")
        third = add_wire(35.56)

    assert first.status == second.status == third.status == "committed"
    assert first.detail["checks"]["baseline_cache_hit"] is False
    assert second.detail["checks"]["baseline_cache_hit"] is True
    assert third.detail["checks"]["baseline_cache_hit"] is False


@pytest.mark.slow
def test_declared_milestone_runs_one_complete_check_and_caches_snapshot(tmp_path: Path) -> None:
    schematic = tmp_path / "final.kicad_sch"
    create_schematic_file(schematic, "Final")
    BASELINE_CHECK_CACHE.clear()
    MILESTONE_RESULT_CACHE.clear()

    with patch("kicad_auto_mcp.sch.sch_write_checks.full_candidate_checks",
               side_effect=lambda path: _full_checks(path)) as full_checks:
        result = validate_schematic_milestone(str(schematic), "final_publish")
        cached = validate_schematic_milestone(str(schematic), "final_publish")

    assert result["success"] is True
    assert result["milestone"] == "final_publish"
    assert result["baseline_cached"] is True
    assert result["cache_hit"] is False
    assert cached["cache_hit"] is True
    assert len(BASELINE_CHECK_CACHE) == 1
    full_checks.assert_called_once()


def test_validation_caches_rebind_project_inputs_and_read_editor_state_live(tmp_path, monkeypatch):
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text('(kicad_sch (symbol (lib_id "Local:R") '
                         '(property "Footprint" "Local:R")))', encoding="utf-8")
    project = schematic.with_suffix(".kicad_pro")
    project.write_text('{"erc": {"rule_severities": {"test": "ignore"}}}', encoding="utf-8")
    footprint_dir = tmp_path / "Local.pretty"
    footprint_dir.mkdir()
    footprint = footprint_dir / "R.kicad_mod"
    footprint.write_text('(footprint "R" (descr "one"))', encoding="utf-8")
    table = tmp_path / "fp-lib-table"
    table.write_text('(fp_lib_table (lib (name "Local") (type "KiCad") '
                     '(uri "${KIPRJMOD}/Local.pretty")))', encoding="utf-8")
    monkeypatch.setenv("KICAD_VERSION", "10.99")
    monkeypatch.setattr(review, "library_index_status",
                        lambda kind, path: {"library_index_hash": kind})

    def collect(path, *args):
        return {"snapshot": {"sha256": "immutable"},
                "graph": {"sheet_instances": [{"schematic_path": str(path)}]},
                "footprint": footprint.read_text(encoding="utf-8"),
                "project": project.read_text(encoding="utf-8"),
                "table": table.read_text(encoding="utf-8")}

    def full_checks(path):
        checks = _full_checks(path)
        checks["netlist"]["topology_fingerprint"] = json.dumps(collect(path), sort_keys=True)
        return checks

    monkeypatch.setattr(review, "_collect_review_evidence", collect)
    monkeypatch.setattr("kicad_auto_mcp.sch.sch_write_checks.full_candidate_checks", full_checks)

    def verify_recomputed():
        evidence = review.cached_review_evidence(schematic)
        milestone = validate_schematic_milestone(str(schematic), "critical_repair")
        assert milestone["success"] and milestone["cache_hit"] is False, milestone
        checks, hit = cached_baseline_checks(schematic)
        assert hit and json.loads(checks["netlist"]["topology_fingerprint"]) == collect(schematic)
        assert json.loads(milestone["topology_fingerprint"]) == collect(schematic)
        assert all(evidence[key] == value for key, value in collect(schematic).items())
        return evidence

    initial = verify_recomputed()
    assert initial["editor_state"]["gui_state_not_conflicting"]
    (tmp_path / f"~{schematic.name}.lck").touch()
    assert not review.cached_review_evidence(schematic)["editor_state"]["gui_state_not_conflicting"]

    project.write_text(project.read_text().replace("ignore", "error"), encoding="utf-8")
    verify_recomputed()
    table.write_text(table.read_text() + "\n", encoding="utf-8")
    verify_recomputed()
    prior = footprint.stat()
    footprint.write_text(footprint.read_text().replace("one", "two"), encoding="utf-8")
    os.utime(footprint, ns=(prior.st_atime_ns, prior.st_mtime_ns))
    verify_recomputed()


def test_native_erc_does_not_reuse_report_after_referenced_footprint_changes(
    tmp_path, monkeypatch,
):
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text('(kicad_sch (symbol (property "Footprint" "Local:R")))',
                         encoding="utf-8")
    (tmp_path / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "Local") (type "KiCad") (uri "${KIPRJMOD}/Local.pretty")))',
        encoding="utf-8")
    library = tmp_path / "Local.pretty"
    library.mkdir()
    footprint = library / "R.kicad_mod"
    footprint.write_text("one", encoding="utf-8")
    monkeypatch.setenv("KICAD_VERSION", "10.99")

    def run(stage, args, **kwargs):
        report = {"description": footprint.read_text(encoding="utf-8")}
        return _fake_cli([], report)(stage, args, **kwargs)

    monkeypatch.setattr(cli, "run_kicad_cli", run)
    assert cli.run_erc(schematic)["report"]["description"] == "one"
    footprint.write_text("two", encoding="utf-8")
    assert cli.run_erc(schematic)["report"]["description"] == "two"


@pytest.mark.slow
def test_netlist_and_erc_run_once_per_schematic_snapshot(tmp_path: Path) -> None:
    schematic = tmp_path / "snapshot.kicad_sch"
    create_schematic_file(schematic, "Snapshot")
    stages: list[str] = []
    original = cli.run_kicad_cli

    def counted(stage: str, args: list[str], **kwargs):
        stages.append(stage)
        return original(stage, args, **kwargs)

    with patch("kicad_auto_mcp.core.cli.run_kicad_cli", side_effect=counted):
        first = cli.generate_netlist(schematic)
        second = cli.generate_netlist(schematic)
        cli.run_erc(schematic)
        cli.run_erc(schematic)

        assert stages == ["netlist", "erc"]
        assert first == second
        # Independent tools must not be able to corrupt each other's view of the snapshot.
        assert first is not second
        first["topology"]["nets"].append({"name": "mutated", "nodes": []})
        assert cli.generate_netlist(schematic)["topology"] == second["topology"]

        schematic.write_text(schematic.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        cli.generate_netlist(schematic)

    assert stages == ["netlist", "erc", "netlist"]


def _fake_cli(stages: list[str], report: dict):
    """Stand in for kicad-cli: record the stage and write the report it was asked for."""
    def run(stage: str, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        stages.append(stage)
        output = Path(args[args.index("-o") + 1])
        output.write_text(json.dumps(report), encoding="utf-8")
        return subprocess.CompletedProcess([stage], 0, "", "")
    return run


@pytest.mark.kicad
def test_pcb_drc_runs_once_per_board_snapshot(tmp_path: Path) -> None:
    """A DRC is the most expensive kicad-cli call in a routing session (~6 s of process
    start plus board load) and a session reads the report several times over one
    unchanged board.  Reuse it until the board or its design rules actually change."""
    board = tmp_path / "cached.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108))", encoding="utf-8")
    stages: list[str] = []
    report = {"violations": [{"type": "clearance"}], "unconnected_items": []}
    cli._PCB_DRC_CACHE.clear()

    with patch("kicad_auto_mcp.core.cli.run_kicad_cli", side_effect=_fake_cli(stages, report)):
        first = cli.run_pcb_drc(board)
        second = cli.run_pcb_drc(board)
        assert stages == ["pcb_drc"]
        assert first == second

        # A changed board re-runs; so does a changed design-rule sidecar.
        board.write_text("(kicad_pcb (version 20240108) (net 0 \"\"))", encoding="utf-8")
        cli.run_pcb_drc(board)
        (tmp_path / "cached.kicad_dru").write_text("(version 1)", encoding="utf-8")
        cli.run_pcb_drc(board)

    assert stages == ["pcb_drc", "pcb_drc", "pcb_drc"]


@pytest.mark.parametrize(("suffix", "siblings", "sidecar", "content"), [
    # ERC severity classes and custom rules live in the project file.
    (".kicad_sch", None, ".kicad_pro", '{"erc": {}}'),
    # Custom DRC rules live outside the board file.
    (".kicad_pcb", (".kicad_pro", ".kicad_dru"), ".kicad_dru", "(version 1)"),
])
@pytest.mark.kicad
def test_snapshot_key_tracks_the_rule_sidecar(
        tmp_path: Path, suffix: str, siblings: tuple[str, ...] | None, sidecar: str,
        content: str) -> None:
    """A report bound only to the design file's bytes would survive a rule change that
    should invalidate it."""
    design = tmp_path / f"rules{suffix}"
    if suffix == ".kicad_sch":
        create_schematic_file(design, "Rules")
    else:
        design.write_text("(kicad_pcb (version 20240108))", encoding="utf-8")
    before = (cli.schematic_provider_cache_key(design) if siblings is None else
              cli._snapshot_key(design, siblings=siblings))
    (tmp_path / f"rules{sidecar}").write_text(content, encoding="utf-8")
    after = (cli.schematic_provider_cache_key(design) if siblings is None else
             cli._snapshot_key(design, siblings=siblings))

    assert before is not None and after is not None
    assert before[0] == after[0]
    assert before[1] != after[1]


def test_schematic_snapshot_key_tracks_every_sub_sheet(tmp_path: Path, monkeypatch) -> None:
    """Keyed on the root bytes alone, editing only a child sheet returned the parent's cached
    netlist and ERC, so every freshness check downstream compared against a stale circuit."""
    (tmp_path / "sheets").mkdir()
    child = tmp_path / "sheets" / "child.kicad_sch"
    child.write_text('(kicad_sch (sheet (property "Sheetfile" "leaf.kicad_sch")))', encoding="utf-8")
    leaf = tmp_path / "sheets" / "leaf.kicad_sch"
    leaf.write_text("(kicad_sch)", encoding="utf-8")
    top = tmp_path / "top.kicad_sch"
    top.write_text('(kicad_sch (sheet (property "Sheetfile" "sheets/child.kicad_sch")))',
                   encoding="utf-8")

    monkeypatch.setenv("KICAD_VERSION", "10.99")
    before = cli.schematic_provider_cache_key(top)
    leaf.write_text('(kicad_sch (symbol (lib_id "Device:R")))', encoding="utf-8")
    assert cli.schematic_provider_cache_key(top) != before


def test_snapshot_key_ignores_kicad_rewriting_the_project_file(tmp_path: Path) -> None:
    """KiCad rewrites the .kicad_pro on open; that must not cost another DRC/ERC run."""
    board = tmp_path / "rules.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108))", encoding="utf-8")
    project = tmp_path / "rules.kicad_pro"
    project.write_text('{"meta": {"filename": "rules.kicad_pro"}, "board": {"a": 1}}',
                       encoding="utf-8")
    before = cli._snapshot_key(board)
    project.write_text('{\n  "board": {\n    "a": 1\n  },\n  "meta": {\n    "filename": "x.kicad_pro"\n  }\n}\n',
                       encoding="utf-8")
    assert cli._snapshot_key(board) == before
    project.write_text('{"meta": {}, "board": {"a": 2}}', encoding="utf-8")
    assert cli._snapshot_key(board) != before
