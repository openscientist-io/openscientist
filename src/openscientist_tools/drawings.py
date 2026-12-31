"""Standalone `find_drawings` tool."""

from __future__ import annotations

from openscientist.drawings.catalogue import is_named, search
from openscientist_tools.server import mcp


@mcp.tool()
def find_drawings(query: str) -> str:
    """Find drawings of cells, organelles, tissues and organs for the nodes of a report diagram.

    Args:
        query: The one thing the node shows, in a few words (e.g., 'amyloid plaque')

    Returns:
        Matching drawings, closest first, each with the icon attribute that puts it in a node
    """
    found = search(query)
    if not found:
        return (
            f"No drawing shows '{query}'. Try another name for it, or leave the node "
            "without an icon. Never use a drawing of something else."
        )
    named = [drawing for drawing in found if is_named(drawing, query)]
    lines = [
        f'- icon="{drawing.id}": {drawing.name}. {" ".join(drawing.description.split())[:200]}'
        for drawing in named or found
    ]
    if not named:
        lines.insert(
            0,
            f"None is named '{query}'. These only mention it, so use one only if it shows "
            "the very thing the node stands for:",
        )
    return "\n".join(lines)
