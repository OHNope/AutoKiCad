"""Construction of the process-wide FastMCP application.

``KiCadAutoMCP`` owns the tool registry instead of FastMCP's internal ``ToolManager``: tools are
built with the public ``Tool.from_function`` and served through FastMCP's public ``list_tools`` /
``call_tool`` override points, which ``FastMCP`` binds as the wire handlers.  The only FastMCP
internal this package touches is the low-level server behind ``self._mcp_server``, and only in
this class.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Collection

from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools import Tool
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.stdio import stdio_server

from ..core.demo_recording import record_frames
from ..core.profiling import instrument_material_tool
from .response_rounding import round_response_floats


# The subschema-bearing keywords pydantic emits for tool signatures.
_SUBSCHEMA_MAPS = frozenset({"properties", "$defs"})
_SUBSCHEMA_LISTS = frozenset({"anyOf", "oneOf", "prefixItems"})
_SUBSCHEMA_VALUES = frozenset({"items", "additionalProperties"})


def strip_schema_titles(schema: Any) -> Any:
    """Drop pydantic's generated ``title`` keywords ("Board Path", "<tool>Arguments").

    Only the keyword is removed: a property *named* ``title`` survives, and instance
    data under ``default``/``enum``/``const`` is never walked.
    """
    if not isinstance(schema, dict):
        return schema
    stripped: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if key in _SUBSCHEMA_MAPS:
            value = {name: strip_schema_titles(item) for name, item in value.items()}
        elif key in _SUBSCHEMA_LISTS:
            value = [strip_schema_titles(item) for item in value]
        elif key in _SUBSCHEMA_VALUES:
            value = strip_schema_titles(value)
        stripped[key] = value
    return stripped


Dispatch = Callable[[str, dict[str, Any], Any], Awaitable[Any]]


class KiCadAutoMCP(FastMCP):
    """FastMCP whose tools/list and tools/call are served from ``self.tools``.

    ``listed_tools`` names the tools ``tools/list`` publishes, ``publish_input_schema``
    rewrites a published input schema, and ``dispatch`` runs a ``tools/call``; the tool
    visibility and response modules install them.  Unset, every tool is listed unchanged and
    called directly.
    """

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.tools: dict[str, Tool] = {}
        self.listed_tools: Callable[[], Collection[str]] = lambda: self.tools
        self.publish_input_schema: Callable[[dict[str, Any]], dict[str, Any]] = lambda schema: schema
        self.dispatch: Dispatch = self.run_tool

    def add_tool(self, fn: Callable[..., Any], name: str | None = None, title: str | None = None,
                 description: str | None = None, annotations: types.ToolAnnotations | None = None,
                 icons: list[types.Icon] | None = None, meta: dict[str, Any] | None = None,
                 structured_output: bool | None = None) -> None:
        """Register ``fn``, profiled, demo-recorded and float-rounded, with a title-free published
        schema."""
        tool = Tool.from_function(
            instrument_material_tool(record_frames(round_response_floats(fn))), name=name, title=title,
            description=description, annotations=annotations, icons=icons, meta=meta,
            structured_output=structured_output,
        )
        if tool.name in self.tools:
            raise ValueError(f"tool {tool.name!r} is registered twice")
        # Titles are ~22% of every published input schema and carry nothing the property name
        # does not.  ``Tool.parameters`` is publication-only; calls validate through
        # ``fn_metadata.arg_model``.
        tool.parameters = strip_schema_titles(tool.parameters)
        self.tools[tool.name] = tool

    def remove_tool(self, name: str) -> None:
        if self.tools.pop(name, None) is None:
            raise ToolError(f"Unknown tool: {name}")

    def get_tool(self, name: str) -> Tool | None:
        """A registered tool, listed or not."""
        return self.tools.get(name)

    def listed_tool_names(self) -> list[str]:
        listed = self.listed_tools()
        return sorted(name for name in self.tools if name in listed)

    async def list_tools(self) -> list[types.Tool]:
        return [
            types.Tool(name=tool.name, title=tool.title, description=tool.description,
                       inputSchema=self.publish_input_schema(tool.parameters),
                       outputSchema=tool.output_schema, annotations=tool.annotations,
                       icons=tool.icons, _meta=tool.meta)
            for tool in (self.tools[name] for name in self.listed_tool_names())
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        return await self.dispatch(name, arguments, self.get_context())

    async def run_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        """Run one tool with FastMCP's argument validation and result conversion, ungated."""
        tool = self.tools.get(name)
        if tool is None:
            raise ToolError(f"Unknown tool: {name}")
        return await tool.run(arguments, context=context, convert_result=True)

    async def call_tool_as_client(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        """Run one ``tools/call`` through the low-level request handler, with no client session.

        This is the path a stdio client reaches: argument validation, ``dispatch``, output-schema
        validation, and failures reported as an ``isError`` result rather than raised.
        """
        handler = self._mcp_server.request_handlers[types.CallToolRequest]
        request = types.CallToolRequest(
            method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments),
        )
        return (await handler(request)).root

    def set_instructions(self, instructions: str) -> None:
        self._mcp_server.instructions = instructions

    async def run_stdio_async(self) -> None:
        """Serve stdio, advertising ``tools.listChanged``.

        FastMCP's default ``NotificationOptions()`` declares ``tools_changed=False``; a client
        that honours the advertised capability would then drop every list-changed notification
        the phase gate sends.
        """
        async with stdio_server() as (read_stream, write_stream):
            await self._mcp_server.run(
                read_stream, write_stream,
                self._mcp_server.create_initialization_options(
                    NotificationOptions(tools_changed=True)),
            )


mcp = KiCadAutoMCP("kicad-auto-mcp")
