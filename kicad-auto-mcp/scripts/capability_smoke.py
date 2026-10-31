from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


REQUIRED_TOOLS = {
    "server_info", "validate_connectivity_contract", "apply_atomic_schematic_patch",
    "run_schematic_static_checks", "run_erc",
}


async def smoke() -> None:
    server = StdioServerParameters(command=sys.executable, args=["-m", "kicad_auto_mcp.server"],
                                   env=dict(os.environ))
    async with stdio_client(server) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = await session.list_tools()
            deployed = {tool.name for tool in tools.tools}
            missing = sorted(REQUIRED_TOOLS - deployed)
            if missing:
                raise RuntimeError(f"missing deployed MCP tools: {missing}")
            response = await session.call_tool("server_info", {})
            payload = json.loads(response.content[0].text)
            if payload.get("server_info_schema_version") != "kicad_auto_mcp_server_info.v2":
                raise RuntimeError("server_info schema mismatch")
            build_sha = str(payload.get("build_git_sha") or "")
            if len(build_sha) not in {40, 64} or any(character not in "0123456789abcdef"
                                                     for character in build_sha.lower()):
                raise RuntimeError("server_info did not expose a build git SHA")
            declared = set(payload["runtime_capabilities"]["deployed_tools"])
            if declared != deployed:
                raise RuntimeError("server_info deployed_tools does not match MCP discovery")


if __name__ == "__main__":
    asyncio.run(smoke())
