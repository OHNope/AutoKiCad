"""The native-update commit consumes only the reviewed immutable plan."""
from pathlib import Path

import pytest

from kicad_auto_mcp.app import pcb_schematic_update as update, plan_store
from kicad_auto_mcp.app.context import new_context
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.fileio import json_text
from kicad_auto_mcp.core.hash_utils import sha256_ref
from kicad_auto_mcp.core.outcome import PlanResult, SolverRef, SubjectRef


def test_apply_commits_exact_proposal_and_rejects_reuse(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / "project"
    root.mkdir()
    board, schematic, review = root / "x.kicad_pcb", root / "x.kicad_sch", root / "review.json"
    board.write_bytes(b"old board")
    schematic.write_bytes(b"schematic")
    review.write_bytes(b"review")
    inputs = {str(board): update._hash(board)}
    proposals = {"board": update._proposal(root, b"new board"),
                 "project": update._proposal(root, b"new project")}
    body = {"operations": [], "root": str(root), "board": str(board), "schematic": str(schematic),
            "review": str(review), "topology": {}, "libraries": {}, "options": {},
            "netlist_sha256": "sha256:test", "proposals": proposals, "delta": {}, "provider": {},
            "semantic_handoff": str(root / "semantic.json"), "object_binding": None}
    plan = plan_store.put(root, update.KIND, subject=SubjectRef(kind="pcb_board", identity={"board": str(board)},
                          state={"board": update._hash(board)}),
                          dependencies={"inputs": sha256_ref(json_text(inputs))}, reach_mm=None,
                          solver=SolverRef(provider="test"),
                          result=PlanResult(status="solved", applicable=True, complete=True), body=body)
    plan_store.record_locator(root, plan.plan_id)
    monkeypatch.setattr(update, "inspect_sch_review_gate", lambda *_: {"ok": True})
    monkeypatch.setattr(update, "_input_files", lambda *_: (inputs, {}))
    result = update.apply_update_from_schematic(new_context(root), plan.plan_id)
    assert board.read_bytes() == b"new board"
    assert board.with_suffix(".kicad_pro").read_bytes() == b"new project"
    assert Path(result["receipt"]["path"]).is_file()
    with pytest.raises(KicadAutoError) as error:
        update.apply_update_from_schematic(new_context(root), plan.plan_id)
    assert error.value.code == "plan_stale"


def test_workspace_binding_detects_changed_update_receipt(tmp_path: Path) -> None:
    from kicad_auto_mcp.core.hash_utils import file_sha256
    from kicad_auto_mcp.pcb.pcb_workspace_tx import workspace_binding_digest, workspace_binding_freshness

    receipt = tmp_path / "receipt.json"
    receipt.write_text("original")
    binding = {"schematic_update_receipt": {"path": str(receipt), "sha256": file_sha256(receipt)}}
    binding["binding_sha256"] = workspace_binding_digest(binding)
    manifest = {"workspace_binding": binding}
    assert workspace_binding_freshness(tmp_path, manifest) == []
    receipt.write_text("changed")
    assert workspace_binding_freshness(tmp_path, manifest) == ["schematic_update_receipt"]


def test_parity_requires_execution_proof_and_rejects_mismatch(tmp_path: Path, monkeypatch) -> None:
    import json

    board = tmp_path / "x.kicad_pcb"
    board.with_suffix(".kicad_pro").write_text('{}')
    def provider(_board, report, **_kwargs):
        report.write_text(json.dumps({"schematic_parity": [{"type": "net_conflict"}]}))
        return {"stdout": "Found 1 schematic parity issue", "stderr": ""}
    monkeypatch.setattr(update, "pcb_drc_report", provider)
    with pytest.raises(KicadAutoError) as mismatch:
        update._verify_parity(board, True)
    assert mismatch.value.code == "schematic_board_mismatch"
    def no_proof(_board, report, **_kwargs):
        report.write_text('{"schematic_parity": []}')
        return {"stdout": "", "stderr": ""}
    monkeypatch.setattr(update, "pcb_drc_report", no_proof)
    with pytest.raises(KicadAutoError) as no_evidence:
        update._verify_parity(board, True)
    assert no_evidence.value.code == "provider_failed"
    assert board.with_suffix(".kicad_pro").read_text() == '{}'


def test_parity_reports_filter_advisory(tmp_path: Path, monkeypatch) -> None:
    import json

    board = tmp_path / "x.kicad_pcb"
    board.with_suffix(".kicad_pro").write_text('{}')
    advisory = {"type": "footprint_filters_mismatch", "severity": "warning"}
    def provider(_board, report, **_kwargs):
        report.write_text(json.dumps({"schematic_parity": [advisory]}))
        return {"stdout": "Found 1 schematic parity issue", "stderr": ""}
    monkeypatch.setattr(update, "pcb_drc_report", provider)
    assert update._verify_parity(board, True)["warnings"] == [advisory]


def test_schematic_update_error_codes_are_registered() -> None:
    for code in ("semantic_handoff_invalid", "footprint_unresolved", "artifact_corrupt",
                 "schematic_board_mismatch", "provider_failed", "sch_review_gate",
                 "native_update_failed", "plan_locator_conflict"):
        assert KicadAutoError(code, "test").code == code


def test_plan_apply_and_stale_input(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / "p"
    root.mkdir()
    board, schematic, review, semantic = (root / "x.kicad_pcb", root / "x.kicad_sch",
                                           root / "review.json", root / "semantic.json")
    for path in (board, schematic, review, semantic):
        path.write_text("old")
    board.with_suffix(".kicad_pro").write_text('{}')
    monkeypatch.setattr(update, "_sheets", lambda *_: [schematic])
    monkeypatch.setattr(update, "inspect_sch_review_gate", lambda *_: {"ok": True})
    monkeypatch.setattr(update, "generate_netlist", lambda *_: {
        "raw": "(export)", "sha256": "sha256:test", "topology": {"components": [], "nets": []}})
    monkeypatch.setattr(update, "_input_files", lambda *_: (
        {str(p): update._hash(p) for p in (board, schematic, review, semantic, board.with_suffix('.kicad_pro'))}, {}))
    monkeypatch.setattr(update, "_stage_footprint_table", lambda *_: None)
    def import_netlist(staged_board, _netlist, **_kwargs):
        staged_board.write_text("updated")
        return {"error_count": 0}
    monkeypatch.setattr(update, "import_netlist", import_netlist)
    monkeypatch.setattr(update, "read_pcb_graph", lambda *_: {"objects": {"footprints": []}})
    monkeypatch.setattr(update, "_stage_new_footprints", lambda *_: None)
    monkeypatch.setattr(update, "resave_pcb_native", lambda path: path.read_bytes())
    monkeypatch.setattr(update, "_verify", lambda *_: {"correspondence_ok": True})
    monkeypatch.setattr(update, "_verify_parity", lambda *_: {"schematic_parity": True})
    plan = update.plan_update_from_schematic(new_context(root), schematic, board, review,
                                             semantic_handoff=semantic)
    assert board.read_text() == "old"
    update.apply_update_from_schematic(new_context(root), plan["plan_id"])
    assert board.read_text() == "updated"
    plan = update.plan_update_from_schematic(new_context(root), schematic, board, review,
                                             semantic_handoff=semantic)
    schematic.write_text("changed")
    with pytest.raises(KicadAutoError) as error:
        update.apply_update_from_schematic(new_context(root), plan["plan_id"])
    assert error.value.code == "plan_stale"
    assert board.read_text() == "updated"


def test_failed_workspace_entry_removes_only_owned_directory(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "project"
    root.mkdir()
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    unrelated = workspaces / "unrelated"
    unrelated.mkdir()
    def fail(*args, **kwargs):
        target = workspaces / args[3]
        target.mkdir()
        (target / ".entry-owner").write_text(kwargs["ownership_token"])
        raise ValueError("injected compilation failure")
    monkeypatch.setattr(update, "create_workspace_from_manual_update", fail)
    with pytest.raises(ValueError, match="injected"):
        update.create_manual_workspace(new_context(root), root / "x.kicad_pcb", root / "x.kicad_sch",
                                       workspaces, "new", None, None)
    assert not (workspaces / "new").exists()
    assert unrelated.is_dir()
