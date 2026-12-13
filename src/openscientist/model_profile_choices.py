"""The admin's choices per model profile, seeded once and checked before a job runs."""

from collections.abc import Iterable, Mapping

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert

from openscientist.admin_settings import AdminSettingsMissingError, current_admin_settings
from openscientist.database.models.admin_settings import AdminSettings, ModelProfileChoice
from openscientist.database.session import get_admin_session, get_session_ctx
from openscientist.exceptions import ModelProfileUnavailableError
from openscientist.providers import provider_class
from openscientist.providers.base import AirgapEgress
from openscientist.settings import (
    HARNESSES,
    MODEL_ROLE_FIELDS,
    JobProfile,
    ModelProfile,
    ProviderSettings,
    model_profile,
    model_profiles,
)


def cannot_be_airgapped(settings: ProviderSettings) -> bool:
    """Whether a job on ``settings`` has no air-gapped egress posture."""
    posture = provider_class(settings.provider_id).airgap_posture(settings)
    return posture.mode is AirgapEgress.UNSUPPORTED


def chosen_settings(profile: ModelProfile, choice: ModelProfileChoice) -> ProviderSettings:
    """The profile's settings with the admin's models and harness laid over."""
    update_values: dict[str, str | None] = {
        field: getattr(choice, field) for field in MODEL_ROLE_FIELDS
    }
    update_values["harness"] = choice.harness
    return profile.settings.model_copy(update=update_values)


def unairgappable_profiles(choices: Iterable[ModelProfileChoice]) -> list[str]:
    """The ids of the profiles among ``choices`` the registry holds and that
    cannot be air-gapped on their chosen models and harness."""
    return [
        choice.profile_id
        for choice in choices
        if (profile := model_profile(choice.profile_id)) is not None
        and cannot_be_airgapped(chosen_settings(profile, choice))
    ]


async def seed_model_profile_choices() -> None:
    """Insert the choices of every profile the registry holds with no row yet, and
    the first profile as the default while none is stored.

    A row starts from the profile's own models and harness, enabled unless air-gap
    is on and the profile cannot be air-gapped. A stored row is never overwritten.
    """
    profiles = model_profiles()
    airgapped = (await current_admin_settings()).airgapped
    rows = [
        {
            "profile_id": profile.id,
            "enabled": not (airgapped and cannot_be_airgapped(profile.settings)),
            **profile_choice_values(profile),
        }
        for profile in profiles
    ]
    async with get_admin_session() as session:
        await session.execute(insert(ModelProfileChoice).values(rows).on_conflict_do_nothing())
        await session.execute(
            update(AdminSettings)
            .where(AdminSettings.default_model_profile_id.is_(None))
            .values(default_model_profile_id=profiles[0].id)
        )
        await session.commit()


async def _choice(profile_id: str) -> ModelProfileChoice | None:
    async with get_session_ctx() as session:
        return await session.get(ModelProfileChoice, profile_id)


def _require_usable(
    profile_id: str,
    choice: ModelProfileChoice | None,
    settings: ProviderSettings,
    airgapped: bool,
) -> None:
    if choice is None or not choice.enabled:
        raise ModelProfileUnavailableError(profile_id, "is disabled")
    if airgapped and cannot_be_airgapped(settings):
        raise ModelProfileUnavailableError(profile_id, "cannot be air-gapped")


async def job_profile_settings(profile: JobProfile) -> ProviderSettings:
    """The settings a stored job starts, chats or regenerates its report on.

    Raises:
        ModelProfileUnavailableError: the profile is absent from the registry,
            disabled, or cannot be air-gapped while air-gap is on.
    """
    settings = profile.settings()
    airgapped = (await current_admin_settings()).airgapped
    _require_usable(profile.profile_id, await _choice(profile.profile_id), settings, airgapped)
    return settings


async def new_job_profile() -> tuple[str, ProviderSettings]:
    """The admin's default profile id and the settings a new job records from it.

    Raises:
        AdminSettingsMissingError: no default is stored, which the web seeds at startup.
        ModelProfileUnavailableError: the default is absent from the registry,
            disabled, cannot be air-gapped while air-gap is on, or holds a model
            or harness its profile no longer allows.
    """
    admin = await current_admin_settings()
    profile_id = admin.default_model_profile_id
    if profile_id is None:
        raise AdminSettingsMissingError(
            "no default model profile is stored, which the web seeds at startup"
        )
    profile = model_profile(profile_id)
    if profile is None:
        raise ModelProfileUnavailableError(profile_id)
    choice = await _choice(profile_id)
    if choice is None:
        raise ModelProfileUnavailableError(profile_id, "is disabled")
    if reason := invalid_choice(profile, choice_values(choice)):
        raise ModelProfileUnavailableError(profile_id, reason)
    settings = chosen_settings(profile, choice)
    _require_usable(profile_id, choice, settings, admin.airgapped)
    return profile_id, settings


def accepted_harnesses(provider_id: str) -> tuple[str, ...]:
    """The harnesses ``agent/factory.py`` accepts for a provider, ``auto`` first."""
    from openscientist.agent.factory import agent_class_for_provider_id

    accepted: list[str] = []
    for harness in HARNESSES:
        try:
            agent_class_for_provider_id(provider_id, harness)
        except ValueError:
            continue
        accepted.append(harness)
    return tuple(accepted)


def profile_choice_values(profile: ModelProfile) -> dict[str, str | None]:
    """The models and harness a profile declares, which its choices start from."""
    values: dict[str, str | None] = {
        field: getattr(profile.settings, field) for field in MODEL_ROLE_FIELDS
    }
    values["harness"] = profile.settings.harness
    return values


def choice_values(choice: ModelProfileChoice) -> dict[str, str | None]:
    """A stored choice's models and harness keyed by field."""
    values: dict[str, str | None] = {field: getattr(choice, field) for field in MODEL_ROLE_FIELDS}
    values["harness"] = choice.harness
    return values


def invalid_choice(profile: ModelProfile, values: Mapping[str, str | None]) -> str | None:
    """Why ``values`` is a choice ``profile`` no longer allows, None while it allows it."""
    for field in MODEL_ROLE_FIELDS:
        model = values[field]
        if model is not None and model not in profile.models:
            alias = ProviderSettings.model_fields[field].alias
            return f"chooses {model} as {alias}, which is not one of its models"
    harness = values["harness"]
    if harness not in accepted_harnesses(profile.settings.provider_id):
        return f"chooses the {harness} harness, which its provider refuses"
    return None


def choice_refusal(
    profile: ModelProfile, values: Mapping[str, str | None], *, enabled: bool, airgapped: bool
) -> str | None:
    """Why the admin may not store ``values`` for ``profile``, None when every check passes.

    Every model must be one of the profile's and match its provider's naming.
    An enabled profile must also have a complete configuration and, while
    air-gap is on, an air-gapped posture.
    """
    if reason := invalid_choice(profile, values):
        return f"Model profile {profile.id} {reason}"
    provider_cls = provider_class(profile.settings.provider_id)
    for field in MODEL_ROLE_FIELDS:
        if format_error := provider_cls.validate_model_format(values[field]):
            return format_error
    if not enabled:
        return None
    return enable_refusal(
        profile.id, profile.settings.model_copy(update=dict(values)), airgapped=airgapped
    )


def enable_refusal(profile_id: str, settings: ProviderSettings, *, airgapped: bool) -> str | None:
    """Why jobs cannot run on ``settings``, None when its configuration is complete
    and, while air-gap is on, air-gapped."""
    if config_errors := provider_class(settings.provider_id).config_errors(settings):
        return f"Model profile {profile_id} is not fully configured: {' '.join(config_errors)}"
    if airgapped and cannot_be_airgapped(settings):
        return f"Model profile {profile_id} cannot be air-gapped, and air-gap is on"
    return None
