"""One error envelope: registered codes only, typed by exception type, never by message text."""

from __future__ import annotations

import ast
import asyncio
import inspect
from pathlib import Path

import kicad_auto_mcp.tool_registry  # noqa: F401  (registers every tool)
from kicad_auto_mcp.core.errors import ERROR_CODES, KicadAutoError, as_typed
from kicad_auto_mcp.runtime.mcp_runtime import mcp
from kicad_auto_mcp.tool_cli import EXIT_TOOL_ERROR, TOOL_VISIBILITY, run_call

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "kicad_auto_mcp"


def _subclasses(cls: type) -> set[type]:
    found = set()
    for sub in cls.__subclasses__():
        found |= {sub} | _subclasses(sub)
    return found


def _code_position(cls: type) -> tuple[int, str] | None:
    parameters = [name for name in inspect.signature(cls.__init__).parameters if name != "self"]
    for name in ("code", "error_code"):
        if name in parameters:
            return parameters.index(name), name
    return None


def test_every_literal_code_raised_is_registered() -> None:
    positions = {cls.__name__: _code_position(cls) for cls in _subclasses(KicadAutoError)}
    positions["KicadAutoError"] = (0, "code")
    unregistered = []
    for path in PACKAGE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # ``super().__init__`` resolves to the enclosing class's base, not always KicadAutoError.
        base_of = {id(call): (cls.bases[0].id if cls.bases and isinstance(cls.bases[0], ast.Name)
                              else None)
                   for cls in ast.walk(tree) if isinstance(cls, ast.ClassDef)
                   for call in ast.walk(cls) if isinstance(call, ast.Call)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else (
                base_of.get(id(node)) if isinstance(node.func, ast.Attribute)
                and node.func.attr == "__init__" else None)
            position = positions.get(name) if name else None
            if position is None:
                continue
            index, keyword = position
            values = [node.args[index]] if len(node.args) > index else []
            values += [item.value for item in node.keywords if item.arg == keyword]
            for value in values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str) \
                        and value.value not in ERROR_CODES:
                    unregistered.append(f"{path.name}:{node.lineno} {value.value}")
    assert not unregistered, unregistered


def test_untyped_exceptions_are_classified_by_type() -> None:
    assert as_typed(ValueError("bad stale_snapshot items[3]")).code == "invalid_request"
    assert as_typed(RuntimeError("boom")).code == "internal_error"
    typed = KicadAutoError("plan_stale", "moved", plan_id="p")
    assert as_typed(typed) is typed


def test_no_message_text_classification_remains() -> None:
    offenders = []
    for layer in ("runtime", "tools", "app"):
        for path in (PACKAGE / layer).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for needle in ("in str(exc)", "str(exc).lower()", "in message.lower()"):
                if needle in text:
                    offenders.append(f"{layer}/{path.name}: {needle}")
    assert not offenders, offenders


def test_input_errors_and_tool_errors_share_the_envelope() -> None:
    bad_input = asyncio.run(mcp.call_tool_as_client("read_pcb_design_rules", {"bogus": 1}))
    assert bad_input.isError is True
    assert bad_input.structuredContent["error_code"] == "invalid_tool_input"
    assert bad_input.structuredContent["recovery_action"]["operation"] == "get_tool_input_schema"

    refused = asyncio.run(mcp.call_tool_as_client(
        "read_pcb_design_rules", {"board_path": "not-a-board.txt"}))
    assert refused.isError is True
    assert refused.structuredContent["error_code"] == "invalid_request"
    assert refused.structuredContent["success"] is False


def test_cli_maps_an_error_to_its_exit_code() -> None:
    try:
        status, envelope = run_call("read_pcb_design_rules", {"board_path": "not-a-board.txt"})
    finally:
        TOOL_VISIBILITY.deactivate()  # the CLI activates the process-wide controller
    assert status == EXIT_TOOL_ERROR and envelope["is_error"] is True
    assert envelope["error"]["error_code"] == "invalid_request"
