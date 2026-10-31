"""Superseded / source-unverified confirmations cannot justify reopen or connectivity changes.

Regression for sc035hgs J1: a reopen reason cited an "already user-confirmed" map whose pin text
was a wrong model transcription, and reverted a correct fix.
"""

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.sch.confirmation_rules import value_sha256
from kicad_auto_mcp.runtime.generation_preflight import _confirmation_state
from kicad_auto_mcp.runtime.generation_workflow import (WorkflowGateError, begin_workflow, complete_phase,
                                                reopen_phase, workflow_state_path)
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.tools.verification_tools import _contract_confirmation_findings
from workflow_fixtures import gate_valid_content


WRONG_MAP = "1 GND; 2 SDA; 3 SCL; 4 GND; 5 RESET; 6 3V3"


def _item(identifier: str, **extra: object) -> dict:
    return {"confirmation_id": identifier, "input_hash": f"sha256:{identifier}",
            "status": "decided", "blocking_level": "blocks_generation", "objects": ["J1"],
            "decision": {"option_id": "use_official_map"},
            "options": [{"option_id": "use_official_map", "label": "Use official map"}],
            **extra}


def _queue(root: Path, *items: dict) -> None:
    path = root / ".kicad-auto" / "confirmations" / "items.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": "confirmation_queue.v1", "items": list(items)}),
                    encoding="utf-8")


def _sc035hgs_queue(root: Path) -> None:
    wrong = _item("conf.j1-map", superseded_by="conf.j1-map-fix", status="superseded",
                  evidence={"candidate_map": WRONG_MAP, "official_source": "https://x.invalid"})
    fixed = _item("conf.j1-map-fix", supersedes=["conf.j1-map"])
    unverified = _item("conf.j1-unchecked",
                       evidence={"candidate_map": WRONG_MAP, "official_source": "https://x.invalid"})
    _queue(root, wrong, fixed, unverified)


def _artifact(root: Path, schematic: Path, kind: str) -> dict[str, str]:
    state = json.loads(workflow_state_path(schematic).read_text(encoding="utf-8"))
    path = Path(state["generation_staging"]) / "workflow-artifacts" / f"{kind}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(gate_valid_content(kind, state)) + "\n", encoding="utf-8")
    return {"kind": kind, "path": str(path), "sha256": file_sha256(path)}


def _connectivity_token(root: Path) -> tuple[Path, str]:
    schematic = root / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    staging = root / ".kicad-auto" / "staging" / "gen-cite"
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(json.dumps({
        "schema_version": "sch_generation_handoff.v1", "generation_id": "gen-cite",
        "project": {"project_root": "../../..", "schematic_path": schematic.name},
    }) + "\n", encoding="utf-8")
    token = begin_workflow(schematic, "gen-cite", staging)["phase_token"]
    for kinds in (("requirements_receipt",), ("source_mpn_evidence_receipt",),
                  ("library_contract_receipt",), ("topology_write_receipt", "topology_spec")):
        token = complete_phase(schematic, token,
                               [_artifact(root, schematic, kind) for kind in kinds])["phase_token"]
    return schematic, token


def test_reopen_rejects_uncited_superseded_and_unverified_confirmations(tmp_path: Path) -> None:
    _sc035hgs_queue(tmp_path)
    schematic, token = _connectivity_token(tmp_path)

    with pytest.raises(WorkflowGateError, match="cites no confirmation_id"):
        reopen_phase(schematic, token, "topology_write",
                     "Correct J1 pins to the already user-confirmed camera-subboard map")
    with pytest.raises(WorkflowGateError, match="superseded by conf.j1-map-fix"):
        reopen_phase(schematic, token, "topology_write", "apply conf.j1-map pin text")
    with pytest.raises(WorkflowGateError, match="not checked against the cited source"):
        reopen_phase(schematic, token, "topology_write", "J1 map",
                     confirmation_ids=["conf.j1-unchecked"])
    with pytest.raises(WorkflowGateError, match="not in the confirmation queue"):
        reopen_phase(schematic, token, "topology_write", "per conf.unknown.")

    reopened = reopen_phase(schematic, token, "topology_write",
                            "Apply user-confirmed conf.j1-map-fix (official sources map).")
    assert reopened["reopened"]["cited_confirmation_ids"] == ["conf.j1-map-fix"]


def test_connectivity_contract_citations_are_checked(tmp_path: Path) -> None:
    _sc035hgs_queue(tmp_path)
    schematic = tmp_path / "board.kicad_sch"
    contract = {"required_pins": [
        {"reference": "J1", "pin": "6", "net": "GND", "confirmation_id": "conf.j1-map-fix"},
        {"reference": "J1", "pin": "1", "net": "3V3", "rationale": "see conf.j1-map"},
    ]}
    findings = _contract_confirmation_findings(schematic, contract)
    assert [(item["code"], item["confirmation_id"]) for item in findings] == [
        ("confirmation_superseded", "conf.j1-map")]
    assert findings[0]["effective_confirmation_id"] == "conf.j1-map-fix"
    assert findings[0]["blocking"] is True
    assert _contract_confirmation_findings(schematic, {"required_pins": []}) == []


def test_verified_transcription_is_citable(tmp_path: Path) -> None:
    item = _item("conf.j1-checked",
                 evidence={"candidate_map": WRONG_MAP, "official_source": "https://x.invalid"},
                 transcription_checks={"candidate_map": {
                     "status": "verified", "table_sha256": value_sha256(WRONG_MAP)}})
    _queue(tmp_path, item)
    assert _contract_confirmation_findings(
        tmp_path / "board.kicad_sch", {"note": "conf.j1-checked"}) == []


def test_preflight_ignores_superseded_open_items_and_reports_unverified(tmp_path: Path) -> None:
    open_old = _item("conf.old", status="open", decision=None, superseded_by="conf.new")
    _queue(tmp_path, open_old, _item("conf.new", supersedes=["conf.old"]),
           _item("conf.raw", evidence={"pin_map": WRONG_MAP, "official_source": "x"}))
    check = _confirmation_state(tmp_path)
    assert check["passed"] is True
    assert check["superseded_confirmation_ids"] == {"conf.old": "conf.new"}
    assert check["unverified_transcriptions"] == {"conf.raw": {"pin_map": "unverified"}}

    _queue(tmp_path, _item("conf.old", superseded_by="conf.missing"))
    check = _confirmation_state(tmp_path)
    assert (check["passed"], check["reason"]) == (False, "invalid_confirmation_queue")
