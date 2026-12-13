"""Profiles an admin stored in Postgres, joined to the registry after the operator's."""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist import stored_model_profiles
from openscientist.database.crypto import encrypt
from openscientist.database.models import AdminModelProfile
from openscientist.settings import ModelProfile, ProviderSettings, model_profile, model_profiles
from openscientist.stored_model_profiles import (
    ModelProfileIdConflictError,
    load_stored_model_profiles,
    unavailable_stored_profiles,
)
from tests.helpers import fake_admin_session

_OPERATOR = ModelProfile(
    id="operator",
    label="operator",
    models=("claude-sonnet-4-5",),
    settings=ProviderSettings.model_validate(
        {"OPENSCIENTIST_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-operator"}
    ),
)

_GATEWAY = {
    "OPENSCIENTIST_PROVIDER": "cborg",
    "ANTHROPIC_AUTH_TOKEN": "cborg-stored",
    "ANTHROPIC_BASE_URL": "https://api.cborg.lbl.gov",
}


def _row(profile_id: str, values: dict[str, str], *, label: str | None = None) -> AdminModelProfile:
    return AdminModelProfile(
        id=profile_id,
        label=label or profile_id,
        models=["claude-sonnet-4-6", "claude-haiku-4-5"],
        values_ciphertext=encrypt(json.dumps(values)),
    )


@pytest.fixture
def operator_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The operator declares one profile, and profiles created in the UI are allowed."""
    settings = SimpleNamespace(model_profiles=(_OPERATOR,), admin_model_profiles=True)
    with patch("openscientist.settings.get_settings", return_value=settings):
        monkeypatch.setattr(stored_model_profiles, "get_settings", lambda: settings)
        yield settings


@pytest.fixture
def admin_db(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
    monkeypatch.setattr(stored_model_profiles, "get_admin_session", fake_admin_session(db_session))
    return db_session


@pytest.mark.asyncio
async def test_a_stored_profile_joins_the_registry_after_the_operators(
    admin_db: AsyncSession, operator_registry: SimpleNamespace
) -> None:
    admin_db.add(_row("gateway", _GATEWAY, label="Lab gateway"))
    await admin_db.commit()

    await load_stored_model_profiles()

    assert [profile.id for profile in model_profiles()] == ["operator", "gateway"]
    stored = model_profile("gateway")
    assert stored is not None
    assert stored.source == "admin"
    assert stored.label == "Lab gateway"
    assert stored.models == ("claude-sonnet-4-6", "claude-haiku-4-5")
    assert stored.settings.provider_id == "cborg"
    assert stored.settings.anthropic_auth_token == "cborg-stored"
    # An unset main model starts as the first declared one, as in a file table.
    assert stored.settings.model == "claude-sonnet-4-6"
    assert unavailable_stored_profiles() == {}


@pytest.mark.asyncio
async def test_the_stored_values_never_come_from_the_env(
    admin_db: AsyncSession, operator_registry: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://env.example")
    admin_db.add(_row("gateway", {"OPENSCIENTIST_PROVIDER": "cborg", "ANTHROPIC_AUTH_TOKEN": "t"}))
    await admin_db.commit()

    await load_stored_model_profiles()

    stored = model_profile("gateway")
    assert stored is not None
    assert stored.settings.anthropic_base_url != "https://env.example"


@pytest.mark.asyncio
async def test_with_the_floor_set_no_stored_profile_is_loaded(
    admin_db: AsyncSession, operator_registry: SimpleNamespace
) -> None:
    operator_registry.admin_model_profiles = False
    admin_db.add(_row("gateway", _GATEWAY))
    await admin_db.commit()

    await load_stored_model_profiles()

    assert model_profile("gateway") is None
    assert "OPENSCIENTIST_ADMIN_MODEL_PROFILES=false" in unavailable_stored_profiles()["gateway"]


@pytest.mark.asyncio
async def test_a_profile_that_cannot_be_decrypted_is_unavailable_and_the_rest_load(
    admin_db: AsyncSession, operator_registry: SimpleNamespace
) -> None:
    foreign = Fernet(Fernet.generate_key()).encrypt(json.dumps(_GATEWAY).encode()).decode()
    admin_db.add(
        AdminModelProfile(
            id="rotated", label="rotated", models=["claude-sonnet-4-6"], values_ciphertext=foreign
        )
    )
    admin_db.add(_row("gateway", _GATEWAY))
    await admin_db.commit()

    await load_stored_model_profiles()

    assert model_profile("rotated") is None
    assert "cannot be decrypted" in unavailable_stored_profiles()["rotated"]
    assert model_profile("gateway") is not None


@pytest.mark.asyncio
async def test_a_profile_its_validation_refuses_is_unavailable_with_the_reason(
    admin_db: AsyncSession, operator_registry: SimpleNamespace
) -> None:
    admin_db.add(_row("broken", {"OPENSCIENTIST_PROVIDER": "no-such-provider"}))
    await admin_db.commit()

    await load_stored_model_profiles()

    assert model_profile("broken") is None
    assert "no-such-provider" in unavailable_stored_profiles()["broken"]


@pytest.mark.asyncio
async def test_a_stored_id_the_operator_also_declares_refuses_the_load(
    admin_db: AsyncSession, operator_registry: SimpleNamespace
) -> None:
    admin_db.add(_row("operator", _GATEWAY))
    await admin_db.commit()

    with pytest.raises(ModelProfileIdConflictError, match="operator"):
        await load_stored_model_profiles()
