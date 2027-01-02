"""What a research question asks for, recorded once before the agent acts.

Each item is a ``deliverable``, something to produce such as a figure, a lookup
or a description, or a ``test``, a claim to test or a comparison. The report
opens with the items in the order asked, and the verdict rules apply to the
tests among them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, select, update

from openscientist.database.models.analysis_log import AnalysisLog
from openscientist.database.models.job import Job
from openscientist.database.session import async_session_local

LABEL_MAX_LENGTH = 300


class RequestedItem(BaseModel):
    """One thing the research question asks for."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["deliverable", "test"]
    label: str = Field(min_length=1, max_length=LABEL_MAX_LENGTH)


async def record_requested_items(job_id: UUID, items: Sequence[RequestedItem]) -> bool:
    """Record ``items`` on the job, unless they are already recorded or the
    agent has already logged an action, and say whether they were recorded."""
    statement = (
        update(Job)
        .where(
            Job.id == job_id,
            Job.requested_items.is_(None),
            ~exists(select(AnalysisLog.id).where(AnalysisLog.job_id == job_id)),
        )
        .values(requested_items=[item.model_dump() for item in items])
        .returning(Job.id)
    )
    async with async_session_local() as session:
        recorded = (await session.execute(statement)).scalar_one_or_none()
        await session.commit()
    return recorded is not None
