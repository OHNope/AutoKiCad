"""Match groups end to end: a restored dataset case binds its handoff and reproduces the review's
``match_group`` finding, and length tuning brings the group inside its budget as the review
measures it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from semantic_fixtures import semantic_documents

from kicad_auto_mcp.core import dataset_store as ds
from kicad_auto_mcp.pcb.pcb_board import apply_board_operations, read_pcb_graph
from kicad_auto_mcp.pcb.pcb_layer_roles import board_stackup
from kicad_auto_mcp.pcb.pcb_length_tuning import plan_length_tuning
from kicad_auto_mcp.pcb.pcb_routing_review import check_pad_connectivity_many
from kicad_auto_mcp.pcb.pcb_semantic_inputs import board_semantic_documents
from kicad_auto_mcp.pcb.pcb_signal_path_feasibility import signal_path_feasibility
from kicad_auto_mcp.pcb.pcb_signal_paths import (MATCH_CHECK, evaluate_signal_paths,
                                                 handoff_source_ids, match_groups, path_lengths)
from kicad_auto_mcp.pcb.pcb_timing_budget import LayerDelays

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


def test_length_tuning_brings_the_group_inside_its_budget_as_the_review_measures_it(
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
    delays = LayerDelays(board_stackup(board), graph["board"]["copper_layers"])
    assert all(row["verdict"] == "pass"
               for row in match_groups(paths, lengths, frozenset(), delays)[0]["members"])
    # Only as far as the budget's edge: nothing like the 8 mm a zero delta would take.
    assert plan["groups"][0]["needs"][0]["need_mm"] < 7.5


def test_a_group_inside_its_clock_budget_asks_for_no_tuning(tmp_path: Path) -> None:
    board = _restored(tmp_path, {"basis": "clock", "clock_mhz": 40,
                                 "internal_skew": {"ps": 100, "note": "assumed"}})
    plan = plan_length_tuning(board, group_ids=None, max_height_mm=1.5, partial_ok=False)
    assert plan["success"] and plan["operations"] == []
    assert (plan["groups"][0]["status"], plan["groups"][0]["level"]) == ("within_budget", "should")


def test_a_window_narrower_than_the_uncertainty_is_undetermined_not_tuned(tmp_path: Path) -> None:
    board = _restored(tmp_path, {"basis": "guide_window", "window_mm": 1.27,
                                 "internal_skew": {"ps": 100, "note": "assumed"}})
    plan = plan_length_tuning(board, group_ids=None, max_height_mm=1.5, partial_ok=False)
    assert plan["success"] and plan["operations"] == []
    assert plan["groups"][0]["status"] == "undetermined"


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


#: Two pairs between two connectors on one edge, both opening down: A runs inside B's U.
PAIR_NETS = ("A_P", "A_N", "B_P", "B_N")
PAIR_PADS = {"J1": {"1": ("B_P", 2.4), "2": ("B_N", 3.0), "3": ("A_P", 3.6), "4": ("A_N", 4.2)},
             "J2": {"1": ("A_N", 20.0), "2": ("A_P", 20.6), "3": ("B_N", 21.2), "4": ("B_P", 21.8)}}
PAIR_PROFILE = {"schema_version": "special_routing_profile.v1", "profile_id": "nested",
                "kind": "differential_pair", "coupling": "continuous",
                "evidence_refs": [{"source": "fabrication_profile", "ref": "source.espressif#mipi",
                                   "note": "100 ohm pair"}],
                "trace_width_mm": 0.2, "minimum_track_width_mm": 0.2, "target_spacing_mm": 0.45,
                "spacing_tolerance_mm": 0.03, "escape_radius_mm": 1.0, "maximum_vias": 0,
                "skew": {"timing": {"basis": "limit", "window_mm": 0.254,
                                    "internal_skew": {"ps": 0, "note": "connectors"}}}}


def _nested_sources(root: Path) -> dict[str, Path]:
    """Inner pair A and outer pair B unrouted, the board edge just below the pads (the
    connector bodies' place), so both leave upward and A runs inside B's U."""
    body = "".join(
        f'(footprint "Test:FPC" (layer "F.Cu") (uuid "fp-{ref}") (at 0 0) '
        f'(property "Reference" "{ref}") '
        + "".join(f'(pad "{number}" smd rect (at {x} 2) (size 0.3 1.2) (layers "F.Cu") '
                  f'(net {PAIR_NETS.index(net) + 1} "{net}") '
                  f'(uuid "00000000-0000-4000-8000-{100 * int(ref[1]) + int(number):012x}"))'
                  for number, (net, x) in pads.items()) + ")"
        for ref, pads in PAIR_PADS.items()) + _edges(-2, -12, 26, 3.2)
    timing = {"basis": "guide_window", "window_mm": 0.762,
              "internal_skew": {"ps": 0, "note": "connectors"}}
    group = {**GROUP, "group_id": "csi", "reference_path": "b_p", "timing": timing}
    def path(path_id: str, net: str) -> dict:
        ends = {ref: next(number for number, (name, _) in pads.items() if name == net)
                for ref, pads in PAIR_PADS.items()}
        return {**_path(path_id, f"J1.{ends['J1']}", f"J2.{ends['J2']}", timing), "match_group": group}
    return _case(root, PAIR_NETS, body, [path(net.lower(), net) for net in PAIR_NETS])


def test_nested_pairs_are_rerouted_together_inside_their_match_budget(tmp_path: Path) -> None:
    # sc035hgs CSI, 2026-11-17: two FPC connectors side by side on one edge nest every pair
    # inside the next; the inner pair had no room for bumps and the outer one no length yet.
    board = _restored(tmp_path, sources=_nested_sources)
    pairs = [{"profile": PAIR_PROFILE, "net_pad_groups": [[f"J1.{a}", f"J2.{b}"], [f"J1.{c}", f"J2.{d}"]],
              "layer": "F.Cu", "allow_vias": False}
             for a, b, c, d in (("3", "2", "4", "1"), ("1", "4", "2", "3"))]
    plan = plan_length_tuning(board, group_ids=["csi"], max_height_mm=3.0, partial_ok=False,
                              pairs=pairs, clearance_mm=0.15)
    assert plan["success"], plan.get("failure_reason")
    _, text = apply_board_operations(board, plan["operations"])
    board.write_text(text, encoding="utf-8")
    graph = read_pcb_graph(board)
    assert not graph["objects"].get("vias")
    assert all(check["connected"] for check in check_pad_connectivity_many(
        board, [tuple(pair) for pair in plan["pad_pairs"]]))
    paths = board_semantic_documents(board)["pcb_guidance"]["signal_paths"]
    lengths = {path_id: row["length_mm"] for path_id, row in path_lengths(graph, paths).items()}
    for path_id, predicted in plan["groups"][0]["predicted"].items():
        assert abs(lengths[path_id] - predicted) < 0.05
    delays = LayerDelays(board_stackup(board), graph["board"]["copper_layers"])
    assert all(row["verdict"] == "pass" for row in
               match_groups(paths, path_lengths(graph, paths), frozenset(), delays)[0]["members"])
    # Each pair's own skew stays inside its 0.254 mm window: the bumps were coupled.
    for pair in ("a", "b"):
        assert abs(lengths[f"{pair}_p"] - lengths[f"{pair}_n"]) <= 0.254
    # The inner pair gained length: before tuning it was several millimetres short.
    assert lengths["a_p"] > lengths["b_p"] - 0.762
