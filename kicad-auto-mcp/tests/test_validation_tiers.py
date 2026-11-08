import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.core import cli
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.sch_write_checks import BASELINE_CHECK_CACHE, MILESTONE_RESULT_CACHE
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


@pytest.mark.slow
def test_milestone_write_reuses_hash_bound_baseline(tmp_path: Path) -> None:
    schematic = tmp_path / "milestone.kicad_sch"
    create_schematic_file(schematic, "Milestone")
    BASELINE_CHECK_CACHE.clear()

    with patch("kicad_auto_mcp.sch.sch_write_checks.full_candidate_checks",
               side_effect=lambda path: _full_checks(path)) as full_checks, \
         patch("kicad_auto_mcp.app.sch_edits.full_candidate_checks",
               side_effect=lambda path: full_checks(path)):
        first = write_schematic(schematic, [{"op": "annotate_symbols"}], dry_run=True,
                                preserve_topology=False, validation_level="milestone")
        second = write_schematic(schematic, [{"op": "annotate_symbols"}], dry_run=True,
                                 preserve_topology=False, validation_level="milestone")

    assert (first.status, second.status) == ("no_change", "no_change")
    assert first.detail["checks"]["baseline_cache_hit"] is False
    assert second.detail["checks"]["baseline_cache_hit"] is True
    assert full_checks.call_count == 3


@pytest.mark.slow
def test_declared_milestone_runs_one_complete_check_and_caches_snapshot(tmp_path: Path) -> None:
    schematic = tmp_path / "final.kicad_sch"
    create_schematic_file(schematic, "Final")
    BASELINE_CHECK_CACHE.clear()
    MILESTONE_RESULT_CACHE.clear()

    with patch("kicad_auto_mcp.tools.verification_tools.full_candidate_checks",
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
    kwargs = {} if siblings is None else {"siblings": siblings}

    before = cli._snapshot_key(design, **kwargs)
    (tmp_path / f"rules{sidecar}").write_text(content, encoding="utf-8")
    after = cli._snapshot_key(design, **kwargs)

    assert before is not None and after is not None
    assert before[0] == after[0]
    assert before[1] != after[1]


def test_schematic_snapshot_key_tracks_every_sub_sheet(tmp_path: Path) -> None:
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

    before = cli._snapshot_key(top, hierarchy=True)
    leaf.write_text('(kicad_sch (symbol (lib_id "Device:R")))', encoding="utf-8")
    assert cli._snapshot_key(top, hierarchy=True) != before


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
