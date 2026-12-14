"""The model profiles an admin creates in the admin page, and their loading into the registry."""

import json
from collections.abc import Mapping, Sequence

from sqlalchemy import select

from openscientist.database.crypto import EncryptionError, decrypt
from openscientist.database.models.admin_settings import AdminModelProfile
from openscientist.database.session import get_admin_session
from openscientist.providers import provider_class
from openscientist.providers.base import SetupQuestion
from openscientist.providers.vertex import retain_key_signings
from openscientist.settings import (
    MODEL_ROLE_FIELDS,
    ModelProfile,
    ProviderSettings,
    declared_model_profile,
    get_settings,
    set_stored_model_profiles,
)

#: Why the deployment refuses every stored profile.
FLOOR_REASON = "Profiles created here are locked by OPENSCIENTIST_ADMIN_MODEL_PROFILES=false."
#: The providers a profile created in the admin page may use, each on keys and endpoints alone.
STORED_PROFILE_PROVIDERS = (
    "anthropic",
    "cborg",
    "vertex",
    "foundry",
    "bedrock",
    "openai",
    "azure-openai",
    "ollama",
    "vllm",
    "llamacpp",
)
#: The kinds of variable whose stored value never returns to the browser.
SECRET_KINDS = frozenset({"secret", "file"})
#: Variables naming a host path or a pasted login, which only the operator sets.
_OPERATOR_ONLY = frozenset({"AWS_PROFILE", "CLAUDE_CODE_OAUTH_TOKEN"})
#: The uploaded GCP service account key of a stored Vertex profile.
SERVICE_ACCOUNT_KEY = "GOOGLE_APPLICATION_CREDENTIALS_JSON"
#: The upload a stored profile takes in place of a host path question.
_UPLOADS = {
    "GCP_CREDENTIALS_FILE": SetupQuestion(
        SERVICE_ACCOUNT_KEY, kind="file", help="the GCP service account key, a JSON file"
    ),
}
_MODEL_ROLE_ALIASES = frozenset(
    ProviderSettings.model_fields[field].alias for field in MODEL_ROLE_FIELDS
)

_unavailable: dict[str, str] = {}


class ModelProfileIdConflictError(RuntimeError):
    """A stored profile holds an id the operator also declares."""


def unavailable_stored_profiles() -> dict[str, str]:
    """Each stored profile the registry does not hold, with the reason."""
    return dict(_unavailable)


def profile_fields(provider_id: str) -> tuple[SetupQuestion, ...]:
    """The variables a stored profile on ``provider_id`` takes, in the wizard's order."""
    return tuple(
        _UPLOADS.get(question.env, question)
        for question in provider_class(provider_id).setup_questions()
        if question.env in _UPLOADS
        or (
            question.kind != "path"
            and question.env not in _OPERATOR_ONLY
            and question.env not in _MODEL_ROLE_ALIASES
        )
    )


def stored_values(row: AdminModelProfile) -> dict[str, str]:
    """The provider variables ``row`` stores, decrypted strictly.

    Raises:
        ValueError: the values cannot be decrypted with this deployment's key.
    """
    try:
        values: dict[str, str] = json.loads(decrypt(row.values_ciphertext))
    except EncryptionError:
        raise ValueError(
            "Its credentials cannot be decrypted with this OPENSCIENTIST_SECRET_KEY."
        ) from None
    return values


def stored_profile(
    profile_id: str, label: str, models: Sequence[str], values: Mapping[str, str]
) -> ModelProfile:
    """The profile these stored fields declare, validated like a profiles file table.

    Raises:
        ValueError: a field the validation refuses, named in the message.
    """
    table = {**values, "label": label, "models": list(models)}
    return declared_model_profile("stored profile", profile_id, table, source="admin")


def _stored_profile(row: AdminModelProfile) -> ModelProfile:
    return stored_profile(row.id, row.label, row.models, stored_values(row))


async def load_stored_model_profiles() -> None:
    """Load every stored profile into the registry after the operator's.

    A profile that cannot be decrypted or validated stays out with its reason,
    and with OPENSCIENTIST_ADMIN_MODEL_PROFILES=false every one does.

    Raises:
        ModelProfileIdConflictError: A stored profile holds an id the operator declares.
    """
    settings = get_settings()
    async with get_admin_session() as session:
        rows = (
            (
                await session.execute(
                    select(AdminModelProfile).order_by(AdminModelProfile.created_at)
                )
            )
            .scalars()
            .all()
        )
    operator_ids = {profile.id for profile in settings.model_profiles}
    if conflicts := sorted(row.id for row in rows if row.id in operator_ids):
        raise ModelProfileIdConflictError(
            f"Model profile {', '.join(conflicts)} is declared by the operator and stored in "
            "the admin page. Rename the operator's profile, or delete the stored one."
        )
    profiles: list[ModelProfile] = []
    unavailable: dict[str, str] = {}
    for row in rows:
        if not settings.admin_model_profiles:
            unavailable[row.id] = FLOOR_REASON
            continue
        try:
            profiles.append(_stored_profile(row))
        except ValueError as error:
            unavailable[row.id] = str(error)
    set_stored_model_profiles(tuple(profiles))
    retain_key_signings(
        key for profile in profiles if (key := profile.settings.google_application_credentials_json)
    )
    global _unavailable  # noqa: PLW0603
    _unavailable = unavailable
