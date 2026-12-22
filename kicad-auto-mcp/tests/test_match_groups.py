"""Match groups: a restored dataset case binds its handoff and reproduces the review's
``match_group`` finding, and placement reports the tuning debt its poses leave."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from semantic_fixtures import semantic_documents

from kicad_auto_mcp.core import dataset_store as ds
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_layer_roles import board_stackup
from kicad_auto_mcp.pcb.pcb_semantic_inputs import board_semantic_documents
from kicad_auto_mcp.pcb.pcb_signal_path_feasibility import signal_path_feasibility
from kicad_auto_mcp.pcb.pcb_signal_paths import (
    MATCH_CHECK, evaluate_signal_paths, handoff_source_ids,
)

NETS = ("D0", "SIG")
GROUP = {"group_id": "sdio", "reference_path": "sig",
         "timing": {"basis": "limit", "window_mm": 1.27,
                    "internal_skew": {"ps": 0, "note": "bare parts"}},
         "evidence_refs": ["source.espressif#sdio"]}


def _path(path_id: str, driver: str, receiver: str, timing: dict) -> dict:
    return {"path_id": path_id, "class": "high_speed", "direction": "unidirectional",
            "driver": driver, "receivers": [receiver], "series_elements": [], "branches": [],
            "evidence_refs": ["source.espressif#sdio"], "match_group": {**GROUP, "timing": timing}}


def _part(reference: str, at: tuple[float, float], number: str, net: str) -> str:
    code = NETS.index(net) + 1
    return (f'(footprint "Test:P" (layer "F.Cu") (uuid "fp-{reference}") (at {at[0]} {at[1]}) '
            f'(property "Reference" "{reference}") (pad "{number}" smd rect (at 0 0) '
            f'(size 0.6 0.6) (layers "F.Cu") (net {code} "{net}") (uuid "{reference}-{number}")))')


def _track(net: str, a: tuple[float, float], b: tuple[float, float], uid: int) -> str:
    return (f"(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.2) (layer \"F.Cu\") "
            f'(net {NETS.index(net) + 1}) (uuid "00000000-0000-4000-8000-{uid:012x}"))')


def _edges(x0: float, y0: float, x1: float, y1: float) -> str:
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return "".join(
        f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type default)) '
        f'(layer "Edge.Cuts") (uuid "e{i}"))'
        for i, (a, b) in enumerate(zip(corners, corners[1:] + corners[:1])))


def _case(root: Path, nets: tuple[str, ...], body: str, paths: list[dict]) -> dict[str, Path]:
    """A two-layer board of ``body`` and the handoff files declaring ``paths``."""
    root.mkdir(parents=True)
    board = root / "board.kicad_pcb"
    table = " ".join(f'(net {code} "{name}")' for code, name in enumerate(nets, start=1))
    board.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n  (general (thickness 1.6))\n"
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        f'  (setup (pad_to_mask_clearance 0))\n  (net 0 "") {table}\n  {body}\n)\n',
        encoding="utf-8")
    documents = semantic_documents("sem-tune", coverage={
        "status": "complete", "covered_scopes": ["pcb_placement.signal_paths"],
        "degraded_scopes": [], "blocked_scopes": [], "unresolved_items": [],
        "readiness": {"schematic_ready": True, "pcb_ready": True, "schematic_blockers": [],
                      "pcb_blockers": []}}, signal_paths=paths)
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


def _sources(root: Path, timing: dict) -> dict[str, Path]:
    """A board whose D0 runs 12 mm against a 20 mm SIG reference, and its handoff files."""
    sig = [(0, 6), (0, 10), (12, 10), (12, 6)]
    body = (_part("U1", (0, 0), "1", "D0") + _part("J2", (12, 0), "1", "D0")
            + _part("U2", (0, 6), "2", "SIG") + _part("J3", (12, 6), "2", "SIG")
            + _track("D0", (0, 0), (12, 0), 1)
            + "".join(_track("SIG", a, b, 10 + i) for i, (a, b) in enumerate(zip(sig, sig[1:])))
            + _edges(-3, -4, 15, 13))
    return _case(root, NETS, body, [_path("sig", "U2.2", "J3.2", timing),
                                    _path("d0", "U1.1", "J2.1", timing)])


def _restored(tmp_path: Path, timing: dict = GROUP["timing"], sources=None) -> Path:
    files = (sources or (lambda root: _sources(root, timing)))(tmp_path / "run")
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
    stackup = board_stackup(board)
    result = evaluate_signal_paths(read_pcb_graph(board), documents["pcb_guidance"],
                                   handoff_source_ids(documents), stackup)[MATCH_CHECK]
    assert (result["status"], result["level"]) == ("fail", "must")
    # Evidence that resolves to no source never makes the limit a must.
    unresolved = evaluate_signal_paths(read_pcb_graph(board), documents["pcb_guidance"],
                                       frozenset(), stackup)[MATCH_CHECK]
    assert unresolved["level"] == "should"


def test_placement_reports_tuning_debt_only_past_the_budget(tmp_path: Path) -> None:
    def debt(root: Path, timing: dict) -> float:
        board = _restored(root, timing)
        graph = read_pcb_graph(board)
        # Poses alone already put the reference 8 mm beyond d0.
        next(pad for pad in graph["objects"]["pads"] if pad["reference"] == "J3")["position"]["x_mm"] += 8
        return signal_path_feasibility(graph, board_semantic_documents(board)["pcb_guidance"],
                                       frozenset(), board_stackup(board), {})["tuning_debt_mm"]
    assert debt(tmp_path / "limit", GROUP["timing"]) == pytest.approx(6.73, abs=0.01)
    assert debt(tmp_path / "clock", {"basis": "clock", "clock_mhz": 40,
                                     "internal_skew": {"ps": 0, "note": "bare parts"}}) == 0.0
