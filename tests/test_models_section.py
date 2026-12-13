"""The Models section's save paths: each profile's choices, its checks, and the default."""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist import stored_model_profiles
from openscientist.database.crypto import encrypt
from openscientist.database.models import (
    AdminModelProfile,
    AdminSettingChange,
    AdminSettings,
    ModelProfileChoice,
    User,
)
from openscientist.settings import ModelProfile, ProviderSettings, model_profile
from openscientist.stored_model_profiles import load_stored_model_profiles
from openscientist.webapp_components.pages import models_section
from openscientist.webapp_components.pages.models_section import (
    delete_model_profile,
    save_default_model_profile,
    save_model_profile_choice,
)
from openscientist.webapp_components.utils import permissions
from openscientist.webapp_components.utils.permissions import AdminAccess
from tests.helpers import fake_admin_session


def _anthropic(profile_id: str, **provider_values: str) -> ModelProfile:
    provider = ProviderSettings.model_validate(
        {"OPENSCIENTIST_PROVIDER": "anthropic", **provider_values}
    )
    return ModelProfile(
        id=profile_id,
        label=profile_id,
        # The env-declared profile takes its models unchecked, so one may be misnamed.
        models=("claude-sonnet-4-5", "claude-haiku-4-5", "sonnet"),
        settings=provider,
    )


_KEYED = _anthropic("keyed", ANTHROPIC_API_KEY="sk-test")
_KEYLESS = _anthropic("keyless")
_SPARE = _anthropic("spare", ANTHROPIC_API_KEY="sk-spare")


@pytest.fixture
def registry() -> Iterator[SimpleNamespace]:
    """The operator declares three profiles, with no air-gap floor, and profiles
    created in the UI are allowed."""
    settings = SimpleNamespace(
        model_profiles=(_KEYED, _KEYLESS, _SPARE),
        airgap=SimpleNamespace(enabled=False),
        admin_model_profiles=True,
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
    """A signed-in admin, the default row on ``keyed``, and every profile stored:
    ``keyed`` enabled on sonnet, ``keyless`` and ``spare`` disabled."""
    user = User(email="models-admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.execute(delete(ModelProfileChoice))
    db_session.add_all(
        [
            ModelProfileChoice(
                profile_id="keyed", enabled=True, model="claude-sonnet-4-5", harness="auto"
            ),
            ModelProfileChoice(profile_id="keyless", enabled=False, harness="auto"),
            ModelProfileChoice(profile_id="spare", enabled=False, harness="auto"),
        ]
    )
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


async def _store_lab(db_session: AsyncSession) -> None:
    """``lab``, a profile created in the admin page, stored enabled and loaded."""
    db_session.add(
        AdminModelProfile(
            id="lab",
            label="Lab",
            models=["claude-sonnet-4-5"],
            values_ciphertext=encrypt(
                json.dumps({"OPENSCIENTIST_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-lab"})
            ),
        )
    )
    db_session.add(ModelProfileChoice(profile_id="lab", enabled=True, harness="auto"))
    await db_session.commit()
    await load_stored_model_profiles()


async def _choice(db_session: AsyncSession, profile_id: str) -> ModelProfileChoice:
    choice = await db_session.get_one(ModelProfileChoice, profile_id)
    await db_session.refresh(choice)
    return choice


async def _history(db_session: AsyncSession) -> list[tuple[str, str | None, str | None]]:
    changes = (
        await db_session.execute(select(AdminSettingChange).order_by(AdminSettingChange.setting))
    ).scalars()
    return [(change.setting, change.old_value, change.new_value) for change in changes]


async def _default(db_session: AsyncSession) -> str | None:
    row = (await db_session.execute(select(AdminSettings))).scalar_one()
    await db_session.refresh(row)
    return row.default_model_profile_id


@pytest.mark.asyncio
async def test_a_saved_choice_is_stored_with_one_history_row_per_field(
    db_session: AsyncSession, admin: User
) -> None:
    success, message = await save_model_profile_choice(
        AdminAccess(),
        "keyed",
        {
            "model": "claude-haiku-4-5",
            "anthropic_chat_model": "claude-sonnet-4-5",
            "harness": "omp",
        },
    )

    assert (success, message) == (True, "Model profile keyed saved.")
    choice = await _choice(db_session, "keyed")
    assert (choice.model, choice.anthropic_chat_model, choice.harness) == (
        "claude-haiku-4-5",
        "claude-sonnet-4-5",
        "omp",
    )
    assert choice.updated_by == admin.id
    assert await _history(db_session) == [
        ("model_profile.keyed.anthropic_chat_model", "provider default", "claude-sonnet-4-5"),
        ("model_profile.keyed.harness", "auto", "omp"),
        ("model_profile.keyed.model", "claude-sonnet-4-5", "claude-haiku-4-5"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile_id", "values", "refusal"),
    [
        (
            "keyed",
            {"enabled": False},
            "Model profile keyed is the default. Pick another default before disabling it.",
        ),
        (
            "keyed",
            {"model": "claude-opus-4-5"},
            "Model profile keyed chooses claude-opus-4-5 as OPENSCIENTIST_MODEL, "
            "which is not one of its models",
        ),
        (
            "keyed",
            {"harness": "codex"},
            "Model profile keyed chooses the codex harness, which its provider refuses",
        ),
        (
            "keyed",
            {"model": "sonnet"},
            "OPENSCIENTIST_MODEL='sonnet' does not look like an Anthropic model name",
        ),
        ("keyless", {"enabled": True}, "Model profile keyless is not fully configured: "),
        ("retired", {"enabled": True}, "Model profile retired is not in the registry"),
    ],
)
async def test_a_choice_failing_a_check_is_refused_and_nothing_is_stored(
    db_session: AsyncSession,
    admin: User,
    profile_id: str,
    values: dict[str, object],
    refusal: str,
) -> None:
    success, message = await save_model_profile_choice(AdminAccess(), profile_id, values)

    assert success is False
    assert message.startswith(refusal)
    assert await _history(db_session) == []
    assert (await _choice(db_session, "keyed")).enabled is True
    assert (await _choice(db_session, "keyless")).enabled is False


@pytest.mark.asyncio
async def test_a_disabled_profile_takes_a_model_while_its_configuration_is_incomplete(
    db_session: AsyncSession, admin: User
) -> None:
    success, _ = await save_model_profile_choice(
        AdminAccess(), "keyless", {"model": "claude-haiku-4-5"}
    )

    assert success is True
    assert (await _choice(db_session, "keyless")).model == "claude-haiku-4-5"


@pytest.mark.asyncio
async def test_a_profile_holding_a_dropped_model_can_still_be_disabled(
    db_session: AsyncSession, admin: User
) -> None:
    """The stored model left the profile's list, and disabling must not wait on a new pick."""
    other = await _choice(db_session, "keyless")
    other.enabled = True
    other.model = "claude-3-opus"
    await db_session.commit()

    success, _ = await save_model_profile_choice(AdminAccess(), "keyless", {"enabled": False})

    assert success is True
    assert (await _choice(db_session, "keyless")).enabled is False


@pytest.mark.asyncio
async def test_enabling_a_profile_picks_the_queue_again(
    db_session: AsyncSession, admin: User
) -> None:
    manager = MagicMock()

    with patch("openscientist.web_app.get_job_manager", return_value=manager):
        success, _ = await save_model_profile_choice(AdminAccess(), "spare", {"enabled": True})
        assert success is True
        manager._start_next_queued_job.assert_called_once_with()

        manager.reset_mock()
        success, _ = await save_model_profile_choice(
            AdminAccess(), "spare", {"model": "claude-haiku-4-5"}
        )
        assert success is True
        manager._start_next_queued_job.assert_not_called()


@pytest.mark.asyncio
async def test_limits_are_stored_with_one_history_row_per_changed_limit(
    db_session: AsyncSession, admin: User
) -> None:
    manager = MagicMock()

    with patch("openscientist.web_app.get_job_manager", return_value=manager):
        success, _ = await save_model_profile_choice(
            AdminAccess(),
            "keyed",
            {"max_job_cost_usd": 2.5, "max_spend_24h_usd": 10.0, "warn_spend_24h_usd": 8.0},
        )

    assert success is True
    choice = await _choice(db_session, "keyed")
    assert (
        choice.max_job_cost_usd,
        choice.max_spend_month_usd,
        choice.max_spend_24h_usd,
        choice.warn_spend_24h_usd,
    ) == (2.5, None, 10.0, 8.0)
    assert await _history(db_session) == [
        ("model_profile.keyed.max_job_cost_usd", "no limit", "2.5"),
        ("model_profile.keyed.max_spend_24h_usd", "no limit", "10.0"),
        ("model_profile.keyed.warn_spend_24h_usd", "no limit", "8.0"),
    ]
    # A changed limit may release jobs held on it.
    manager._start_next_queued_job.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "refusal"),
    [
        ({"max_spend_month_usd": 0.0}, "Profile spend (month) must be above 0"),
        (
            {"max_spend_24h_usd": 5.0, "warn_spend_24h_usd": 5.0},
            "The 24-hour warning of model profile keyed must sit below its 24-hour limit",
        ),
    ],
)
async def test_a_limit_out_of_range_is_refused_and_nothing_is_stored(
    db_session: AsyncSession, admin: User, values: dict[str, object], refusal: str
) -> None:
    success, message = await save_model_profile_choice(AdminAccess(), "keyed", values)

    assert (success, message) == (False, f"{refusal}.")
    assert await _history(db_session) == []
    assert (await _choice(db_session, "keyed")).max_spend_24h_usd is None


@pytest.mark.asyncio
async def test_the_default_moves_to_an_enabled_profile_with_a_history_row(
    db_session: AsyncSession, admin: User
) -> None:
    spare = await _choice(db_session, "spare")
    spare.enabled = True
    await db_session.commit()

    success, message = await save_default_model_profile(AdminAccess(), "spare")

    assert (success, message) == (True, "New jobs now run on model profile spare.")
    assert await _default(db_session) == "spare"
    assert await _history(db_session) == [("default_model_profile", "keyed", "spare")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile_id", "stored", "refusal"),
    [
        ("keyless", {}, "Enable model profile keyless before making it the default."),
        ("keyless", {"enabled": True}, "Model profile keyless is not fully configured: "),
        (
            "keyless",
            {"enabled": True, "model": "claude-3-opus"},
            "Model profile keyless chooses claude-3-opus as OPENSCIENTIST_MODEL",
        ),
        ("retired", {}, "Model profile retired is not in the registry."),
    ],
)
async def test_the_default_refuses_a_profile_new_jobs_cannot_run_on(
    db_session: AsyncSession,
    admin: User,
    profile_id: str,
    stored: dict[str, object],
    refusal: str,
) -> None:
    other = await _choice(db_session, "keyless")
    for field, value in stored.items():
        setattr(other, field, value)
    await db_session.commit()

    success, message = await save_default_model_profile(AdminAccess(), profile_id)

    assert success is False
    assert message.startswith(refusal)
    assert await _default(db_session) == "keyed"
    assert await _history(db_session) == []


@pytest.mark.asyncio
async def test_a_visitor_who_is_no_longer_admin_changes_nothing(
    db_session: AsyncSession, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(models_section, "is_current_user_admin", lambda: False)
    spare = await _choice(db_session, "spare")
    spare.enabled = True
    await db_session.commit()

    refusal = (False, "You are not authorized to save settings.")
    assert await save_model_profile_choice(AdminAccess(), "keyed", {"harness": "omp"}) == refusal
    assert await save_default_model_profile(AdminAccess(), "spare") == refusal
    assert (await _choice(db_session, "keyed")).harness == "auto"
    assert await _default(db_session) == "keyed"
    assert await _history(db_session) == []


@pytest.mark.asyncio
async def test_saving_the_stored_values_again_writes_no_history(
    db_session: AsyncSession, admin: User
) -> None:
    unchanged = (True, "No changes to save.")
    assert (
        await save_model_profile_choice(
            AdminAccess(), "keyed", {"enabled": True, "model": "claude-sonnet-4-5"}
        )
        == unchanged
    )
    assert await save_default_model_profile(AdminAccess(), "keyed") == unchanged
    assert await _history(db_session) == []


def test_current_user_uuid_is_none_outside_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a signed-in visitor the change would carry no author."""
    monkeypatch.setattr(models_section, "get_current_user_id", lambda: None)
    assert models_section.current_user_uuid() is None


def test_current_user_uuid_reads_the_signed_in_visitor(monkeypatch: pytest.MonkeyPatch) -> None:
    user_id = str(uuid4())
    monkeypatch.setattr(models_section, "get_current_user_id", lambda: user_id)
    assert models_section.current_user_uuid() == UUID(user_id)


@pytest.mark.asyncio
async def test_deleting_a_stored_profile_removes_it_with_one_history_row(
    db_session: AsyncSession, admin: User
) -> None:
    await _store_lab(db_session)
    assert model_profile("lab") is not None

    assert await delete_model_profile(AdminAccess(), "lab") == (
        True,
        "Model profile lab deleted.",
    )

    assert await db_session.get(AdminModelProfile, "lab") is None
    assert await db_session.get(ModelProfileChoice, "lab") is None
    assert model_profile("lab") is None
    assert await _history(db_session) == [("model_profile.lab", "Lab", "deleted")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile_id", "refusal"),
    [
        ("keyed", "keyed is declared by the operator and cannot be deleted here."),
        ("missing", "Unknown model profile: missing"),
    ],
)
async def test_only_a_stored_profile_can_be_deleted(
    db_session: AsyncSession, admin: User, profile_id: str, refusal: str
) -> None:
    assert await delete_model_profile(AdminAccess(), profile_id) == (False, refusal)
    assert await _history(db_session) == []


@pytest.mark.asyncio
async def test_the_default_profile_cannot_be_deleted(db_session: AsyncSession, admin: User) -> None:
    await _store_lab(db_session)
    await save_default_model_profile(AdminAccess(), "lab")
    history = await _history(db_session)

    assert await delete_model_profile(AdminAccess(), "lab") == (
        False,
        "Model profile lab is the default. Pick another default before deleting it.",
    )
    assert await db_session.get(AdminModelProfile, "lab") is not None
    assert await _history(db_session) == history


@pytest.mark.asyncio
async def test_with_the_floor_set_no_stored_profile_can_be_deleted(
    db_session: AsyncSession, admin: User, registry: SimpleNamespace
) -> None:
    await _store_lab(db_session)
    registry.admin_model_profiles = False

    assert await delete_model_profile(AdminAccess(), "lab") == (
        False,
        "Profiles created here are locked by OPENSCIENTIST_ADMIN_MODEL_PROFILES=false.",
    )
    assert await db_session.get(AdminModelProfile, "lab") is not None
