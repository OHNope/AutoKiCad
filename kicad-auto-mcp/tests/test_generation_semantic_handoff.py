"""Publishing and rebinding the semantic handoff."""

from generation_workflow_support import *  # noqa: F403 -- the shared workflow fixtures
from semantic_fixtures import functional_block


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
        "items": [functional_block("block.main", ["object.u1"])],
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
