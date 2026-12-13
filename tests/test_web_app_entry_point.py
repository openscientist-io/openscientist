"""The web app started the way its container starts it, ``python -m
openscientist.web_app``, takes the container's arguments and serves the pages
that reach the job manager."""

from __future__ import annotations

import asyncio
import os
import runpy
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from openscientist import web_app
from openscientist.database.models import Job, Session, Skill, SkillSource, User
from tests.db_logins import ADMIN_PASSWORD, WEB_PASSWORD, login_url

_STARTUP_SECONDS = 60
_REQUEST_SECONDS = 30


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], {"host": "0.0.0.0", "port": 8080, "jobs_dir": Path("jobs")}),
        (
            ["--host", "127.0.0.1", "--port", "9000", "--jobs-dir", "/data/jobs", "--reload"],
            {"host": "127.0.0.1", "port": 9000, "jobs_dir": Path("/data/jobs")},
        ),
    ],
)
def test_the_command_line_starts_main(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], expected: dict[str, object]
) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(web_app, "main", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(sys, "argv", ["openscientist.web_app", *argv])
    runpy.run_module("openscientist.web_app", run_name="__main__")
    assert calls == [expected]


@dataclass(frozen=True)
class _SignedIn:
    token: str
    job_id: str


@pytest_asyncio.fixture
async def signed_in(test_engine: AsyncEngine) -> AsyncIterator[_SignedIn]:
    """An approved user with a login session and one job of their own."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"entry-{uuid4().hex}@pages.test", name="Entry", is_approved=True)
        db.add(user)
        await db.flush()
        job = Job(owner_id=user.id, research_question="Entry point job", status="completed")
        login, token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([job, login])
        await db.commit()
    yield _SignedIn(token, str(job.id))
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


async def _skill_ids(database_url: str) -> tuple[set[UUID], set[UUID]]:
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as db:
            skills = set(await db.scalars(select(Skill.id)))
            sources = set(await db.scalars(select(SkillSource.id)))
    finally:
        await engine.dispose()
    return skills, sources


async def _remove_skills_since(database_url: str, skills: set[UUID], sources: set[UUID]) -> None:
    """Delete the skills and skill sources created after the ids were read."""
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as db:
            await db.execute(delete(Skill).where(Skill.id.not_in(skills)))
            await db.execute(delete(SkillSource).where(SkillSource.id.not_in(sources)))
            await db.commit()
    finally:
        await engine.dispose()


@dataclass(frozen=True)
class _Web:
    base_url: str
    log: Path


@pytest.fixture(scope="module")
def container_started_web(
    test_database_url: str, _apply_migrations_once: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[_Web]:
    """A web process started with ``python -m openscientist.web_app``. Its
    startup seeds the default skill sources and syncs their skills, which
    later tests reading every enabled skill must not see."""
    skills_before, sources_before = asyncio.run(_skill_ids(test_database_url))
    tmp_path = tmp_path_factory.mktemp("web")
    port = _free_port()
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in {"PYTEST_CURRENT_TEST", "DATABASE_URL", "ADMIN_DATABASE_URL"}
    }
    environment |= {
        "DATABASE_URL": login_url(test_database_url, "openscientist_web", WEB_PASSWORD),
        "ADMIN_DATABASE_URL": login_url(test_database_url, "openscientist_admin", ADMIN_PASSWORD),
        "OPENSCIENTIST_BASE_URL": f"http://127.0.0.1:{port}",
        "OPENSCIENTIST_LLM_PROXY_PORT": str(_free_port()),
        "OPENSCIENTIST_EXEC_BROKER_PORT": str(_free_port()),
    }
    log_path = tmp_path / "web.log"
    with log_path.open("w") as log:
        web = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "openscientist.web_app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
            cwd=tmp_path,
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + _STARTUP_SECONDS
        while True:
            assert web.poll() is None, f"the web exited at startup:\n{log_path.read_text()}"
            assert time.monotonic() < deadline, f"the web never answered:\n{log_path.read_text()}"
            try:
                if httpx.get(f"{base_url}/health", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.2)
        yield _Web(base_url, log_path)
    finally:
        web.terminate()
        try:
            web.wait(timeout=_REQUEST_SECONDS)
        except subprocess.TimeoutExpired:
            web.kill()
            web.wait(timeout=_REQUEST_SECONDS)
        asyncio.run(_remove_skills_since(test_database_url, skills_before, sources_before))


@pytest.mark.parametrize("page", ["/jobs", "/new", "/job/{job_id}"])
def test_a_signed_in_page_loads_in_the_container_started_web(
    container_started_web: _Web, signed_in: _SignedIn, page: str
) -> None:
    response = httpx.get(
        container_started_web.base_url + page.format(job_id=signed_in.job_id),
        cookies={"session_token": signed_in.token},
        timeout=_REQUEST_SECONDS,
    )

    assert response.status_code == 200, container_started_web.log.read_text()
    assert "/login" not in str(response.url)
