"""Pinned local process and MCP identity. No configurable commands or HTTP routes."""
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys

from tooling.ticket.weather_contract import SERVER, declaration


@asynccontextmanager
async def session(limit):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = StdioServerParameters(command=sys.executable,
        args=["-B", "-X", "utf8", "-m", "tooling.ticket.weather_server", str(limit)],
        cwd=str(Path(__file__).resolve().parents[2]))
    with open(os.devnull, "w") as quiet:
        async with stdio_client(config, errlog=quiet) as streams, ClientSession(*streams) as client:
            yield client


async def approved(client):
    info = await client.initialize()
    if ((info.serverInfo.name, info.serverInfo.version) != (SERVER, "1")
            or info.capabilities.tools is None or info.capabilities.tools.listChanged):
        return False
    result = await client.list_tools()
    return (result.nextCursor is None and len(result.tools) == 1 and
            result.tools[0].model_dump(by_alias=True, exclude_none=True) == declaration())
