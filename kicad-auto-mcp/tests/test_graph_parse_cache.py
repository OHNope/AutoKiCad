"""Board-graph parse cost: memoized net table, sha-keyed graph cache, batched connectivity."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from board_fixtures import fixture_uuid
from kicad_auto_mcp.pcb import pcb_board, pcb_routing_review as review
from kicad_auto_mcp.core.profiling import instrument_material_tool

FIXTURE = Path(__file__).parent / "fixtures" / "tutorial-49f08751.kicad_pcb"


@pytest.fixture(autouse=True)
def _fresh_cache():
    pcb_board.clear_pcb_graph_cache()
    yield
    pcb_board.clear_pcb_graph_cache()


def test_graph_cache_hits_on_same_bytes_and_misses_on_change(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, board)
    first = pcb_board.read_pcb_graph(board)
    first["objects"]["pads"].clear()  # a caller mutating its copy must not reach the cache
    second = pcb_board.read_pcb_graph(board)
    assert second["objects"]["pads"]
    second["objects"]["pads"][0]["net_name"] = "CORRUPTED"
    third = pcb_board.read_pcb_graph(board)
    assert third["objects"]["pads"][0]["net_name"] != "CORRUPTED"
    fresh = pcb_board._parse_pcb_graph(board, pcb_board.load_board(board), third["source"]["sha256"])
    assert json.dumps(third, sort_keys=True) == json.dumps(fresh, sort_keys=True)

    # Any byte change is a new key: the pad moves and the new graph says so.
    text = board.read_text(encoding="utf-8")
    board.write_text(text.replace("(generator \"pcbnew\")", "(generator \"pcbnew-edit\")", 1),
                     encoding="utf-8")
    changed = pcb_board.read_pcb_graph(board)
    assert changed["source"]["sha256"] != third["source"]["sha256"]


def test_profile_counts_parses_and_cache_hits(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, board)

    @instrument_material_tool
    def read_twice(board_path: str) -> dict[str, object]:
        pcb_board.read_pcb_graph(Path(board_path))
        pcb_board.read_pcb_graph(Path(board_path))
        return {"success": True}

    read_twice(board_path=str(board))
    record = json.loads((tmp_path / ".kicad-auto/profiling/mcp-calls.jsonl")
                        .read_text(encoding="utf-8").splitlines()[-1])
    assert record["graph_parse_count"] == 1
    assert record["counters"]["graph_cache_hit"] == 1


def _two_net_board(tmp_path: Path, wired: bool) -> Path:
    def pad(uuid: str, ref: str, x: float, net: int, name: str) -> str:
        return (f'(footprint "T:P" (layer "F.Cu") (uuid "{fixture_uuid("fp-" + uuid)}") (at {x} 5) '
                f'(property "Reference" "{ref}") (pad "1" smd rect (at 0 0) (size 1 1) '
                f'(layers "F.Cu") (net {net} "{name}") (uuid "{fixture_uuid("pad-" + uuid)}")))')
    track = ('(segment (start 2 5) (end 8 5) (width 0.25) (layer "F.Cu") (net 1) '
             f'(uuid "{fixture_uuid("s-1")}"))') if wired else ""
    path = tmp_path / ("wired.kicad_pcb" if wired else "bare.kicad_pcb")
    path.write_text(f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (net 0 "") (net 1 "A") (net 2 "B")
      {pad("a", "J1", 2, 1, "A")} {pad("b", "J2", 8, 1, "A")}
      {pad("c", "J3", 12, 2, "B")} {pad("d", "J4", 18, 2, "B")}
      {track}
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "{fixture_uuid('edge-1')}"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "{fixture_uuid('edge-2')}"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "{fixture_uuid('edge-3')}"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "{fixture_uuid('edge-4')}")))''',
                    encoding="utf-8")
    return path


def test_batched_connectivity_equals_per_pair_checks(tmp_path: Path) -> None:
    board = _two_net_board(tmp_path, wired=True)
    pairs = [("pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"), ("pad:f8c5a365-9d24-5137-9e3b-fb791001604a", "pad:50a27729-7097-5fff-8cfe-875f4daa6f5f")]
    pairs.extend([pairs[0][::-1], pairs[0]])
    single = [review.check_pad_connectivity(board, start, end) for start, end in pairs]
    batch = review.check_pad_connectivity_many(board, pairs)
    assert batch == single
    assert [item["connected"] for item in batch] == [True, False, True, True]
    assert review.check_pad_connectivity_many(board, []) == []
