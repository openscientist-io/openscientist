"""API Keys management page."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from nicegui import ui
from sqlalchemy import ColumnElement, Select, String, func, select, union
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from openscientist.api.auth import generate_api_key_secret, hash_secret
from openscientist.auth import get_current_user_id, is_current_user_admin, require_auth
from openscientist.database.models import APIKey, User
from openscientist.database.paging import count_rows
from openscientist.database.rls import set_current_user
from openscientist.database.search import contains
from openscientist.database.session import get_admin_session, get_session_ctx
from openscientist.webapp_components.components.common import (
    counted,
    empty_on_open,
    format_relative_time,
    name_icon_button,
    render_dialog_actions,
    render_search_action,
    render_search_actions,
)
from openscientist.webapp_components.components.dialogs import (
    notify_outcome,
    open_confirm_dialog,
    render_dialog_title,
)
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    TableSort,
    TickedAction,
    shown_from,
)
from openscientist.webapp_components.utils import in_page_client
from openscientist.webapp_components.utils.permissions import revalidate_session

logger = logging.getLogger(__name__)

MAX_KEYS_PER_USER = 10

_STATUS_SLOT = r"""
<q-td :props="props">
    <q-badge :color="props.row.status_color" outline>
        {{ props.row.status }}
    </q-badge>
</q-td>
"""


def _api_key_columns(is_admin: bool) -> list[dict[str, Any]]:
    """Return table column definitions, including User column for admins."""
    columns = [
        {
            "name": "name",
            "label": "Name",
            "field": "name",
            "align": "left",
            "sortable": True,
            **shown_from("phone", wraps=True),
        },
    ]
    if is_admin:
        columns.append(
            {
                "name": "user",
                "label": "User",
                "field": "user",
                "align": "left",
                "sortable": True,
                **shown_from("tablet", wraps=True),
            }
        )
    columns.extend(
        [
            {
                "name": "created_at",
                "label": "Created",
                "field": "created_at",
                "align": "left",
                **shown_from("laptop" if is_admin else "tablet"),
            },
            {
                "name": "last_used_at",
                "label": "Last Used",
                "field": "last_used_at",
                "align": "left",
                **shown_from("tablet"),
            },
            {
                "name": "usage_count",
                "label": "Uses",
                "field": "usage_count",
                "align": "center",
                "sortable": True,
                **shown_from("tablet"),
            },
            {"name": "status", "label": "Status", "field": "status", "align": "center"},
        ]
    )
    return columns


def _user_display(user: User | None) -> str:
    """The user's name with their email, whichever exist."""
    if not user:
        return ""
    if user.name and user.email:
        return f"{user.name} ({user.email})"
    return user.name or user.email


def _api_key_rows(api_keys: list[APIKey]) -> list[dict[str, Any]]:
    """Serialize API keys for table rows."""
    rows: list[dict[str, Any]] = []
    for api_key in api_keys:
        rows.append(
            {
                "id": str(api_key.id),
                "name": api_key.name,
                "user": _user_display(api_key.user),
                "created_at": format_relative_time(api_key.created_at),
                "last_used_at": format_relative_time(api_key.last_used_at)
                if api_key.last_used_at
                else "Never",
                "usage_count": api_key.usage_count,
                "is_active": api_key.is_active,
                "status": "Active" if api_key.is_active else "Revoked",
                "status_color": "positive" if api_key.is_active else "grey",
            }
        )
    return rows


def _normalize_key_name(raw_name: str | None) -> str:
    """Return normalized key name."""
    return (raw_name or "").strip()


def _validate_key_name(name: str) -> str | None:
    """Validate key name and return error message, if any."""
    if not name:
        return "Key name is required"
    if len(name) > 100:
        return "Key name must be 100 characters or less"
    return None


async def _check_user_key_limit(session: Any, user_uuid: UUID) -> bool:
    """Return True if user already reached key limit."""
    result = await session.execute(select(func.count()).where(APIKey.user_id == user_uuid))
    return (result.scalar() or 0) >= MAX_KEYS_PER_USER


async def _key_name_exists(session: Any, user_uuid: UUID, key_name: str) -> bool:
    """Return True when same key name already exists for user."""
    result = await session.execute(
        select(APIKey).where(APIKey.user_id == user_uuid, APIKey.name == key_name)
    )
    return result.scalar_one_or_none() is not None


async def _create_key_for_user(user_id: str, key_name: str) -> str:
    """Create API key and return plaintext key to display exactly once."""
    caller = await revalidate_session()
    if caller is None or caller["user_id"] != user_id:
        raise ValueError("Your session is no longer valid. Please sign in again.")
    user_uuid = UUID(user_id)
    async with get_session_ctx() as session:
        await set_current_user(session, user_uuid)
        if await _check_user_key_limit(session, user_uuid):
            raise ValueError(f"Maximum {MAX_KEYS_PER_USER} API keys allowed")
        if await _key_name_exists(session, user_uuid, key_name):
            raise ValueError("A key with this name already exists")

        secret = generate_api_key_secret()
        full_key = f"{key_name}:{secret}"
        session.add(APIKey(user_id=user_uuid, name=key_name, key_hash=hash_secret(secret)))
        await session.commit()
    return full_key


async def _still_allowed(user_id: str, is_admin: bool) -> bool:
    """Whether the caller is still signed in as ``user_id``, and as an admin with ``is_admin``."""
    caller = await revalidate_session()
    return (
        caller is not None
        and caller["user_id"] == user_id
        and (not is_admin or bool(caller["is_admin"]))
    )


async def _revoke_key(api_key_id: str, requester_id: str, is_admin: bool) -> bool:
    """Revoke API key by id, enforcing ownership for non-admin users."""
    if not await _still_allowed(requester_id, is_admin):
        return False
    key_uuid = UUID(api_key_id)
    requester_uuid = UUID(requester_id)

    if is_admin:
        async with get_admin_session() as session:
            result = await session.execute(select(APIKey).where(APIKey.id == key_uuid))
            api_key = result.scalar_one_or_none()
            if not api_key:
                return False
            api_key.is_active = False
            await session.commit()
            return True

    async with get_session_ctx() as session:
        await set_current_user(session, requester_uuid)
        result = await session.execute(
            select(APIKey).where(APIKey.id == key_uuid, APIKey.user_id == requester_uuid)
        )
        api_key = result.scalar_one_or_none()
        if not api_key:
            return False
        api_key.is_active = False
        await session.commit()
        return True


def _api_keys_query(search: str, owner: UUID | None) -> Select[tuple[APIKey]]:
    """The keys of ``owner``, or of every user when None, whose name holds
    ``search``, or for every user also whose owner's name or email does. The
    two matches are separate selects so each one uses its own table's trigram
    index."""
    listed = select(APIKey)
    if owner is not None:
        listed = listed.where(APIKey.user_id == owner)
        if search:
            listed = listed.where(contains(APIKey.name, search))
    elif search:
        matching = union(
            select(APIKey.id).where(contains(APIKey.name, search)),
            select(APIKey.id)
            .join(User, User.id == APIKey.user_id)
            .where(contains(User.name, search) | contains(User.email, search)),
        )
        listed = listed.where(APIKey.id.in_(matching))
    return listed


_KEY_SORT_KEYS: dict[str, ColumnElement[Any]] = {
    "name": func.lower(APIKey.name),
    "user": (
        select(func.coalesce(User.name, User.email))
        .where(User.id == APIKey.user_id)
        .scalar_subquery()
    ),
    "created_at": APIKey.created_at.expression,
    "usage_count": APIKey.usage_count.expression,
}

_NEWEST_FIRST = TableSort("created_at", descending=True)


@asynccontextmanager
async def _keys_session(owner: UUID | None) -> AsyncIterator[AsyncSession]:
    """A session reading the keys of ``owner``, or of every user when None."""
    if owner is None:
        async with get_admin_session() as session:
            yield session
    else:
        async with get_session_ctx() as session:
            await set_current_user(session, owner)
            yield session


async def _active_keys(key_ids: list[str], user_id: str, is_admin: bool) -> list[APIKey]:
    """The active keys among ``key_ids``, which the browser names, that the
    caller may revoke, by name."""
    if not await _still_allowed(user_id, is_admin):
        return []
    owner = None if is_admin else UUID(user_id)
    async with _keys_session(owner) as session:
        found = await session.scalars(
            _api_keys_query("", owner)
            .where(APIKey.is_active, APIKey.id.cast(String).in_(key_ids))
            .options(selectinload(APIKey.user))
            .order_by(func.lower(APIKey.name), APIKey.id)
        )
        return list(found)


async def _api_key_page(
    user_id: str,
    is_admin: bool,
    *,
    search: str,
    offset: int,
    limit: int,
    sort: TableSort = _NEWEST_FIRST,
) -> TablePage | None:
    """One page of the keys the caller sees in the order ``sort``, or None
    once the caller's session or admin role ended."""
    if not await _still_allowed(user_id, is_admin):
        return None
    expression = _KEY_SORT_KEYS[sort.column]
    order = expression.desc() if sort.descending else expression.asc()
    owner = None if is_admin else UUID(user_id)
    listed = _api_keys_query(search, owner)
    paged = (
        listed.options(selectinload(APIKey.user))
        .order_by(order, APIKey.created_at.desc(), APIKey.id)
        .offset(offset)
        .limit(limit)
    )
    async with _keys_session(owner) as session:
        total = await count_rows(session, listed)
        api_keys = list(await session.scalars(paged))
    return TablePage(_api_key_rows(api_keys), total)


def _add_status_slot(table: ui.table) -> None:
    table.add_slot("body-cell-status", _STATUS_SLOT)


async def _show_key_created_dialog(full_key: str) -> None:
    """Show one-time dialog containing newly generated API key."""
    with ui.dialog() as dialog, ui.card().classes("w-full max-w-lg"):
        render_dialog_title(dialog, "API Key Created").classes("text-lg font-bold mb-2")
        with ui.row().classes("w-full bg-amber-100 border-l-4 border-amber-500 p-3 mb-4"):
            ui.icon("warning", color="amber-700").classes("mr-2")
            ui.label("Copy this key now. You won't be able to see it again!").classes(
                "text-amber-800"
            )
        with ui.row().classes("w-full gap-2 items-center"):
            key_display = ui.input(value=full_key).classes("flex-grow")
            key_display.props("readonly outlined dense")

            async def copy_key() -> None:
                await ui.run_javascript(f"navigator.clipboard.writeText({full_key!r})")
                ui.notify("Key copied to clipboard", type="positive")

            name_icon_button(
                ui.button(icon="content_copy", on_click=copy_key).props("flat color=primary"),
                "Copy to clipboard",
            )
        ui.markdown(
            "Use this key in the `Authorization` header:\n\n"
            "```\nAuthorization: Bearer <name>:<secret>\n```"
        ).classes("mt-4 text-sm text-gray-600")
        with ui.row().classes("w-full justify-end mt-4"):
            ui.button("Done", on_click=dialog.close).props("color=primary")
    dialog.open()


async def _open_revoke_dialog(
    key_ids: list[str], user_id: str, is_admin: bool, on_revoked: Callable[[], Awaitable[None]]
) -> None:
    """Ask before revoking the keys among ``key_ids`` the caller may revoke."""
    keys = await _active_keys(key_ids, user_id, is_admin)
    if not keys:
        await on_revoked()
        return
    names = {str(key.id): key.name for key in keys}
    count = counted(len(keys), "API key")

    @in_page_client
    async def revoke() -> None:
        stayed = []
        for key_id, name in names.items():
            try:
                revoked = await _revoke_key(key_id, user_id, is_admin)
            except Exception:
                logger.exception("Failed to revoke API key %s", key_id)
                revoked = False
            if not revoked:
                stayed.append(name)
        done = len(names) - len(stayed)
        notify_outcome(
            f"Revoked {counted(done, 'API key')}" if done else "", "Could not revoke", stayed
        )
        await on_revoked()

    open_confirm_dialog(
        title="Revoke API key" if len(keys) == 1 else "Revoke API keys",
        question="Revoke this API key?" if len(keys) == 1 else f"Revoke these {count}?",
        items=[
            f"{key.name}, owned by {key.user.name or key.user.email}" if is_admin else key.name
            for key in keys
        ],
        detail="Applications using a revoked key can no longer sign in. This cannot be undone.",
        confirm_label=f"Revoke {count}",
        run=revoke,
    )


def _api_keys_intro(is_admin: bool) -> str:
    """Return intro markdown text for API keys page."""
    admin_prefix = "**Admin view**: You can see all API keys across all users. " if is_admin else ""
    return (
        admin_prefix + "API keys allow programmatic access to the OpenScientist REST API. "
        "Keys use the format `name:secret` for authentication."
    )


def _search_placeholder(is_admin: bool) -> str:
    """Return search placeholder text based on role."""
    if is_admin:
        return "Search keys by name, user name or email"
    return "Search keys by name"


def _make_create_key_handler(
    *,
    dialog: ui.dialog,
    key_name_input: ui.input,
    user_id: str,
    load_keys: Callable[[], Awaitable[None]],
) -> Callable[[], Awaitable[None]]:
    """Build create-key callback bound to page state, closing ``dialog`` once a key exists."""

    @in_page_client
    async def create_key() -> None:
        key_name = _normalize_key_name(key_name_input.value)
        error = _validate_key_name(key_name)
        if error:
            key_name_input.validate()
            ui.notify(error, type="negative")
            return
        try:
            full_key = await _create_key_for_user(user_id, key_name)
        except ValueError as exc:
            ui.notify(str(exc), type="negative")
            return
        except Exception as exc:
            logger.error("Failed to create API key: %s", exc, exc_info=True)
            ui.notify("Failed to create key. Please try again.", type="negative")
            return
        dialog.close()
        await _show_key_created_dialog(full_key)
        await load_keys()

    return create_key


def _create_key_dialog(user_id: str, load_keys: Callable[[], Awaitable[None]]) -> ui.dialog:
    """The closed dialog naming and creating an API key."""
    with ui.dialog() as dialog, ui.card().classes("w-96"):
        render_dialog_title(dialog, "Create API Key").classes("text-lg font-bold")
        key_name_input = (
            ui.input(
                label="Key Name",
                placeholder="e.g., my-script, ci-pipeline",
                validation={
                    "Required": lambda value: bool(value and value.strip()),
                    "Max 100 characters": lambda value: len(value) <= 100 if value else True,
                },
            )
            .props("outlined dense autofocus")
            .classes("w-full")
        )
        render_dialog_actions(
            on_confirm=_make_create_key_handler(
                dialog=dialog,
                key_name_input=key_name_input,
                user_id=user_id,
                load_keys=load_keys,
            ),
            on_cancel=dialog.close,
            confirm_label="Create",
        ).mark("create-key")
    empty_on_open(dialog, key_name_input)
    return dialog


@ui.page("/api-keys")
@require_auth
async def api_keys_page() -> None:
    """API Keys management page."""
    ui.page_title("API Keys - OpenScientist")
    is_admin = is_current_user_admin()
    render_navigator(active_page="api-keys")

    user_id = get_current_user_id()
    assert user_id is not None

    with ui.column().classes("w-full max-w-5xl mx-auto p-4 gap-6"):
        ui.markdown("# API Keys")
        ui.markdown(_api_keys_intro(is_admin))

        with ui.row().classes("w-full items-center gap-2 text-sm text-gray-600"):
            ui.icon("info", size="sm").classes("text-blue-500")
            ui.markdown(
                "See the [API Reference](/docs#api-reference) for endpoint documentation, "
                "or try the interactive [Swagger UI](/api-docs) and [ReDoc](/api-redoc)."
            ).classes("m-0")

        create_dialog = _create_key_dialog(user_id, lambda: keys.show_first_page())

        async def keys_changed() -> None:
            keys.clear_selection()
            await keys.reload()

        async def revoke_ticked(ticked: list[str]) -> None:
            await _open_revoke_dialog(ticked, user_id, is_admin, keys_changed)

        with render_search_actions() as actions:
            revoke_button = TickedAction(
                "revoke-keys",
                "block",
                "negative",
                "Revoke the ticked active keys",
                revoke_ticked,
                applies=lambda row: bool(row["is_active"]),
            )
            render_search_action(
                "open-create-key", "add", "primary", "Create an API key", create_dialog.open
            )

        async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
            return await _api_key_page(
                user_id,
                is_admin,
                search=search,
                offset=offset,
                limit=limit,
                sort=keys.sort or _NEWEST_FIRST,
            )

        keys = PagedTable(
            load_page,
            columns=_api_key_columns(is_admin),
            row_key="id",
            search_placeholder=_search_placeholder(is_admin),
            empty="No API keys yet. Create one to get started.",
            error_message="Failed to load API keys. Check server logs.",
            setup=_add_status_slot,
            dense=True,
            selection="multiple",
            ticked_actions=[revoke_button],
            sort=_NEWEST_FIRST,
            beside_search=actions,
        )

        # NiceGUI sends an async page once it returns, so loading here puts
        # the keys into the first HTML.
        await keys.show_first_page()
