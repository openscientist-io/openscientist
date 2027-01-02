"""Recording a tool run in the job's analysis log."""

from __future__ import annotations

from typing import Any

from openscientist.knowledge_state import KnowledgeState
from openscientist_tools.state import STATE


async def log_run(
    action: str, description: str, *, success: bool, text: str, **inputs: Any
) -> None:
    """Log the run with ``text`` as its output when it succeeded, and as its
    error when it did not. ``inputs`` go to the log entry untouched."""
    ks = await KnowledgeState.load_from_database(STATE.job_id)
    ks.log_analysis(
        action=action,
        description=description,
        output=text if success else None,
        error=None if success else text,
        success=success,
        **inputs,
    )
    await ks.save_to_database(STATE.job_id)
