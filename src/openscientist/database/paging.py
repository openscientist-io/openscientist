"""Counting the rows a query selects, for the pages a list is shown in."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def count_rows(session: AsyncSession, statement: Select[Any]) -> int:
    """The number of rows ``statement`` selects, counted by the database."""
    counted = select(func.count()).select_from(statement.order_by(None).subquery())
    return int(await session.scalar(counted) or 0)
