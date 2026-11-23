"""The generation dataset store: content-addressed cases that restore without their source."""

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.core import dataset_store as ds


def _draft(case_type: str = "local", family: str = "cam-adapter", failure: dict | None = None) -> dict:
    return {
        "schema_version": ds.CASE_SCHEMA, "case_type": case_type,
        "source": {"project": "stamp-p4", "family": family, "run_id": "rec7"},
        "dependencies": [{"layout_path": "board.kicad_pcb", "role": "board"},
                         {"layout_path": "plans/pair-plan.json", "role": "planning"}],
        "versions": {"tool_build": "abc", "kicad": "9.0", "engine": "r8", "evaluators": {"route_quality": "v3"}},
        "request": {"tool": "plan_pcb_special_routes", "arguments": {"plan_artifact": "plans/pair-plan.json"}},
        "observed_metrics": {"route_quality": {"evaluator_version": "v3", "values": {"length_ratio": 1.2}}},
        "expected_constraints": [{"source": {"kind": "datasheet", "ref": "p4#sdio"},
                                  "compiled": {"check": "pcb.signal_path.series_termination", "ref": "R1",
                                               "op": "<=", "value_mm": 3}}],
        "adjudicated_labels": [], "failure_reason": failure,
    }


def _files(tmp_path: Path) -> dict[str, Path]:
    board, plan = tmp_path / "src" / "b.kicad_pcb", tmp_path / "src" / "plan.json"
    board.parent.mkdir(parents=True, exist_ok=True)
    board.write_text("(kicad_pcb)", encoding="utf-8")
    plan.write_text(json.dumps({"plan": 1}), encoding="utf-8")
    return {"board.kicad_pcb": board, "plans/pair-plan.json": plan}


def test_a_case_restores_its_layout_without_the_source(tmp_path: Path) -> None:
    root = tmp_path / "datasets"
    files = _files(tmp_path)
    row = ds.write_case(_draft(), files, root)
    for source in files.values():
        source.unlink()
    restored = ds.restore_case(row["case_id"], tmp_path / "restored", root)
    assert restored["plans/pair-plan.json"].read_text(encoding="utf-8") == json.dumps({"plan": 1})
    assert json.loads((root / "index.jsonl").read_text(encoding="utf-8"))["case_id"] == row["case_id"]


def test_a_missing_dependency_fails_the_restore(tmp_path: Path) -> None:
    root = tmp_path / "datasets"
    row = ds.write_case(_draft(), _files(tmp_path), root)
    case = ds.read_case(row["case_id"], root)
    blob = next(root.glob("blobs/sha256/*/*"))
    blob.unlink()
    with pytest.raises(ds.DatasetError) as missing:
        ds.restore_case(case["case_id"], tmp_path / "restored", root)
    assert missing.value.code == "dataset_dependency_missing"


def test_a_schema_rejected_bundle_is_a_failure_case_and_never_a_quality_label(tmp_path: Path) -> None:
    root = tmp_path / "datasets"
    row = ds.write_case(_draft("failure", failure={"category": "schema", "detail": "v2 guidance"}),
                        _files(tmp_path), root)
    assert row["tags"] == ["failure:schema"]
    labelled = {**_draft("failure", failure={"category": "schema", "detail": "x"}),
                "adjudicated_labels": [{"label": "bad_layout"}]}
    with pytest.raises(ds.DatasetError):
        ds.write_case(labelled, _files(tmp_path), root)
    with pytest.raises(ds.DatasetError):
        ds.write_case(_draft("local", failure={"category": "schema"}), _files(tmp_path), root)


def test_a_family_keeps_its_split(tmp_path: Path) -> None:
    root = tmp_path / "datasets"
    first = ds.write_case(_draft(family="motor-2l"), _files(tmp_path), root)
    second_draft = _draft(family="motor-2l")
    second_draft["source"]["run_id"] = "rec8"
    second = ds.write_case(second_draft, _files(tmp_path), root)
    assert first["case_id"] != second["case_id"] and first["split"] == second["split"]


def test_ingest_reads_each_dependency_from_its_source_path(tmp_path: Path, monkeypatch) -> None:
    # rec11/rec12: a per-file map in the 4096-byte worker packet could not hold a whole board's
    # dependencies; the draft names each file itself and the store drops the local path.
    root = tmp_path / "datasets"
    monkeypatch.setenv(ds.ROOT_ENV, str(root))
    files = _files(tmp_path)
    draft = _draft()
    for item in draft["dependencies"]:
        item["source_path"] = str(Path("..") / "src" / files[item["layout_path"]].name)
    draft_path = tmp_path / "scratch" / "draft.json"
    draft_path.parent.mkdir()
    draft_path.write_text(json.dumps(draft), encoding="utf-8")
    assert ds.main(["ingest", "--draft", str(draft_path)]) == 0
    [case_dir] = (root / "cases").iterdir()
    restored = ds.restore_case(case_dir.name, tmp_path / "restored", root)
    assert restored["board.kicad_pcb"].read_text(encoding="utf-8") == "(kicad_pcb)"
    assert all("source_path" not in item for item in ds.read_case(case_dir.name, root)["dependencies"])
