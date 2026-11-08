"""Match groups end to end: a restored dataset case binds its handoff and reproduces the review's
``match_group`` finding, and length tuning brings the group inside its window as the review
measures it."""

from __future__ import annotations

import json
from pathlib import Path

from semantic_fixtures import semantic_documents

from kicad_auto_mcp.core import dataset_store as ds
from kicad_auto_mcp.pcb.pcb_board import apply_board_operations, read_pcb_graph
from kicad_auto_mcp.pcb.pcb_length_tuning import plan_length_tuning
from kicad_auto_mcp.pcb.pcb_semantic_inputs import board_semantic_documents
from kicad_auto_mcp.pcb.pcb_signal_paths import (MATCH_CHECK, evaluate_signal_paths,
                                                 handoff_source_ids, match_groups, path_lengths)

NETS = ("D0", "SIG")
GROUP = {"group_id": "sdio", "reference_path": "sig", "window_mm": 1.27,
         "evidence_refs": ["source.espressif#sdio"]}


def _path(path_id: str, driver: str, receiver: str) -> dict:
    return {"path_id": path_id, "class": "high_speed", "direction": "unidirectional",
            "driver": driver, "receivers": [receiver], "series_elements": [], "branches": [],
            "evidence_refs": ["source.espressif#sdio"], "match_group": GROUP}


def _part(reference: str, at: tuple[float, float], number: str, net: str) -> str:
    code = NETS.index(net) + 1
    return (f'(footprint "Test:P" (layer "F.Cu") (uuid "fp-{reference}") (at {at[0]} {at[1]}) '
            f'(property "Reference" "{reference}") (pad "{number}" smd rect (at 0 0) '
            f'(size 0.6 0.6) (layers "F.Cu") (net {code} "{net}") (uuid "{reference}-{number}")))')


def _track(net: str, a: tuple[float, float], b: tuple[float, float], uid: int) -> str:
    return (f"(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.2) (layer \"F.Cu\") "
            f'(net {NETS.index(net) + 1}) (uuid "00000000-0000-4000-8000-{uid:012x}"))')


def _sources(root: Path) -> dict[str, Path]:
    """A board whose D0 runs 12 mm against a 20 mm SIG reference, and its handoff files."""
    sig = [(0, 6), (0, 10), (12, 10), (12, 6)]
    edges = "".join(
        f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type default)) '
        f'(layer "Edge.Cuts") (uuid "e{i}"))'
        for i, (a, b) in enumerate([((-3, -4), (15, -4)), ((15, -4), (15, 13)),
                                    ((15, 13), (-3, 13)), ((-3, 13), (-3, -4))]))
    body = (_part("U1", (0, 0), "1", "D0") + _part("J2", (12, 0), "1", "D0")
            + _part("U2", (0, 6), "2", "SIG") + _part("J3", (12, 6), "2", "SIG")
            + _track("D0", (0, 0), (12, 0), 1)
            + "".join(_track("SIG", a, b, 10 + i) for i, (a, b) in enumerate(zip(sig, sig[1:])))
            + edges)
    root.mkdir(parents=True)
    board = root / "board.kicad_pcb"
    board.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n  (general (thickness 1.6))\n"
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        '  (setup (pad_to_mask_clearance 0))\n  (net 0 "") (net 1 "D0") (net 2 "SIG")\n'
        f"  {body}\n)\n", encoding="utf-8")
    documents = semantic_documents("sem-tune", coverage={
        "status": "complete", "covered_scopes": ["pcb_placement.signal_paths"],
        "degraded_scopes": [], "blocked_scopes": [], "unresolved_items": [],
        "readiness": {"schematic_ready": True, "pcb_ready": True, "schematic_blockers": [],
                      "pcb_blockers": []}},
                                   signal_paths=[_path("sig", "U2.2", "J3.2"),
                                                 _path("d0", "U1.1", "J2.1")])
    documents["source_refs"]["items"] = [{"source_id": "source.espressif"}]
    files = {"board.kicad_pcb": board}
    for kind, document in documents.items():
        path = root / "semantic" / f"{kind}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")
        files[f"semantic/{kind}.json"] = path
    # The handoff index and projection are semantic documents of the case too, not artifacts.
    for name, schema in (("handoff", "sch_semantic_analysis_handoff.v1"),
                         ("schematic_projection", "schematic_projection.v1")):
        path = root / "semantic" / f"{name}.json"
        path.write_text(json.dumps({"schema_version": schema}), encoding="utf-8")
        files[f"semantic/{name}.json"] = path
    return files


def _restored(tmp_path: Path) -> Path:
    files = _sources(tmp_path / "run")
    draft = {"schema_version": ds.CASE_SCHEMA, "case_type": "failure",
             "source": {"project": "tune", "family": "tune", "run_id": "r1"},
             "dependencies": [{"layout_path": layout, "role": "board" if layout.endswith(".kicad_pcb")
                               else "semantic"} for layout in files],
             "versions": {"tool_build": "t", "kicad": None, "engine": None, "evaluators": {}},
             "request": None, "observed_metrics": {}, "expected_constraints": [],
             "adjudicated_labels": [],
             "failure_reason": {"category": "electrical", "detail": "match_group"}}
    root = tmp_path / "datasets"
    row = ds.write_case(draft, files, root)
    ds.restore_case(row["case_id"], tmp_path / "restored", root)
    return tmp_path / "restored" / "board.kicad_pcb"


def test_a_restored_case_reproduces_its_match_group_finding(tmp_path: Path) -> None:
    board = _restored(tmp_path)
    documents = board_semantic_documents(board)
    result = evaluate_signal_paths(read_pcb_graph(board), documents["pcb_guidance"],
                                   handoff_source_ids(documents))[MATCH_CHECK]
    assert (result["status"], result["level"]) == ("fail", "must")
    # Evidence that resolves to no source never makes the window a must.
    unresolved = evaluate_signal_paths(read_pcb_graph(board), documents["pcb_guidance"],
                                       frozenset())[MATCH_CHECK]
    assert unresolved["level"] == "should"


def test_length_tuning_brings_the_group_inside_its_window_as_the_review_measures_it(
        tmp_path: Path) -> None:
    board = _restored(tmp_path)
    plan = plan_length_tuning(board, group_ids=None, max_height_mm=1.5, partial_ok=False)
    assert plan["success"], plan.get("failure_reason")
    assert plan["groups"][0]["needs"][0]["path_id"] == "d0"
    _, text = apply_board_operations(board, plan["operations"])
    board.write_text(text, encoding="utf-8")
    graph = read_pcb_graph(board)
    paths = board_semantic_documents(board)["pcb_guidance"]["signal_paths"]
    lengths = path_lengths(graph, paths)
    for path_id, predicted in plan["groups"][0]["predicted"].items():
        assert abs(lengths[path_id]["length_mm"] - predicted) < 0.05
    group = match_groups(paths, lengths, frozenset())[0]
    assert all(abs(row["delta_mm"]) <= GROUP["window_mm"] for row in group["members"])
