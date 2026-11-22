"""A schematic write is staged and judged before the file is touched."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.app import sch_edits
from kicad_auto_mcp.app.sch_edits import write_schematic
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.core.outcome import ReportEntry, ValidationReport
from kicad_auto_mcp.runtime.projection import write_response
from kicad_auto_mcp.sch.authoring import create_schematic_file

WIRE = [{"op": "add_wire", "arguments": {"start": [25.4, 25.4], "end": [50.8, 25.4]}}]


def _checks(fingerprint: str) -> dict:
    return {"fast_topology_fingerprint": fingerprint, "graph": {"counts": {}},
            "schema_version": "fast", "snapshot_ref": "x", "counts": {}, "findings": [],
            "acceptable": True}


@pytest.fixture
def schematic(tmp_path: Path) -> Path:
    path = tmp_path / "board.kicad_sch"
    create_schematic_file(path, "Write")
    return path


def test_a_write_commits_the_staged_copy(schematic: Path) -> None:
    before = file_sha256(schematic)
    outcome = write_schematic(schematic, WIRE, dry_run=False, preserve_topology=False)
    assert outcome.status == "committed"
    assert file_sha256(schematic) == outcome.after.state["schematic"] != before
    assert write_response(outcome, schematic, "test")["applied"] is True


def test_a_topology_change_is_refused_and_the_file_is_untouched(schematic: Path,
                                                                monkeypatch) -> None:
    fingerprints = iter(["before", "after"])
    monkeypatch.setattr(sch_edits, "fast_candidate_checks",
                        lambda _path: _checks(next(fingerprints)))
    monkeypatch.setattr(sch_edits, "fast_check_delta", lambda _b, _a: {"acceptable": True})
    before = schematic.read_bytes()
    outcome = write_schematic(schematic, WIRE, dry_run=False, preserve_topology=True)
    assert outcome.status == "rejected" and outcome.rejection.error_code == "topology_changed"
    assert schematic.read_bytes() == before
    wire = write_response(outcome, schematic, "test")
    assert wire["success"] is False and wire["error_code"] == "topology_changed"


def test_a_stale_snapshot_is_an_error(schematic: Path) -> None:
    with pytest.raises(KicadAutoError) as stale:
        write_schematic(schematic, WIRE, dry_run=False, preserve_topology=False,
                        expected_snapshot_ref="sha256:" + "0" * 64)
    assert stale.value.code == "stale_snapshot"


def test_missing_topology_evidence_refuses_the_write_as_unavailable(schematic, monkeypatch):
    class UnavailablePolicy:
        def report(self, *args):
            return ValidationReport(policy_id="test", entries={
                "topology": ReportEntry(requirement="required", status="unavailable"),
            })

    monkeypatch.setattr(sch_edits, "_policy", lambda *_: UnavailablePolicy())
    before = schematic.read_bytes()
    outcome = write_schematic(schematic, WIRE, dry_run=False, preserve_topology=True)
    wire = write_response(outcome, schematic, "test")
    assert wire["error_code"] == "validation_unavailable"
    assert wire["validation"]["verdict"] == "unavailable"
    assert schematic.read_bytes() == before
