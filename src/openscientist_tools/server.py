"""FastMCP server instance and tool registrations."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP
from mcp.types import Tool

from openscientist.prompts.contract import contract_tools
from openscientist_tools.state import STATE

_ALWAYS_LOADED = frozenset() if STATE.chat else frozenset(contract_tools(use_hypotheses=True))


class _ToolServer(FastMCP):
    async def list_tools(self) -> list[Tool]:
        """Mark the contract tools of a discovery session for Claude Code to load at session start."""
        tools = await super().list_tools()
        for tool in tools:
            if tool.name in _ALWAYS_LOADED:
                tool.meta = {**(tool.meta or {}), "anthropic/alwaysLoad": True}
        return tools


mcp = _ToolServer("openscientist-tools")


@mcp.tool()
def ping(message: str = "hello") -> str:
    """Round-trip smoke tool that echoes the job id from server state."""
    return f"pong: {message} from job {STATE.job_id}"


from openscientist_tools import (  # noqa: F401, E402
    code_exec,
    document,
    drawings,
    job_meta,
    knowledge,
    phenix,
    pubmed,
)
