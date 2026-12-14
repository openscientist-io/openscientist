"""The Models section on the admin Settings tab, driven through the page."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from nicegui import ui
from nicegui.elements.upload_files import SmallFileUpload
from nicegui.testing import User as Browser
from nicegui.testing import user_simulation
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from openscientist import stored_model_profiles
from openscientist.providers.base import LLM_PROXY_URL_ENV, ServedModelsError
from openscientist.settings import ModelProfile, ProviderSettings
from openscientist.stored_model_profiles import load_stored_model_profiles
from openscientist.webapp_components.pages import models_section
from openscientist.webapp_components.pages.admin import admin_page
from tests.admin_row import set_admin_settings_row, set_model_profile_choice
from tests.test_provider_vertex import service_account_key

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
    settings = SimpleNamespace(
        model_profiles=(_LAB,), airgap=SimpleNamespace(enabled=False), admin_model_profiles=True
    )
    with (
        patch("openscientist.settings.get_settings", return_value=settings),
        patch.object(models_section, "get_settings", return_value=settings),
        patch.object(stored_model_profiles, "get_settings", return_value=settings),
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
            "retired: unavailable. The model profiles file no longer declares it. "
            "Its queued jobs are held and its chats refused."
        )

        for select_field in browser.find(kind=ui.select, content="Main model").elements:
            select_field.value = "claude-haiku-4-5"
        browser.find("Save Lab Anthropic").click()
        assert await _notified(browser) == ["Model profile lab saved."]
        await browser.should_not_see("Invalid choice", retries=50)

        browser.notify.messages.clear()
        await browser.should_see("Save Lab Anthropic", retries=50)
        (picker,) = browser.find(kind=ui.select, content="Default profile for new jobs").elements
        picker.value = "lab"
        browser.find("Make default").click()
        assert await _notified(browser) == ["New jobs now run on model profile lab."]
        await browser.should_see(
            "The default profile stays enabled. Pick another default first.", retries=50
        )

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
    async with test_engine.connect() as conn:
        default = await conn.scalar(text("SELECT default_model_profile_id FROM admin_settings"))
    assert default == "lab"


_KEYLESS = ModelProfile(
    id="keyless",
    label="Keyless Anthropic",
    models=("claude-sonnet-4-5",),
    settings=ProviderSettings.model_validate({"OPENSCIENTIST_PROVIDER": "anthropic"}),
)


@pytest.mark.asyncio
async def test_the_section_tells_why_a_profile_cannot_run_while_air_gapped(
    admin_token: str, test_engine: AsyncEngine
) -> None:
    settings = SimpleNamespace(
        model_profiles=(_KEYLESS,), airgap=SimpleNamespace(enabled=False), admin_model_profiles=True
    )
    await set_model_profile_choice(test_engine, "keyless", enabled=False)
    await set_admin_settings_row(test_engine, airgapped=True)
    with (
        patch("openscientist.settings.get_settings", return_value=settings),
        patch.object(models_section, "get_settings", return_value=settings),
    ):
        async with user_simulation(root=admin_page) as browser:
            browser.http_client.cookies.set("session_token", admin_token)
            await browser.open("/")
            await browser.should_see("Keyless Anthropic", retries=50)
            await browser.should_see("Disabled, so its queued jobs are held and its chats refused.")
            await browser.should_see("Configuration incomplete: ANTHROPIC_API_KEY")
            await browser.should_see(
                "Unavailable while air-gap is on, since it cannot be air-gapped."
            )


def _option_label(browser: Browser, role: str, model: str) -> str:
    (select_field,) = browser.find(kind=ui.select, content=role).elements
    assert isinstance(select_field.options, dict)
    return str(select_field.options[model])


@pytest.mark.asyncio
async def test_the_section_marks_a_declared_model_the_provider_does_not_serve(
    admin_token: str,
    test_engine: AsyncEngine,
    registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        models_section, "_list_served_models", lambda profile: frozenset({"claude-sonnet-4-5"})
    )
    await set_model_profile_choice(test_engine, "lab", model="claude-sonnet-4-5")
    async with user_simulation(root=admin_page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        await browser.should_see("The provider does not serve claude-haiku-4-5.", retries=50)
        assert _option_label(browser, "Main model", "claude-haiku-4-5") == (
            "claude-haiku-4-5 (not served by the provider)"
        )
        assert _option_label(browser, "Main model", "claude-sonnet-4-5") == "claude-sonnet-4-5"


@pytest.mark.asyncio
async def test_a_failed_listing_shows_its_reason_and_marks_nothing(
    admin_token: str,
    test_engine: AsyncEngine,
    registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(profile: ModelProfile) -> frozenset[str]:
        raise ServedModelsError("HTTP 401 (invalid x-api-key)")

    monkeypatch.setattr(models_section, "_list_served_models", refused)
    await set_model_profile_choice(test_engine, "lab", model="claude-sonnet-4-5")
    async with user_simulation(root=admin_page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        await browser.should_see(
            "Could not list served models, HTTP 401 (invalid x-api-key).", retries=50
        )
        await browser.should_not_see("does not serve")
        assert _option_label(browser, "Main model", "claude-haiku-4-5") == "claude-haiku-4-5"


@pytest.mark.asyncio
async def test_renders_share_a_fresh_listing_until_refresh_lists_again(
    admin_token: str,
    test_engine: AsyncEngine,
    registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = [frozenset(_LAB.models), frozenset({"claude-sonnet-4-5"})]
    calls: list[str] = []

    def list_served(profile: ModelProfile) -> frozenset[str]:
        calls.append(profile.id)
        return answers[len(calls) - 1]

    monkeypatch.setattr(models_section, "_list_served_models", list_served)
    await set_model_profile_choice(test_engine, "lab", model="claude-sonnet-4-5")
    async with user_simulation(root=admin_page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        await browser.should_see("Lab Anthropic", retries=50)
        await browser.open("/")
        await browser.should_see("Lab Anthropic", retries=50)
        await asyncio.sleep(0.2)
        assert calls == ["lab"]
        await browser.should_not_see("does not serve")

        browser.find("Refresh served models").click()
        await browser.should_see("The provider does not serve claude-haiku-4-5.", retries=50)
        assert calls == ["lab", "lab"]


@pytest.mark.asyncio
async def test_a_stored_profile_that_cannot_be_decrypted_is_shown_and_deleted(
    admin_token: str, test_engine: AsyncEngine, registry: None
) -> None:
    foreign = Fernet(Fernet.generate_key()).encrypt(b"{}").decode()
    async with test_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO admin_model_profiles (id, label, models, values_ciphertext) "
                "VALUES ('rotated', 'Rotated', ARRAY['claude-sonnet-4-5'], :ciphertext)"
            ),
            {"ciphertext": foreign},
        )
    await load_stored_model_profiles()
    async with user_simulation(root=admin_page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        await browser.should_see(
            "rotated: unavailable. Its credentials cannot be decrypted with this "
            "OPENSCIENTIST_SECRET_KEY. Its queued jobs are held and its chats refused.",
            retries=50,
        )
        browser.find("Delete rotated").click()
        assert await _notified(browser) == ["Model profile rotated deleted."]
        await browser.should_not_see("rotated: unavailable", retries=50)

    async with test_engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM admin_model_profiles")) == 0


@pytest.mark.asyncio
async def test_a_profile_created_in_the_dialog_joins_the_section(
    admin_token: str, test_engine: AsyncEngine, registry: None
) -> None:
    await set_model_profile_choice(test_engine, "lab")
    try:
        async with user_simulation(root=admin_page) as browser:
            browser.http_client.cookies.set("session_token", admin_token)
            await browser.open("/")
            await browser.should_see("New profile", retries=50)
            browser.find("New profile").click()
            await browser.should_see("New model profile", retries=50)
            browser.find(kind=ui.input, content="Id").type("gateway")
            browser.find(kind=ui.input, content="Label").type("Lab gateway")
            for select_field in browser.find(kind=ui.select, content="Provider").elements:
                select_field.value = "cborg"
            await browser.should_see("ANTHROPIC_AUTH_TOKEN", retries=50)
            browser.find(kind=ui.input, content="Models, comma separated").type("claude-sonnet-4-6")
            browser.find(kind=ui.input, content="ANTHROPIC_AUTH_TOKEN").type("cborg-secret")
            browser.find(kind=ui.input, content="ANTHROPIC_BASE_URL").type(
                "https://api.cborg.lbl.gov"
            )
            browser.find("Create profile").click()
            assert await _notified(browser) == ["Model profile gateway created."]
            await browser.should_see("gateway, created here on CBORG", retries=50)

            browser.notify.messages.clear()
            browser.find("Edit gateway").click()
            await browser.should_see("Set. Leave blank to keep it.", retries=50)
            for url_field in browser.find(kind=ui.input, content="ANTHROPIC_BASE_URL").elements:
                assert url_field.value == "https://api.cborg.lbl.gov"
                url_field.value = "https://gw.example"
            for token_field in browser.find(kind=ui.input, content="ANTHROPIC_AUTH_TOKEN").elements:
                assert token_field.value == ""
            browser.find("Save profile").click()
            assert await _notified(browser) == ["Model profile gateway saved."]
    finally:
        async with test_engine.begin() as conn:
            await conn.execute(text("DELETE FROM admin_model_profiles"))
            await conn.execute(
                text("DELETE FROM model_profile_choices WHERE profile_id = 'gateway'")
            )


@pytest.mark.asyncio
async def test_a_vertex_profile_takes_its_key_as_an_upload(
    admin_token: str,
    test_engine: AsyncEngine,
    registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(LLM_PROXY_URL_ENV, raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    key = service_account_key("uploaded@p.iam.gserviceaccount.com")
    try:
        async with user_simulation(root=admin_page) as browser:
            browser.http_client.cookies.set("session_token", admin_token)
            await browser.open("/")
            await browser.should_see("New profile", retries=50)
            browser.find("New profile").click()
            await browser.should_see("New model profile", retries=50)
            browser.find(kind=ui.input, content="Id").type("gcp")
            for select_field in browser.find(kind=ui.select, content="Provider").elements:
                select_field.value = "vertex"
            await browser.should_see("GOOGLE_APPLICATION_CREDENTIALS_JSON", retries=50)
            browser.find(kind=ui.input, content="Models, comma separated").type(
                "claude-sonnet-4-5@20250929"
            )
            browser.find(kind=ui.input, content="ANTHROPIC_VERTEX_PROJECT_ID").type("my-project")
            browser.find(kind=ui.input, content="GCP_BILLING_ACCOUNT_ID").type("012345-ABCDEF")
            browser.find(kind=ui.input, content="CLOUD_ML_REGION").type("us-east5")
            for upload in browser.find(kind=ui.upload).elements:
                await upload.handle_uploads(
                    [SmallFileUpload("key.json", "application/json", key.encode())]
                )
            browser.find("Create profile").click()
            assert await _notified(browser) == ["Model profile gcp created."]
            await browser.should_see("gcp, created here on Vertex AI", retries=50)

            browser.find("Edit gcp").click()
            await browser.should_see(
                "Set to uploaded@p.iam.gserviceaccount.com. Upload a key to replace it.",
                retries=50,
            )
    finally:
        async with test_engine.begin() as conn:
            await conn.execute(text("DELETE FROM admin_model_profiles"))
            await conn.execute(text("DELETE FROM model_profile_choices WHERE profile_id = 'gcp'"))
