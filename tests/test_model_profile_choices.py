"""Seeding the admin's choices per model profile, and the refusals of a new job on them."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from openscientist.exceptions import ModelProfileUnavailableError
from openscientist.model_profile_choices import new_job_profile, seed_model_profile_choices
from openscientist.settings import ModelProfile, ProviderSettings
from tests.admin_row import (
    reset_admin_settings_row,
    set_admin_settings_row,
    set_model_profile_choice,
)


def _anthropic(profile_id: str, models: tuple[str, ...], **provider_values: str) -> ModelProfile:
    provider = ProviderSettings.model_validate(
        {"OPENSCIENTIST_PROVIDER": "anthropic", **provider_values}
    )
    return ModelProfile(id=profile_id, label=profile_id, models=models, settings=provider)


#: No key, so it cannot be air-gapped.
_LAB = _anthropic(
    "lab", ("claude-sonnet-4-5", "claude-haiku-4-5"), OPENSCIENTIST_MODEL="claude-sonnet-4-5"
)
_KEYED = _anthropic(
    "keyed",
    ("claude-opus-4-5",),
    OPENSCIENTIST_MODEL="claude-opus-4-5",
    ANTHROPIC_API_KEY="sk-test",
)


@pytest_asyncio.fixture(autouse=True)
async def _default_row_after(test_engine: AsyncEngine) -> AsyncIterator[None]:
    yield
    await reset_admin_settings_row(test_engine)


async def _choices(test_engine: AsyncEngine) -> dict[str, dict[str, object]]:
    async with test_engine.connect() as conn:
        rows = (await conn.execute(text("SELECT * FROM model_profile_choices"))).mappings()
        return {row["profile_id"]: dict(row) for row in rows}


async def _default(test_engine: AsyncEngine) -> object:
    async with test_engine.connect() as conn:
        return await conn.scalar(text("SELECT default_model_profile_id FROM admin_settings"))


@pytest.mark.asyncio
async def test_seeding_writes_each_profile_once_and_the_first_as_the_default(
    web_login: None, test_engine: AsyncEngine
) -> None:
    await set_admin_settings_row(test_engine, airgapped=True, default_model_profile_id=None)
    async with test_engine.begin() as conn:
        await conn.execute(text("DELETE FROM model_profile_choices"))
    registry = SimpleNamespace(model_profiles=(_LAB, _KEYED))
    with patch("openscientist.model_profile_choices.get_settings", return_value=registry):
        await seed_model_profile_choices()
        choices = await _choices(test_engine)
        assert {profile: row["enabled"] for profile, row in choices.items()} == {
            "lab": False,
            "keyed": True,
        }
        assert choices["lab"]["model"] == "claude-sonnet-4-5"
        assert choices["lab"]["anthropic_default_opus_model"] is None
        assert choices["lab"]["harness"] == "auto"
        assert await _default(test_engine) == "lab"

        async with test_engine.begin() as conn:
            await conn.execute(text("UPDATE admin_settings SET default_model_profile_id = 'keyed'"))
        await set_model_profile_choice(test_engine, "lab", enabled=True, model="claude-haiku-4-5")
        await seed_model_profile_choices()

    choices = await _choices(test_engine)
    assert choices["lab"]["enabled"] is True
    assert choices["lab"]["model"] == "claude-haiku-4-5"
    assert await _default(test_engine) == "keyed"


@pytest.mark.asyncio
async def test_a_new_job_records_the_stored_choices(test_engine: AsyncEngine) -> None:
    await set_admin_settings_row(test_engine, default_model_profile_id="lab")
    await set_model_profile_choice(
        test_engine, "lab", model="claude-haiku-4-5", anthropic_chat_model="claude-sonnet-4-5"
    )
    with patch(
        "openscientist.settings.get_settings",
        return_value=SimpleNamespace(model_profiles=(_LAB,)),
    ):
        profile_id, settings = await new_job_profile()
    assert profile_id == "lab"
    assert settings.model == "claude-haiku-4-5"
    assert settings.anthropic_chat_model == "claude-sonnet-4-5"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choices", "airgapped", "reason"),
    [
        (
            {"model": "claude-opus-4-5"},
            False,
            "chooses claude-opus-4-5 as OPENSCIENTIST_MODEL, which is not one of its models",
        ),
        (
            {"anthropic_default_haiku_model": "claude-3-haiku"},
            False,
            "chooses claude-3-haiku as ANTHROPIC_DEFAULT_HAIKU_MODEL, which is not one of its models",
        ),
        ({"harness": "codex"}, False, "chooses the codex harness, which its provider refuses"),
        ({"enabled": False}, False, "is disabled"),
        ({}, True, "cannot be air-gapped"),
    ],
)
async def test_a_new_job_is_refused_on_a_default_it_cannot_run_on(
    test_engine: AsyncEngine, choices: dict[str, object], airgapped: bool, reason: str
) -> None:
    await set_admin_settings_row(test_engine, default_model_profile_id="lab", airgapped=airgapped)
    await set_model_profile_choice(test_engine, "lab", **choices)
    with (
        patch(
            "openscientist.settings.get_settings",
            return_value=SimpleNamespace(model_profiles=(_LAB, _KEYED)),
        ),
        pytest.raises(ModelProfileUnavailableError) as refusal,
    ):
        await new_job_profile()
    assert str(refusal.value) == f"Model profile lab {reason}"
