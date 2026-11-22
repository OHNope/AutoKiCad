"""Coverage for the standalone read_pcb_drc_report tool.

The tool reuses ``cli.run_pcb_drc`` (patched here, mirroring how the rest of the
suite stubs it with a minimal ``{"success": True, "clean": True}`` dict) and must
stay mock-tolerant of that minimal shape exactly like ``_drc_summary`` in
``pcb_generation.py`` does.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from kicad_auto_mcp import server
from kicad_auto_mcp.core import cli
from kicad_auto_mcp.tools.pcb_read_tools import read_pcb_drc_report


def _report() -> dict:
    """A plausible KiCad DRC report: two clearance errors, eleven silk warnings and one
    starved thermal, plus two unconnected items -- enough to exercise error-first ordering,
    per-type rollup and truncation.
    """
    violations = [
        {"type": "clearance", "severity": "error", "description": "clear 1",
         "items": [{"uuid": "v1", "pos": {"x": 1, "y": 2}, "description": "track/pad"},
                   {"uuid": "v1b", "pos": {"x": 3, "y": 4}, "description": "track/via"}]},
        {"type": "silk_over_copper", "severity": "warning", "description": "silk 1", "items": []},
        {"type": "clearance", "severity": "error", "description": "clear 2",
         "items": [{"pos": {"x": 5, "y": 6}, "description": "pad/pad"}]},
        {"type": "starved_thermal", "severity": "warning", "description": "starved 1",
         "items": [{"uuid": "st", "pos": {"x": 7, "y": 8}}]},
    ]
    violations += [{"type": "silk_over_copper", "severity": "warning",
                    "description": f"silk {index}", "items": []}
                   for index in range(2, 12)]
    return {
        "success": True,
        "clean": False,
        "report": {
            "violations": violations,
            "unconnected_items": [
                {"description": "Missing connection between items", "items": [
                    {"description": "Pad 1 [GND] of U1 on F.Cu", "uuid": "p1"},
                    {"description": "Pad 3 [GND] of U2 on F.Cu", "uuid": "p2"}]},
                {"description": "Missing connection between items", "items": []},
            ],
        },
    }


def test_cli_drc_counts_a_zone_cited_against_itself_like_kicad(monkeypatch, tmp_path: Path) -> None:
    board = tmp_path / "candidate.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    monkeypatch.setattr(cli, "_snapshot_key", lambda *args, **kwargs: (str(board), "test"))

    def fake_run(stage, args, **kwargs):
        output = Path(args[args.index("-o") + 1])
        output.write_text(json.dumps({
            "violations": [],
            "unconnected_items": [{
                "items": [
                    {"uuid": "zone-1", "description": "Zone [GND] on F.Cu"},
                    {"uuid": "zone-1", "description": "Zone [GND] on F.Cu"},
                ],
            }],
        }), encoding="utf-8")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(cli, "run_kicad_cli", fake_run)
    result = cli.run_pcb_drc(board)

    assert result["clean"] is False
    assert result["unconnected_count"] == 1
    assert result["zone_fragment_unconnected_count"] == 1


def _board(tmp_path: Path) -> Path:
    board = tmp_path / "candidate.kicad_pcb"
    board.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        "  (general (thickness 1.6))\n"
        "  (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal) (44 \"Edge.Cuts\" user))\n"
        "  (net 0 \"\"))",
        encoding="utf-8",
    )
    return board


def test_clean_report_keeps_empty_type_counts_on_the_wire(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda board: {
        "success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}})
    result = asyncio.run(server.mcp.call_tool_as_client(
        "read_pcb_drc_report", {"board_path": str(_board(tmp_path))}))
    assert not result.isError
    assert result.structuredContent["by_type"] == {}


def test_compact_returns_counts_rollup_and_bounded_error_first_digests(
        tmp_path: Path, monkeypatch) -> None:
    board = _board(tmp_path)
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda _board: _report())

    result = read_pcb_drc_report(str(board))

    assert result["success"] is True
    assert result["response_profile"] == "compact"
    assert result["schema_version"] == "pcb_drc_report.v1"
    assert result["clean"] is False
    assert result["violation_count"] == 14
    assert result["unconnected_count"] == 2
    assert result["total_count"] == 16
    assert result["by_type"] == {"clearance": 2, "silk_over_copper": 11, "starved_thermal": 1}
    # Errors first, then warnings; bounded to the compact limit.
    assert [item["type"] for item in result["violations"][:2]] == ["clearance", "clearance"]
    assert len(result["violations"]) == 8
    assert result["violations_truncated"] is True
    assert len(result["unconnected_items"]) == 2
    assert result["unconnected_truncated"] is False
    # The complete report is not inlined but stays addressable through the artifact.
    assert "report" not in result
    # The mock board has no objects, so no cited uuid resolves to an alias and the raw
    # UUID is dropped -- the AI sees only human facts (pos/description/reference/pin/net).
    first = result["violations"][0]
    assert "uuid" not in first and "alias" not in first
    assert first["pos"] == {"x": 1, "y": 2}
    assert first["items"] == [{"pos": {"x": 1, "y": 2}, "description": "track/pad"},
                              {"pos": {"x": 3, "y": 4}, "description": "track/via"}]
    unconnected = result["unconnected_items"][0]
    assert unconnected["pad1"] == {"reference": "U1", "pin": "1", "net": "GND"}
    assert "uuid" not in unconnected["pad1"]
    assert result["unconnected_items"][1]["pad1"] is None

    # A zone reported unconnected to itself is one pour split into islands: a counted open.
    zone = {"uuid": "zone-gnd", "description": "Zone [GND] on F.Cu"}
    real_open = {"netname": "SIG", "description": "unconnected SIG", "items": [
        {"uuid": "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "description": "Pad 1 [SIG] of J1 on F.Cu"},
        {"uuid": "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "description": "Pad 2 [SIG] of J2 on F.Cu"},
    ]}
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda _board: {
        "success": True, "clean": False,
        "report": {"violations": [], "unconnected_items": [
            {"description": "Zone [GND] on F.Cu", "items": [zone, dict(zone)]}, real_open,
        ]},
    })
    zoned = read_pcb_drc_report(str(board))
    assert zoned["unconnected_count"] == 2
    assert zoned["zone_fragment_unconnected_count"] == 1
    assert [(item["netname"], item.get("kind")) for item in zoned["unconnected_items"]] == [
        ("GND", "zone_fragment"), ("SIG", None)]
    assert zoned["zone_fragments"] == [{"located": False, "reason": "zone_not_on_board"}]


def test_compact_artifact_keeps_the_complete_report_on_disk(tmp_path: Path, monkeypatch) -> None:
    board = _board(tmp_path)
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda _board: _report())

    result = read_pcb_drc_report(str(board))

    artifact = result["drc_artifact"]
    assert artifact["artifact_id"].startswith("artifact:")
    assert "sha256" not in artifact and "path" not in artifact
    relative = artifact["artifact_id"].removeprefix("artifact:")
    payload = json.loads(Path(board.parent / relative).read_text(encoding="utf-8"))
    assert payload["violation_count"] == 14
    assert len(payload["violations"]) == 14
    assert payload["report"]["violations"][0]["type"] == "clearance"


def test_full_inlines_the_complete_report(tmp_path: Path, monkeypatch) -> None:
    board = _board(tmp_path)
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda _board: _report())

    summary = read_pcb_drc_report(str(board), response_profile="summary")
    # summary is a larger bounded slice: everything here, but still no inline report.
    assert len(summary["violations"]) == 14
    assert summary["violations_truncated"] is False
    assert "report" not in summary

    result = read_pcb_drc_report(str(board), response_profile="full")

    assert result["response_profile"] == "full"
    assert len(result["violations"]) == 14
    assert result["report"]["violations"][0]["type"] == "clearance"
    assert "violations_truncated" not in result


def test_unbacked_keeps_the_full_report_inline_as_the_only_copy(tmp_path: Path, monkeypatch) -> None:
    board = _board(tmp_path)
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda _board: _report())

    result = read_pcb_drc_report(str(board), artifact_backed=False)

    assert result["artifact_backed"] is False
    assert "drc_artifact" not in result
    assert len(result["violations"]) == 14
    assert "report" in result


def test_provider_failure_returns_a_clean_dict(tmp_path: Path, monkeypatch) -> None:
    board = _board(tmp_path)
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc",
                        lambda _board: {"success": False, "error": "boom"})

    result = read_pcb_drc_report(str(board))

    assert result["success"] is False
    assert result["error_code"] == "provider_unavailable"

    # A provider that raises is caught into the same error envelope.
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc",
                        lambda _board: (_ for _ in ()).throw(RuntimeError("kicad-cli exploded")))
    raised = read_pcb_drc_report(str(board))
    assert raised["success"] is False
    assert "kicad-cli exploded" in raised["message"]


def test_invalid_board_path_and_profile_return_clean_errors(tmp_path: Path, monkeypatch) -> None:
    board = _board(tmp_path)
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda _board: _report())

    bad_suffix = read_pcb_drc_report(str(board) + ".txt")
    assert bad_suffix["success"] is False

    bad_profile = read_pcb_drc_report(str(board), response_profile="verbose")
    assert bad_profile["success"] is False
    assert "response_profile" in bad_profile["message"]

    bad_artifact = read_pcb_drc_report(str(board), artifact_backed="yes")
    assert bad_artifact["success"] is False
    assert "artifact_backed" in bad_artifact["message"]
