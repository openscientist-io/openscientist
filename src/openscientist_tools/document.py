"""Standalone `read_document` tool."""

from __future__ import annotations

import asyncio
from pathlib import Path

from openscientist.document_reader import read_document as _backend_read_document
from openscientist_tools.job_paths import OutsideJobDirError, resolve_job_file
from openscientist_tools.run_log import log_run
from openscientist_tools.server import mcp
from openscientist_tools.state import STATE


@mcp.tool()
async def read_document(file_path: str) -> str:
    """Read text content from a PDF, Word, or Excel document.

    Only regular files inside the job directory are readable. Absolute
    paths must stay inside it and relative paths resolve to
    ``<STATE.job_dir>/data/<basename(file_path)>``.
    """
    success, text = await asyncio.to_thread(_read, file_path)
    await log_run(
        "read_document", f"Read {file_path}", success=success, text=text, file_path=file_path
    )
    return text


def _read(file_path: str) -> tuple[bool, str]:
    """Whether the document was read, and its text or why it was not."""
    path = Path(file_path)
    if not path.is_absolute():
        path = STATE.job_dir / "data" / path.name
    try:
        path = resolve_job_file(path, STATE.job_dir)
    except OutsideJobDirError:
        return False, (
            f"❌ File not readable (must be a regular file inside the job directory): {file_path}"
        )
    if not path.exists():
        data_dir = STATE.job_dir / "data"
        if data_dir.exists():
            available = [f.name for f in data_dir.iterdir() if f.is_file()]
            if available:
                return False, (
                    f"❌ File not found: {file_path}\n\n"
                    f"Available files in data directory:\n"
                    + "\n".join(f"  - {name}" for name in available)
                )
        return False, f"❌ File not found: {file_path}"
    try:
        return True, _backend_read_document(path)
    except Exception as e:
        return False, f"❌ Failed to read document: {e}"
