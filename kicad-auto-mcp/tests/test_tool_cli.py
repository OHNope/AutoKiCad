import asyncio
import io
import json
import subprocess
from pathlib import Path

import pytest

from kicad_auto_mcp.core import build_identity
from kicad_auto_mcp import server, tool_cli
from kicad_auto_mcp.runtime import toolsets
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.app.sch_workflow import workflow_state_path
from kicad_auto_mcp.runtime.mcp_responses import TOOL_VISIBILITY


@pytest.fixture
def isolated_visibility():
    """The CLI activates the process-wide controller; put the ungated surface back."""
    yield TOOL_VISIBILITY
    TOOL_VISIBILITY.deactivate()


@pytest.fixture(autouse=True)
def project_less_run_log(tmp_path: Path, monkeypatch) -> Path:
    """Calls without a project path must not append to the real ~/.kicad-auto run log."""
    directory = tmp_path / "home-run-logs"
    monkeypatch.setenv(tool_cli.RUN_LOG_DIR_ENV, str(directory))
    monkeypatch.delenv(tool_cli.RUN_SESSION_ENV, raising=False)
    monkeypatch.delenv(tool_cli.RUN_LOG_ENV, raising=False)
    return directory


def _envelope(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


@pytest.mark.kicad
def test_public_call_tool_works_without_a_request_context(tmp_path: Path) -> None:
    # FastMCP.call_tool hands the dispatch a Context whose ``session`` raises ValueError.
    schematic = tmp_path / "empty.kicad_sch"
    create_schematic_file(schematic, "No request")

    content, structured = asyncio.run(server.mcp.call_tool(
        "list_schematic_refs", {"schematic_path": str(schematic)},
    ))

    assert structured["success"] is True
    assert json.loads(content[0].text) == structured


@pytest.mark.kicad
def test_call_subcommand_runs_the_tool_and_records_the_build(
        tmp_path: Path, capsys, monkeypatch, isolated_visibility) -> None:
    schematic = tmp_path / "empty.kicad_sch"
    create_schematic_file(schematic, "CLI call")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"schematic_path": str(schematic)})))

    with pytest.raises(SystemExit) as exited:
        server.main(["call", "list_schematic_refs", "--json", "-", "--profile", "sch",
                     "--out", str(tmp_path / "envelope.json")])

    assert exited.value.code == tool_cli.EXIT_OK
    envelope = _envelope(capsys)
    assert envelope == json.loads((tmp_path / "envelope.json").read_text(encoding="utf-8"))
    assert envelope["schema_version"] == tool_cli.SCHEMA_VERSION
    assert envelope["arguments"] == {"schematic_path": str(schematic)}
    assert envelope["is_error"] is False
    assert envelope["result"]["success"] is True
    pinned = build_identity.capture_build()
    assert envelope["build"]["git_sha"] == pinned["git_sha"]
    assert envelope["build"]["dirty"] == pinned["dirty"]
    assert isolated_visibility.profile == "sch"


def test_call_reports_input_schema_errors_as_tool_errors(capsys, isolated_visibility) -> None:
    status = tool_cli.main(["list_schematic_refs", "--json", '{"schematic_path": 3}'])

    assert status == tool_cli.EXIT_TOOL_ERROR
    envelope = _envelope(capsys)
    assert envelope["is_error"] is True
    assert envelope["error"]["error_code"] == "invalid_tool_input"
    assert envelope["error"]["reason"]["json_pointer"] == "/schematic_path"


def test_call_rejects_arguments_that_are_not_an_object(capsys) -> None:
    assert tool_cli.main(["server_info", "--json", "[1]"]) == tool_cli.EXIT_USAGE
    assert capsys.readouterr().out == ""


@pytest.mark.kicad
def test_call_is_gated_by_the_workflow_phase_persisted_on_disk(
        tmp_path: Path, capsys, isolated_visibility) -> None:
    schematic = tmp_path / "gated.kicad_sch"
    create_schematic_file(schematic, "Gated")
    state = workflow_state_path(schematic)
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"phase": "requirements", "status": "active",
                                 "schematic_path": str(schematic)}), encoding="utf-8")

    status = tool_cli.main(["add_schematic_symbol", "--profile", "sch", "--json",
                            json.dumps({"schematic_path": str(schematic)})])

    assert status == tool_cli.EXIT_TOOL_ERROR
    error = _envelope(capsys)["error"]
    assert error["error_code"] == "tool_not_allowed_in_phase"
    assert error["reason"]["phase"] == "requirements"


@pytest.mark.kicad
def test_expect_build_refuses_differing_sources_unless_allowed(
        tmp_path: Path, monkeypatch, isolated_visibility) -> None:
    calls = []
    monkeypatch.setattr(tool_cli, "compare_to_expected", lambda sha: calls.append(sha) or {
        "expected_build": sha, "matches_expected": False,
        "differing_paths": ["kicad-auto-mcp/src/kicad_auto_mcp/router.py"],
    })
    schematic = tmp_path / "pinned.kicad_sch"
    create_schematic_file(schematic, "Pinned")
    arguments = {"schematic_path": str(schematic)}

    status, envelope = tool_cli.run_call("list_schematic_refs", arguments, expect_build="8d99f92")
    assert status == tool_cli.EXIT_BUILD_REFUSED
    assert envelope["error"]["error_code"] == "build_mismatch"
    assert "result" not in envelope

    status, envelope = tool_cli.run_call("list_schematic_refs", arguments,
                                         expect_build="8d99f92", allow_dirty=True)
    assert status == tool_cli.EXIT_OK
    assert envelope["build"]["allow_dirty"] is True
    assert envelope["build"]["differing_paths"] == ["kicad-auto-mcp/src/kicad_auto_mcp/router.py"]
    assert calls == ["8d99f92", "8d99f92"]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def test_build_identity_tracks_only_executed_sources(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "checkout"
    package = root / "kicad-auto-mcp" / "src" / "kicad_auto_mcp"
    package.mkdir(parents=True)
    (package / "router.py").write_text("A = 1\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "notes.md").write_text("v1\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-q", "-m", "build")
    built = _git(root, "rev-parse", "HEAD")
    monkeypatch.setattr(build_identity, "SOURCE_ROOT", root)
    monkeypatch.delenv("KICAD_AUTO_MCP_GIT_SHA", raising=False)

    # A docs-only edit leaves the executed build clean and identical to the pin.
    (root / "docs" / "notes.md").write_text("v2\n", encoding="utf-8")
    assert build_identity.probe_build()["dirty"] is False
    assert build_identity.compare_to_expected(built[:7])["matches_expected"] is True

    (package / "router.py").write_text("A = 2\n", encoding="utf-8")
    (package / "new_tool.py").write_text("", encoding="utf-8")
    probe = build_identity.probe_build()
    assert probe["git_sha"] == built
    assert probe["dirty"] is True
    assert probe["dirty_paths"] == ["kicad-auto-mcp/src/kicad_auto_mcp/new_tool.py",
                                    "kicad-auto-mcp/src/kicad_auto_mcp/router.py"]
    comparison = build_identity.compare_to_expected(built)
    assert comparison["matches_expected"] is False
    assert comparison["differing_paths"] == probe["dirty_paths"]
    assert build_identity.compare_to_expected("0" * 40)["expected_build_resolved"] is None


def test_capture_build_pins_the_first_probe(monkeypatch) -> None:
    probes = iter([{"git_sha": "a" * 40}, {"git_sha": "b" * 40}])
    monkeypatch.setattr(build_identity, "_captured", None)
    monkeypatch.setattr(build_identity, "probe_build", lambda: next(probes))

    assert build_identity.capture_build()["git_sha"] == "a" * 40
    assert build_identity.capture_build()["git_sha"] == "a" * 40


@pytest.mark.kicad
def test_call_appends_a_run_log_record_and_defaults_out_into_the_project(
        tmp_path: Path, capsys, isolated_visibility) -> None:
    project = tmp_path / "board"
    (project / "sub").mkdir(parents=True)
    (project / "board.kicad_pro").write_text("{}", encoding="utf-8")
    schematic = project / "sub" / "board.kicad_sch"
    create_schematic_file(schematic, "Logged")
    arguments = {"schematic_path": str(schematic)}

    for _ in range(2):
        assert tool_cli.main(["list_schematic_refs", "--profile", "sch", "--session", "run 7",
                              "--json", json.dumps(arguments)]) == tool_cli.EXIT_OK
    assert tool_cli.main(["list_schematic_refs", "--session", "run 7",
                          "--json", '{"schematic_path": 3, "project_path": "%s"}' % project]
                         ) == tool_cli.EXIT_TOOL_ERROR
    envelope = json.loads(capsys.readouterr().out.split("\n}\n")[0] + "\n}")

    log = project / ".kicad-auto" / "run-logs" / "run_7.jsonl"
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [record["is_error"] for record in records] == [False, False, True]
    first = records[0]
    assert first["schema_version"] == tool_cli.RUN_LOG_SCHEMA_VERSION
    assert first["tool"] == "list_schematic_refs"
    assert first["session"] == "run_7"
    assert first["build_git_sha"] == build_identity.capture_build()["git_sha"]
    assert first["duration_ms"] >= 0 and first["exit_status"] == tool_cli.EXIT_OK
    assert first["args_sha256"] == records[1]["args_sha256"] != records[2]["args_sha256"]
    assert str(schematic) not in json.dumps(first)
    assert records[2]["error_code"] == "invalid_tool_input"
    out = Path(first["output_path"])
    assert out.parent == log.parent / "run_7"
    assert json.loads(out.read_text(encoding="utf-8")) == envelope
    assert len({record["output_path"] for record in records}) == 3


def test_run_log_falls_back_to_the_home_dir_and_can_be_disabled(
        tmp_path: Path, monkeypatch, capsys, project_less_run_log, isolated_visibility) -> None:
    assert tool_cli.main(["server_info", "--session", "s"]) == tool_cli.EXIT_OK
    assert [json.loads(line)["tool"] for line in
            (project_less_run_log / "s.jsonl").read_text().splitlines()] == ["server_info"]

    explicit = tmp_path / "explicit.json"
    assert tool_cli.main(["server_info", "--session", "s", "--no-run-log",
                          "--out", str(explicit)]) == tool_cli.EXIT_OK
    monkeypatch.setenv(tool_cli.RUN_LOG_ENV, "off")
    assert tool_cli.main(["server_info", "--session", "s"]) == tool_cli.EXIT_OK
    assert explicit.is_file()
    assert len((project_less_run_log / "s.jsonl").read_text().splitlines()) == 1
    assert len(list((project_less_run_log / "s").iterdir())) == 1


def test_run_log_project_never_lands_inside_a_generation_workspace(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    workspace = project / ".kicad-auto" / "pcb-generation" / "ws1"
    workspace.mkdir(parents=True)
    (project / "proj.kicad_pro").write_text("{}", encoding="utf-8")
    board = workspace / "candidate.kicad_pcb"
    board.write_text("", encoding="utf-8")

    assert tool_cli.run_log_project({"board_path": str(board)}) == project
    assert tool_cli.run_log_project({}, str(project / "proj.kicad_sch")) == project
    assert tool_cli.run_log_project({"schematic_path": 3}) is None


def test_describe_is_run_logged_under_a_named_session(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(tool_cli.RUN_LOG_DIR_ENV, str(tmp_path))
    assert tool_cli.describe_main(["server_info", "--session", "rec11"]) == 0
    [line] = (tmp_path / "rec11.jsonl").read_text().splitlines()
    assert json.loads(line)["tool"] == "describe:server_info"
