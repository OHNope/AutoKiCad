"""Presentation and block writes inside the workflow."""

from generation_workflow_support import *  # noqa: F403 -- the shared workflow fixtures


def test_layout_response_is_directly_accepted_as_formal_frame_receipt(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    snapshot = file_sha256(schematic)
    write_result = fake_write("committed", snapshot)
    clean = {"success": True, "findings": []}
    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"),
          patch("kicad_auto_mcp.tools.presentation_tools.validate_block_regions",
                return_value=[]),
          patch("kicad_auto_mcp.tools.presentation_tools.write_schematic", return_value=write_result),
          patch("kicad_auto_mcp.tools.presentation_tools.static_schematic_checks", return_value=clean),
          patch("kicad_auto_mcp.tools.presentation_tools.lint_schematic_presentation", return_value=clean)):
        layout = validate_schematic_block_layout(
            str(schematic), [{"block_id": "usb", "members": ["U1"]}],
        )

    assert layout["layout_receipt"]["schema_version"] == "schematic_layout_receipt.v1"
    assert layout["layout_receipt"]["member_layout_stable"] is True
    framed_write = fake_write("previewed")
    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"),
          patch("kicad_auto_mcp.tools.presentation_tools.scoped_block_operations",
                return_value={"operations": [], "scope": {}, "style": "frame"}),
          patch("kicad_auto_mcp.tools.presentation_tools._block_presentation_preflight",
                return_value={"passed": True}),
          patch("kicad_auto_mcp.tools.presentation_tools.write_schematic", return_value=framed_write)):
        framed = create_schematic_block(
            str(schematic), "usb", "USB", ["U1"],
            layout_receipt=layout, dry_run=True,
            anchor_reference="U1", anchor_kind="module",
        )

    assert framed["success"] is True


def test_subfunction_block_api_rejects_peer_frame_materialization(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    with patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"), \
            pytest.raises(Exception, match="parent top-level anchor group"):
        create_schematic_block(
            str(schematic), "block.u1.boot_reset", "Boot/reset", ["U1", "R1"],
            parent_block_id="block.u1", block_level="subfunction", dry_run=True,
        )


def test_top_level_block_api_requires_explicit_anchor_ownership(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    with patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"), \
            pytest.raises(Exception, match="requires anchor_reference and anchor_kind"):
        create_schematic_block(str(schematic), "block.controls", "Controls", ["R1"], dry_run=True)


def test_presentation_transaction_uses_one_milestone_validation(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    expected = file_sha256(schematic)
    written = fake_write("committed")
    operations = [{"op": "add_text", "arguments": {
        "text": "USB", "position": [25.4, 25.4],
    }}]
    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"),
          patch("kicad_auto_mcp.tools.presentation_tools.write_schematic", return_value=written) as writer):
        result = apply_presentation_transaction(
            str(schematic), operations, expected, phase_token="phase", dry_run=False,
        )

    assert result["success"]
    assert writer.call_args.kwargs["expected_snapshot_sha256"] == expected

    with patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"), \
            pytest.raises(Exception):
        apply_presentation_transaction(
            str(schematic), [{"op": "transform_symbol", "arguments": {}}], expected,
            phase_token="phase", dry_run=True,
        )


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
    written = fake_write("previewed")
    operations = [{"op": "add_group", "arguments": {
        "name": "block.power", "members": ["R1"],
    }}]

    with (patch("kicad_auto_mcp.tools.presentation_tools._require_presentation_phase"),
          patch("kicad_auto_mcp.tools.presentation_tools.write_schematic", return_value=written) as writer):
        result = apply_presentation_transaction(
            str(schematic), operations, expected, phase_token="phase", dry_run=True,
        )

    assert result["success"]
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
    written = fake_write("committed")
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
          patch("kicad_auto_mcp.tools.presentation_tools.write_schematic", return_value=written) as writer):
        result = apply_topology_preserving_local_routing_transaction(
            str(schematic), "phase", expected, block_ids=["block.local"], dry_run=False,
        )

    assert result["success"]
    assert compiler.call_args.kwargs["reconstruct_only"] is True
    assert compiler.call_args.kwargs["allow_rotation"] is False
    assert writer.call_args.kwargs["expected_snapshot_sha256"] == expected
