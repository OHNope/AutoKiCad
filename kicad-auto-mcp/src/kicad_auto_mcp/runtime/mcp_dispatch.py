"""MCP call-time gate, error envelope and response handling.

Every failure leaves here in one shape: the error envelope as structured content of an ``isError``
result.  A ``CallToolResult`` passes the low-level handler without output-schema validation, so
the envelope does not have to satisfy a tool's success output schema.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from mcp import types
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import ValidationError as PydanticValidationError

from ..app.sch_workflow import register_state_observer
from ..core.errors import KicadAutoError, as_typed
from .projection import error_envelope
from .tool_visibility import ToolVisibility


def _request_session(context: Any) -> Any:
    """The client session behind ``context``, or None for a call made outside any request.

    FastMCP hands a call without a live request (``FastMCP.call_tool`` from a script or the
    ``kicad-auto-mcp call`` CLI) a ``Context`` whose ``session`` property raises ``ValueError``
    instead of returning None, so ``getattr`` with a default does not cover it.
    """
    if context is None:
        return None
    try:
        return context.session
    except (AttributeError, ValueError):
        return None


def error_result(envelope: dict[str, Any]) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text",
                                   text=json.dumps(envelope, ensure_ascii=False, indent=2))],
        structuredContent=envelope, isError=True)


def as_error_result(result: Any) -> Any:
    """A tool that returned the error envelope travels as an ``isError`` result."""
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict) \
            and result[1].get("success") is False and "error_code" in result[1]:
        return error_result(result[1])
    return result


def unexpected_arguments(mcp: Any, name: str, arguments: dict[str, Any]) -> KicadAutoError | None:
    """Refuse a top-level argument the tool does not take, as nested models already do.

    FastMCP drops an unknown top-level argument silently, so a removed or misspelled one (the
    board-only workspace entry's former ``semantic_handoff_path``) ran as if never passed.
    """
    tool = mcp.get_tool(name)
    expected = set(((tool.parameters if tool is not None else None) or {}).get("properties") or {})
    unknown = sorted(set(arguments or {}) - expected) if tool is not None else []
    if not unknown:
        return None
    return KicadAutoError(
        "invalid_tool_input", f"{name} takes no argument {', '.join(unknown)}", tool=name,
        json_pointer=f"/{unknown[0]}", unexpected_fields=unknown, expected_fields=sorted(expected))


def install_tool_dispatch(
    mcp: Any,
    *,
    compact_result: Callable[..., Any],
    output_schema: Callable[[str], Any],
    schema_validation_detail: Callable[[str, dict[str, Any], Any], KicadAutoError],
    project_response: Callable[[Any], Any],
    round_floats: Callable[[Any], Any],
) -> tuple[ToolVisibility, Callable[..., Any], Callable[..., Any]]:
    """Install the authoritative call gate as ``mcp.dispatch`` and return its runtime state."""
    original_call = mcp.run_tool
    visibility = ToolVisibility(mcp)
    register_state_observer(visibility.observe_write)

    def failure(exc: KicadAutoError) -> types.CallToolResult:
        return error_result(round_floats(project_response(error_envelope(exc))))

    async def call_tool_with_schema_errors(
        name: str, arguments: dict[str, Any], context: Any = None,
    ) -> Any:
        try:
            refusal = visibility.rejection(name) or unexpected_arguments(mcp, name, arguments)
            if refusal is not None:
                return failure(refusal)
            result = await original_call(name, arguments, context)
            return as_error_result(compact_result(result, output_schema(name), arguments,
                                                  tool_name=name))
        except KicadAutoError as exc:
            # The projected response broke its wire contract.
            return failure(exc)
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, PydanticValidationError):
                return failure(schema_validation_detail(name, arguments, cause))
            if cause is None and name not in mcp.tools:
                raise
            return failure(as_typed(cause if cause is not None else exc))
        finally:
            # Notify after the phase-changing result so list updates cannot race it.
            session = _request_session(context)
            if session is not None:
                await visibility.notify(session)

    mcp.dispatch = call_tool_with_schema_errors
    return visibility, original_call, call_tool_with_schema_errors
