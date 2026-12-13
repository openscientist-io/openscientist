"""Shared test utilities.

This module contains helper functions used across multiple test files.
These are separated from conftest.py so they can be imported without
mypy resolution issues.
"""

import asyncio
import os
import time
import tracemalloc
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.providers.base import ClaudeCompatible, CodexCompatible, CostInfo
from openscientist.settings import DEFAULT_MODEL_PROFILE_ID, JobProfile, ProviderSettings

#: The env's profile, with nothing recorded over it.
DEFAULT_JOB_PROFILE = JobProfile(profile_id=DEFAULT_MODEL_PROFILE_ID, recorded={})


def inert_provider_settings() -> ProviderSettings:
    """Default provider settings built without reading the environment."""
    return ProviderSettings.model_construct()


class StubClaudeProvider(ClaudeCompatible):
    """Minimal concrete `ClaudeCompatible` for tests that need a provider
    instance but do not exercise real provider behavior. Implements every
    abstract member with inert defaults; subclass and override as needed."""

    def __init__(self, settings: ProviderSettings | None = None) -> None:
        super().__init__(settings or inert_provider_settings())

    @property
    def id(self) -> str:
        return "stub"

    display_name = "Stub"

    def validate_required_config(self) -> list[str]:
        return []

    def setup_environment(self) -> None:
        return None

    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        return CostInfo(
            provider_name=self.display_name,
            month_spend_usd=None,
            recent_spend_usd=None,
            recent_period_hours=lookback_hours,
        )

    def claude_sdk_env(self) -> dict[str, str]:
        return {}

    def claude_model_name(self) -> str:
        return "stub-model"

    def harness_env(self, *, proxy: str | None) -> dict[str, str]:
        return {}


class StubCodexProvider(CodexCompatible):
    """Minimal concrete `CodexCompatible` for tests that need a Codex-family
    provider instance. Implements every abstract member with inert defaults;
    subclass and override as needed."""

    def __init__(self, settings: ProviderSettings | None = None) -> None:
        super().__init__(settings or inert_provider_settings())

    @property
    def id(self) -> str:
        return "stub-codex"

    display_name = "Stub Codex"

    def validate_required_config(self) -> list[str]:
        return []

    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        return CostInfo(
            provider_name=self.display_name,
            month_spend_usd=None,
            recent_spend_usd=None,
            recent_period_hours=lookback_hours,
        )

    def codex_config_overrides(self) -> list[str]:
        return []

    def codex_model_name(self) -> str:
        return "stub-codex-model"

    def codex_model_provider_id(self) -> str:
        return "stub"

    def codex_sdk_env(self) -> dict[str, str]:
        return {}


async def enable_rls(session: AsyncSession) -> None:
    """Switch session from admin role to app role (enables RLS enforcement).

    Use this when you need to test RLS behavior within the same session
    that created fixture data. Switches from openscientist_admin to openscientist_app.
    """
    await session.execute(text("SET ROLE openscientist_app"))


async def advisory_lock_waiter(engine: AsyncEngine, deadline_seconds: float) -> int:
    """The pid of a backend waiting on an advisory lock, polled until one waits.

    Raises:
        AssertionError: No backend waited within ``deadline_seconds``.
    """
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        async with AsyncSession(engine) as db:
            pid = await db.scalar(
                text("SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND NOT granted LIMIT 1")
            )
        if pid is not None:
            return int(pid)
        await asyncio.sleep(0.05)
    raise AssertionError(f"no backend waited on an advisory lock within {deadline_seconds} s")


def fake_admin_session(session_obj: Any) -> Any:
    """Build an async context manager that yields the provided session.

    Useful for monkeypatching ``get_admin_session`` in tests so that the
    test's own database session is used instead of creating a new one.
    """

    @asynccontextmanager
    async def _ctx() -> AsyncIterator[Any]:
        yield session_obj

    return _ctx


def sparse_file(path: Path, size: int) -> Path:
    """A file whose apparent size is ``size`` but that holds no data behind
    it, the way the agent would plant one with ``os.truncate``."""
    path.write_bytes(b"")
    os.truncate(path, size)
    return path


@contextmanager
def bounded_peak(limit: int = 64 * 1024 * 1024) -> Iterator[None]:
    """The block's peak of traced Python memory must grow by less than
    ``limit`` bytes, which proves an oversized sparse file was refused by its
    size instead of read into memory."""
    started = not tracemalloc.is_tracing()
    if started:
        tracemalloc.start()
    _, peak_before = tracemalloc.get_traced_memory()
    try:
        yield
    finally:
        _, peak_after = tracemalloc.get_traced_memory()
        if started:
            tracemalloc.stop()
    delta = peak_after - peak_before
    assert delta < limit, f"the block's memory peak grew by {delta} bytes"


def assert_names_a_build_command(message: str) -> None:
    """``message`` tells the reader to build the missing images and names the
    command that builds them."""
    from openscientist.exceptions import BUILD_IMAGES_COMMAND

    assert BUILD_IMAGES_COMMAND in message, message


def isolate_nicegui_app_setup(monkeypatch: Any) -> None:
    """Let the web app add middleware and exception handlers to NiceGUI's single
    global app after an earlier test built its middleware stack, and drop what
    it added at teardown."""
    from nicegui import app

    monkeypatch.setattr(app, "user_middleware", list(app.user_middleware))
    monkeypatch.setattr(app, "exception_handlers", dict(app.exception_handlers))
    monkeypatch.setattr(app, "middleware_stack", None)
