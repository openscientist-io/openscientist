"""The Models section of the admin Settings tab: each profile's models, harness
and state, and the default profile new jobs run on."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from nicegui import background_tasks, ui
from sqlalchemy import select

from openscientist.admin_settings import AdminSettingsValues
from openscientist.auth import get_current_user_id, is_current_user_admin
from openscientist.database.models import (
    AdminModelProfile,
    AdminSettingChange,
    AdminSettings,
    ModelProfileChoice,
)
from openscientist.database.models.admin_settings import PROFILE_LIMIT_FIELDS
from openscientist.model_profile_choices import (
    accepted_harnesses,
    cannot_be_airgapped,
    choice_refusal,
    choice_values,
    chosen_settings,
    invalid_choice,
)
from openscientist.providers import provider_class
from openscientist.providers.base import ServedModelsError
from openscientist.settings import (
    MODEL_ROLE_FIELDS,
    ModelProfile,
    get_settings,
    model_profile,
    model_profiles,
)
from openscientist.stored_model_profiles import (
    FLOOR_REASON,
    load_stored_model_profiles,
    unavailable_stored_profiles,
)
from openscientist.webapp_components.components.common import (
    limit_input_value,
    render_limit_input,
)
from openscientist.webapp_components.utils.permissions import AdminAccess, admin_access

logger = logging.getLogger(__name__)

_ROLE_LABELS = {
    "model": "Main model",
    "anthropic_chat_model": "Chat model",
    "anthropic_small_fast_model": "Small fast model",
    "anthropic_default_sonnet_model": "Sonnet model",
    "anthropic_default_haiku_model": "Haiku model",
    "anthropic_default_opus_model": "Opus model",
}
_LIMIT_LABELS = {
    "max_job_cost_usd": "Job cost limit",
    "max_spend_month_usd": "Profile spend (month)",
    "max_spend_24h_usd": "Profile spend (24 h)",
    "warn_spend_24h_usd": "Profile spend warning (24 h)",
}
_CHOICE_FIELDS = (*MODEL_ROLE_FIELDS, "harness")
#: The select key standing for an unset role, which leaves it to the provider.
_PROVIDER_DEFAULT = ""
DEFAULT_PROFILE_SETTING = "default_model_profile"
#: How long a profile's served-models listing stays fresh.
_SERVED_MODELS_TTL_SECONDS = 600.0
_SERVED_MODELS_TIMEOUT_SECONDS = 5.0
#: Each profile's listing with the monotonic time it started, shared by every render.
_served_models: dict[str, tuple[float, asyncio.Task[frozenset[str] | None]]] = {}


def forget_served_models() -> None:
    """Drop every cached listing, so the next render lists each provider again."""
    _served_models.clear()


def _list_served_models(profile: ModelProfile) -> frozenset[str] | None:
    return provider_class(profile.settings.provider_id).served_models(
        profile.settings, _SERVED_MODELS_TIMEOUT_SECONDS
    )


def _served_models_of(profile: ModelProfile) -> asyncio.Task[frozenset[str] | None]:
    """The profile's listing, started off the event loop unless a fresh one exists."""
    now = time.monotonic()
    cached = _served_models.get(profile.id)
    if cached is not None and now - cached[0] < _SERVED_MODELS_TTL_SECONDS:
        return cached[1]
    listing = asyncio.create_task(asyncio.to_thread(_list_served_models, profile))
    _served_models[profile.id] = (now, listing)
    return listing


async def _mark_unserved(
    profile: ModelProfile,
    model_selects: list[tuple[ui.select, dict[str, str]]],
    notes: ui.column,
) -> None:
    """Mark the declared models the provider does not serve, once its listing answers."""
    try:
        served = await asyncio.shield(_served_models_of(profile))
    except ServedModelsError as error:
        if not notes.is_deleted:
            with notes:
                ui.label(f"Could not list served models, {error}.").classes("text-xs text-gray-500")
        return
    if served is None or notes.is_deleted:
        return
    unserved = [model for model in profile.models if model not in served]
    if not unserved:
        return
    with notes:
        ui.label(f"The provider does not serve {', '.join(unserved)}.").classes(
            "text-xs text-red-700"
        )
    for select_field, options in model_selects:
        select_field.set_options(
            {
                key: f"{label} (not served by the provider)" if key in unserved else label
                for key, label in options.items()
            }
        )


def _choice_text(field: str, value: object) -> str:
    """A choice as the history shows it."""
    if value is None:
        return "no limit" if field in PROFILE_LIMIT_FIELDS else "provider default"
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


def current_user_uuid() -> UUID | None:
    """The current user's id as a UUID, or None outside a request."""
    user_id = get_current_user_id()
    return None if user_id is None else UUID(user_id)


def _airgapped(row: AdminSettings) -> bool:
    return row.airgapped or get_settings().airgap.enabled


async def save_model_profile_choice(
    access: AdminAccess, profile_id: str, values: Mapping[str, object]
) -> tuple[bool, str]:
    """Store a profile's enabled state, models, harness and limits, one history
    row per changed field, once the changed choice passes the profile's checks."""
    if not is_current_user_admin():
        logger.warning("Non-admin attempt to save model profile choices blocked")
        return False, "You are not authorized to save settings."
    profile = model_profile(profile_id)
    if profile is None:
        return False, f"Model profile {profile_id} is not in the registry, so it cannot change."

    changed_by = current_user_uuid()
    async with access.session() as session:
        # The air-gap switch and the default lock the same row, so neither can
        # slip a profile past the other's check.
        admin_row = (
            await session.execute(select(AdminSettings).with_for_update())
        ).scalar_one_or_none()
        if admin_row is None:
            return False, "The admin settings row is missing. The web seeds it at startup."
        choice = (
            await session.execute(
                select(ModelProfileChoice)
                .where(ModelProfileChoice.profile_id == profile_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if choice is None:
            return (
                False,
                f"Model profile {profile_id} has no choices. The web seeds them at startup.",
            )

        old: dict[str, object] = {
            **choice_values(choice),
            "enabled": choice.enabled,
            **{field: getattr(choice, field) for field in PROFILE_LIMIT_FIELDS},
        }
        new = {field: values.get(field, previous) for field, previous in old.items()}
        changed = [field for field in old if new[field] != old[field]]
        if not changed:
            return True, "No changes to save."
        enabled = bool(new["enabled"])
        if not enabled and admin_row.default_model_profile_id == profile_id:
            return False, (
                f"Model profile {profile_id} is the default. Pick another default before "
                "disabling it."
            )
        enabling = enabled and not choice.enabled
        if enabling or any(field in _CHOICE_FIELDS for field in changed):
            chosen = {field: _model_or_none(new[field]) for field in _CHOICE_FIELDS}
            if refusal := choice_refusal(
                profile, chosen, enabled=enabled, airgapped=_airgapped(admin_row)
            ):
                return False, refusal
        limits = {field: _limit_or_none(new[field]) for field in PROFILE_LIMIT_FIELDS}
        limits_changed = any(field in PROFILE_LIMIT_FIELDS for field in changed)
        if limits_changed and (refusal := _limit_refusal(profile_id, limits)):
            return False, refusal

        for field in changed:
            setattr(choice, field, new[field])
            session.add(
                AdminSettingChange(
                    changed_by=changed_by,
                    setting=f"model_profile.{profile_id}.{field}",
                    old_value=_choice_text(field, old[field]),
                    new_value=_choice_text(field, new[field]),
                )
            )
        choice.updated_at = datetime.now(UTC)
        choice.updated_by = changed_by
        await session.commit()

    if enabling or limits_changed:
        # Jobs held on this profile may start now.
        from openscientist.web_app import get_job_manager

        try:
            await asyncio.to_thread(get_job_manager()._start_next_queued_job)
        except Exception as e:
            logger.warning("Could not re-pick the queue after saving a profile: %s", e)
    return True, f"Model profile {profile_id} saved."


def _model_or_none(value: object) -> str | None:
    return None if value is None else str(value)


def _limit_or_none(value: object) -> float | None:
    return None if value is None else float(cast("float", value))


def _limit_refusal(profile_id: str, limits: Mapping[str, float | None]) -> str | None:
    """Why the admin may not store ``limits``, None when each is above 0 and the
    24-hour warning sits below the 24-hour limit."""
    for field in PROFILE_LIMIT_FIELDS:
        limit = limits[field]
        if limit is not None and limit <= 0:
            return f"{_LIMIT_LABELS[field]} must be above 0."
    warn, hard = limits["warn_spend_24h_usd"], limits["max_spend_24h_usd"]
    if warn is not None and hard is not None and warn >= hard:
        return (
            f"The 24-hour warning of model profile {profile_id} must sit below its 24-hour limit."
        )
    return None


async def save_default_model_profile(access: AdminAccess, profile_id: str) -> tuple[bool, str]:
    """Make ``profile_id`` the profile new jobs run on, once it is enabled and
    its choices pass the profile's checks."""
    if not is_current_user_admin():
        logger.warning("Non-admin attempt to change the default model profile blocked")
        return False, "You are not authorized to save settings."
    profile = model_profile(profile_id)
    if profile is None:
        return False, f"Model profile {profile_id} is not in the registry."

    changed_by = current_user_uuid()
    async with access.session() as session:
        row = (await session.execute(select(AdminSettings).with_for_update())).scalar_one_or_none()
        if row is None:
            return False, "The admin settings row is missing. The web seeds it at startup."
        if row.default_model_profile_id == profile_id:
            return True, "No changes to save."
        choice = (
            await session.execute(
                select(ModelProfileChoice)
                .where(ModelProfileChoice.profile_id == profile_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if choice is None or not choice.enabled:
            return False, f"Enable model profile {profile_id} before making it the default."
        if refusal := choice_refusal(
            profile, choice_values(choice), enabled=True, airgapped=_airgapped(row)
        ):
            return False, refusal

        session.add(
            AdminSettingChange(
                changed_by=changed_by,
                setting=DEFAULT_PROFILE_SETTING,
                old_value=row.default_model_profile_id,
                new_value=profile_id,
            )
        )
        row.default_model_profile_id = profile_id
        row.updated_at = datetime.now(UTC)
        row.updated_by = changed_by
        await session.commit()
    return True, f"New jobs now run on model profile {profile_id}."


async def delete_model_profile(access: AdminAccess, profile_id: str) -> tuple[bool, str]:
    """Delete a profile created in the admin page with its choices, one history row.

    Its jobs are held and its spend stays in the ledger."""
    if not is_current_user_admin():
        logger.warning("Non-admin attempt to delete a model profile blocked")
        return False, "You are not authorized to save settings."
    if not get_settings().admin_model_profiles:
        return False, FLOOR_REASON

    changed_by = current_user_uuid()
    async with access.session() as session:
        # The default picker locks the same row, so the default cannot move onto it meanwhile.
        admin_row = (
            await session.execute(select(AdminSettings).with_for_update())
        ).scalar_one_or_none()
        if admin_row is None:
            return False, "The admin settings row is missing. The web seeds it at startup."
        row = await session.get(AdminModelProfile, profile_id, with_for_update=True)
        if row is None:
            if model_profile(profile_id) is not None:
                return (
                    False,
                    f"{profile_id} is declared by the operator and cannot be deleted here.",
                )
            return False, f"Unknown model profile: {profile_id}"
        if admin_row.default_model_profile_id == profile_id:
            return False, (
                f"Model profile {profile_id} is the default. Pick another default before "
                "deleting it."
            )
        await session.delete(row)
        if (choice := await session.get(ModelProfileChoice, profile_id)) is not None:
            await session.delete(choice)
        session.add(
            AdminSettingChange(
                changed_by=changed_by,
                setting=f"model_profile.{profile_id}",
                old_value=row.label,
                new_value="deleted",
            )
        )
        await session.commit()
    await load_stored_model_profiles()
    return True, f"Model profile {profile_id} deleted."


def _model_options(profile: ModelProfile, stored: str | None) -> dict[str, str]:
    """The provider default and the profile's models, plus a stored model it no
    longer allows, marked, so the form shows what is stored."""
    options = {_PROVIDER_DEFAULT: "Provider default", **{model: model for model in profile.models}}
    if stored is not None and stored not in options:
        options[stored] = f"{stored} (not one of its models)"
    return options


def _harness_options(profile: ModelProfile, stored: str) -> dict[str, str]:
    options = {harness: harness for harness in accepted_harnesses(profile.settings.provider_id)}
    if stored not in options:
        options[stored] = f"{stored} (refused by its provider)"
    return options


def _problems(profile: ModelProfile, choice: ModelProfileChoice, airgapped: bool) -> list[str]:
    """Why jobs cannot run on the profile as stored, worded for the admin."""
    problems: list[str] = []
    if not choice.enabled:
        problems.append("Disabled, so its queued jobs are held and its chats refused.")
    if reason := invalid_choice(profile, choice_values(choice)):
        problems.append(f"Invalid choice: it {reason}. Pick again before new jobs can use it.")
        return problems
    settings = chosen_settings(profile, choice)
    if config_errors := provider_class(settings.provider_id).config_errors(settings):
        problems.append(f"Configuration incomplete: {' '.join(config_errors)}")
    if airgapped and cannot_be_airgapped(settings):
        problems.append("Unavailable while air-gap is on, since it cannot be air-gapped.")
    return problems


async def render_models_section(
    access: AdminAccess, current: AdminSettingsValues, refresh: Callable[[], Awaitable[None]]
) -> None:
    """The Models card, every registry profile with its form, then the stored
    profiles the registry no longer holds."""
    async with access.session() as session:
        stored = {
            choice.profile_id: choice
            for choice in (await session.execute(select(ModelProfileChoice))).scalars()
        }
    profiles = model_profiles()
    registry_ids = {profile.id for profile in profiles}

    with ui.card().classes("w-full p-4"):
        with ui.row().classes("w-full items-center justify-between mb-2"):
            ui.label("Models").classes("text-lg font-bold")

            async def list_again() -> None:
                forget_served_models()
                await refresh()

            ui.button("Refresh served models", icon="refresh", on_click=list_again).props(
                "flat dense"
            )
        _render_default_picker(profiles, stored, current, refresh)
        for profile in profiles:
            choice = stored.get(profile.id)
            if choice is not None:
                _render_profile(profile, choice, current, refresh)
        unavailable = unavailable_stored_profiles()
        for profile_id in sorted((stored.keys() | unavailable.keys()) - registry_ids):
            reason = unavailable.get(profile_id, "The model profiles file no longer declares it.")
            with (
                ui.row()
                .classes("items-center gap-2 mt-4")
                .props(f'data-model-profile="{profile_id}"')
            ):
                ui.icon("fa-solid fa-circle-xmark", size="14px").classes("text-red-700")
                ui.label(
                    f"{profile_id}: unavailable. {reason} "
                    "Its queued jobs are held and its chats refused."
                ).classes("text-sm text-gray-700")
                if profile_id in unavailable and reason != FLOOR_REASON:
                    _render_delete_button(profile_id, refresh)


def _render_delete_button(profile_id: str, refresh: Callable[[], Awaitable[None]]) -> None:
    async def delete() -> None:
        access = await admin_access()
        if access is None:
            return
        success, message = await delete_model_profile(access, profile_id)
        ui.notify(message, type="positive" if success else "negative")
        if success:
            await refresh()

    ui.button(f"Delete {profile_id}", icon="delete", on_click=delete).props(
        "flat dense color=negative"
    )


def _render_default_picker(
    profiles: tuple[ModelProfile, ...],
    stored: Mapping[str, ModelProfileChoice],
    current: AdminSettingsValues,
    refresh: Callable[[], Awaitable[None]],
) -> None:
    options = {
        profile.id: profile.label
        for profile in profiles
        if (choice := stored.get(profile.id)) is not None and choice.enabled
    }
    default = current.default_model_profile_id
    if default is not None and default not in options:
        options[default] = f"{default} (unavailable)"
    with ui.row().classes("w-full items-center gap-4"):
        picker = ui.select(options, value=default, label="Default profile for new jobs").props(
            "outlined dense"
        )
        picker.classes("min-w-[16rem]")

        async def make_default() -> None:
            access = await admin_access()
            if access is None or picker.value is None:
                return
            success, message = await save_default_model_profile(access, str(picker.value))
            ui.notify(message, type="positive" if success else "negative")
            if success:
                await refresh()

        ui.button("Make default", on_click=make_default).props("outline")


def _render_profile(
    profile: ModelProfile,
    choice: ModelProfileChoice,
    current: AdminSettingsValues,
    refresh: Callable[[], Awaitable[None]],
) -> None:
    is_default = current.default_model_profile_id == profile.id
    provider_name = provider_class(profile.settings.provider_id).display_name
    with (
        ui.column()
        .classes("w-full gap-2 mt-4 p-3 rounded border border-gray-300")
        .props(f'data-model-profile="{profile.id}"')
    ):
        with ui.row().classes("items-center gap-2"):
            ui.label(profile.label).classes("text-subtitle2 font-bold")
            origin = "operator profile" if profile.source == "operator" else "created here"
            ui.label(f"{profile.id}, {origin} on {provider_name}").classes("text-xs text-gray-500")
            if is_default:
                ui.badge("Default", color="primary")
        for problem in _problems(profile, choice, current.airgapped):
            ui.label(problem).classes("text-xs text-red-700")
        served_notes = ui.column().classes("gap-1")

        enabled = ui.switch("Enabled", value=choice.enabled)
        if is_default:
            enabled.props("disable")
            ui.label("The default profile stays enabled. Pick another default first.").classes(
                "text-xs text-gray-500"
            )
        selects: dict[str, ui.select] = {}
        model_selects: list[tuple[ui.select, dict[str, str]]] = []
        with (
            ui.element("div")
            .classes("w-full gap-x-6 gap-y-3")
            .style("display: grid; grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr))")
        ):
            for field in MODEL_ROLE_FIELDS:
                value = getattr(choice, field)
                options = _model_options(profile, value)
                selects[field] = ui.select(
                    options,
                    value=_PROVIDER_DEFAULT if value is None else value,
                    label=_ROLE_LABELS[field],
                ).props("outlined dense")
                model_selects.append((selects[field], options))
            selects["harness"] = ui.select(
                _harness_options(profile, choice.harness), value=choice.harness, label="Harness"
            ).props("outlined dense")
        background_tasks.create(
            _mark_unserved(profile, model_selects, served_notes),
            name=f"served models of {profile.id}",
        )
        ui.label(
            "Limits on this profile's own spend. The deployment limits on this form "
            "still apply to every profile's spend together, and a job stops at the lower "
            "job cost limit."
        ).classes("text-xs text-gray-500")
        limits: dict[str, tuple[ui.number, ui.checkbox]] = {}
        with (
            ui.element("div")
            .classes("w-full gap-x-6 gap-y-3")
            .style("display: grid; grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr))")
        ):
            for field in PROFILE_LIMIT_FIELDS:
                with ui.column().classes("min-w-0 gap-0"):
                    number, no_limit = render_limit_input(
                        f"{_LIMIT_LABELS[field]} (USD)", getattr(choice, field)
                    )
                    limits[field] = (number.classes("w-full"), no_limit)

        async def save() -> None:
            access = await admin_access()
            if access is None:
                return
            values: dict[str, object] = {"enabled": bool(enabled.value)}
            for field, select_field in selects.items():
                values[field] = select_field.value or None
            try:
                for field, (number, no_limit) in limits.items():
                    values[field] = limit_input_value(_LIMIT_LABELS[field], number, no_limit)
            except ValueError as error:
                ui.notify(str(error), type="negative")
                return
            success, message = await save_model_profile_choice(access, profile.id, values)
            ui.notify(message, type="positive" if success else "negative")
            if success:
                await refresh()

        with ui.row().classes("w-full justify-end gap-2"):
            if profile.source == "admin" and not is_default:
                _render_delete_button(profile.id, refresh)
            ui.button(f"Save {profile.label}", icon="save", on_click=save).props("color=primary")
