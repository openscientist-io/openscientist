"""Creating and editing a stored model profile through the Models section's dialog."""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist import stored_model_profiles
from openscientist.database.crypto import decrypt
from openscientist.database.models import (
    AdminModelProfile,
    AdminSettingChange,
    AdminSettings,
    ModelProfileChoice,
    User,
)
from openscientist.settings import ModelProfile, ProviderSettings, model_profile
from openscientist.stored_model_profiles import profile_fields
from openscientist.webapp_components.pages import models_section
from openscientist.webapp_components.pages.models_section import (
    save_stored_model_profile,
    stored_profile_form,
)
from openscientist.webapp_components.utils import permissions
from openscientist.webapp_components.utils.permissions import AdminAccess
from tests.helpers import fake_admin_session

_KEYED = ModelProfile(
    id="keyed",
    label="keyed",
    models=("claude-sonnet-4-5",),
    settings=ProviderSettings.model_validate(
        {"OPENSCIENTIST_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-operator"}
    ),
)
_GATEWAY_URL = "https://api.cborg.lbl.gov"


@pytest.fixture
def registry() -> Iterator[SimpleNamespace]:
    """The operator declares ``keyed``, and profiles created in the UI are allowed."""
    settings = SimpleNamespace(
        model_profiles=(_KEYED,), airgap=SimpleNamespace(enabled=False), admin_model_profiles=True
    )
    with (
        patch("openscientist.settings.get_settings", return_value=settings),
        patch.object(models_section, "get_settings", return_value=settings),
        patch.object(stored_model_profiles, "get_settings", return_value=settings),
    ):
        yield settings


@pytest.fixture
async def admin(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, registry: SimpleNamespace
) -> User:
    """A signed-in admin, with ``keyed`` stored enabled and the default."""
    user = User(email="profile-dialog-admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.execute(delete(ModelProfileChoice))
    db_session.add(ModelProfileChoice(profile_id="keyed", enabled=True, harness="auto"))
    row = (await db_session.execute(select(AdminSettings))).scalar_one()
    row.default_model_profile_id = "keyed"
    row.airgapped = False
    await db_session.commit()
    await db_session.refresh(user)
    monkeypatch.setattr(models_section, "is_current_user_admin", lambda: True)
    monkeypatch.setattr(models_section, "get_current_user_id", lambda: str(user.id))
    monkeypatch.setattr(permissions, "get_admin_session", fake_admin_session(db_session))
    monkeypatch.setattr(stored_model_profiles, "get_admin_session", fake_admin_session(db_session))
    return user


async def _history(db_session: AsyncSession) -> list[tuple[str, str | None, str | None]]:
    changes = (
        await db_session.execute(select(AdminSettingChange).order_by(AdminSettingChange.setting))
    ).scalars()
    return [(change.setting, change.old_value, change.new_value) for change in changes]


async def _stored_values(db_session: AsyncSession, profile_id: str) -> dict[str, str]:
    row = await db_session.get_one(AdminModelProfile, profile_id)
    await db_session.refresh(row)
    values: dict[str, str] = json.loads(decrypt(row.values_ciphertext))
    return values


async def _create_gateway(**values: str) -> tuple[bool, str]:
    return await save_stored_model_profile(
        AdminAccess(),
        "gateway",
        creating=True,
        label="Lab gateway",
        provider_id="cborg",
        models=["claude-sonnet-4-6", "claude-haiku-4-5"],
        values={"ANTHROPIC_AUTH_TOKEN": "cborg-secret", "ANTHROPIC_BASE_URL": _GATEWAY_URL}
        | values,
    )


def test_the_form_asks_the_wizard_questions_without_paths_models_or_logins() -> None:
    assert [q.env for q in profile_fields("anthropic")] == ["ANTHROPIC_API_KEY"]
    assert [q.env for q in profile_fields("bedrock")] == [
        "AWS_REGION",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
    ]
    assert [q.env for q in profile_fields("openai")] == ["OPENAI_API_KEY"]


@pytest.mark.asyncio
async def test_a_created_profile_is_stored_loaded_enabled_and_recorded(
    db_session: AsyncSession, admin: User
) -> None:
    assert await _create_gateway() == (True, "Model profile gateway created.")

    assert await _stored_values(db_session, "gateway") == {
        "OPENSCIENTIST_PROVIDER": "cborg",
        "ANTHROPIC_AUTH_TOKEN": "cborg-secret",
        "ANTHROPIC_BASE_URL": _GATEWAY_URL,
    }
    profile = model_profile("gateway")
    assert profile is not None
    assert profile.settings.anthropic_auth_token == "cborg-secret"
    choice = await db_session.get_one(ModelProfileChoice, "gateway")
    assert (choice.enabled, choice.model) == (True, "claude-sonnet-4-6")
    assert await _history(db_session) == [
        ("model_profile.gateway", None, "created"),
        ("model_profile.gateway.ANTHROPIC_AUTH_TOKEN", None, "changed"),
        ("model_profile.gateway.ANTHROPIC_BASE_URL", None, _GATEWAY_URL),
        ("model_profile.gateway.label", None, "Lab gateway"),
        ("model_profile.gateway.models", None, "claude-sonnet-4-6, claude-haiku-4-5"),
        ("model_profile.gateway.OPENSCIENTIST_PROVIDER", None, "cborg"),
    ]


@pytest.mark.asyncio
async def test_a_profile_failing_its_enable_checks_is_saved_disabled_naming_the_check(
    db_session: AsyncSession, admin: User
) -> None:
    success, message = await save_stored_model_profile(
        AdminAccess(),
        "keyless",
        creating=True,
        label="Keyless",
        provider_id="anthropic",
        models=["claude-sonnet-4-5"],
        values={},
    )

    assert success
    assert message.startswith("Model profile keyless created disabled. Model profile keyless is")
    assert "not fully configured" in message
    assert not (await db_session.get_one(ModelProfileChoice, "keyless")).enabled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile_id", "refusal"),
    [
        ("keyed", "Model profile keyed already exists. Choose another id."),
        ("bad id", "may hold only letters, digits, - and _"),
    ],
)
async def test_a_create_is_refused_for_a_held_or_invalid_id(
    db_session: AsyncSession, admin: User, profile_id: str, refusal: str
) -> None:
    success, message = await save_stored_model_profile(
        AdminAccess(),
        profile_id,
        creating=True,
        label="x",
        provider_id="anthropic",
        models=["claude-sonnet-4-5"],
        values={"ANTHROPIC_API_KEY": "sk-x"},
    )
    assert not success
    assert refusal in message
    assert await _history(db_session) == []


@pytest.mark.asyncio
async def test_a_create_is_refused_for_an_id_another_stored_profile_holds(
    db_session: AsyncSession, admin: User
) -> None:
    await _create_gateway()
    assert await _create_gateway() == (
        False,
        "Model profile gateway already exists. Choose another id.",
    )


@pytest.mark.asyncio
async def test_a_model_the_provider_does_not_name_that_way_is_refused(
    db_session: AsyncSession, admin: User
) -> None:
    success, message = await save_stored_model_profile(
        AdminAccess(),
        "wrong",
        creating=True,
        label="Wrong",
        provider_id="anthropic",
        models=["gpt-4o"],
        values={"ANTHROPIC_API_KEY": "sk-x"},
    )
    assert not success
    assert "gpt-4o" in message
    assert await db_session.get(AdminModelProfile, "wrong") is None


@pytest.mark.asyncio
async def test_an_edit_keeps_a_blank_secret_and_records_only_what_changed(
    db_session: AsyncSession, admin: User
) -> None:
    await _create_gateway()
    await db_session.execute(delete(AdminSettingChange))
    await db_session.commit()

    assert await save_stored_model_profile(
        AdminAccess(),
        "gateway",
        creating=False,
        label="Lab gateway",
        provider_id="cborg",
        models=["claude-sonnet-4-6", "claude-haiku-4-5"],
        values={"ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_BASE_URL": "https://gw.example"},
    ) == (True, "Model profile gateway saved.")

    assert (await _stored_values(db_session, "gateway"))["ANTHROPIC_AUTH_TOKEN"] == "cborg-secret"
    profile = model_profile("gateway")
    assert profile is not None
    assert profile.settings.anthropic_base_url == "https://gw.example"
    assert await _history(db_session) == [
        ("model_profile.gateway.ANTHROPIC_BASE_URL", _GATEWAY_URL, "https://gw.example"),
    ]


@pytest.mark.asyncio
async def test_the_form_values_never_carry_a_secret(db_session: AsyncSession, admin: User) -> None:
    await _create_gateway()

    form = await stored_profile_form(AdminAccess(), "gateway")

    assert form is not None
    assert form.text_values == {"ANTHROPIC_BASE_URL": _GATEWAY_URL}
    assert form.secrets_set == frozenset({"ANTHROPIC_AUTH_TOKEN"})
    assert "cborg-secret" not in repr(form)


@pytest.mark.asyncio
async def test_an_edit_that_breaks_an_enabled_profile_is_refused(
    db_session: AsyncSession, admin: User
) -> None:
    await _create_gateway()

    success, message = await save_stored_model_profile(
        AdminAccess(),
        "gateway",
        creating=False,
        label="Lab gateway",
        provider_id="anthropic",
        models=["claude-sonnet-4-5"],
        values={},
    )

    assert not success
    assert "not fully configured" in message
    assert (await _stored_values(db_session, "gateway"))["OPENSCIENTIST_PROVIDER"] == "cborg"


@pytest.mark.asyncio
async def test_with_the_floor_set_no_profile_can_be_created(
    db_session: AsyncSession, admin: User, registry: SimpleNamespace
) -> None:
    registry.admin_model_profiles = False
    assert await _create_gateway() == (
        False,
        "Profiles created here are locked by OPENSCIENTIST_ADMIN_MODEL_PROFILES=false.",
    )
    assert await db_session.get(AdminModelProfile, "gateway") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile_id", "creating", "provider_id", "refusal"),
    [
        ("vertexed", True, "vertex", "Profiles created here cannot use the vertex provider."),
        ("missing", False, "cborg", "Unknown model profile: missing"),
    ],
)
async def test_a_save_is_refused_for_a_provider_or_profile_the_dialog_cannot_hold(
    db_session: AsyncSession,
    admin: User,
    profile_id: str,
    creating: bool,
    provider_id: str,
    refusal: str,
) -> None:
    assert await save_stored_model_profile(
        AdminAccess(),
        profile_id,
        creating=creating,
        label="x",
        provider_id=provider_id,
        models=["claude-sonnet-4-6"],
        values={},
    ) == (False, refusal)
    assert await _history(db_session) == []


@pytest.mark.asyncio
async def test_saving_the_stored_fields_again_writes_no_history(
    db_session: AsyncSession, admin: User
) -> None:
    await _create_gateway()
    await db_session.execute(delete(AdminSettingChange))
    await db_session.commit()

    assert await save_stored_model_profile(
        AdminAccess(),
        "gateway",
        creating=False,
        label="Lab gateway",
        provider_id="cborg",
        models=["claude-sonnet-4-6", "claude-haiku-4-5"],
        values={"ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_BASE_URL": _GATEWAY_URL},
    ) == (True, "No changes to save.")
    assert await _history(db_session) == []


@pytest.mark.asyncio
async def test_a_profile_that_cannot_be_decrypted_is_neither_shown_nor_edited(
    db_session: AsyncSession, admin: User
) -> None:
    db_session.add(
        AdminModelProfile(
            id="rotated",
            label="Rotated",
            models=["claude-sonnet-4-6"],
            values_ciphertext=Fernet(Fernet.generate_key()).encrypt(b"{}").decode(),
        )
    )
    await db_session.commit()

    assert await stored_profile_form(AdminAccess(), "rotated") is None
    assert await stored_profile_form(AdminAccess(), "missing") is None
    success, message = await save_stored_model_profile(
        AdminAccess(),
        "rotated",
        creating=False,
        label="Rotated",
        provider_id="cborg",
        models=["claude-sonnet-4-6"],
        values={"ANTHROPIC_AUTH_TOKEN": "t"},
    )
    assert not success
    assert message.startswith("Model profile rotated: Its credentials cannot be decrypted")


@pytest.mark.asyncio
async def test_a_signed_out_caller_cannot_save_a_profile(
    db_session: AsyncSession, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(models_section, "is_current_user_admin", lambda: False)
    assert await _create_gateway() == (False, "You are not authorized to save settings.")
    assert await db_session.get(AdminModelProfile, "gateway") is None
