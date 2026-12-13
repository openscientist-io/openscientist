"""The admin Settings tab's save path, its guards, and the form's display."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import AsyncIterator, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.sql.selectable import Select

from openscientist.admin_settings import AdminSettingsValues
from openscientist.database.models import (
    AdminSettingChange,
    AdminSettings,
    ModelProfileChoice,
    User,
)
from openscientist.settings import (
    DEFAULT_MODEL_PROFILE_ID,
    AirgapSettings,
    AuthSettings,
    BudgetSettings,
    ContainerSettings,
    FileSettings,
    Settings,
)
from openscientist.webapp_components.components import common, paged_table
from openscientist.webapp_components.pages import models_section, settings_panel
from openscientist.webapp_components.utils import permissions
from openscientist.webapp_components.utils.permissions import AdminAccess
from tests.admin_row import (
    reset_admin_settings_row,
    set_admin_settings_row,
    set_model_profile_choice,
)
from tests.helpers import fake_admin_session

_BASE = {
    "max_job_cost_usd": 12.5,
    "max_project_spend_month_usd": None,
    "max_project_spend_24h_usd": 500.0,
    "warn_project_spend_24h_usd": 100.0,
    "agent_cpu": 2.0,
    "executor_cpu": 0.5,
    "agent_memory_mib": 8192,
    "executor_memory_mib": 512,
    "agent_timeout_seconds": 14400,
    "executor_timeout_seconds": 120,
    "max_file_size_mb": 1000,
    "max_concurrent_jobs": 0,
    "max_iterations": 20,
    "scheduler_window_hours": 24.0,
    "session_duration_days": 30,
    "airgapped": False,
}

_UPDATED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest_asyncio.fixture(autouse=True)
async def _default_row_after(test_engine: AsyncEngine) -> AsyncIterator[None]:
    """Every test leaves the default row the suite expects."""
    yield
    await reset_admin_settings_row(test_engine)


async def _write_row(db_session: AsyncSession, **overrides: object) -> None:
    await db_session.execute(delete(AdminSettings))
    db_session.add(AdminSettings(id=True, **{**_BASE, **overrides}))
    await db_session.commit()


async def _disable_every_profile(db_session: AsyncSession) -> None:
    """No enabled profile is left to refuse turning air-gap on."""
    await db_session.execute(update(ModelProfileChoice).values(enabled=False))
    await db_session.commit()


async def _commit_row(test_engine: AsyncEngine) -> None:
    await set_admin_settings_row(test_engine, **_BASE)


async def _commit_user(test_engine: AsyncEngine) -> UUID:
    async with test_engine.begin() as conn:
        result = await conn.execute(
            text("INSERT INTO users (email, name) VALUES (:email, 'Admin') RETURNING id"),
            {"email": f"settings-{uuid4().hex}@example.com"},
        )
        user_id: UUID = result.scalar_one()
        return user_id


def _values(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = dict(_BASE)
    values.update(overrides)
    return values


def _floor(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setattr(
        settings_panel,
        "get_settings",
        lambda: SimpleNamespace(
            airgap=SimpleNamespace(enabled=enabled),
            provider=SimpleNamespace(provider_id="anthropic"),
        ),
    )


@pytest.fixture(autouse=True)
def _admin_rights_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller's session and admin role survive every recheck."""
    monkeypatch.setattr(permissions, "revalidate_admin_session", AsyncMock(return_value=True))


def _admin(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession, user: User) -> None:
    monkeypatch.setattr(settings_panel, "is_current_user_admin", lambda: True)
    monkeypatch.setattr(models_section, "get_current_user_id", lambda: str(user.id))
    monkeypatch.setattr(permissions, "get_admin_session", fake_admin_session(db_session))


async def _change_pairs(db_session: AsyncSession) -> list[tuple[str, str | None, str | None]]:
    changes = (
        (
            await db_session.execute(
                select(AdminSettingChange).order_by(
                    AdminSettingChange.changed_at, AdminSettingChange.id
                )
            )
        )
        .scalars()
        .all()
    )
    return [(c.setting, c.old_value, c.new_value) for c in changes]


async def _row(db_session: AsyncSession) -> AdminSettings:
    return (await db_session.execute(select(AdminSettings))).scalar_one()


@pytest.mark.asyncio
async def test_a_save_records_only_the_changed_settings(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(email="admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await _write_row(db_session)
    await _disable_every_profile(db_session)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)

    success, _ = await settings_panel.save_admin_settings(
        AdminAccess(), _values(agent_cpu=4.0, max_project_spend_24h_usd=None, airgapped=True)
    )

    assert success is True
    row = await _row(db_session)
    assert row.agent_cpu == 4.0
    assert row.max_project_spend_24h_usd is None
    assert row.airgapped is True
    assert row.updated_by == user.id
    assert row.updated_at is not None

    assert sorted(await _change_pairs(db_session)) == [
        ("Agent CPU", "2.0", "4.0"),
        ("Air-gap", "off", "on"),
        ("Project spend (24 h)", "500.0", "no limit"),
    ]
    changes = (await db_session.execute(select(AdminSettingChange))).scalars().all()
    assert all(c.changed_by == user.id for c in changes)


@pytest.mark.asyncio
async def test_cost_visibility_persists_with_history(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(email="visibility-admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await _write_row(db_session)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)
    success, _ = await settings_panel.save_admin_settings(
        AdminAccess(), _values(show_job_costs=False)
    )
    assert success
    db_session.expire_all()
    assert (await _row(db_session)).show_job_costs is False
    assert ("Show job costs to users", "on", "off") in await _change_pairs(db_session)


@pytest.mark.asyncio
async def test_an_unchanged_save_writes_no_history(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(email="admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await _write_row(db_session)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)

    success, _ = await settings_panel.save_admin_settings(AdminAccess(), _values())

    assert success is True
    row = await _row(db_session)
    assert row.updated_by is None
    assert await _change_pairs(db_session) == []


@pytest.mark.asyncio
async def test_a_save_that_changes_a_value_picks_the_queue(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed limit may release a held queue, so the save picks once."""
    user = User(email="admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await _write_row(db_session)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)

    manager = SimpleNamespace(_start_next_queued_job=MagicMock(return_value=False))
    with patch("openscientist.web_app.get_job_manager", return_value=manager):
        success, _ = await settings_panel.save_admin_settings(AdminAccess(), _values(agent_cpu=4.0))

    assert success is True
    manager._start_next_queued_job.assert_called_once_with()


@pytest.mark.asyncio
async def test_a_save_with_no_changes_does_not_pick_the_queue(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(email="admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await _write_row(db_session)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)

    manager = SimpleNamespace(_start_next_queued_job=MagicMock(return_value=False))
    with patch("openscientist.web_app.get_job_manager", return_value=manager):
        success, _ = await settings_panel.save_admin_settings(AdminAccess(), _values())

    assert success is True
    manager._start_next_queued_job.assert_not_called()


@pytest.mark.asyncio
async def test_an_out_of_bounds_value_is_refused_and_writes_nothing(
    db_session: AsyncSession,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The row and user are committed on their own, because a CHECK violation
    # aborts the db_session's transaction and rolls its rows back with it.
    user_id = await _commit_user(test_engine)
    await _commit_row(test_engine)
    user = User(email="admin@example.com", name="Admin", id=user_id)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)
    success, message = await settings_panel.save_admin_settings(
        AdminAccess(), _values(agent_cpu=0.0)
    )

    assert success is False
    assert "Agent CPU" in message
    row = await _row(db_session)
    await db_session.refresh(row)
    assert row.agent_cpu == 2.0
    assert row.updated_by is None
    assert await _change_pairs(db_session) == []


@pytest.mark.asyncio
async def test_the_airgap_switch_cannot_be_turned_off_while_the_floor_locks_it(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(email="admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await _write_row(db_session, airgapped=True)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, True)

    success, _ = await settings_panel.save_admin_settings(AdminAccess(), _values(airgapped=False))

    assert success is False
    row = await _row(db_session)
    await db_session.refresh(row)
    assert row.airgapped is True
    assert row.updated_by is None
    assert await _change_pairs(db_session) == []


@pytest.mark.asyncio
async def test_turning_airgap_on_is_refused_while_an_enabled_profile_cannot_be_airgapped(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The env profile is Anthropic without a key, which has no air-gapped posture."""
    user = User(email="admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await _write_row(db_session)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)

    success, message = await settings_panel.save_admin_settings(
        AdminAccess(), _values(airgapped=True)
    )

    assert success is False
    assert f"cannot be air-gapped: {DEFAULT_MODEL_PROFILE_ID}." in message
    row = await _row(db_session)
    await db_session.refresh(row)
    assert row.airgapped is False
    assert await _change_pairs(db_session) == []


@pytest.mark.asyncio
async def test_a_non_admin_cannot_save(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(email="admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await _write_row(db_session)
    monkeypatch.setattr(settings_panel, "is_current_user_admin", lambda: False)
    monkeypatch.setattr(permissions, "get_admin_session", fake_admin_session(db_session))
    _floor(monkeypatch, False)

    success, _ = await settings_panel.save_admin_settings(AdminAccess(), _values(agent_cpu=4.0))

    assert success is False
    row = await _row(db_session)
    await db_session.refresh(row)
    assert row.agent_cpu == 2.0
    assert row.updated_by is None
    assert await _change_pairs(db_session) == []


class _HistoryResult:
    def all(self) -> list[tuple[AdminSettingChange, User | None]]:
        return []

    def tuples(self) -> list[tuple[AdminSettingChange, User | None]]:
        return []


class _HistorySession:
    async def execute(self, stmt: Select) -> _HistoryResult:
        return _HistoryResult()

    async def scalar(self, stmt: Select) -> int:
        return 0


@asynccontextmanager
async def _history_session() -> AsyncIterator[_HistorySession]:
    yield _HistorySession()


def _make_element(*_args: object, **_kwargs: object) -> MagicMock:
    """One NiceGUI stand-in element that also serves as a context manager."""
    element = MagicMock()
    element.__enter__ = MagicMock(return_value=element)
    element.__exit__ = MagicMock(return_value=False)
    element.classes.return_value = element
    element.style.return_value = element
    return element


def _panel_ui_mock() -> MagicMock:
    """A NiceGUI stand-in whose container elements serve as context managers."""
    mock = MagicMock()
    for name in ("card", "column", "row", "element"):
        setattr(mock, name, _make_element)
    return mock


def _panel_values(airgap_locked: bool) -> AdminSettingsValues:
    return AdminSettingsValues(
        max_job_cost_usd=12.5,
        max_project_spend_month_usd=None,
        max_project_spend_24h_usd=500.0,
        warn_project_spend_24h_usd=100.0,
        agent_cpu=2.0,
        executor_cpu=0.5,
        agent_memory_mib=8192,
        executor_memory_mib=512,
        agent_timeout_seconds=14400,
        executor_timeout_seconds=120,
        max_file_size_mb=1000,
        max_concurrent_jobs=0,
        max_iterations=20,
        scheduler_window_hours=24.0,
        airgapped=True,
        airgap_locked=airgap_locked,
        session_duration_days=30,
        updated_at=_UPDATED_AT,
        updated_by=None,
    )


def test_every_setting_column_has_a_form_field() -> None:
    """A column added to the settings row cannot be left out of the form."""
    columns = {column.name for column in AdminSettings.__table__.columns} - {
        "id",
        "updated_at",
        "updated_by",
        "default_model_profile_id",
    }
    form = {column for column, *_ in settings_panel._FIELDS} | {
        settings_panel._AIRGAP[0],
        settings_panel._COST_VISIBILITY[0],
    }
    assert form == columns


@pytest.mark.asyncio
@pytest.mark.parametrize("airgap_locked", [False, True])
async def test_the_airgap_switch_is_disabled_exactly_when_the_floor_locks_it(
    monkeypatch: pytest.MonkeyPatch, airgap_locked: bool
) -> None:
    monkeypatch.setattr(
        settings_panel,
        "current_admin_settings",
        AsyncMock(return_value=_panel_values(airgap_locked)),
    )
    monkeypatch.setattr(permissions, "get_admin_session", _history_session)
    mock_ui = _panel_ui_mock()
    with (
        patch.object(settings_panel, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
        patch.object(settings_panel, "render_models_section", AsyncMock()),
        patch.object(paged_table, "ui", mock_ui),
        patch.object(paged_table, "render_table_search", MagicMock()),
        patch.object(paged_table, "render_empty_state", MagicMock()),
        patch.object(settings_panel, "render_alert_banner", MagicMock()),
    ):
        await settings_panel.render_settings_panel()

    switch = mock_ui.switch
    assert switch.call_args.kwargs["value"] is True
    if airgap_locked:
        switch.return_value.props.assert_called_with("disable")
    else:
        switch.return_value.props.assert_not_called()


@pytest.mark.asyncio
async def test_each_field_shows_the_description_from_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The helper text under a field is the settings.py description of the env
    field the admin setting maps to, so the wording cannot drift into two copies."""
    monkeypatch.setattr(
        settings_panel,
        "current_admin_settings",
        AsyncMock(return_value=_panel_values(airgap_locked=False)),
    )
    monkeypatch.setattr(permissions, "get_admin_session", _history_session)
    mock_ui = _panel_ui_mock()
    with (
        patch.object(settings_panel, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
        patch.object(settings_panel, "render_models_section", AsyncMock()),
        patch.object(paged_table, "ui", mock_ui),
        patch.object(paged_table, "render_table_search", MagicMock()),
        patch.object(paged_table, "render_empty_state", MagicMock()),
        patch.object(settings_panel, "render_alert_banner", MagicMock()),
    ):
        await settings_panel.render_settings_panel()

    expected = {
        BudgetSettings.model_fields["max_job_cost_usd"].description,
        BudgetSettings.model_fields["warn_project_spend_24h_usd"].description,
        ContainerSettings.model_fields["agent_cpu"].description,
        ContainerSettings.model_fields["agent_memory"].description,
        ContainerSettings.model_fields["agent_timeout"].description,
        FileSettings.model_fields["max_file_size_mb"].description,
        Settings.model_fields["max_concurrent_jobs"].description,
        Settings.model_fields["max_iterations"].description,
        Settings.model_fields["scheduler_window_hours"].description,
        AuthSettings.model_fields["session_duration_days"].description,
        AirgapSettings.model_fields["enabled"].description,
    }
    rendered: list[str] = [
        call.args[0]
        for call in mock_ui.label.call_args_list
        if call.args and isinstance(call.args[0], str)
    ]
    for desc in expected:
        # The helper line merges the description and the bound, so the wording
        # is a prefix of the rendered label, not a standalone one.
        assert desc is not None
        assert any(desc in label for label in rendered)


def test_a_history_row_names_the_changer_or_unknown() -> None:
    """The history shows the changer's email, the name if it has none, or Unknown."""
    assert settings_panel._who(None) == "Unknown"
    assert (
        settings_panel._who(User(email="author@example.com", name="Author")) == "author@example.com"
    )
    assert settings_panel._who(User(email="", name="JustName")) == "JustName"
    assert settings_panel._who(User(email="", name="")) == "Unknown"


def test_a_rejection_without_a_named_check_names_a_setting() -> None:
    """A database rejection that names no check constraint still names a setting."""
    exc = IntegrityError("UPDATE admin_settings", {}, Exception("database error"))
    assert settings_panel._rejected_setting(exc) == "A setting"


@pytest.mark.asyncio
async def test_a_save_reports_that_the_row_is_missing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(email="admin@example.com", name="Admin")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    await db_session.execute(delete(AdminSettings))
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)

    success, _ = await settings_panel.save_admin_settings(AdminAccess(), _values(agent_cpu=4.0))

    assert success is False
    assert await _change_pairs(db_session) == []


def _collect_form() -> tuple[dict[str, ui.number], dict[str, ui.checkbox], ui.switch]:
    """A filled-in form, every budget ticked No limit and the switch on. The
    widgets are fakes carrying just the value the form reads."""
    numbers: dict[str, ui.number] = {}
    no_limit: dict[str, ui.checkbox] = {}
    for column, *_rest, kind in settings_panel._FIELDS:
        if kind == "budget":
            numbers[column] = cast(ui.number, SimpleNamespace(value=None))
            no_limit[column] = cast(ui.checkbox, SimpleNamespace(value=True))
        else:
            numbers[column] = cast(ui.number, SimpleNamespace(value=3))
    return numbers, no_limit, cast(ui.switch, SimpleNamespace(value=True))


def test_the_form_collects_each_column_with_its_type() -> None:
    """The form hands the row a typed value per column, no limit as None."""
    numbers, no_limit, switch = _collect_form()
    numbers["max_job_cost_usd"] = cast(ui.number, SimpleNamespace(value=7))
    no_limit["max_job_cost_usd"] = cast(ui.checkbox, SimpleNamespace(value=False))
    values = settings_panel._collect(numbers, no_limit, switch)

    assert values["airgapped"] is True
    assert isinstance(values["max_job_cost_usd"], float) and values["max_job_cost_usd"] == 7.0
    for column, *_rest, kind in settings_panel._FIELDS:
        if column == "max_job_cost_usd":
            continue
        if kind == "budget":
            assert values[column] is None
        elif kind == "int":
            assert isinstance(values[column], int) and values[column] == 3
        else:
            assert isinstance(values[column], float) and values[column] == 3.0


def test_a_budget_field_without_a_value_or_no_limit_is_rejected() -> None:
    """A budget without a value and without No limit ticked is not a valid form."""
    numbers, no_limit, switch = _collect_form()
    no_limit["max_project_spend_24h_usd"] = cast(ui.checkbox, SimpleNamespace(value=False))
    with pytest.raises(ValueError, match="Enter a value for Project spend"):
        settings_panel._collect(numbers, no_limit, switch)


def test_a_non_budget_field_without_a_value_is_rejected() -> None:
    """A setting that needs a value is not a valid form when it is empty."""
    numbers, no_limit, switch = _collect_form()
    numbers["agent_cpu"] = cast(ui.number, SimpleNamespace(value=None))
    with pytest.raises(ValueError, match="Enter a value for Agent CPU"):
        settings_panel._collect(numbers, no_limit, switch)


@pytest.mark.asyncio
async def test_a_load_failure_shows_an_error_banner_instead_of_the_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings_panel,
        "current_admin_settings",
        AsyncMock(side_effect=RuntimeError("database down")),
    )
    mock_ui = _panel_ui_mock()
    banner = MagicMock()
    with (
        patch.object(settings_panel, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
        patch.object(settings_panel, "render_models_section", AsyncMock()),
        patch.object(paged_table, "ui", mock_ui),
        patch.object(paged_table, "render_table_search", MagicMock()),
        patch.object(settings_panel, "render_alert_banner", banner),
        patch.object(paged_table, "render_empty_state", MagicMock()),
    ):
        await settings_panel.render_settings_panel()

    banner.assert_called_once()
    assert banner.call_args.kwargs["severity"] == "error"
    assert mock_ui.number.call_count == 0
    assert mock_ui.table.call_count == 0


@pytest.mark.asyncio
async def test_a_successful_save_stores_the_values_and_writes_history(
    db_session: AsyncSession,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The row and user are committed on their own, so the panel's real reader
    # sees them, the way a running deployment sees the seeded row.
    user_id = await _commit_user(test_engine)
    await _commit_row(test_engine)
    await set_model_profile_choice(test_engine, DEFAULT_MODEL_PROFILE_ID, enabled=False)
    user = User(email="admin@example.com", name="Admin", id=user_id)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)
    mock_ui = _panel_ui_mock()
    with (
        patch.object(settings_panel, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
        patch.object(settings_panel, "render_models_section", AsyncMock()),
        patch.object(paged_table, "ui", mock_ui),
        patch.object(paged_table, "render_table_search", MagicMock()),
        patch.object(paged_table, "render_empty_state", MagicMock()),
        patch.object(settings_panel, "render_alert_banner", MagicMock()),
    ):
        await settings_panel.render_settings_panel()
        on_click = mock_ui.button.call_args.kwargs["on_click"]
        # The form holds each input behind its .props().classes() return.
        mock_ui.number.return_value.props.return_value.classes.return_value.value = 5
        mock_ui.checkbox.return_value.props.return_value.classes.return_value.value = True
        mock_ui.switch.return_value.value = True
        await on_click()

    assert mock_ui.notify.call_args.kwargs["type"] == "positive"
    row = await _row(db_session)
    await db_session.refresh(row)
    assert row.agent_cpu == 5.0
    assert row.agent_memory_mib == 5
    assert row.max_job_cost_usd is None
    assert row.airgapped is True
    assert row.updated_by == user.id
    pairs = set(await _change_pairs(db_session))
    assert ("Agent CPU", "2.0", "5.0") in pairs
    assert ("Job cost limit", "12.5", "no limit") in pairs
    assert ("Air-gap", "off", "on") in pairs


@pytest.mark.asyncio
async def test_a_missing_value_changes_nothing(
    db_session: AsyncSession,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = await _commit_user(test_engine)
    await _commit_row(test_engine)
    user = User(email="admin@example.com", name="Admin", id=user_id)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)
    mock_ui = _panel_ui_mock()
    with (
        patch.object(settings_panel, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
        patch.object(settings_panel, "render_models_section", AsyncMock()),
        patch.object(paged_table, "ui", mock_ui),
        patch.object(paged_table, "render_table_search", MagicMock()),
        patch.object(paged_table, "render_empty_state", MagicMock()),
        patch.object(settings_panel, "render_alert_banner", MagicMock()),
    ):
        await settings_panel.render_settings_panel()
        on_click = mock_ui.button.call_args.kwargs["on_click"]
        mock_ui.number.return_value.props.return_value.classes.return_value.value = None
        mock_ui.checkbox.return_value.props.return_value.classes.return_value.value = False
        mock_ui.switch.return_value.value = False
        await on_click()

    assert mock_ui.notify.call_args.kwargs["type"] == "negative"
    row = await _row(db_session)
    await db_session.refresh(row)
    assert row.agent_cpu == 2.0
    assert row.updated_by is None
    assert await _change_pairs(db_session) == []


@pytest.mark.asyncio
async def test_a_rejected_save_changes_nothing(
    db_session: AsyncSession,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = await _commit_user(test_engine)
    await _commit_row(test_engine)
    user = User(email="admin@example.com", name="Admin", id=user_id)
    _admin(monkeypatch, db_session, user)
    _floor(monkeypatch, False)
    mock_ui = _panel_ui_mock()
    with (
        patch.object(settings_panel, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
        patch.object(settings_panel, "render_models_section", AsyncMock()),
        patch.object(paged_table, "ui", mock_ui),
        patch.object(paged_table, "render_table_search", MagicMock()),
        patch.object(paged_table, "render_empty_state", MagicMock()),
        patch.object(settings_panel, "render_alert_banner", MagicMock()),
    ):
        await settings_panel.render_settings_panel()
        on_click = mock_ui.button.call_args.kwargs["on_click"]
        # Every field at 0 passes the form, which the CHECK constraints refuse.
        mock_ui.number.return_value.props.return_value.classes.return_value.value = 0
        mock_ui.checkbox.return_value.props.return_value.classes.return_value.value = True
        mock_ui.switch.return_value.value = True
        await on_click()

    assert mock_ui.notify.call_args.kwargs["type"] == "negative"
    row = await _row(db_session)
    await db_session.refresh(row)
    assert row.agent_cpu == 2.0
    assert row.updated_by is None
    assert await _change_pairs(db_session) == []


@pytest.mark.asyncio
async def test_the_change_history_lists_each_change_with_its_changer(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(email="author@example.com", name="Author")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    db_session.add(
        AdminSettingChange(
            changed_at=datetime(2026, 1, 2, 10, 0, tzinfo=UTC),
            changed_by=user.id,
            setting="Agent CPU",
            old_value="2.0",
            new_value="4.0",
        )
    )
    db_session.add(
        AdminSettingChange(
            changed_at=datetime(2026, 1, 2, 11, 0, tzinfo=UTC),
            changed_by=None,
            setting="Air-gap",
            old_value="off",
            new_value="on",
        )
    )
    await db_session.commit()

    monkeypatch.setattr(
        settings_panel,
        "current_admin_settings",
        AsyncMock(return_value=_panel_values(False)),
    )
    monkeypatch.setattr(permissions, "get_admin_session", fake_admin_session(db_session))
    mock_ui = _panel_ui_mock()
    with (
        patch.object(settings_panel, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
        patch.object(settings_panel, "render_models_section", AsyncMock()),
        patch.object(paged_table, "ui", mock_ui),
        patch.object(paged_table, "render_table_search", MagicMock()),
        patch.object(paged_table, "render_empty_state", MagicMock()),
        patch.object(settings_panel, "render_alert_banner", MagicMock()),
    ):
        await settings_panel.render_settings_panel()

    rows = mock_ui.table.return_value.classes.return_value.rows
    assert [row["who"] for row in rows] == ["Unknown", "author@example.com"]
    assert [row["setting"] for row in rows] == ["Air-gap", "Agent CPU"]
    assert [row["old"] for row in rows] == ["off", "2.0"]
    assert [row["new"] for row in rows] == ["on", "4.0"]


@pytest.mark.asyncio
async def test_an_empty_history_shows_the_empty_state(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        settings_panel,
        "current_admin_settings",
        AsyncMock(return_value=_panel_values(False)),
    )
    monkeypatch.setattr(permissions, "get_admin_session", fake_admin_session(db_session))
    empty = MagicMock()
    mock_ui = _panel_ui_mock()
    with (
        patch.object(settings_panel, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
        patch.object(settings_panel, "render_models_section", AsyncMock()),
        patch.object(paged_table, "ui", mock_ui),
        patch.object(paged_table, "render_table_search", MagicMock()),
        patch.object(paged_table, "render_empty_state", empty),
        patch.object(settings_panel, "render_alert_banner", MagicMock()),
    ):
        await settings_panel.render_settings_panel()

    empty.assert_called_once_with("No settings have been changed yet.")
    assert mock_ui.table.call_count == 0
