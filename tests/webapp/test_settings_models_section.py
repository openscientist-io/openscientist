"""The Models section on the admin Settings tab, driven through the page."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from nicegui import ui
from nicegui.testing import User as Browser
from nicegui.testing import user_simulation
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from openscientist.settings import ModelProfile, ProviderSettings
from openscientist.webapp_components.pages import models_section
from openscientist.webapp_components.pages.admin import admin_page
from tests.admin_row import set_model_profile_choice

_LAB = ModelProfile(
    id="lab",
    label="Lab Anthropic",
    models=("claude-sonnet-4-5", "claude-haiku-4-5"),
    settings=ProviderSettings.model_validate(
        {"OPENSCIENTIST_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-test"}
    ),
)


@pytest.fixture
def registry() -> Iterator[None]:
    """The registry holds only ``lab``, so the stored ``default`` and ``retired`` are gone."""
    settings = SimpleNamespace(model_profiles=(_LAB,), airgap=SimpleNamespace(enabled=False))
    profiles = {profile.id: profile for profile in settings.model_profiles}
    with (
        patch.object(models_section, "get_settings", return_value=settings),
        patch.object(models_section, "model_profile", side_effect=profiles.get),
    ):
        yield


async def _notified(browser: Browser) -> list[str]:
    for _ in range(100):
        if browser.notify.messages:
            break
        await asyncio.sleep(0.1)
    return list(browser.notify.messages)


@pytest.mark.asyncio
async def test_the_section_marks_a_dropped_model_and_saves_a_new_pick(
    admin_token: str, test_engine: AsyncEngine, registry: None
) -> None:
    await set_model_profile_choice(test_engine, "lab", model="claude-3-opus")
    await set_model_profile_choice(test_engine, "retired", enabled=False)
    async with user_simulation(root=admin_page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        await browser.should_see("Lab Anthropic", retries=50)
        await browser.should_see(
            "Invalid choice: it chooses claude-3-opus as OPENSCIENTIST_MODEL, which is not "
            "one of its models. Pick again before new jobs can use it."
        )
        await browser.should_see(
            "retired: unavailable, the model profiles file no longer declares it. "
            "Its queued jobs are held and its chats refused."
        )

        for select_field in browser.find(kind=ui.select, content="Main model").elements:
            select_field.value = "claude-haiku-4-5"
        browser.find("Save Lab Anthropic").click()
        assert await _notified(browser) == ["Model profile lab saved."]
        await browser.should_not_see("Invalid choice", retries=50)

    async with test_engine.connect() as conn:
        model = await conn.scalar(
            text("SELECT model FROM model_profile_choices WHERE profile_id = 'lab'")
        )
        history = (
            await conn.execute(
                text(
                    "SELECT setting, old_value, new_value FROM admin_setting_changes "
                    "WHERE setting LIKE 'model_profile.%'"
                )
            )
        ).all()
    assert model == "claude-haiku-4-5"
    assert [tuple(row) for row in history] == [
        ("model_profile.lab.model", "claude-3-opus", "claude-haiku-4-5")
    ]
