from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from kicad_auto_mcp.core.project_records import (clean_project_records, inspect_project_records,
                                            reset_project_history)
from kicad_auto_mcp.core.hash_utils import file_sha256


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_cleanup_preserves_design_data_and_active_closure(tmp_path: Path) -> None:
    control = tmp_path / ".kicad-auto"
    write_json(control / "state.json", {
        "schema_version": "kicad_auto_state.v1",
        "active_generation": {"generation_id": "gen-active",
                              "handoff_path": ".kicad-auto/generations/gen-active/handoff_manifest.json"},
    })
    write_json(control / "generations/gen-active/handoff_manifest.json", {"generation_id": "gen-active"})
    write_json(control / "generations/gen-old/handoff_manifest.json", {"generation_id": "gen-old"})
    write_json(control / "reviews/review-active/sch_review.json",
               {"project": {"generation_id": "gen-active", "reviewed_at": "2026-07-14T02:00:00Z"}})
    write_json(control / "reviews/review-active-old/sch_review.json",
               {"project": {"generation_id": "gen-active", "reviewed_at": "2026-07-14T01:00:00Z"}})
    write_json(control / "reviews/review-old/sch_review.json",
               {"project": {"generation_id": "gen-old"}})
    write_json(control / "confirmations/items.json", {"items": []})
    (control / "sources/source.pdf").parent.mkdir(parents=True)
    (control / "sources/source.pdf").write_bytes(b"source")
    (control / "staging/incomplete").mkdir(parents=True)

    preview = clean_project_records(tmp_path, include_published_history=True, dry_run=True)
    selected = {item["path"] for item in preview["selected"]}
    assert ".kicad-auto/staging/incomplete" in selected
    assert ".kicad-auto/generations/gen-old" in selected
    assert ".kicad-auto/reviews/review-old" in selected
    assert ".kicad-auto/reviews/review-active-old" in selected
    assert ".kicad-auto/generations/gen-active" not in selected
    assert ".kicad-auto/reviews/review-active" not in selected

    result = clean_project_records(tmp_path, include_published_history=True, dry_run=False)
    assert result["success"]
    assert (control / "generations/gen-active").is_dir()
    assert (control / "reviews/review-active").is_dir()
    assert (control / "confirmations/items.json").is_file()
    assert (control / "sources/source.pdf").is_file()
    assert not (control / "generations/gen-old").exists()
    assert not (control / "reviews/review-active-old").exists()
    assert not (control / "staging/incomplete").exists()


def test_default_cleanup_only_selects_ephemeral_records(tmp_path: Path) -> None:
    control = tmp_path / ".kicad-auto"
    (control / "staging/run").mkdir(parents=True)
    (control / "generations/gen-old").mkdir(parents=True)
    inventory = inspect_project_records(tmp_path)
    assert {item["category"] for item in inventory["records"]} == {"ephemeral", "published_history"}
    result = clean_project_records(tmp_path)
    assert {item["path"] for item in result["selected"]} == {".kicad-auto/staging/run"}


def test_reset_history_retains_semantics_then_removes_active_records(tmp_path: Path) -> None:
    control = tmp_path / ".kicad-auto"
    generation = control / "generations/gen-active"
    semantic = {"schema_version": "semantic_manifest.v1", "generation_id": "gen-active", "items": []}
    write_json(generation / "semantic_manifest.json", semantic)
    semantic_hash = "sha256:" + hashlib.sha256(
        (generation / "semantic_manifest.json").read_bytes()).hexdigest()
    write_json(generation / "handoff_manifest.json", {
        "generation_id": "gen-active",
        "artifacts": [{"kind": "semantic_manifest", "path": "semantic_manifest.json",
                       "sha256": semantic_hash}],
    })
    write_json(control / "state.json", {
        "schema_version": "kicad_auto_state.v1",
        "active_generation": {"generation_id": "gen-active",
                              "handoff_path": ".kicad-auto/generations/gen-active/handoff_manifest.json"},
    })
    write_json(control / "reviews/review-active/sch_review.json",
               {"project": {"generation_id": "gen-active", "reviewed_at": "2026-07-14T02:00:00Z"}})
    preview = reset_project_history(tmp_path)
    assert preview["dry_run"] and generation.is_dir()
    result = reset_project_history(tmp_path, dry_run=False)
    assert result["success"]
    retained = control / "design-data/detached-gen-active"
    assert json.loads((retained / "semantic_manifest.json").read_text()) == semantic
    state = json.loads((control / "state.json").read_text())
    assert "active_generation" not in state
    assert state["retained_design_data"]["path"] == ".kicad-auto/design-data/detached-gen-active"
    assert not generation.exists()
    assert not (control / "reviews/review-active").exists()


def test_active_unpublished_workflow_is_protected_and_blocks_history_reset(tmp_path: Path) -> None:
    control = tmp_path / ".kicad-auto"
    staging = control / "staging/gen-active"
    artifact = staging / "topology_spec.json"
    write_json(artifact, {"schema_version": "topology_spec.v1"})
    artifact_hash = file_sha256(artifact)
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    write_json(control / "state.json", {})
    write_json(control / "generation-workflows/workflow.json", {
        "schema_version": "schematic_generation_workflow.v1",
        "workflow_id": "workflow-active",
        "generation_id": "gen-active",
        "schematic_path": str(schematic),
        "phase": "connectivity_contract",
        "status": "active",
        "phase_input": {"artifacts": [{
            "kind": "topology_spec", "path": str(artifact), "sha256": artifact_hash,
        }]},
        "receipts": [],
    })

    cleanup = clean_project_records(tmp_path, dry_run=True)
    preview = reset_project_history(tmp_path, dry_run=True)

    assert not any(item["path"] == ".kicad-auto/staging/gen-active"
                   for item in cleanup["selected"])
    assert any(item["path"] == ".kicad-auto/staging/gen-active"
               for item in cleanup["protected"])
    assert preview["active_generation_workflows"][0]["workflow_id"] == "workflow-active"
    with pytest.raises(ValueError, match="active unpublished schematic generation workflow"):
        reset_project_history(tmp_path, dry_run=False)
    assert artifact.is_file()
    assert (control / "generation-workflows/workflow.json").is_file()
