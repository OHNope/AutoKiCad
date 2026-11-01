"""The connectivity gate and the power-flag close."""

from generation_workflow_support import *  # noqa: F403 -- the shared workflow fixtures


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
