"""Each usage test reads only the jobs it creates."""

import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.database.models import Job


@pytest_asyncio.fixture(autouse=True)
async def _only_this_tests_jobs(db_session: AsyncSession) -> None:
    """Other test files commit jobs, and the usage window reads every job."""
    await db_session.execute(delete(Job))
