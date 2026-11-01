"""The receipt chain: begin, completion, checkpoints, recovery and bounded reopening."""

from generation_workflow_support import *  # noqa: F403 -- the shared workflow fixtures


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
