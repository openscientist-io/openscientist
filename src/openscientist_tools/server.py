"""FastMCP server instance and tool registrations."""

from __future__ import annotations

import contextlib

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from openscientist.osai.tools import SELECTABLE_TOOLS
from openscientist_tools.state import STATE

mcp = FastMCP("openscientist-tools")


@mcp.tool()
def ping(message: str = "hello") -> str:
    """Round-trip smoke tool that echoes the job id from server state."""
    return f"pong: {message} from job {STATE.job_id}"


from openscientist_tools import (  # noqa: F401, E402
    code_exec,
    document,
    job_meta,
    knowledge,
    phenix,
    plan,
    pubmed,
)

# A run launched from a research plan goes without the optional tools its plan
# did not give it. A tool this server never registered has nothing to remove.
for _name in STATE.disabled_tools:
    if _name in SELECTABLE_TOOLS:
        with contextlib.suppress(ToolError):
            mcp.remove_tool(_name)
