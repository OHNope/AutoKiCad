import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.connectivity import ConnectivityContractError
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.app.sch_workflow import (
    ALLOWED_API_IDS,
    WorkflowGateError,
    workflow_state_path,
    begin_workflow,
    classify_workflow_state,
    complete_phase,
    phase_contract,
    record_failure,
    reopen_phase,
    resume_after_diagnosis,
    resume_workflow,
)
from kicad_auto_mcp.pcb.project_init import initialize_project_git_repository
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.presentation_tools import (apply_presentation_transaction,
                                                     apply_topology_preserving_local_routing_transaction,
                                                     create_schematic_block,
                                                     reflow_schematic_blocks,
                                                     validate_schematic_block_layout)
from kicad_auto_mcp.tools.schematic_authoring_tools import add_schematic_symbol
from kicad_auto_mcp.tools.schematic_label_tools import (add_no_connect, add_schematic_wire,
                                                        batch_add_standard_power_symbols)
from kicad_auto_mcp.server import mcp
from kicad_auto_mcp.app.sch_workflow import persist_generation_artifact
from kicad_auto_mcp.tools.verification_tools import (_validate_power_flags_only, close_power_flags,
                                                     commit_connectivity_gate,
                                                     finalize_schematic_verification,
                                                     precheck_power_flags,
                                                     prepare_connectivity_contract,
                                                     validate_connectivity_contract,
                                                     validate_schematic_functional_block_connectivity)
from kicad_auto_mcp.tools.workflow_tools import (complete_schematic_generation_phase,
                                                 rebind_semantic_handoff,
                                                 validate_and_publish_semantic_handoff,
                                                 validate_existing_semantic_handoff)
from kicad_auto_mcp.core.models import WriteResult
from kicad_auto_mcp.core.hash_utils import file_sha256
from workflow_fixtures import gate_valid_content

# The final verifier's own checks, isolated from the evidence-closure audit (covered separately).
_READY_HANDOFF = {"schema_version": "sch_semantic_analysis_handoff.v1", "state": "ready",
                  "coverage": {"status": "complete", "readiness": {"schematic_ready": True}}}


def _passing_evidence_closure(path, handoff, workflow_state, **_):
    return {"schema_version": "evidence_closure_receipt.v1", "status": "passed",
            "gate_passed": True, "semantic_handoff": {"path": str(handoff)},
            "failure_reasons": []}



def _artifact(root: Path, kind: str, value: object | None = None) -> dict[str, str]:
    state_path = workflow_state_path(root / "board.kicad_sch")
    if not state_path.is_file():
        candidates = list((root / ".kicad-auto" / "generation-workflows").glob("*.json"))
        state_path = candidates[0] if len(candidates) == 1 else state_path
    state = json.loads(state_path.read_text(encoding="utf-8"))
    artifact_root = Path(state["generation_staging"]) / "workflow-artifacts"
    artifact_root.mkdir(parents=True, exist_ok=True)
    path = artifact_root / f"{kind}.json"
    path.write_text(json.dumps(value or gate_valid_content(kind, state)) + "\n", encoding="utf-8")
    return {
        "kind": kind,
        "path": str(path),
        "sha256": file_sha256(path),
    }


def _begin_workflow(schematic: Path, generation_id: str) -> dict[str, object]:
    staging = schematic.parent / ".kicad-auto" / "staging" / generation_id
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(json.dumps({
        "schema_version": "sch_generation_handoff.v1",
        "generation_id": generation_id,
        "project": {"project_root": "../../..", "schematic_path": schematic.name},
    }) + "\n", encoding="utf-8")
    return begin_workflow(schematic, generation_id, staging)


def test_workflow_refuses_to_begin_on_a_missing_schematic(tmp_path: Path) -> None:
    # 2026-10-20: a workflow begun before create_schematic could never write its topology,
    # because every phase gates create_schematic.
    with pytest.raises(WorkflowGateError, match="schematic_missing"):
        _begin_workflow(tmp_path / "board.kicad_sch", "gen-missing")


def test_phase_completion_computes_omitted_artifact_sha256(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic\n", encoding="utf-8")
    started = _begin_workflow(schematic, "gen-server-hash")
    artifact = _artifact(tmp_path, "requirements_receipt")

    advanced = complete_phase(
        schematic,
        str(started["phase_token"]),
        [{"kind": artifact["kind"], "path": artifact["path"]}],
    )

    bound = advanced["receipts"][0]["output_snapshot"]["artifacts"][0]
    assert bound["sha256"] == artifact["sha256"]


def test_published_workflow_keeps_a_valid_receipt_chain(tmp_path: Path) -> None:
    """Publishing renames staging into the generation; the chain must still verify as complete."""
    from kicad_auto_mcp.app.sch_workflow import PHASES, REQUIRED_OUTPUT_KINDS

    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic\n", encoding="utf-8")
    token = str(_begin_workflow(schematic, "gen-published")["phase_token"])
    for phase in PHASES[:-1]:
        token = str(complete_phase(schematic, token, [
            _artifact(tmp_path, kind) for kind in sorted(REQUIRED_OUTPUT_KINDS[phase])
        ])["phase_token"])
    published = tmp_path / ".kicad-auto" / "generations" / "gen-published"
    published.parent.mkdir(parents=True)
    (tmp_path / ".kicad-auto" / "staging" / "gen-published").rename(published)
    complete_phase(schematic, token, [
        {"kind": "published_handoff", "path": str(published / "handoff_manifest.json")},
    ])

    state = classify_workflow_state(schematic)
    assert state["classification"] == "complete", state["errors"]
    assert state["chain_valid"] is True


def test_library_contract_exposes_expanded_callable_tool_ids(tmp_path: Path) -> None:
    """Capability labels remain stable, while callers receive callable tool IDs."""
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic\n", encoding="utf-8")
    started = _begin_workflow(schematic, "gen-library-tools")
    advanced = complete_phase(
        schematic,
        str(started["phase_token"]),
        [_artifact(tmp_path, "requirements_receipt")],
    )
    advanced = complete_phase(
        schematic,
        str(advanced["phase_token"]),
        [_artifact(tmp_path, "source_mpn_evidence_receipt")],
    )

    contract = phase_contract(schematic)

    assert contract["phase"] == "library_contract"
    assert "library_resolution" in contract["allowed_api_ids"]
    assert "search_symbols" in contract["allowed_tool_ids"]
    assert "library_resolution" not in contract["allowed_tool_ids"]


def test_semantic_presentation_compiler_and_supported_tools_are_registered() -> None:
    tools = asyncio.run(mcp.list_tools())
    local_routing = next(
        tool for tool in tools
        if tool.name == "apply_topology_preserving_local_routing_transaction"
    )
    apply_presentation = next(
        tool for tool in tools if tool.name == "apply_presentation_transaction"
    )
    assert "plan_id" in apply_presentation.inputSchema["properties"]
    assert "plan_token" not in apply_presentation.inputSchema["properties"]
    assert local_routing.inputSchema["properties"]["dry_run"]["default"] is True
    assert {"expected_snapshot_sha256", "plan_id"} <= set(local_routing.inputSchema["properties"])


def _advance_to_connectivity(schematic: Path, root: Path) -> str:
    state = _begin_workflow(schematic, "gen-test")
    token = state["phase_token"]
    for kinds in (
        ("requirements_receipt",),
        ("source_mpn_evidence_receipt",),
        ("library_contract_receipt",),
        ("topology_write_receipt", "topology_spec"),
    ):
        state = complete_phase(schematic, token, [_artifact(root, kind) for kind in kinds])
        token = state["phase_token"]
    assert state["phase"] == "connectivity_contract"
    return token


def _advance_to_connectivity_with_contract(
    schematic: Path, root: Path, contract: dict[str, object],
) -> tuple[str, str, Path]:
    state = _begin_workflow(schematic, "gen-contract")
    token = state["phase_token"]
    for kind in (
        "requirements_receipt", "source_mpn_evidence_receipt", "library_contract_receipt",
    ):
        state = complete_phase(schematic, token, [_artifact(root, kind)])
        token = state["phase_token"]
    contract_path = root / "connectivity_contract.json"
    contract_path.write_text(json.dumps(contract) + "\n", encoding="utf-8")
    state = complete_phase(schematic, token, [
        _artifact(root, "topology_write_receipt"),
        _artifact(root, "topology_spec"),
    ])
    contract_sha = file_sha256(contract_path)
    prepared = persist_generation_artifact(
        schematic, "connectivity_preparation_receipt", {
            "schema_version": "connectivity_preparation_receipt.v1",
            "schematic_path": str(schematic.resolve()),
            "schematic_sha256": file_sha256(schematic),
            "contract_path": str(contract_path),
            "contract_sha256": contract_sha,
            "contract_schema_version": contract.get("schema_version"),
            "topology_fingerprint": "topology-prepared",
            "findings": [],
            "status": "passed",
        },
    )
    receipt_id = prepared["sha256"]
    return state["phase_token"], receipt_id, contract_path


def _typed_manifest() -> dict[str, object]:
    return {
        "schema_version": "connectivity_contract.v1",
        "ground_net": "GND",
        "power_rails": ["VIN"],
        "functional_blocks": [],
        "required_block_kinds": [],
        "devices": [],
        "decoupling_capacitors": [],
        "required_pins": [],
        "power_flags": [],
    }


def _advance_to_topology_write(schematic: Path, root: Path) -> str:
    state = _begin_workflow(schematic, "gen-block")
    token = state["phase_token"]
    for kind in (
        "requirements_receipt",
        "source_mpn_evidence_receipt",
        "library_contract_receipt",
    ):
        state = complete_phase(schematic, token, [_artifact(root, kind)])
        token = state["phase_token"]
    assert state["phase"] == "topology_write"
    return token


def test_phase_tokens_rotate_and_stale_token_is_rejected(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    started = _begin_workflow(schematic, "gen-one")
    advanced = complete_phase(
        schematic, started["phase_token"], [_artifact(tmp_path, "requirements_receipt")],
    )

    assert advanced["phase"] == "source_mpn_evidence"
    with pytest.raises(WorkflowGateError, match="stale or invalid"):
        complete_phase(
            schematic, started["phase_token"],
            [_artifact(tmp_path, "source_mpn_evidence_receipt")],
        )


def test_workflow_requires_and_binds_one_canonical_generation_staging(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")

    with pytest.raises(WorkflowGateError, match="bundle.py init"):
        begin_workflow(schematic, "gen-canonical")
    with pytest.raises(WorkflowGateError, match="gen-<id>"):
        begin_workflow(schematic, "canonical")

    started = _begin_workflow(schematic, "gen-canonical")
    staging = tmp_path / ".kicad-auto/staging/gen-canonical"
    assert started["generation_staging"] == str(staging.resolve())

    persisted = persist_generation_artifact(
        schematic, "requirements_receipt", {"status": "passed"},
    )
    assert Path(persisted["path"]).parent == staging / "workflow-artifacts"

    outside = tmp_path / "outside.json"
    outside.write_text("{}\n", encoding="utf-8")
    with pytest.raises(WorkflowGateError, match="canonical generation staging"):
        complete_phase(schematic, started["phase_token"], [{
            "kind": "requirements_receipt",
            "path": str(outside),
            "sha256": file_sha256(outside),
        }])


def test_resume_fails_closed_when_bound_staging_manifest_disappears(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    started = _begin_workflow(schematic, "gen-resume-staging")
    manifest = Path(started["generation_staging"]) / "handoff_manifest.json"
    manifest.unlink()

    classification = classify_workflow_state(schematic)

    assert classification["classification"] == "corrupt"
    assert any("bundle.py init" in error for error in classification["errors"])
    with pytest.raises(WorkflowGateError, match="cannot be resumed"):
        resume_workflow(schematic)


def test_explicit_staging_supports_schematic_below_project_root(tmp_path: Path) -> None:
    schematic = tmp_path / "hardware" / "board.kicad_sch"
    schematic.parent.mkdir()
    schematic.write_text("schematic", encoding="utf-8")
    staging = tmp_path / ".kicad-auto/staging/gen-nested"
    staging.mkdir(parents=True)
    (staging / "handoff_manifest.json").write_text(json.dumps({
        "schema_version": "sch_generation_handoff.v1",
        "generation_id": "gen-nested",
        "project": {"project_root": "../../..", "schematic_path": "hardware/board.kicad_sch"},
    }) + "\n", encoding="utf-8")

    started = begin_workflow(schematic, "gen-nested", staging)

    assert started["generation_staging"] == str(staging.resolve())


def test_symbol_deletion_is_a_phase_gated_topology_edit(tmp_path: Path) -> None:
    from kicad_auto_mcp.app.sch_workflow import authorize
    from kicad_auto_mcp.tools.schematic_label_tools import batch_delete_schematic_symbols

    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_connectivity(schematic, tmp_path)

    # Outside topology_write a managed workflow refuses the delete before touching the file.
    refused = batch_delete_schematic_symbols(
        str(schematic), [{"kind": "symbol", "reference": "#PWR001"}], phase_token=token,
    )
    assert refused["success"] is False
    assert schematic.read_text(encoding="utf-8") == "schematic"

    # sc035hgs J1 fix: the wrong power symbol on a connector pin must be removable in topology_write.
    reopened = reopen_phase(schematic, token, "topology_write", "swap J1 power pins")
    authorize(schematic, reopened["phase_token"], "batch_delete_schematic_symbols",
              {"topology_write"})


def test_connectivity_prepares_once_then_commits_and_closes_by_receipt(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_connectivity(schematic, tmp_path)
    contract = tmp_path / "connectivity_contract.json"
    contract.write_text(json.dumps(_typed_manifest()) + "\n", encoding="utf-8")
    contract_sha = file_sha256(contract)
    aggregate = {
        "success": True,
        "schema_version": "connectivity_contract_validation.v1",
        "findings": [],
        "counts": {},
        "functional_block_results": [],
        "topology_fingerprint": "topology-prepared",
    }
    local = {
        "success": True,
        "schema_version": "local_connection_contract_validation.v1",
        "findings": [],
        "counts": {},
        "waived": [],
    }
    power = {
        "success": True,
        "schema_version": "power_flag_contract_validation.v1",
        "findings": [],
        "topology_fingerprint": "topology-with-flags",
    }

    with (
        patch(
            "kicad_auto_mcp.tools.verification_tools._validate_connectivity_contract_evidence",
            return_value=(aggregate, {}),
        ) as aggregate_validator,
        patch("kicad_auto_mcp.tools.verification_tools.local_connection_findings", return_value=local),
        patch(
            "kicad_auto_mcp.tools.verification_tools.static_schematic_checks",
            return_value={"success": True, "findings": []},
        ),
        patch("kicad_auto_mcp.tools.verification_tools._validate_power_flags_only",
              return_value=power) as power_validator,
    ):
        prepared = prepare_connectivity_contract(
            str(schematic), str(contract), contract_sha,
        )
        committed = commit_connectivity_gate(
            str(schematic), prepared["receipt_id"], token,
        )
        prechecked = precheck_power_flags(
            str(schematic), prepared["receipt_id"], committed["phase_token"],
        )
        closed = close_power_flags(
            str(schematic), prepared["receipt_id"], committed["phase_token"],
        )

    assert prepared["prepared"] is True
    assert committed["next_phase"] == "power_flags"
    assert prechecked["precheck_passed"] is True
    assert prechecked["workflow_advanced"] is False
    assert "next_phase" not in prechecked
    assert closed["next_phase"] == "semantic_analysis"
    assert closed["cache_hit"] is True
    assert aggregate_validator.call_count == 1
    assert power_validator.call_count == 1
    committed_receipt = json.loads(
        Path(committed["receipt"]["path"]).read_text(encoding="utf-8")
    )
    assert committed_receipt["preparation_receipt_id"] == prepared["receipt_id"]


def test_power_flag_close_revalidates_when_snapshot_changes_after_precheck(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token, receipt_id, _ = _advance_to_connectivity_with_contract(
        schematic, tmp_path, _typed_manifest(),
    )
    power = {
        "success": True,
        "schema_version": "power_flag_contract_validation.v1",
        "findings": [],
        "topology_fingerprint": "topology-with-flags",
    }

    with (patch("kicad_auto_mcp.tools.verification_tools.validate_connectivity_contract",
                return_value={"success": True, "findings": [],
                              "functional_block_results": [],
                              "topology_fingerprint": "topology-prepared"}),
          patch("kicad_auto_mcp.tools.verification_tools._validate_power_flags_only",
                return_value=power) as power_validator,
          patch("kicad_auto_mcp.tools.verification_tools.static_schematic_checks",
                return_value={"success": True, "findings": []})):
        committed = commit_connectivity_gate(
            str(schematic), receipt_id, token,
        )
        precheck_power_flags(str(schematic), receipt_id, committed["phase_token"])
        schematic.write_text("schematic changed", encoding="utf-8")
        closed = close_power_flags(str(schematic), receipt_id, committed["phase_token"])

    assert closed["gate_passed"] is True
    assert closed["cache_hit"] is False
    assert power_validator.call_count == 2


def test_power_flag_cache_fails_closed_when_contract_changes_after_precheck(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token, receipt_id, contract_path = _advance_to_connectivity_with_contract(
        schematic, tmp_path, _typed_manifest(),
    )
    power = {"success": True, "findings": [], "topology_fingerprint": "topology"}

    with (patch("kicad_auto_mcp.tools.verification_tools.validate_connectivity_contract",
                return_value={"success": True, "findings": [],
                              "functional_block_results": [],
                              "topology_fingerprint": "topology"}),
          patch("kicad_auto_mcp.tools.verification_tools._validate_power_flags_only",
                return_value=power) as power_validator,
          patch("kicad_auto_mcp.tools.verification_tools.static_schematic_checks",
                return_value={"success": True, "findings": []})):
        committed = commit_connectivity_gate(
            str(schematic), receipt_id, token,
        )
        precheck_power_flags(str(schematic), receipt_id, committed["phase_token"])
        contract_path.write_text(json.dumps({**_typed_manifest(), "power_rails": ["VOUT"]}) + "\n",
                                 encoding="utf-8")
        closed = close_power_flags(str(schematic), receipt_id, committed["phase_token"])

    assert closed["success"] is False
    assert "contract" in closed["message"]
    assert power_validator.call_count == 1


def test_power_flag_gate_surfaces_undriven_ground_candidate(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    pin_ref = {
        "kind": "pin",
        "schematic_path": str(schematic),
        "locator": {"reference": "J1", "pin_number": "4"},
    }
    pins = [
        {"reference": "#PWR008", "number": "1", "type": "power_in",
         "uuid": "pin-gnd", "mcp_ref": {**pin_ref, "locator": {
             "reference": "#PWR008", "pin_number": "1",
         }}},
        {"reference": "J1", "number": "4", "type": "passive",
         "uuid": "pin-j1-4", "mcp_ref": pin_ref},
    ]
    topology = {"nets": [{"name": "GND", "nodes": [
        {"reference": "#PWR008", "pin": "1"},
        {"reference": "J1", "pin": "4"},
    ]}]}
    graph = {"symbols": [{
        "reference": "#PWR008", "lib_id": "power:GND", "uuid": "symbol-gnd",
    }]}
    erc = {"success": True, "report": {"sheets": [{"path": "/", "violations": [{
        "type": "power_pin_not_driven",
        "severity": "error",
        "description": "Input Power pin not driven by any Output Power pins #PWR008 / GND",
        "items": [{"uuid": "symbol-gnd"}],
    }]}]}}
    with (
        patch("kicad_auto_mcp.tools.verification_tools.cli_netlist", return_value={
            "success": True, "topology": topology, "topology_fingerprint": "topology-1",
        }),
        patch("kicad_auto_mcp.tools.verification_tools.list_pin_locations", return_value=pins),
        patch("kicad_auto_mcp.tools.verification_tools.read_graph", return_value=graph),
        patch("kicad_auto_mcp.tools.verification_tools.power_flag_rails", return_value={}),
        patch("kicad_auto_mcp.tools.verification_tools.cli_erc", return_value=erc),
    ):
        result = _validate_power_flags_only(schematic, {"power_flags": []})

    assert result["success"] is False
    candidate, = result["missing_power_flag_candidates"]
    assert candidate["rail"] == "GND"
    assert candidate["candidate_source_objects"] == [{"mcp_ref": pin_ref}]
    assert [item["type"] for item in candidate["erc_violations"]] == ["power_pin_not_driven"]


def test_connectivity_commit_rejects_stale_preparation_snapshot(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_connectivity(schematic, tmp_path)
    contract = tmp_path / "connectivity_contract.json"
    contract.write_text(json.dumps(_typed_manifest()) + "\n", encoding="utf-8")
    contract_sha = file_sha256(contract)
    aggregate = {
        "success": True,
        "schema_version": "connectivity_contract_validation.v1",
        "findings": [],
        "counts": {},
        "functional_block_results": [],
        "topology_fingerprint": "topology-prepared",
    }
    with (
        patch(
            "kicad_auto_mcp.tools.verification_tools._validate_connectivity_contract_evidence",
            return_value=(aggregate, {}),
        ),
        patch("kicad_auto_mcp.tools.verification_tools.local_connection_findings", return_value={
            "success": True,
            "schema_version": "local_connection_contract_validation.v1",
            "findings": [],
            "counts": {},
            "waived": [],
        }),
    ):
        prepared = prepare_connectivity_contract(
            str(schematic), str(contract), contract_sha,
        )
    schematic.write_text("changed", encoding="utf-8")

    committed = commit_connectivity_gate(
        str(schematic), prepared["receipt_id"], token,
    )

    assert committed["success"] is False
    assert "stale" in committed["message"]


def test_connectivity_prepare_rejects_schema_before_graph_validation(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    manifest = _typed_manifest()
    manifest.pop("devices")
    contract = tmp_path / "connectivity_contract.json"
    contract.write_text(json.dumps(manifest) + "\n", encoding="utf-8")
    contract_sha = file_sha256(contract)

    with patch(
        "kicad_auto_mcp.tools.verification_tools._validate_connectivity_contract_evidence"
    ) as aggregate:
        result = prepare_connectivity_contract(
            str(schematic), str(contract), contract_sha,
        )

    assert result["success"] is False
    assert result["failure_reasons"][0]["failure_type"] == "schema"
    assert result["failure_reasons"][0]["conflicting_path"] == "/devices"
    aggregate.assert_not_called()


def test_topology_phase_can_be_reopened_for_hash_bound_repair(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_connectivity(schematic, tmp_path)
    state_path = workflow_state_path(schematic)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["failure_budget"]["classes"]["batch_symbol_preflight"] = {
        "phase": "topology_write", "input_digest": "old-input", "count": 1,
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")

    reopened = reopen_phase(schematic, token, "topology_write", "repair EN and IO0")

    assert reopened["phase"] == "topology_write"
    assert reopened["sequence"] == 3
    assert [receipt["phase"] for receipt in reopened["receipts"]] == [
        "requirements", "source_mpn_evidence", "library_contract",
    ]
    assert {"add_schematic_wire", "add_schematic_net_label"}.issubset(
        reopened["allowed_api_ids"]
    )
    assert reopened["phase_token"] != token
    assert reopened["reopened"]["discarded_receipt_count"] == 1
    assert reopened["reopened"]["discarded_failure_class_count"] == 1
    assert reopened["failure_budget"]["classes"] == {}
    with pytest.raises(WorkflowGateError, match="stale or invalid"):
        complete_phase(
            schematic, token,
            [_artifact(tmp_path, "topology_write_receipt"), _artifact(tmp_path, "topology_spec")],
        )


def test_declared_pwr_flag_may_be_placed_inside_the_topology_snapshot(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    started = _begin_workflow(schematic, "gen-flag-phase")

    early = add_schematic_symbol(
        str(schematic), "power:PWR_FLAG", "#FLG01",
        phase_token=str(started["phase_token"]),
    )
    token = str(started["phase_token"])
    for kind in (
        "requirements_receipt", "source_mpn_evidence_receipt", "library_contract_receipt",
    ):
        state = complete_phase(schematic, token, [_artifact(tmp_path, kind)])
        token = str(state["phase_token"])
    assert state["phase"] == "topology_write"
    in_topology = add_schematic_symbol(
        str(schematic), "power:PWR_FLAG", "#FLG01", phase_token=token,
    )

    assert early.success is False
    assert "not allowed in phase requirements" in str(early.message)
    # The phase guard now passes during topology_write, so the contract's declared flags can live
    # in the same snapshot the connectivity gate is prepared against; only the typed intent is
    # still missing here.
    assert in_topology.success is False
    assert "typed power_flag_intent" in str(in_topology.message)


def test_library_contract_can_be_reopened_to_refresh_expired_receipts(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_topology_write(schematic, tmp_path)

    reopened = reopen_phase(
        schematic, token, "library_contract", "refresh expired footprint resolution receipts",
    )

    assert reopened["phase"] == "library_contract"
    assert reopened["sequence"] == 2
    assert [receipt["phase"] for receipt in reopened["receipts"]] == [
        "requirements", "source_mpn_evidence",
    ]
    assert "library_resolution" in reopened["allowed_api_ids"]
    assert reopened["phase_token"] != token
    assert reopened["reopened"]["discarded_receipt_count"] == 1


def test_library_contract_reopen_rejects_partial_topology_changes(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_topology_write(schematic, tmp_path)
    schematic.write_text("schematic with partial topology", encoding="utf-8")

    with pytest.raises(WorkflowGateError, match="after schematic changes"):
        reopen_phase(
            schematic, token, "library_contract", "refresh expired footprint receipts",
        )


@pytest.mark.parametrize("changed", [True, False])
def test_completed_generation_phase_creates_a_git_checkpoint(tmp_path: Path, changed: bool) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    initialize_project_git_repository(tmp_path)
    started = _begin_workflow(schematic, "gen-one")
    if changed:
        schematic.write_text("schematic with requirements", encoding="utf-8")

    result = complete_schematic_generation_phase(
        str(schematic), started["phase_token"], [_artifact(tmp_path, "requirements_receipt")],
    )

    assert result["success"] is True
    if not changed:
        # A phase that only changed local workflow state has nothing to commit.
        assert result["git_checkpoint"]["committed"] is False
        assert result["git_checkpoint"]["reason"] == "no_changes"
        return
    assert result["git_checkpoint"]["committed"] is True
    assert len(result["git_checkpoint"]["commit"]) == 40
    assert "receipts" not in result
    assert "created_at" not in result and "updated_at" not in result
    tracked = subprocess.run(["git", "ls-files"], cwd=tmp_path, text=True,
                             capture_output=True, check=True).stdout.splitlines()
    assert tracked == ["board.kicad_sch"]


def test_interrupted_workflow_revalidates_chain_and_rotates_recovery_token(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    started = _begin_workflow(schematic, "gen-resume")
    advanced = complete_phase(
        schematic, started["phase_token"], [_artifact(tmp_path, "requirements_receipt")],
    )

    classified = classify_workflow_state(schematic)
    resumed = resume_workflow(schematic)

    assert classified["classification"] == "resumable" and classified["chain_valid"]
    assert resumed["phase"] == "source_mpn_evidence"
    assert resumed["phase_token"] != advanced["phase_token"]
    with pytest.raises(WorkflowGateError, match="stale or invalid"):
        complete_phase(
            schematic, advanced["phase_token"],
            [_artifact(tmp_path, "source_mpn_evidence_receipt")],
        )


def test_workflow_recovery_refuses_a_tampered_receipt_chain(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    started = _begin_workflow(schematic, "gen-corrupt")
    complete_phase(
        schematic, started["phase_token"], [_artifact(tmp_path, "requirements_receipt")],
    )
    state_path = workflow_state_path(schematic)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["receipts"][0]["status"] = "tampered"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    classified = classify_workflow_state(schematic)

    assert classified["classification"] == "corrupt"
    assert any("receipt_sha256 mismatch" in error for error in classified["errors"])
    with pytest.raises(WorkflowGateError, match="cannot be resumed"):
        resume_workflow(schematic)


def test_layout_response_is_directly_accepted_as_formal_frame_receipt(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    snapshot = file_sha256(schematic)
    write_result = WriteResult(success=True, dry_run=False, changed=False,
                               after_snapshot_sha256=snapshot)
    clean = {"success": True, "findings": []}
    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"),
          patch("kicad_auto_mcp.tools.presentation_tools.validate_block_regions",
                return_value=[]),
          patch("kicad_auto_mcp.tools.presentation_tools._verified_write", return_value=write_result),
          patch("kicad_auto_mcp.tools.presentation_tools.static_schematic_checks", return_value=clean),
          patch("kicad_auto_mcp.tools.presentation_tools.lint_schematic_presentation", return_value=clean)):
        layout = validate_schematic_block_layout(
            str(schematic), [{"block_id": "usb", "members": ["U1"]}],
        )

    assert layout.layout_receipt["schema_version"] == "schematic_layout_receipt.v1"
    assert layout.layout_receipt["member_layout_stable"] is True
    framed_write = WriteResult(success=True, dry_run=True)
    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"),
          patch("kicad_auto_mcp.tools.presentation_tools.scoped_block_operations",
                return_value={"operations": [], "scope": {}, "style": "frame"}),
          patch("kicad_auto_mcp.tools.presentation_tools._block_presentation_preflight",
                return_value={"passed": True}),
          patch("kicad_auto_mcp.tools.presentation_tools._verified_write", return_value=framed_write)):
        framed = create_schematic_block(
            str(schematic), "usb", "USB", ["U1"],
            layout_receipt=layout.model_dump(), dry_run=True,
            anchor_reference="U1", anchor_kind="module",
        )

    assert framed.success is True


def test_subfunction_block_api_rejects_peer_frame_materialization(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    with patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"):
        result = create_schematic_block(
            str(schematic), "block.u1.boot_reset", "Boot/reset", ["U1", "R1"],
            parent_block_id="block.u1", block_level="subfunction", dry_run=True,
        )
    assert result.success is False
    assert "parent top-level anchor group" in result.message


def test_top_level_block_api_requires_explicit_anchor_ownership(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    with patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"):
        result = create_schematic_block(str(schematic), "block.controls", "Controls", ["R1"], dry_run=True)
    assert result.success is False
    assert "requires anchor_reference and anchor_kind" in result.message


def test_existing_semantic_handoff_classifies_fresh_and_rebind_needed(tmp_path: Path) -> None:
    assert "rebind_semantic_handoff" in ALLOWED_API_IDS["semantic_analysis"]
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    handoff = tmp_path / "handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "project": {"schematic_sha256": "sha256:stale"},
    }), encoding="utf-8")
    validated = {"state": "ready", "analysis_id": "sem-1"}
    same_circuit = {"equivalent": True, "electrical_fingerprint": "sha256:" + "c" * 64}
    with (patch("kicad_auto_mcp.tools.workflow_tools.handoff_circuit_status", return_value=same_circuit),
          patch("kicad_auto_mcp.tools.workflow_tools.inspect_semantic_analysis_handoff",
                return_value=validated)):
        fresh = validate_existing_semantic_handoff(str(schematic), str(handoff))
    with (patch("kicad_auto_mcp.tools.workflow_tools.handoff_circuit_status", return_value=same_circuit),
          patch("kicad_auto_mcp.tools.workflow_tools.inspect_semantic_analysis_handoff",
                side_effect=[ValueError("stale for current schematic"), validated])):
        rebound = validate_existing_semantic_handoff(str(schematic), str(handoff))

    assert fresh["classification"] == "fresh"
    assert rebound["classification"] == "rebind_needed"


def test_rebind_semantic_handoff_after_complete_workflow_skips_phase_gate(tmp_path: Path) -> None:
    """A presentation edit after the workflow completed rebinds standalone, not via a token."""
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("edited after completion", encoding="utf-8")
    rebound = {"success": True, "classification": "rebound",
               "semantic_handoff_path": str(tmp_path / "rebound.json")}
    with (
        patch("kicad_auto_mcp.tools.workflow_tools.inspect_generation_workflow",
              return_value={"status": "complete", "phase": "erc_static_roundtrip"}),
        patch("kicad_auto_mcp.tools.workflow_tools.authorize_phase",
              side_effect=AssertionError("a complete workflow has no phase token")),
        patch("kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff",
              return_value={"success": True, "classification": "rebind_needed"}),
        patch("kicad_auto_mcp.tools.workflow_tools.create_rebound_semantic_handoff",
              return_value=rebound),
        patch("kicad_auto_mcp.tools.workflow_tools.rebind_generation_phase_artifact",
              side_effect=AssertionError("a complete workflow chain is immutable")),
    ):
        result = rebind_semantic_handoff(
            str(tmp_path / "handoff.json"), str(schematic), str(tmp_path / "refs.json"),
            response_profile="full")

    assert result["success"] is True
    assert "workflow_rebind" not in result and "workflow_rebind_receipt" not in result


def test_rebind_semantic_handoff_preserves_semantics_and_updates_only_bindings(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("current schematic", encoding="utf-8")
    previous_dir = tmp_path / ".kicad-auto/design-data/semantics/sem-v3"
    previous_dir.mkdir(parents=True)
    object_refs = {
        "schema_version": "semantic_object_refs.v1",
        "analysis_id": "sem-v3",
        "items": [{
            "object_ref_id": "object.u1", "binding_status": "unique",
            "uuid": "old-uuid", "reference": "U1", "semantic_role": "controller",
        }],
    }
    semantic = {
        "schema_version": "semantic_manifest.v1",
        "analysis_id": "sem-v3",
        "items": [{"block_id": "block.main", "member_object_refs": ["object.u1"]}],
    }
    artifacts = []
    for kind, document in (("object_refs", object_refs), ("semantic_manifest", semantic)):
        artifact_path = previous_dir / f"{kind}.json"
        artifact_path.write_text(json.dumps(document) + "\n", encoding="utf-8")
        artifacts.append({
            "kind": kind,
            "path": artifact_path.name,
            "sha256": file_sha256(artifact_path),
            "schema_version": document["schema_version"],
        })
    previous = previous_dir / "handoff.json"
    previous_document = {
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "analysis_id": "sem-v3",
        "analysis_mode": "generated_compile",
        "state": "partial",
        "project": {
            "schematic_path": schematic.name,
            "schematic_sha256": "sha256:stale",
            "semantic_core_schematic_sha256": "sha256:stale",
        },
        "artifacts": artifacts,
        "input_hashes": {"placement_analysis_evidence": "sha256:evidence"},
        "coverage": {"status": "complete", "readiness": {"schematic_ready": True}},
        "confirmation_state_sha256": "sha256:confirmation",
    }
    previous.write_text(json.dumps(previous_document) + "\n", encoding="utf-8")
    previous_bytes = previous.read_bytes()
    final_refs = tmp_path / "final-object-refs.json"
    final_refs.write_text(json.dumps({"items": [{
        "object_ref_id": "object.u1", "binding_status": "unique",
        "uuid": "current-uuid", "reference": "U1",
    }]}) + "\n", encoding="utf-8")
    with (
        patch("kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff", return_value={
            "success": True,
            "classification": "rebind_needed",
        }),
        patch("kicad_auto_mcp.tools.semantic_rebind.inspect_semantic_analysis_handoff", return_value={
            "schema_version": "sch_semantic_analysis_handoff.v1",
            "analysis_id": "rebound",
        }),
        patch("kicad_auto_mcp.tools.semantic_rebind.schematic_projection",
              return_value={"schema_version": "schematic_projection.v1",
                            "fingerprints": {"electrical": "sha256:" + "c" * 64}}),
    ):
        result = rebind_semantic_handoff(str(previous), str(schematic), str(final_refs))

    assert result["success"] is True
    assert result["classification"] == "rebound"
    assert previous.read_bytes() == previous_bytes
    rebound_path = Path(result["semantic_handoff_path"])
    rebound = json.loads(rebound_path.read_text(encoding="utf-8"))
    rebound_refs = json.loads((rebound_path.parent / "object_refs.json").read_text(encoding="utf-8"))
    rebound_semantic = json.loads(
        (rebound_path.parent / "semantic_manifest.json").read_text(encoding="utf-8")
    )
    assert rebound["analysis_id"] != "sem-v3"
    assert rebound["rebind_provenance"]["previous_analysis_id"] == "sem-v3"
    assert rebound_refs["items"][0]["uuid"] == "current-uuid"
    assert rebound_refs["items"][0]["semantic_role"] == "controller"
    assert rebound_semantic["items"] == semantic["items"]
    # A rebound handoff tracks part fields from here on, even if its predecessor did not.
    assert rebound["project"]["schematic_projection_sha256"] == file_sha256(
        rebound_path.parent / "schematic_projection.json")


def test_presentation_transaction_uses_one_milestone_validation(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    expected = file_sha256(schematic)
    written = WriteResult(success=True, dry_run=False)
    operations = [{"op": "add_text", "arguments": {
        "text": "USB", "position": [25.4, 25.4],
    }}]
    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"),
          patch("kicad_auto_mcp.tools.presentation_tools._verified_write", return_value=written) as writer):
        result = apply_presentation_transaction(
            str(schematic), operations, expected, phase_token="phase", dry_run=False,
        )

    assert result.success
    assert writer.call_args.kwargs["expected_snapshot_sha256"] == expected

    with patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"):
        rejected = apply_presentation_transaction(
            str(schematic), [{"op": "transform_symbol", "arguments": {}}], expected,
            phase_token="phase", dry_run=True,
        )
    assert rejected.success is False


@pytest.mark.kicad
def test_presentation_transaction_resolves_component_aliases_before_native_write(
        tmp_path: Path) -> None:
    schematic = tmp_path / "alias-write.kicad_sch"
    create_schematic_file(schematic, "Alias write")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric",
        "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    symbol_uuid = next(item["uuid"] for item in read_graph(schematic)["symbols"]
                       if item["reference"] == "R1")
    expected = file_sha256(schematic)
    written = WriteResult(success=True, dry_run=True)
    operations = [{"op": "add_group", "arguments": {
        "name": "block.power", "members": ["R1"],
    }}]

    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"),
          patch("kicad_auto_mcp.tools.presentation_tools._verified_write", return_value=written) as writer):
        result = apply_presentation_transaction(
            str(schematic), operations, expected, phase_token="phase", dry_run=True,
        )

    assert result.success
    native_operations = writer.call_args.args[1]
    assert native_operations[0]["arguments"]["members"] == [symbol_uuid]


def test_generation_presentation_routes_only_through_guarded_transaction(tmp_path: Path) -> None:
    assert not ALLOWED_API_IDS["presentation"].intersection({
        "route_block_internal_nets", "layout_and_route_functional_block",
        "layout_and_route_semantic_blocks", "reroute_schematic_net",
    })

    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    expected = file_sha256(schematic)
    written = WriteResult(success=True, dry_run=False)
    compiled = {
        "schema_version": "semantic_block_layout_plan.v1",
        "operations": [{"op": "add_wire", "arguments": {
            "start": [0.0, 0.0], "end": [2.54, 0.0],
        }}],
        "blocks": [], "preserved_nets": [], "artifacts": {},
        "policy": {"reconstruct_only": True, "moves_symbols": False},
    }
    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase", return_value={}),
          patch("kicad_auto_mcp.tools.presentation_tools._workflow_semantic_handoff",
                return_value=tmp_path / "handoff.json"),
          patch("kicad_auto_mcp.tools.presentation_tools.semantic_block_layout_plan",
                return_value=compiled) as compiler,
          patch("kicad_auto_mcp.tools.presentation_tools._verified_write", return_value=written) as writer):
        result = apply_topology_preserving_local_routing_transaction(
            str(schematic), "phase", expected, block_ids=["block.local"], dry_run=False,
        )

    assert result.success
    assert compiler.call_args.kwargs["reconstruct_only"] is True
    assert compiler.call_args.kwargs["allow_rotation"] is False
    assert writer.call_args.kwargs["expected_snapshot_sha256"] == expected


def test_publish_semantic_handoff_validates_and_attaches_in_one_transition(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    handoff = tmp_path / "handoff.json"
    handoff.write_text('{"state":"partial"}\n', encoding="utf-8")
    schematic_hash = file_sha256(schematic)
    next_state = {"phase": "presentation", "phase_token": "next"}
    with (patch("kicad_auto_mcp.tools.workflow_tools.authorize_phase"),
          patch("kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff", return_value={
              "success": True, "classification": "fresh",
              "handoff": {
                  "state": "partial",
                  "schematic_sha256": schematic_hash,
                  "readiness": {"schematic_ready": True},
              },
          }),
          patch("kicad_auto_mcp.app.sch_workflow.complete_phase",
                return_value=next_state) as complete):
        result = validate_and_publish_semantic_handoff(str(schematic), str(handoff), "phase")

    assert result["success"] and result["phase"] == "presentation"
    artifact = complete.call_args.args[2][0]
    assert artifact["kind"] == "semantic_analysis_handoff"
    assert artifact["sha256"].startswith("sha256:")


def test_publish_generated_semantic_handoff_rejects_missing_attach_bindings(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    handoff = tmp_path / "handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "analysis_mode": "generated_compile",
        "input_hashes": {
            "generation.placement_analysis_evidence": "sha256:placement",
        },
    }) + "\n", encoding="utf-8")
    schematic_hash = file_sha256(schematic)
    with (
        patch("kicad_auto_mcp.tools.workflow_tools.authorize_phase"),
        patch("kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff", return_value={
            "success": True,
            "classification": "fresh",
            "handoff": {
                "schematic_sha256": schematic_hash,
                "readiness": {"schematic_ready": True},
            },
        }),
        patch("kicad_auto_mcp.app.sch_workflow.complete_phase") as complete,
    ):
        result = validate_and_publish_semantic_handoff(str(schematic), str(handoff), "phase")

    assert result["success"] is False
    assert result["classification"] == "generation_attach_incompatible"
    assert result["missing_bindings"]
    complete.assert_not_called()


def test_publish_semantic_handoff_classifies_non_ready_state(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    handoff = tmp_path / "handoff.json"
    handoff.write_text("{}\n", encoding="utf-8")
    schematic_hash = file_sha256(schematic)
    with (
        patch("kicad_auto_mcp.tools.workflow_tools.authorize_phase"),
        patch("kicad_auto_mcp.tools.workflow_tools.validate_existing_semantic_handoff", return_value={
            "success": True,
            "classification": "fresh",
            "handoff": {
                "state": "partial",
                "schematic_sha256": schematic_hash,
                "readiness": {"schematic_ready": False},
            },
        }),
    ):
        result = validate_and_publish_semantic_handoff(str(schematic), str(handoff), "phase")

    assert result["success"] is False
    assert result["classification"] == "schematic_not_ready"
    assert result["error_code"] == "semantic_handoff_schematic_not_ready"


def test_two_same_class_failures_lock_retry_until_changed_batch_diagnosis(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    started = _begin_workflow(schematic, "gen-two")
    token = started["phase_token"]

    first = record_failure(schematic, token, "presentation_compile", "input-a", {"error": "x"})
    second = record_failure(schematic, token, "presentation_compile", "input-a", {"error": "x"})
    assert first["status"] == "active"
    assert second["status"] == "diagnosis_required"
    with pytest.raises(WorkflowGateError, match="materially changed"):
        resume_after_diagnosis(
            schematic, token, "presentation_compile", "input-a",
            _artifact(tmp_path, "batch_diagnostic"),
        )
    resumed = resume_after_diagnosis(
        schematic, token, "presentation_compile", "input-b",
        _artifact(tmp_path, "batch_diagnostic", {"all_failures": ["x"]}),
    )
    assert resumed["status"] == "active"


def test_connectivity_gate_advances_only_exact_clean_topology(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    checks = {
        "graph": {"success": True},
        "netlist": {"success": True, "topology_fingerprint": "topology-1", "topology": {
            "nets": [{"name": "EN", "nodes": [
                {"reference": "U1", "pin": "1"}, {"reference": "R1", "pin": "2"},
            ]}],
        }},
        "erc": {"success": True, "report": {"sheets": []}},
        "static_checks": {"success": True, "findings": []},
        "presentation_lint": {"success": True, "findings": [],
                              "presentation_hard_constraints_ok": True},
    }
    contract = _typed_manifest()
    token, receipt_id, _ = _advance_to_connectivity_with_contract(
        schematic, tmp_path, contract,
    )

    with (patch("kicad_auto_mcp.tools.verification_tools.cli_netlist", return_value=checks["netlist"]),
          patch("kicad_auto_mcp.tools.verification_tools.static_schematic_checks",
                return_value=checks["static_checks"])):
        result = commit_connectivity_gate(str(schematic), receipt_id, token)

    assert result["success"] is True and result["gate_passed"] is True
    assert result["next_phase"] == "power_flags"
    assert result["phase_token"]

    semantic = complete_phase(
        schematic, result["phase_token"], [_artifact(tmp_path, "power_flag_receipt")],
    )
    presentation = complete_phase(
        schematic, semantic["phase_token"], [_artifact(tmp_path, "semantic_analysis_handoff")],
    )
    assert presentation["phase"] == "presentation"


def test_failed_connectivity_receipt_has_reason_when_only_static_check_blocks(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    contract = _typed_manifest()
    token, receipt_id, _ = _advance_to_connectivity_with_contract(
        schematic, tmp_path, contract,
    )
    netlist = {
        "success": True,
        "topology_fingerprint": "topology-static",
        "topology": {"nets": [{
            "name": "EN",
            "nodes": [{"reference": "U1", "pin": "1"}],
        }]},
    }
    static = {
        "success": False,
        "findings": [{
            "code": "rail_merge",
            "blocking": True,
        }],
    }

    with (
        patch("kicad_auto_mcp.tools.verification_tools.cli_netlist", return_value=netlist),
        patch("kicad_auto_mcp.tools.verification_tools.static_schematic_checks", return_value=static),
    ):
        result = commit_connectivity_gate(
            str(schematic), receipt_id, token,
        )

    receipt = json.loads(Path(result["receipt"]["path"]).read_text(encoding="utf-8"))
    assert receipt["status"] == "failed"
    assert [item["error_code"] for item in receipt["failure_reasons"]] == [
        "connectivity_static_integrity_not_clean"]
    assert result["failure_reasons"] == receipt["failure_reasons"]


def test_public_generic_completion_cannot_bypass_connectivity_gate(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_connectivity(schematic, tmp_path)

    result = complete_schematic_generation_phase(
        str(schematic), token, [_artifact(tmp_path, "connectivity_contract_receipt")],
    )

    assert result["success"] is False
    assert "dedicated project-owned validator" in result["message"]


def test_connectivity_gate_rejects_contract_changed_after_topology_receipt(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token, receipt_id, contract_path = _advance_to_connectivity_with_contract(
        schematic, tmp_path, _typed_manifest(),
    )
    contract_path.write_text(json.dumps({
        **_typed_manifest(), "required_pins": [
            {"reference": "J1", "pin": "A8", "expected_nc": True},
        ],
    }) + "\n", encoding="utf-8")

    result = commit_connectivity_gate(
        str(schematic), receipt_id, token,
    )

    assert result["success"] is False
    assert "hash mismatch" in result["message"]


def test_functional_block_receipt_preserves_contract_provider_diagnostic(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_topology_write(schematic, tmp_path)
    manifest = _typed_manifest()
    manifest["power_rails"] = ["VIN", "GND"]
    manifest["functional_blocks"] = [{
        "block_id": "power0",
        "kind": "power_rail",
        "assertions": [{
            "kind": "pin_set",
            "net": "VIN",
            "pins": [{"reference": "J1", "pin": "1"}],
        }],
    }]
    # The file is not a schematic, so stand in for the provider at the point it raises.
    provider_error = ConnectivityContractError(
        "ground_net and power_rails must be mutually exclusive",
        error_code="ground_net_power_rail_conflict",
        failure_type="contract",
        json_pointer="/ground_net",
        conflicting_path="/power_rails/1",
        expected="ground net declared only by /ground_net",
        actual="GND",
        suggested_correction="Remove 'GND' from /power_rails/1; keep it only in /ground_net.",
    )

    with patch(
        "kicad_auto_mcp.tools.verification_tools._validate_connectivity_contract_evidence",
        side_effect=provider_error,
    ):
        result = validate_schematic_functional_block_connectivity(
            str(schematic), manifest, "power0", token,
        )

    receipt = json.loads(Path(result["receipt"]["path"]).read_text(encoding="utf-8"))
    assert receipt["status"] == "failed"
    assert receipt["findings"] == []
    assert receipt["failure_reasons"][0]["error_code"] == "ground_net_power_rail_conflict"
    assert receipt["failure_reasons"][0]["conflicting_path"] == "/power_rails/1"


def test_public_connectivity_error_exposes_ground_conflict_diagnostic(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    manifest = _typed_manifest()
    manifest["power_rails"] = ["VIN", "+3V3", "GND"]
    netlist = {
        "success": True,
        "topology_fingerprint": "topology",
        "topology": {"nets": []},
    }
    graph = {"symbols": [], "no_connects": [], "wires": [], "labels": []}

    with (
        patch("kicad_auto_mcp.tools.verification_tools.cli_netlist", return_value=netlist),
        patch("kicad_auto_mcp.tools.verification_tools.list_pin_locations", return_value=[]),
        patch("kicad_auto_mcp.tools.verification_tools.read_graph", return_value=graph),
    ):
        result = validate_connectivity_contract(
            str(schematic), manifest, require_power_flags_present=False,
        )

    assert result["success"] is False
    assert result["failure_reasons"][0]["error_code"] == "ground_net_power_rail_conflict"
    assert result["failure_reasons"][0]["json_pointer"] == "/ground_net"
    assert result["failure_reasons"][0]["conflicting_path"] == "/power_rails/2"


def test_final_verifier_rechecks_contract_erc_policy_and_roundtrip(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    schematic.with_suffix(".kicad_pro").write_text("{}\n", encoding="utf-8")
    token, contract_receipt_id, _ = _advance_to_connectivity_with_contract(
        schematic, tmp_path, _typed_manifest(),
    )
    state = complete_phase(
        schematic, token, [_artifact(tmp_path, "connectivity_contract_receipt")],
    )
    for kind in ("power_flag_receipt", "semantic_analysis_handoff", "presentation_receipt"):
        state = complete_phase(schematic, state["phase_token"], [_artifact(tmp_path, kind)])
    assert state["phase"] == "erc_static_roundtrip"
    checks = {
        "graph": {"success": True},
        "netlist": {"success": True, "topology_fingerprint": "topology-final"},
        "erc": {"success": True, "report": {"sheets": []}},
        "static_checks": {"success": True, "findings": [],
                          "library_resolution_clean": True, "grid_integrity_clean": True},
        "presentation_lint": {"success": True, "findings": []},
    }
    semantic_handoff = tmp_path / "semantic-handoff.json"
    semantic_handoff.write_text(json.dumps(_READY_HANDOFF), encoding="utf-8")

    with (patch("kicad_auto_mcp.tools.verification_tools.validate_connectivity_contract",
                return_value={"success": True, "findings": []}),
          patch("kicad_auto_mcp.tools.verification_tools.full_candidate_checks", return_value=checks),
          patch("kicad_auto_mcp.tools.verification_tools._build_evidence_closure",
                side_effect=_passing_evidence_closure),
          patch("kicad_auto_mcp.tools.verification_tools._workflow_semantic_handoff",
                return_value=semantic_handoff),
          patch("kicad_auto_mcp.tools.verification_tools.validate_semantic_coverage", return_value={
              "presentation_ok": True, "counts": {"blocking_count": 0},
              "block_coverage": [],
          })):
        result = finalize_schematic_verification(
            str(schematic), contract_receipt_id, state["phase_token"],
        )

    assert result["gate_passed"] is True
    assert result["receipt"]["kind"] == "verification_receipt"
    assert result["next_phase"] == "immutable_publish"
    terminal_contract = phase_contract(schematic)
    assert terminal_contract["transition_rules"]["completion_api"] == "bundle_publish"
    assert terminal_contract["transition_rules"]["terminal_status"] == "complete"
    rejected_terminal_completion = complete_schematic_generation_phase(
        str(schematic), result["phase_token"], [_artifact(tmp_path, "published_handoff")],
    )
    assert rejected_terminal_completion["success"] is False
    assert "dedicated project-owned validator" in rejected_terminal_completion["message"]
    assert "contract" not in result
    assert result["response_profile"] == "compact"
    assert Path(result["artifact_path"]).is_file()
    receipt = json.loads(Path(result["receipt"]["path"]).read_text(encoding="utf-8"))
    assert receipt["semantic_handoff_sha256"].startswith("sha256:")
    assert all(receipt["generation_checks"].values())


def test_final_verifier_preserves_contract_error_when_other_counts_are_clean(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    schematic.with_suffix(".kicad_pro").write_text("{}\n", encoding="utf-8")
    token, contract_receipt_id, _ = _advance_to_connectivity_with_contract(
        schematic, tmp_path, _typed_manifest(),
    )
    state = complete_phase(
        schematic, token, [_artifact(tmp_path, "connectivity_contract_receipt")],
    )
    for kind in ("power_flag_receipt", "semantic_analysis_handoff", "presentation_receipt"):
        state = complete_phase(schematic, state["phase_token"], [_artifact(tmp_path, kind)])
    checks = {
        "graph": {"success": True},
        "netlist": {"success": True, "topology_fingerprint": "topology-final"},
        "erc": {"success": True, "report": {"sheets": []}},
        "static_checks": {
            "success": True,
            "findings": [],
            "library_resolution_clean": True,
            "grid_integrity_clean": True,
        },
        "presentation_lint": {"success": True, "findings": []},
    }
    semantic_handoff = tmp_path / "semantic-handoff.json"
    semantic_handoff.write_text(json.dumps(_READY_HANDOFF), encoding="utf-8")
    contract_error = {
        "success": False,
        "error": "ConnectivityContractError",
        "message": "ground_net and power_rails must be mutually exclusive",
        "findings": [],
        "failure_reasons": [{
            "error_code": "ground_net_power_rail_conflict",
            "failure_type": "contract",
            "message": "ground_net and power_rails must be mutually exclusive",
            "json_pointer": "/ground_net",
            "conflicting_path": "/power_rails/2",
            "expected": "ground net declared only by /ground_net",
            "actual": "GND",
            "suggested_correction": (
                "Remove 'GND' from /power_rails/2; keep it only in /ground_net."
            ),
        }],
    }

    with (
        patch(
            "kicad_auto_mcp.tools.verification_tools.validate_connectivity_contract",
            return_value=contract_error,
        ),
        patch("kicad_auto_mcp.tools.verification_tools.full_candidate_checks", return_value=checks),
        patch("kicad_auto_mcp.tools.verification_tools._build_evidence_closure",
              side_effect=_passing_evidence_closure),
        patch(
            "kicad_auto_mcp.tools.verification_tools._workflow_semantic_handoff",
            return_value=semantic_handoff,
        ),
        patch("kicad_auto_mcp.tools.verification_tools.validate_semantic_coverage", return_value={
            "presentation_ok": True,
            "counts": {"blocking_count": 0},
            "block_coverage": [],
        }),
    ):
        result = finalize_schematic_verification(
            str(schematic), contract_receipt_id, state["phase_token"],
        )

    receipt = json.loads(Path(result["receipt"]["path"]).read_text(encoding="utf-8"))
    assert result["gate_passed"] is False
    assert receipt["status"] == "failed"
    assert receipt["counts"] == {
        "erc_violations": 0,
        "static_blocking": 0,
        "presentation_blocking": 0,
    }
    assert receipt["contract_findings"] == []
    assert receipt["failure_reasons"][0]["error_code"] == "ground_net_power_rail_conflict"
    assert any(
        item["error_code"] == "verification_required_pin_closure_ok_failed"
        for item in receipt["failure_reasons"]
    )


def test_final_verifier_blocks_missing_semantic_presentation_coverage(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    schematic.with_suffix(".kicad_pro").write_text("{}\n", encoding="utf-8")
    token, contract_receipt_id, _ = _advance_to_connectivity_with_contract(
        schematic, tmp_path, _typed_manifest(),
    )
    state = complete_phase(schematic, token, [_artifact(tmp_path, "connectivity_contract_receipt")])
    for kind in ("power_flag_receipt", "semantic_analysis_handoff", "presentation_receipt"):
        state = complete_phase(schematic, state["phase_token"], [_artifact(tmp_path, kind)])
    checks = {
        "graph": {"success": True}, "netlist": {"success": True, "topology_fingerprint": "topology-final"},
        "erc": {"success": True, "report": {"sheets": []}},
        "static_checks": {"success": True, "findings": [],
                          "library_resolution_clean": True, "grid_integrity_clean": True},
        "presentation_lint": {"success": True, "findings": []},
    }
    semantic_handoff = tmp_path / "semantic-handoff.json"
    semantic_handoff.write_text(json.dumps(_READY_HANDOFF), encoding="utf-8")
    with (patch("kicad_auto_mcp.tools.verification_tools.validate_connectivity_contract",
                return_value={"success": True, "findings": []}),
          patch("kicad_auto_mcp.tools.verification_tools.full_candidate_checks", return_value=checks),
          patch("kicad_auto_mcp.tools.verification_tools._build_evidence_closure",
                side_effect=_passing_evidence_closure),
          patch("kicad_auto_mcp.tools.verification_tools._workflow_semantic_handoff",
                return_value=semantic_handoff),
          patch("kicad_auto_mcp.tools.verification_tools.validate_semantic_coverage", return_value={
              "presentation_ok": False, "counts": {"blocking_count": 1},
              "block_coverage": [{"block_id": "block.usb", "status": "missing"}],
          })):
        result = finalize_schematic_verification(
            str(schematic), contract_receipt_id, state["phase_token"],
        )

    assert result["gate_passed"] is False
    assert result["counts"]["presentation_blocking"] == 1
    assert result["receipt"]["kind"] == "verification_receipt"


def test_managed_topology_writer_requires_current_topology_token(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    state = _begin_workflow(schematic, "gen-four")
    token = state["phase_token"]
    for kind in ("requirements_receipt", "source_mpn_evidence_receipt",
                 "library_contract_receipt"):
        state = complete_phase(schematic, token, [_artifact(tmp_path, kind)])
        token = state["phase_token"]
    assert state["phase"] == "topology_write"

    with patch("kicad_auto_mcp.tools.schematic_label_tools._verified_write",
               return_value=WriteResult(success=True, dry_run=True)) as writer:
        rejected = add_schematic_wire(str(schematic), [0, 0], [2.54, 0])
        accepted = add_schematic_wire(
            str(schematic), [0, 0], [2.54, 0], phase_token=token,
        )

    assert rejected.success is False and "phase token" in rejected.message
    writer.assert_called_once()
    assert accepted is writer.return_value


@pytest.mark.kicad
def test_topology_write_allows_one_audited_rigid_reflow(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    create_schematic_file(schematic, "Reflow")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8], "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    token = _advance_to_topology_write(schematic, tmp_path)
    request = [{"block_id": "block.r1", "members": ["R1"], "row": 0, "order": 0}]
    preview = reflow_schematic_blocks(
        str(schematic), request, origin=[25.4, 25.4], phase_token=token, dry_run=True,
        response_profile="full",
    )
    assert preview.success
    target = preview.plan.operations[0].target
    target_locator = target.locator if hasattr(target, "locator") else target["locator"]
    assert target_locator.get("reference") == "R1"
    result = reflow_schematic_blocks(
        str(schematic), request,
        origin=[25.4, 25.4], phase_token=token, dry_run=False,
    )
    assert result.success and result.topology_match
    state = json.loads(workflow_state_path(schematic).read_text(encoding="utf-8"))
    assert state["topology_write_presentation_reflow"]["block_ids"] == ["block.r1"]
    repeated = reflow_schematic_blocks(
        str(schematic), [{"block_id": "block.r1", "members": ["R1"]}],
        phase_token=token, dry_run=False,
    )
    assert repeated.success is False
    assert "only one" in repeated.message


def test_managed_power_symbol_and_nc_writes_require_phase_cas_and_request_id(
    tmp_path: Path,
) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_topology_write(schematic, tmp_path)
    snapshot = file_sha256(schematic)

    missing_phase_power = batch_add_standard_power_symbols(
        str(schematic), [{"rail": "GND", "position": [10.0, 10.0]}],
        expected_snapshot_sha256=snapshot, request_id="power-without-phase",
        dry_run=False,
    )
    missing_phase_nc = add_no_connect(
        str(schematic), position=[10.0, 10.0],
        expected_snapshot_sha256=snapshot, request_id="nc-without-phase",
        dry_run=False,
    )
    power = batch_add_standard_power_symbols(
        str(schematic), [{"rail": "GND", "position": [10.0, 10.0]}],
        phase_token=token, dry_run=False,
    )
    nc = add_no_connect(
        str(schematic), position=[10.0, 10.0], phase_token=token, dry_run=False,
    )

    assert missing_phase_power["success"] is False
    assert "phase token" in missing_phase_power["errors"][0]["message"]
    assert missing_phase_nc.success is False
    assert "phase token" in missing_phase_nc.message
    assert power["success"] is False
    assert "expected_snapshot_sha256" in power["errors"][0]["message"]
    assert nc.success is False
    assert "expected_snapshot_sha256" in nc.message


def test_write_cannot_bypass_current_phase_allowed_api_contract(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    token = _advance_to_connectivity(schematic, tmp_path)

    result = add_no_connect(
        str(schematic), position=[10.0, 10.0], phase_token=token,
        expected_snapshot_sha256=file_sha256(schematic),
        request_id="nc-wrong-phase", dry_run=False,
    )

    assert result.success is False
    assert "allowed API contract" in result.message


def test_footprint_edit_receipt_uses_mpn_field_not_display_value() -> None:
    from kicad_auto_mcp.tools.schematic_label_tools import _symbol_exact_mpn

    # sc035hgs J1: Value "P4X_CSI_15P" is a display name; an empty MPN field means "MPN pending".
    generic = {"value": "P4X_CSI_15P",
               "properties": [{"name": "Value", "value": "P4X_CSI_15P"}, {"name": "MPN", "value": ""}]}
    assert _symbol_exact_mpn(generic, {"Footprint": "Lib:FP"}) is None
    exact = {"value": "AP7366EA", "properties": {"MPN": "AP7366EA-28W5-7"}}
    assert _symbol_exact_mpn(exact, {}) == "AP7366EA-28W5-7"
    assert _symbol_exact_mpn(exact, {"MPN": "AP7366EA-18W5-7"}) == "AP7366EA-18W5-7"
    # Without an MPN field the Value is never read as an MPN.
    assert _symbol_exact_mpn({"value": "PCA9306DCUR", "properties": {}}, {}) is None
