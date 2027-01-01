"""The admin Settings tab, its save path, and the change history."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID

from nicegui import ui
from pydantic_settings import BaseSettings
from sqlalchemy import Select, select
from sqlalchemy.exc import IntegrityError

from openscientist.admin.approvals import parse_email_domains
from openscientist.admin.usage_hints import Hint, load_hints
from openscientist.admin_settings import AdminSettingsValues, current_admin_settings
from openscientist.auth import get_current_user_id, is_current_user_admin
from openscientist.database.models import AdminSettingChange, AdminSettings, User
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.providers.foundry import azure_bill
from openscientist.settings import (
    AirgapSettings,
    AuthSettings,
    BudgetSettings,
    ContainerSettings,
    FileSettings,
    Settings,
    get_settings,
)
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    empty_on_open,
    render_dialog_actions,
    render_search_action,
    render_search_actions,
)
from openscientist.webapp_components.components.dialogs import render_dialog_title
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    TickedAction,
    list_page,
    shown_from,
)
from openscientist.webapp_components.utils.permissions import AdminAccess, admin_access

logger = logging.getLogger(__name__)

# (column, label, unit, allowed range, kind) for every setting of the row.
_FIELDS: tuple[tuple[str, str, str, str, str], ...] = (
    ("max_job_cost_usd", "Job cost limit", "USD", "above 0 or no limit", "budget"),
    (
        "max_project_spend_month_usd",
        "Project spend (month)",
        "USD",
        "above 0 or no limit",
        "budget",
    ),
    ("max_project_spend_24h_usd", "Project spend (24 h)", "USD", "above 0 or no limit", "budget"),
    (
        "warn_project_spend_24h_usd",
        "Project spend warning (24 h)",
        "USD",
        "above 0 or no limit",
        "budget",
    ),
    ("agent_cpu", "Agent CPU", "cores", "above 0", "float"),
    ("executor_cpu", "Executor CPU", "cores", "above 0", "float"),
    ("agent_memory_mib", "Agent memory", "MiB", "whole MiB, above 0", "int"),
    ("executor_memory_mib", "Executor memory", "MiB", "whole MiB, above 0", "int"),
    ("agent_timeout_seconds", "Agent timeout", "seconds", "above 0", "int"),
    ("executor_timeout_seconds", "Executor timeout", "seconds", "above 0", "int"),
    ("max_file_size_mb", "Max file size, per file and per request", "MB", "above 0", "int"),
    ("max_concurrent_jobs", "Max concurrent jobs", "", "0 or more, 0 pauses new starts", "int"),
    ("max_iterations", "Max iterations per job", "", "1 or more", "int"),
    ("scheduler_window_hours", "Scheduler window", "hours", "above 0", "float"),
    ("session_duration_days", "Session length", "days", "1 or more", "int"),
)
_AIRGAP = ("airgapped", "Air-gap")
_COST_VISIBILITY = ("show_job_costs", "Show job costs to users")
_AUTO_APPROVE = ("auto_approve_email_domains", "Auto-approve email domains")
_DATASET_ACCESS = ("dataset_access", "Dataset access rule")
DATASET_ACCESS_LABELS = {
    "all_granted": "Every job gets all the datasets its author has access to. "
    "Sharing a job is up to its author.",
    "picked": "Authors pick the datasets of each job. A job holding datasets can only be shared "
    "with users who have access to all of them, and cannot be made public.",
}

# The Font Awesome Free solid class for each field's icon, shown left of the
# input. Every _FIELDS column and the air-gap switch must have an entry.
_FIELD_ICONS: dict[str, str] = {
    "max_job_cost_usd": "fa-solid fa-sack-dollar",
    "max_project_spend_month_usd": "fa-solid fa-vault",
    "max_project_spend_24h_usd": "fa-solid fa-calendar-day",
    "warn_project_spend_24h_usd": "fa-solid fa-triangle-exclamation",
    "agent_cpu": "fa-solid fa-microchip",
    "executor_cpu": "fa-solid fa-microchip",
    "agent_memory_mib": "fa-solid fa-memory",
    "executor_memory_mib": "fa-solid fa-memory",
    "agent_timeout_seconds": "fa-solid fa-hourglass-half",
    "executor_timeout_seconds": "fa-solid fa-hourglass-half",
    "max_file_size_mb": "fa-solid fa-file-arrow-up",
    "max_concurrent_jobs": "fa-solid fa-layer-group",
    "max_iterations": "fa-solid fa-repeat",
    "scheduler_window_hours": "fa-solid fa-clock",
    "session_duration_days": "fa-solid fa-user-clock",
    "airgapped": "fa-solid fa-plug-circle-xmark",
    "auto_approve_email_domains": "fa-solid fa-user-check",
    "dataset_access": "fa-solid fa-database",
}


def _setting_icon(column: str) -> ui.icon:
    """A field's icon, at the size and in the colour of the input's text."""
    return ui.icon(_FIELD_ICONS[column], size="16px").classes("text-[rgba(0,0,0,0.87)]")


_LABELS = {
    column: label
    for column, label, *_ in (*_FIELDS, _AIRGAP, _COST_VISIBILITY, _AUTO_APPROVE, _DATASET_ACCESS)
}
_INT_COLUMNS = {column for column, *_, kind in _FIELDS if kind == "int"}
_CHECK = re.compile(r"ck_admin_settings_([a-z0-9_]+)")

# (group title, columns) in the order the form shows them.
_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Budgets",
        (
            "max_job_cost_usd",
            "max_project_spend_month_usd",
            "max_project_spend_24h_usd",
            "warn_project_spend_24h_usd",
        ),
    ),
    (
        "Agent and executor",
        (
            "agent_cpu",
            "executor_cpu",
            "agent_memory_mib",
            "executor_memory_mib",
            "agent_timeout_seconds",
            "executor_timeout_seconds",
        ),
    ),
    ("Scheduling", ("max_concurrent_jobs", "max_iterations", "scheduler_window_hours")),
    ("Files and session", ("max_file_size_mb", "session_duration_days")),
)

# The settings.py model and field each admin column maps to, so the panel can
# read the description instead of keeping a second copy of the wording.
_DESCRIPTION_SOURCES: dict[str, tuple[type[BaseSettings], str]] = {
    "max_job_cost_usd": (BudgetSettings, "max_job_cost_usd"),
    "max_project_spend_month_usd": (BudgetSettings, "max_project_spend_month_usd"),
    "max_project_spend_24h_usd": (BudgetSettings, "max_project_spend_24h_usd"),
    "warn_project_spend_24h_usd": (BudgetSettings, "warn_project_spend_24h_usd"),
    "agent_cpu": (ContainerSettings, "agent_cpu"),
    "executor_cpu": (ContainerSettings, "executor_cpu"),
    "agent_memory_mib": (ContainerSettings, "agent_memory"),
    "executor_memory_mib": (ContainerSettings, "executor_memory"),
    "agent_timeout_seconds": (ContainerSettings, "agent_timeout"),
    "executor_timeout_seconds": (ContainerSettings, "executor_timeout"),
    "max_file_size_mb": (FileSettings, "max_file_size_mb"),
    "max_concurrent_jobs": (Settings, "max_concurrent_jobs"),
    "max_iterations": (Settings, "max_iterations"),
    "scheduler_window_hours": (Settings, "scheduler_window_hours"),
    "session_duration_days": (AuthSettings, "session_duration_days"),
    "airgapped": (AirgapSettings, "enabled"),
}


def _description_for(column: str) -> str:
    """The settings.py description of the env field an admin column maps to."""
    model, field_name = _DESCRIPTION_SOURCES[column]
    return str(model.model_fields[field_name].description)


def _value_text(value: object) -> str:
    """The text form of a value, no limit for None, on or off for the switch,
    and a list's entries comma-separated or none."""
    if value is None:
        return "no limit"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, list):
        return ", ".join(value) or "none"
    return str(value)


def _current_user_uuid() -> UUID | None:
    """The current user's id as a UUID, or None outside a request."""
    user_id = get_current_user_id()
    if user_id is None:
        return None
    return UUID(user_id)


_FIELD_BY_COLUMN = {column: (label, unit, rng, kind) for column, label, unit, rng, kind in _FIELDS}


def _render_setting_field(
    column: str,
    current: AdminSettingsValues,
    numbers: dict[str, ui.number],
    no_limit: dict[str, ui.checkbox],
    hints: Sequence[Hint],
) -> None:
    """One form field: value input, and one helper line with the description and the bound."""
    label, unit, rng, kind = _FIELD_BY_COLUMN[column]
    value = getattr(current, column)
    name = f"{label} ({unit})" if unit else label
    with ui.column().classes("min-w-0 gap-0"):
        if kind == "budget":
            field = ui.number(label=name, value=None if value is None else float(value), min=0)
        elif kind == "int":
            field = ui.number(label=name, value=value, min=0, step=1)
        else:
            field = ui.number(label=name, value=value, min=0)
        field.props("outlined dense")
        # The before slot sits outside the outlined border, left of the input.
        with field.add_slot("before"):
            _setting_icon(column)
        numbers[column] = field.classes("w-full")
        if kind == "budget":
            no_limit[column] = (
                ui.checkbox("No limit", value=value is None).props("dense").classes("mt-1")
            )
        ui.label(f"{_description_for(column)} ({rng})").classes("text-xs text-gray-500")
        for hint in hints:
            _render_hint(hint)


def _render_hint(hint: Hint) -> None:
    """A usage hint under its setting, the evidence first and then the advice."""
    with (
        ui.row()
        .classes(
            "w-full no-wrap items-start gap-2 mt-1 p-2 rounded bg-amber-50 border border-[#fcd34d]"
        )
        .props(f'data-usage-hint="{hint.setting}"')
    ):
        ui.icon("fa-solid fa-lightbulb", size="14px").classes("text-amber-700 mt-1")
        with ui.column().classes("gap-1 min-w-0"):
            ui.label(hint.evidence).classes("text-xs text-gray-800")
            ui.label(hint.advice).classes("text-xs font-medium text-amber-900")


async def _usage_hints(access: AdminAccess, current: AdminSettingsValues) -> dict[str, list[Hint]]:
    """The hints keyed by setting, none when the usage cannot be read."""
    try:
        async with access.session() as session:
            hints = await load_hints(session, current, datetime.now(UTC))
    except Exception:
        logger.exception("Failed to read the usage behind the settings hints")
        return {}
    by_setting: dict[str, list[Hint]] = defaultdict(list)
    for hint in hints:
        by_setting[hint.setting].append(hint)
    return by_setting


def _rejected_setting(exc: IntegrityError) -> str:
    """The label of the setting a CHECK violation names, or a fallback name."""
    match = _CHECK.search(str(exc))
    if match is None:
        return "A setting"
    return _LABELS.get(match[1], "A setting")


async def _save_settings(values: dict[str, object]) -> tuple[bool, str]:
    """Save the settings once the caller's admin session survives a re-check."""
    access = await admin_access()
    if access is None:
        return False, "Your admin session is no longer valid. Please refresh the page."
    return await save_admin_settings(access, values)


async def save_admin_settings(access: AdminAccess, values: dict[str, object]) -> tuple[bool, str]:
    """Write the row and one history row per changed value, in one transaction.
    A callable value is applied to the stored value of its column, read under
    the row's lock."""
    if not is_current_user_admin():
        logger.warning("Non-admin attempt to save admin settings blocked")
        return False, "You are not authorized to save settings."

    floor = get_settings().airgap.enabled
    if floor and not values.get("airgapped", True):
        return False, "Air-gap is forced on by the environment and cannot be turned off."

    changed_by = _current_user_uuid()
    async with access.session() as session:
        row = (
            await session.execute(
                select(AdminSettings).where(AdminSettings.id.is_(True)).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            return False, "The admin settings row is missing. The web seeds it at startup."

        # The floor owns the switch, so a locked form never edits the row's value.
        fields = [
            field
            for field in (*_FIELDS, _AIRGAP, _COST_VISIBILITY, _AUTO_APPROVE, _DATASET_ACCESS)
            if not (floor and field[0] == "airgapped")
        ]
        changes: list[AdminSettingChange] = []
        for column, label, *_ in fields:
            old = getattr(row, column)
            new = values.get(column, old)
            if callable(new):
                new = new(old)
            if new == old:
                continue
            setattr(row, column, new)
            changes.append(
                AdminSettingChange(
                    changed_by=changed_by,
                    setting=label,
                    old_value=_value_text(old),
                    new_value=_value_text(new),
                )
            )
        if not changes:
            return True, "No changes to save."

        row.updated_at = datetime.now(UTC)
        row.updated_by = changed_by
        session.add_all(changes)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            logger.error("Admin settings save rejected by the database: %s", exc, exc_info=True)
            return False, f"{_rejected_setting(exc)} is outside its allowed range."

    # A changed limit may release a held queue, so a save picks once at once,
    # off this request's loop.
    from openscientist.web_app import get_job_manager

    try:
        await asyncio.to_thread(get_job_manager()._start_next_queued_job)
    except Exception as e:
        logger.warning("Could not re-pick the queue after saving settings: %s", e)

    return True, "Settings saved."


def _collect(
    numbers: dict[str, ui.number],
    no_limit: dict[str, ui.checkbox],
    switch: ui.switch,
) -> dict[str, object]:
    """The form's values keyed by column, raising ValueError naming a missing one."""
    values: dict[str, object] = {}
    for column, label, *_ in _FIELDS:
        raw = numbers[column].value
        if column in no_limit:
            if no_limit[column].value:
                values[column] = None
            elif raw is None:
                raise ValueError(f"Enter a value for {label} or tick No limit.")
            else:
                values[column] = float(raw)
        elif raw is None:
            raise ValueError(f"Enter a value for {label}.")
        else:
            values[column] = int(raw) if column in _INT_COLUMNS else float(raw)
    values["airgapped"] = bool(switch.value)
    return values


async def render_settings_panel() -> None:
    """Render the Settings tab with the form and the change history."""
    container = ui.column().classes("w-full gap-6")
    await _render_settings(container)


async def _render_settings(container: ui.column) -> None:
    # Inside the container, because after a save the event's own slot, the Save
    # button, is already cleared and the session check reads the client from it.
    with container:
        access = await admin_access()
        if access is None:
            return
        try:
            current = await current_admin_settings()
        except Exception as exc:
            logger.error("Failed to load admin settings: %s", exc, exc_info=True)
            render_alert_banner(
                title="Error",
                message="Failed to load settings. Check server logs.",
                severity="error",
            )
            return

        hints = await _usage_hints(access, current)

        async def reload_history() -> None:
            await history.reload()

        with ui.card().classes("w-full p-4"):
            numbers: dict[str, ui.number] = {}
            no_limit: dict[str, ui.checkbox] = {}
            provider = get_settings().provider
            if provider.provider_id == "foundry":
                bill = azure_bill(provider.model_dump(by_alias=True))
                render_alert_banner(
                    title="Project spend limits and the Azure bill",
                    message=bill.message,
                    severity="info" if bill.counted else "warning",
                )
            for group_title, columns in _GROUPS:
                ui.label(group_title).classes(
                    "text-subtitle2 font-bold text-gray-700 mt-4 first:mt-0"
                )
                # As many columns as fit, each at least 15rem wide.
                with ui.element("div").classes(
                    "w-full grid gap-x-6 gap-y-3 grid-cols-[repeat(auto-fill,minmax(15rem,1fr))]"
                ):
                    for column in columns:
                        _render_setting_field(
                            column, current, numbers, no_limit, hints.get(column, ())
                        )

            ui.label("Datasets").classes("text-subtitle2 font-bold text-gray-700 mt-4")
            with ui.row().classes("w-full items-start no-wrap gap-2"):
                _setting_icon("dataset_access").classes("mt-3")
                with ui.column().classes("gap-0"):
                    dataset_access = ui.radio(DATASET_ACCESS_LABELS, value=current.dataset_access)
                    ui.label(
                        "Who may see a job that uses datasets. Each job keeps the rule it was "
                        "created under."
                    ).classes("text-xs text-gray-500 ml-2")

            ui.label("Connection").classes("text-subtitle2 font-bold text-gray-700 mt-4")
            with ui.row().classes("w-full items-start gap-4"):
                with ui.row().classes("items-center gap-1"):
                    _setting_icon(_AIRGAP[0])
                    switch = ui.switch("Air-gap", value=current.airgapped)
                with ui.column().classes("gap-0"):
                    ui.label(_description_for("airgapped")).classes("text-xs text-gray-500")
                    if current.airgap_locked:
                        switch.props("disable")
                        ui.label(
                            "Locked on because OPENSCIENTIST_AIRGAPPED is set in the environment."
                        ).classes("text-xs text-gray-500")

            cost_visibility = ui.switch(_COST_VISIBILITY[1], value=current.show_job_costs)

            ui.label("Sign-up").classes("text-subtitle2 font-bold text-gray-700 mt-4")
            await _render_approved_domains(current.auto_approve_email_domains, reload_history)

            async def save() -> None:
                try:
                    values = _collect(numbers, no_limit, switch)
                    values["show_job_costs"] = bool(cost_visibility.value)
                    values["dataset_access"] = dataset_access.value
                except ValueError as exc:
                    ui.notify(str(exc), type="negative")
                    return
                success, message = await _save_settings(values)
                ui.notify(message, type="positive" if success else "negative")
                if success:
                    container.clear()
                    await _render_settings(container)

            with ui.row().classes("w-full justify-end mt-4"):
                ui.button("Save", icon="save", on_click=save).props("color=primary")

        history = _history_table()
        await history.reload()


def _history_query(search: str) -> Select[tuple[AdminSettingChange, User]]:
    """The setting changes whose setting, values or author holds ``search``."""
    listed = select(AdminSettingChange, User).outerjoin(
        User, User.id == AdminSettingChange.changed_by
    )
    if search:
        listed = listed.where(
            contains(AdminSettingChange.setting, search)
            | contains(AdminSettingChange.old_value, search)
            | contains(AdminSettingChange.new_value, search)
            | contains(User.name, search)
            | contains(User.email, search)
        )
    return listed


async def _history_page(search: str, offset: int, limit: int) -> TablePage | None:
    access = await admin_access()
    if access is None:
        return None
    listed = _history_query(search)
    async with access.session() as session:
        total = await count_rows(session, listed)
        changes = await session.execute(
            listed.order_by(AdminSettingChange.changed_at.desc(), AdminSettingChange.id.desc())
            .offset(offset)
            .limit(limit)
        )
        rows = [
            {
                "id": str(change.id),
                "when": change.changed_at.strftime("%Y-%m-%d %H:%M"),
                "who": _who(user),
                "setting": change.setting,
                "old": change.old_value or "",
                "new": change.new_value or "",
            }
            for change, user in changes.tuples()
        ]
    return TablePage(rows, total)


_DOMAIN_COLUMNS: list[dict[str, str]] = [
    {
        "name": "domain",
        "label": "Domain",
        "field": "domain",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
]


async def _render_approved_domains(
    stored: Sequence[str], on_change: Callable[[], Awaitable[None]]
) -> None:
    """The auto-approve domains in a paged table, with a button removing the
    ticked ones and a dialog that adds one, each change saved at once, then
    ``on_change`` awaited."""
    domains = list(stored)

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        render_dialog_title(dialog, "Approve Email Domain").classes("text-h6")
        entry = (
            ui.input(label="Email domain to approve", placeholder="example.edu")
            .props("outlined dense autofocus")
            .classes("w-full")
            .mark("domain-input")
        )
        render_dialog_actions(
            on_confirm=lambda: add(), on_cancel=dialog.close, confirm_label="Add"
        ).mark("add-domain")
    empty_on_open(dialog, entry)

    with ui.column().classes("w-full gap-1"):
        with ui.row().classes("w-full items-start no-wrap gap-2"):
            _setting_icon(_AUTO_APPROVE[0])
            ui.label(
                "Accounts signing in with a provider-verified email at one of these domains are "
                "approved without waiting for an admin, and pending ones at their next sign-in "
                "unless an admin rejected them or removed their approval. A domain matches "
                "exactly, so lab.example.edu needs its own entry. Adding or removing one saves "
                "it at once."
            ).classes("text-xs text-gray-500")
        with render_search_actions() as actions:
            remove_button = TickedAction(
                "remove-domains",
                "delete",
                "negative",
                "Remove the ticked domains",
                lambda ticked: remove(ticked),
            )
            render_search_action(
                "open-add-domain", "add", "primary", "Approve an email domain", dialog.open
            )

        async def load(search: str, offset: int, limit: int) -> TablePage:
            wanted = search.casefold()
            listed = [{"domain": domain} for domain in domains if wanted in domain]
            return list_page(listed, offset, limit)

        listing = PagedTable(
            load,
            columns=_DOMAIN_COLUMNS,
            row_key="domain",
            search_placeholder="Search domains",
            empty="No domain is approved, so every new account waits for an admin.",
            error_message="Failed to load the approved domains",
            marker="approved-domains",
            dense=True,
            selection="multiple",
            ticked_actions=[remove_button],
            beside_search=actions,
        )

    async def store(edit: Callable[[list[str]], list[str]]) -> bool:
        success, message = await _save_settings({_AUTO_APPROVE[0]: edit})
        if not success:
            ui.notify(message, type="negative")
            return False
        domains[:] = (await current_admin_settings()).auto_approve_email_domains
        await listing.reload()
        await on_change()
        return True

    async def add() -> None:
        try:
            typed = parse_email_domains(entry.value or "")
        except ValueError as exc:
            ui.notify(str(exc), type="negative")
            return
        if not typed:
            ui.notify("Type a domain such as example.edu first.", type="negative")
            return
        new = [domain for domain in typed if domain not in domains]
        if not new:
            ui.notify(f"{', '.join(typed)} is already approved.", type="negative")
            return
        if await store(lambda current: sorted({*current, *new})):
            dialog.close()
            ui.notify(f"Approved {', '.join(new)}", type="positive")

    async def remove(ticked: list[str]) -> None:
        removed: list[str] = []

        def without_ticked(current: list[str]) -> list[str]:
            removed[:] = [domain for domain in current if domain in ticked]
            return [domain for domain in current if domain not in ticked]

        if not await store(without_ticked):
            return
        listing.clear_selection()
        if removed:
            ui.notify(f"Removed {', '.join(removed)}", type="positive")
        else:
            ui.notify("No ticked domain is approved any more", type="info")

    entry.on("keydown.enter", add)
    await listing.reload()


def _history_table() -> PagedTable:
    """The change history table, empty until its first reload."""
    with ui.column().classes("w-full"):
        ui.label("Change history").classes("text-lg font-bold")
        return PagedTable(
            _history_page,
            columns=[
                {
                    "name": "when",
                    "label": "When",
                    "field": "when",
                    "align": "left",
                    **shown_from("tablet"),
                },
                {
                    "name": "who",
                    "label": "Who",
                    "field": "who",
                    "align": "left",
                    **shown_from("tablet", wraps=True),
                },
                {
                    "name": "setting",
                    "label": "Setting",
                    "field": "setting",
                    "align": "left",
                    **shown_from("phone", wraps=True),
                },
                {
                    "name": "old",
                    "label": "Old",
                    "field": "old",
                    "align": "left",
                    **shown_from("phone", wraps=True),
                },
                {
                    "name": "new",
                    "label": "New",
                    "field": "new",
                    "align": "left",
                    **shown_from("phone", wraps=True),
                },
            ],
            row_key="id",
            search_placeholder="Search changes by setting, value or admin",
            empty="No settings have been changed yet.",
            error_message="Failed to load the change history. Check server logs.",
        )


def _who(user: User | None) -> str:
    """The email or name a history row shows, Unknown if the user is gone."""
    if user is None:
        return "Unknown"
    if user.email:
        return user.email
    return user.name or "Unknown"
