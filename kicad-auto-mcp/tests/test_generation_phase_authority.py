"""Phase authority: tokens, staging binding and which writes each phase allows."""

from generation_workflow_support import *  # noqa: F403 -- the shared workflow fixtures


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
