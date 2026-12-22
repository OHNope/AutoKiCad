"""The copper write path on a real board: the agent draws, the tool measures, KiCad confirms."""

from __future__ import annotations

from pathlib import Path

import pytest

from board_fixtures import routing_board, workspace_candidate
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.tools.pcb_workspace_tools import apply_pcb_workspace_patch


def _tracks(points: list[list[float]]) -> list[dict]:
    return [{"op": "add_track", "arguments": {"start": start, "end": end, "width_mm": 0.25,
                                              "layer": "F.Cu", "net_name": "SIG"}}
            for start, end in zip(points, points[1:])]


@pytest.mark.kicad
def test_drawn_copper_is_committed_only_when_it_is_clear_and_joins_its_pads(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = str(create_workspace(active, tmp_path / "runs", "copper")["workspace"])
    candidate = workspace_candidate(Path(workspace))
    before = candidate.read_bytes()
    pair = [["J1.1", "J2.1"]]

    # Straight through U1's BLOCK pad: the preview names the operation, the commit writes nothing.
    crossing = _tracks([[2, 5], [18, 5]])
    preview = apply_pcb_workspace_patch(workspace, crossing, must_join=pair)
    assert preview["status"] == "previewed" and preview["detail"]["copper"]["clear"] is False
    assert preview["detail"]["copper"]["findings"][0]["operation_index"] == 0
    refused = apply_pcb_workspace_patch(workspace, crossing, must_join=pair, dry_run=False)
    assert refused["status"] == "rejected"

    # Clear of everything but short of J2: legal copper that does not make the declared connection.
    detour = _tracks([[2, 5], [4.5, 2.5], [15.5, 2.5], [18, 5]])
    short = apply_pcb_workspace_patch(workspace, detour[:-1], must_join=pair, dry_run=False)
    assert short["status"] == "rejected"
    assert short["validation"]["checks"]["connectivity"]["status"] == "rejected"
    assert candidate.read_bytes() == before

    committed = apply_pcb_workspace_patch(workspace, detour, must_join=pair, dry_run=False)
    assert committed["status"] == "committed", committed
    tracks = read_pcb_graph(candidate)["objects"]["tracks"]
    assert len(tracks) == 3 and not any(track.get("locked") for track in tracks)

    # Taking a joining track away while drawing on the net opens a pair that was joined.
    removed = {"op": "remove_track", "target": {"kicad_uuid": tracks[-1]["kicad_uuid"]},
               "arguments": {}}
    opened = apply_pcb_workspace_patch(workspace, [removed, *_tracks([[2, 5], [2, 6]])])
    assert opened["detail"]["copper"]["opened_count"] == 1
