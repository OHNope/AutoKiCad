"""MCP call-time schema, phase-gate, and response handling."""

from __future__ import annotations

import json
from typing import Any, Callable

from mcp.server.fastmcp.exceptions import ToolError
from pydantic import ValidationError as PydanticValidationError

from .generation_workflow import register_state_observer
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


def install_tool_dispatch(
    mcp: Any,
    *,
    compact_result: Callable[[Any, Any, dict[str, Any]], Any],
    output_schema: Callable[[str], Any],
    schema_validation_detail: Callable[[str, dict[str, Any], Any], dict[str, Any]],
    project_response: Callable[[Any], Any],
    round_floats: Callable[[Any], Any],
) -> tuple[ToolVisibility, Callable[..., Any], Callable[..., Any]]:
    """Install the authoritative call gate as ``mcp.dispatch`` and return its runtime state."""
    original_call = mcp.run_tool
    visibility = ToolVisibility(mcp)
    register_state_observer(visibility.observe_write)

    async def call_tool_with_schema_errors(
        name: str, arguments: dict[str, Any], context: Any = None,
    ) -> Any:
        try:
            refusal = visibility.rejection_message(name)
            if refusal is not None:
                raise ToolError(refusal)
            result = await original_call(name, arguments, context)
            return compact_result(result, output_schema(name), arguments)
        except ToolError as exc:
            validation_error = exc.__cause__
            if not isinstance(validation_error, PydanticValidationError):
                raise
            detail = round_floats(project_response(
                schema_validation_detail(name, arguments, validation_error),
            ))
            raise ToolError(json.dumps(detail, ensure_ascii=False, sort_keys=True)) from exc
        finally:
            # Notify after the phase-changing result so list updates cannot race it.
            session = _request_session(context)
            if session is not None:
                await visibility.notify(session)

    mcp.dispatch = call_tool_with_schema_errors
    return visibility, original_call, call_tool_with_schema_errors
