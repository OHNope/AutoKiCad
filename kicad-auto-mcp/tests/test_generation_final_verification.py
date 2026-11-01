"""The final verifier."""

from generation_workflow_support import *  # noqa: F403 -- the shared workflow fixtures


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

    assert result["validation"]["verdict"] == "verified"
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
    assert result["validation"]["verdict"] == "rejected"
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

    assert result["validation"]["verdict"] == "rejected"
    assert result["counts"]["presentation_blocking"] == 1
    assert result["receipt"]["kind"] == "verification_receipt"
