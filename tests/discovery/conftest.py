"""A running job with its container's login and environment, for tests that
run the discovery loop against a real database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from openscientist import admin_settings as admin_settings_mod
from openscientist.database.models import Job, User
from openscientist.database.session import get_admin_session
from openscientist.exec_broker import create_exec_broker_app
from openscientist.exec_broker_client import ask_budget
from openscientist.job_container.secrets import issue_run_credentials, revoke_run_credentials
from openscientist.orchestrator import discovery
from openscientist.settings import clear_settings_cache
from tests.db_logins import ADMIN_PASSWORD, login_url
from tests.helpers import DEFAULT_JOB_PROFILE

MODEL = "claude-sonnet-4-6"
_LOGIN_PASSWORD = "budget-test-login"


@asynccontextmanager
async def committed(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session


class DiscoveryRun:
    """A running job and the environment of its container, on a real database."""

    def __init__(self, job_id: str, job_dir: Path, engine: AsyncEngine) -> None:
        self.job_id = job_id
        self.job_dir = job_dir
        self.engine = engine


@pytest_asyncio.fixture
async def run(
    test_engine: AsyncEngine,
    test_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[DiscoveryRun]:
    """A job already running, a container login for it, and the environment a
    container would have, so the loop's database writes run through RLS."""
    async with committed(test_engine) as session:
        owner = User(email=f"owner-{uuid4().hex[:12]}@example.com", name="Owner")
        session.add(owner)
        await session.flush()
        job = Job(
            owner_id=owner.id,
            research_question="Q?",
            status="running",
            max_iterations=2,
            llm_provider="anthropic",
            llm_config={"model": MODEL},
        )
        session.add(job)
        await session.commit()
        job_id = str(job.id)
        owner_id = owner.id

    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    role = f"agent_{uuid4().hex}"
    async with test_engine.begin() as conn:
        await conn.execute(
            text(
                f"CREATE ROLE {role} LOGIN PASSWORD '{_LOGIN_PASSWORD}' IN ROLE openscientist_agent"
            )
        )
        await conn.execute(
            text("INSERT INTO agent_job_roles (role_name, job_id) VALUES (:role, :job)"),
            {"role": role, "job": job_id},
        )

    monkeypatch.setenv("DATABASE_URL", login_url(test_database_url, role, _LOGIN_PASSWORD))
    monkeypatch.setenv(
        "ADMIN_DATABASE_URL", login_url(test_database_url, "openscientist_admin", ADMIN_PASSWORD)
    )
    monkeypatch.setenv(
        "OPENSCIENTIST_EXEC_TOKEN",
        issue_run_credentials(
            job_id, role, "discovery", airgapped=False, profile=DEFAULT_JOB_PROFILE
        ).exec_token,
    )
    monkeypatch.setenv("OPENSCIENTIST_MODEL", MODEL)
    clear_settings_cache()
    try:
        yield DiscoveryRun(job_id, job_dir, test_engine)
    finally:
        revoke_run_credentials(role)
        monkeypatch.undo()
        clear_settings_cache()
        async with test_engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM agent_job_roles WHERE role_name = :role"), {"role": role}
            )
            await conn.execute(text(f"DROP ROLE {role}"))
            await conn.execute(
                text("DELETE FROM cost_records WHERE job_id = :job"), {"job": job_id}
            )
            await conn.execute(text("DELETE FROM jobs WHERE id = :job"), {"job": job_id})
            await conn.execute(text("DELETE FROM users WHERE id = :user"), {"user": owner_id})


@pytest.fixture
def ask_via_broker(run: DiscoveryRun, monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop's ask reaches the real broker app over an ASGI transport."""
    app = create_exec_broker_app(manager=lambda: MagicMock())
    monkeypatch.setattr(
        discovery, "ask_budget", partial(ask_budget, transport=httpx.ASGITransport(app=app))
    )


@pytest.fixture
def admin_settings_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings row read through the admin login, the way the web process can."""

    @asynccontextmanager
    async def _ctx():
        async with get_admin_session() as session:
            yield session

    monkeypatch.setattr(admin_settings_mod, "get_session_ctx", _ctx)
