"""``kicad-auto-mcp call|describe|list``: use the tool surface without an MCP client.

``call`` runs one tool through the server's dispatch path; ``describe`` prints one tool's
published description and input schema; ``list`` prints the tool names a profile registers.

This is the supported fallback when a client loses its MCP connection mid-run.  The call goes
through the same ``tools/call`` request handler a stdio client reaches -- argument validation,
the phase gate, response compaction and output-schema validation -- and prints one JSON envelope
that records which build executed it.  The package is installed editable, so this process
imports the checkout as it is now; ``--expect-build`` refuses to run when the executing sources
differ from the build a session recorded earlier through ``server_info``.

Every ``call`` also appends one compact JSONL record to a run log so a post-run audit can count
calls and timings even when the agent wrote its envelopes to a temporary directory: the log is
``<project>/.kicad-auto/run-logs/<session>.jsonl`` (project resolved from the arguments' path
keys, else ``~/.kicad-auto/run-logs``), and ``--out`` defaults to ``run-logs/<session>/``.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from mcp import types

from . import tool_registry  # noqa: F401  -- registers every tool before activation
from .runtime import toolsets
from .core.build_identity import capture_build, compare_to_expected
from .core.errors import KicadAutoError
from .core.hash_utils import canonical_json_sha256
from .runtime.mcp_responses import TOOL_VISIBILITY
from .runtime.mcp_runtime import mcp
from .runtime.projection import error_envelope
from .tools.workflow_tools import get_tool_input_schema


SCHEMA_VERSION = "kicad_auto_mcp_cli_call.v2"
DESCRIBE_SCHEMA_VERSION = "kicad_auto_mcp_cli_describe.v1"
LIST_SCHEMA_VERSION = "kicad_auto_mcp_cli_list.v1"
EXPECT_BUILD_ENV = "KICAD_AUTO_MCP_EXPECT_BUILD"
RUN_LOG_SCHEMA_VERSION = "kicad_auto_mcp_cli_run_log.v1"
RUN_SESSION_ENV = "KICAD_AUTO_MCP_SESSION_ID"
RUN_LOG_ENV = "KICAD_AUTO_MCP_RUN_LOG"
RUN_LOG_DIR_ENV = "KICAD_AUTO_MCP_RUN_LOG_DIR"
# Argument keys that name a file or directory inside the project the call works on, in the
# order the run log trusts them.
PROJECT_PATH_KEYS = ("project_path", "project_root", "project_dir", "schematic_path", "board_path",
                     "pcb_path", "workspace_path", "active_board_path")

EXIT_OK = 0
EXIT_TOOL_ERROR = 1
EXIT_USAGE = 2
EXIT_BUILD_REFUSED = 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kicad-auto-mcp call",
        description=(
            "Call one kicad-auto tool in-process through the MCP server's own dispatch path "
            "and print a JSON envelope {schema_version, tool, arguments, build, is_error, result|error}. "
            f"Exit status: {EXIT_OK} success, {EXIT_TOOL_ERROR} tool error, {EXIT_USAGE} "
            f"unreadable arguments, {EXIT_BUILD_REFUSED} refused by --expect-build."
        ),
    )
    parser.add_argument("tool", help="Registered tool name, e.g. server_info.")
    parser.add_argument(
        "--json", dest="arguments", default=None, metavar="FILE|-|JSON",
        help="Tool arguments as one JSON object: a file path, '-' for stdin, or inline text "
             "starting with '{'.  Defaults to {}.",
    )
    parser.add_argument(
        "--profile", default=None, choices=sorted(toolsets.PROFILES),
        help=f"Tool surface, as for the server.  Defaults to ${toolsets.PROFILE_ENV_VAR} or "
             f"{toolsets.DEFAULT_PROFILE!r}.",
    )
    parser.add_argument(
        "--workflow-schematic", default=None, metavar="PATH",
        help="Schematic whose generation workflow phase gates this call.  Defaults to the "
             "arguments' schematic_path.",
    )
    parser.add_argument(
        "--expect-build", default=None, metavar="SHA",
        help="Build the session recorded earlier (server_info build_git_sha).  Refuse when "
             "the executing sources differ from it.  Defaults to "
             f"${EXPECT_BUILD_ENV}.",
    )
    parser.add_argument(
        "--allow-dirty", action="store_true",
        help="Run even when the sources differ from --expect-build; the envelope still "
             "records the difference.",
    )
    parser.add_argument("--out", default=None, metavar="FILE",
                        help="Also write the JSON envelope to FILE.  Defaults to "
                             "<run-logs>/<session>/<UTC time>-<tool>.json.")
    parser.add_argument(
        "--session", default=None, metavar="ID",
        help="Run-log name: records go to <project>/.kicad-auto/run-logs/<ID>.jsonl.  Defaults "
             f"to ${RUN_SESSION_ENV} or the UTC date.",
    )
    parser.add_argument(
        "--no-run-log", action="store_true",
        help=f"Write neither the run-log record nor the default --out file (also "
             f"{RUN_LOG_ENV}=off).",
    )
    return parser


def _read_arguments(source: str | None) -> dict[str, Any]:
    if source is None:
        return {}
    if source == "-":
        text = sys.stdin.read()
    elif source.lstrip().startswith("{"):
        text = source
    else:
        text = Path(source).read_text(encoding="utf-8")
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("tool arguments must be a JSON object")
    return value


def _content_value(result: types.CallToolResult) -> Any:
    """What the client would read: structured content, else the parsed text blocks."""
    if result.structuredContent is not None and not result.isError:
        return result.structuredContent
    values: list[Any] = []
    for block in result.content:
        text = getattr(block, "text", None)
        if text is None:
            values.append(block.model_dump(mode="json"))
            continue
        try:
            values.append(json.loads(text))
        except ValueError:
            values.append(text)
    return values[0] if len(values) == 1 else values


def _build_report(expect_build: str | None, allow_dirty: bool) -> tuple[dict[str, Any], bool]:
    build = capture_build()
    build["allow_dirty"] = allow_dirty
    if not expect_build:
        return build, False
    build.update(compare_to_expected(expect_build))
    return build, not build["matches_expected"] and not allow_dirty


def run_call(tool: str, arguments: dict[str, Any], *, profile: str | None = None,
             workflow_schematic: str | None = None, expect_build: str | None = None,
             allow_dirty: bool = False) -> tuple[int, dict[str, Any]]:
    """Run one tool call and return ``(exit status, envelope)``."""
    build, refused = _build_report(expect_build, allow_dirty)
    envelope: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "transport": "in_process_cli",
        "arguments": arguments,
        "tool": tool,
        "build": build,
    }
    if refused:
        envelope["is_error"] = True
        envelope["error"] = error_envelope(KicadAutoError(
            "build_mismatch",
            f"the executing sources differ from expected build {expect_build}; this call would "
            "not run the code the session recorded (check out that build, or pass --allow-dirty "
            "and read build.git_sha as the executed build)",
            expected_build=expect_build, executed_build=build.get("git_sha")))
        return EXIT_BUILD_REFUSED, envelope

    TOOL_VISIBILITY.activate(profile or toolsets.configured_profile())
    schematic = workflow_schematic or arguments.get("schematic_path")
    if isinstance(schematic, str) and schematic:
        TOOL_VISIBILITY.load_workflow(Path(schematic))
    result = asyncio.run(mcp.call_tool_as_client(tool, arguments))
    envelope["is_error"] = bool(result.isError)
    envelope["error" if result.isError else "result"] = _content_value(result)
    return (EXIT_TOOL_ERROR if result.isError else EXIT_OK), envelope


def run_log_project(arguments: dict[str, Any], workflow_schematic: str | None = None) -> Path | None:
    """The KiCad project a call works on: the nearest ``*.kicad_pro`` directory of the first
    path argument, never a directory inside ``.kicad-auto`` (generation workspaces live there)."""
    values = [arguments.get(key) for key in PROJECT_PATH_KEYS] + [workflow_schematic]
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        candidate = Path(value).expanduser().resolve()
        if ".kicad-auto" in candidate.parts:
            candidate = Path(*candidate.parts[:candidate.parts.index(".kicad-auto")])
        directory = candidate if candidate.is_dir() else candidate.parent
        if not directory.is_dir():
            continue
        for parent in (directory, *directory.parents):
            if any(parent.glob("*.kicad_pro")):
                return parent
        return directory
    return None


def run_log_dir(arguments: dict[str, Any], workflow_schematic: str | None = None) -> Path:
    project = run_log_project(arguments, workflow_schematic)
    if project is not None:
        return project / ".kicad-auto" / "run-logs"
    configured = os.environ.get(RUN_LOG_DIR_ENV)
    return Path(configured).expanduser() if configured else Path.home() / ".kicad-auto" / "run-logs"


def _session_name(session: str | None, started: dt.datetime) -> str:
    name = session or os.environ.get(RUN_SESSION_ENV) or started.strftime("%Y-%m-%d")
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or started.strftime("%Y-%m-%d")


def run_log_record(tool: str, arguments: dict[str, Any], envelope: dict[str, Any], *,
                   status: int, started: dt.datetime, duration_ms: int, session: str,
                   out: str | None) -> dict[str, Any]:
    """One compact audit line: what ran, when, how long, on which build, and where the full
    envelope went.  Arguments are hashed, never copied."""
    build = envelope.get("build") or {}
    error = envelope.get("error")
    record: dict[str, Any] = {
        "schema_version": RUN_LOG_SCHEMA_VERSION,
        "session": session,
        "tool": tool,
        "started_at": started.isoformat(timespec="milliseconds"),
        "duration_ms": duration_ms,
        "build_git_sha": build.get("git_sha"),
        "build_dirty": build.get("dirty"),
        "is_error": bool(envelope.get("is_error")),
        "exit_status": status,
        "args_sha256": canonical_json_sha256(arguments),
        "output_path": out,
    }
    if isinstance(error, dict) and error.get("error_code"):
        record["error_code"] = error["error_code"]
    return record


def _append_run_log(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    # One O_APPEND write per record keeps concurrent CLI processes from interleaving lines.
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(descriptor, line.encode("utf-8"))
    finally:
        os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    options = _parser().parse_args(argv)
    try:
        arguments = _read_arguments(options.arguments)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"kicad-auto-mcp call: cannot read tool arguments: {exc}\n")
        return EXIT_USAGE
    started = dt.datetime.now(dt.timezone.utc)
    clock = time.monotonic()
    status, envelope = run_call(
        options.tool, arguments, profile=options.profile,
        workflow_schematic=options.workflow_schematic,
        expect_build=options.expect_build or os.environ.get(EXPECT_BUILD_ENV) or None,
        allow_dirty=options.allow_dirty,
    )
    duration_ms = int((time.monotonic() - clock) * 1000)
    logging = not options.no_run_log and os.environ.get(RUN_LOG_ENV, "").lower() not in {
        "0", "off", "false", "no"}
    out = options.out
    log_path: Path | None = None
    if logging:
        session = _session_name(options.session, started)
        directory = run_log_dir(arguments, options.workflow_schematic)
        log_path = directory / f"{session}.jsonl"
        if out is None:
            safe_tool = re.sub(r"[^A-Za-z0-9_]+", "_", options.tool)
            out = str(directory / session /
                      f"{started.strftime('%Y%m%dT%H%M%S.%fZ')}-{safe_tool}.json")
    try:
        _emit(envelope, out)
    except OSError as exc:
        sys.stderr.write(f"kicad-auto-mcp call: cannot write envelope to {out}: {exc}\n")
        out = None
    if log_path is not None:
        try:
            _append_run_log(log_path, run_log_record(
                options.tool, arguments, envelope, status=status, started=started,
                duration_ms=duration_ms, session=log_path.stem,
                out=str(Path(out).resolve()) if out else None,
            ))
        except OSError as exc:
            sys.stderr.write(f"kicad-auto-mcp call: cannot append run log {log_path}: {exc}\n")
    return status


def run_describe(tool: str) -> tuple[int, dict[str, Any]]:
    """One tool's description, schema hash, input schema (as ``tools/list`` publishes it) and its
    wire response contract with the generated ``response_fields``."""
    lookup = get_tool_input_schema(tool)
    envelope: dict[str, Any] = {"schema_version": DESCRIBE_SCHEMA_VERSION, "tool": tool}
    if not lookup.get("success"):
        envelope.update({"is_error": True, "error": {
            key: lookup[key] for key in ("error_code", "message", "available_api_ids")
        }})
        return EXIT_TOOL_ERROR, envelope
    registered = TOOL_VISIBILITY.get_any_tool(tool)
    envelope.update({
        "is_error": False,
        "build_git_sha": lookup["build_git_sha"],
        "description": registered.description or "",
        "schema_hash": lookup["schema_hash"],
        "input_schema": lookup["input_schema"],
        "response_fields": lookup["response_fields"],
        "response_schema": lookup["response_schema"],
    })
    return EXIT_OK, envelope


def _summary_line(description: str | None) -> str:
    return next((line.strip() for line in (description or "").splitlines() if line.strip()), "")


def run_list(profile: str | None = None,
             workflow_schematic: str | None = None) -> tuple[int, dict[str, Any]]:
    """The tools a profile registers (and, with a workflow, the current phase shows)."""
    TOOL_VISIBILITY.activate(profile or toolsets.configured_profile())
    if workflow_schematic:
        TOOL_VISIBILITY.load_workflow(Path(workflow_schematic))
    names = sorted(TOOL_VISIBILITY.visible())
    return EXIT_OK, {
        "schema_version": LIST_SCHEMA_VERSION,
        "profile": TOOL_VISIBILITY.profile,
        "phase": TOOL_VISIBILITY.phase,
        "count": len(names),
        "tools": [{"name": name,
                   "summary": _summary_line(TOOL_VISIBILITY.get_any_tool(name).description)}
                  for name in names],
    }


def _emit(envelope: dict[str, Any], out: str | None) -> None:
    text = json.dumps(envelope, ensure_ascii=False, indent=2, default=str) + "\n"
    try:
        if out:
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            Path(out).write_text(text, encoding="utf-8")
    finally:
        sys.stdout.write(text)


def describe_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kicad-auto-mcp describe",
        description=("Print one tool's published description, schema_hash, complete input "
                     "schema and wire response contract as JSON {schema_version, tool, is_error, "
                     "description, schema_hash, input_schema, response_fields, response_schema}.  "
                     f"Exit status: {EXIT_OK} found, {EXIT_TOOL_ERROR} unknown "
                     "tool.  The schema and hash equal get_tool_input_schema(api_id=<tool>)."),
    )
    parser.add_argument("tool", help="Registered tool name, e.g. read_schematic_slice.")
    parser.add_argument("--out", default=None, metavar="FILE",
                        help="Also write the JSON envelope to FILE.")
    parser.add_argument("--session", default=None, metavar="ID",
                        help="Run-log name, as for `call`: a line goes to "
                             "~/.kicad-auto/run-logs/<ID>.jsonl so a run's schema reads are "
                             f"audited with its calls.  Defaults to ${RUN_SESSION_ENV}, then "
                             "no log.")
    options = parser.parse_args(argv)
    started = dt.datetime.now(dt.timezone.utc)
    clock = time.monotonic()
    status, envelope = run_describe(options.tool)
    _emit(envelope, options.out)
    session = options.session or os.environ.get(RUN_SESSION_ENV)
    if session and os.environ.get(RUN_LOG_ENV, "").lower() not in {"0", "off", "false", "no"}:
        log_path = run_log_dir({}) / f"{_session_name(session, started)}.jsonl"
        try:
            _append_run_log(log_path, run_log_record(
                f"describe:{options.tool}", {}, envelope, status=status, started=started,
                duration_ms=int((time.monotonic() - clock) * 1000), session=log_path.stem,
                out=str(Path(options.out).resolve()) if options.out else None))
        except OSError as exc:
            sys.stderr.write(f"kicad-auto-mcp describe: cannot append run log {log_path}: {exc}\n")
    return status


def list_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kicad-auto-mcp list",
        description=("Print the tools a profile registers as JSON {schema_version, profile, "
                     "phase, count, tools: [{name, summary}]}; `describe <tool>` prints one "
                     "tool's full description and input schema."),
    )
    parser.add_argument(
        "--profile", default=None, choices=sorted(toolsets.PROFILES),
        help=f"Tool surface, as for the server.  Defaults to ${toolsets.PROFILE_ENV_VAR} or "
             f"{toolsets.DEFAULT_PROFILE!r}.",
    )
    parser.add_argument(
        "--workflow-schematic", default=None, metavar="PATH",
        help="List only the tools that schematic's active generation phase allows.",
    )
    parser.add_argument("--out", default=None, metavar="FILE",
                        help="Also write the JSON envelope to FILE.")
    options = parser.parse_args(argv)
    status, envelope = run_list(options.profile, options.workflow_schematic)
    _emit(envelope, options.out)
    return status
