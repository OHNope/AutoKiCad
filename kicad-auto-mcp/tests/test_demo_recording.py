"""A recording project gets one frame per tool call that changed it, and none for a dry run."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from kicad_auto_mcp import server
from kicad_auto_mcp.core.demo_recording import (frame_files, list_frames, start_recording,
                                                stop_recording)
from kicad_auto_mcp.sch.authoring import create_schematic_file


def _call(name: str, arguments: dict) -> dict:
    result = asyncio.run(server.mcp.call_tool_as_client(name, arguments))
    assert not result.isError, result
    return result.structuredContent


def _wire(schematic: Path, y: float) -> None:
    preview = _call("add_schematic_wire", {"schematic_path": str(schematic),
                                           "start": [25.4, y], "end": [50.8, y]})
    _call("add_schematic_wire", {"schematic_path": str(schematic),
                                 "plan_id": preview["plan_id"], "dry_run": False})


@pytest.mark.kicad
def test_registered_tools_record_frames_only_for_real_changes(tmp_path: Path) -> None:
    schematic = tmp_path / "demo.kicad_sch"
    create_schematic_file(schematic, "Demo")
    (tmp_path / "demo.kicad_pro").write_text("{}\n")
    start_recording(tmp_path / "demo.kicad_pro")
    assert [frame["name"] for frame in list_frames(tmp_path)] == ["0000-start"]

    _wire(schematic, 25.4)
    frames = list_frames(tmp_path)
    # The dry run that planned the wire changed nothing and left no frame.
    assert [frame["name"] for frame in frames] == ["0000-start", "0001-add_schematic_wire"]
    assert frames[-1]["changed"] == ["demo.kicad_sch"]
    assert frame_files(frames[-1])["demo.kicad_sch"].read_bytes() == schematic.read_bytes()
    assert frame_files(frames[-1])["demo.kicad_pro"] == frame_files(frames[0])["demo.kicad_pro"]

    stop_recording(tmp_path)
    _wire(schematic, 30.48)
    assert len(list_frames(tmp_path)) == 2
