"""A pending account is told how long it has waited and how long recent
approvals took."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui.testing import user_simulation
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.admin.approvals import ApprovalWait, OwnApprovalWait
from openscientist.database.models import User
from openscientist.webapp_components.components.banners import (
    approval_wait_lines,
    render_pending_approval_notice,
)
from tests.db_outage import Forwarder

_NOW = datetime(2100, 1, 1, tzinfo=UTC)
_APPROVAL = (
    "An administrator approves each new account before it can start jobs. "
    "Until then you can browse the pages, but starting a new job is disabled. "
    "Reload the page once the account is approved."
)


@pytest_asyncio.fixture
async def pending_user(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[UUID]:
    """An account pending since three days ago."""
    user = User(
        email=f"pending-{uuid4().hex}@notice.test",
        name="Pending",
        created_at=datetime.now(UTC) - timedelta(days=3),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add(user)
        await db.commit()
    yield user.id
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


@pytest.mark.asyncio
async def test_the_notice_tells_a_pending_account_how_long_it_has_waited(
    pending_user: UUID,
) -> None:
    async def notice() -> None:
        await render_pending_approval_notice(str(pending_user))

    async with user_simulation(root=notice) as browser:
        await browser.open("/")
        await browser.should_see("Your account is awaiting approval")
        await browser.should_see(_APPROVAL)
        await browser.should_see("You have been waiting for 3 days.")


@pytest.mark.parametrize(
    ("wait", "expected"),
    [
        (None, [_APPROVAL]),
        (
            OwnApprovalWait(
                waiting_since=_NOW - timedelta(hours=5),
                wait=ApprovalWait(median=None, approvals=2),
            ),
            [
                _APPROVAL,
                "You have been waiting for 5 hours.",
                "Too few accounts were approved in the last 30 days to estimate the usual wait.",
            ],
        ),
        (
            OwnApprovalWait(
                waiting_since=_NOW - timedelta(days=4),
                wait=ApprovalWait(median=timedelta(days=2), approvals=7),
            ),
            [
                _APPROVAL,
                "You have been waiting for 4 days.",
                "Accounts approved in the last 30 days usually waited 2 days, "
                "the median of 7 approvals.",
            ],
        ),
    ],
)
def test_the_notice_names_the_usual_wait_once_enough_accounts_were_approved(
    wait: OwnApprovalWait | None, expected: list[str]
) -> None:
    assert approval_wait_lines(wait, _NOW) == expected
