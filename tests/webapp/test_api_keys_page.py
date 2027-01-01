"""The /api-keys page built in a real signed-in NiceGUI client, read at the
moment NiceGUI sends it (see ``served_page``)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.client import Client
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, APIKey, Session, User
from openscientist.webapp_components.components.paged_table import NO_MATCH_MESSAGE
from openscientist.webapp_components.pages import api_keys
from openscientist.webapp_components.pages.api_keys import api_keys_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage
from tests.webapp.test_dialogs_prerendered import _fire_table_event


@pytest_asyncio.fixture
async def key_holders(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """An admin and a user, each with one API key and a live session, committed."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admin = User(email=f"admin-{uuid4().hex}@keys.test", name="Admin", is_approved=True)
        user = User(email=f"user-{uuid4().hex}@keys.test", name="User", is_approved=True)
        db.add_all([admin, user])
        await db.flush()
        db.add(Administrator(user_id=admin.id))
        admin_key = APIKey(user_id=admin.id, name="admin-script", key_hash=uuid4().hex)
        user_key = APIKey(user_id=user.id, name="user-script", key_hash=uuid4().hex)
        expires = datetime.now(UTC) + timedelta(days=1)
        admin_login, admin_login_token = Session.issue(user_id=admin.id, expires_at=expires)
        user_login, user_login_token = Session.issue(user_id=user.id, expires_at=expires)
        db.add_all([admin_key, user_key, admin_login, user_login])
        await db.commit()
    yield {
        "admin_token": admin_login_token,
        "user_token": user_login_token,
        "admin_key": str(admin_key.id),
        "user_key": str(user_key.id),
        "admin_id": str(admin.id),
        "user_id": str(user.id),
    }
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id.in_([admin.id, user.id])))
        await db.commit()


def _key_ids(client: Client) -> set[str]:
    tables = [e for e in client.elements.values() if isinstance(e, ui.table)]
    return {str(row["id"]) for table in tables for row in table.rows}


def _search_box(client: Client) -> ui.input:
    return next(
        e
        for e in client.elements.values()
        if isinstance(e, ui.input) and str(e.props.get("placeholder")).startswith("Search keys")
    )


@pytest.mark.asyncio
async def test_the_first_html_already_holds_the_users_own_keys(
    database: Forwarder, key_holders: dict[str, str], served_page: ServedPage
) -> None:
    client, sent = await served_page(key_holders["user_token"], api_keys_page, _key_ids)
    assert sent == {key_holders["user_key"]}
    assert _search_box(client).visible


@pytest.mark.asyncio
async def test_a_user_without_keys_gets_no_search_box(
    database: Forwarder,
    key_holders: dict[str, str],
    served_page: ServedPage,
    test_engine: AsyncEngine,
) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(APIKey).where(APIKey.id == UUID(key_holders["user_key"])))
        await db.commit()
    client, sent = await served_page(key_holders["user_token"], api_keys_page, _key_ids)
    assert sent == set()
    assert not _search_box(client).visible


@pytest.mark.asyncio
async def test_a_search_matching_no_key_keeps_the_box_and_says_so(
    database: Forwarder, key_holders: dict[str, str]
) -> None:
    async with user_simulation(root=api_keys_page) as browser:
        browser.http_client.cookies.set("session_token", key_holders["user_token"])
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        assert browser.client is not None
        search = _search_box(browser.client)
        search.set_value("no-such-key")
        await browser.should_see(NO_MATCH_MESSAGE, retries=50)
        assert search.visible


@pytest.mark.asyncio
async def test_the_first_html_already_holds_every_key_for_an_admin(
    database: Forwarder, key_holders: dict[str, str], served_page: ServedPage
) -> None:
    _, sent = await served_page(key_holders["admin_token"], api_keys_page, _key_ids)
    assert {key_holders["admin_key"], key_holders["user_key"]} <= sent


@pytest.mark.asyncio
async def test_demoted_admin_cannot_use_open_api_keys_page(
    database: Forwarder,
    key_holders: dict[str, str],
    served_page: ServedPage,
    test_engine: AsyncEngine,
) -> None:
    from uuid import UUID

    from openscientist.webapp_components.pages.api_keys import _api_key_page, _revoke_key

    client, _ = await served_page(key_holders["admin_token"], api_keys_page, _key_ids)
    async with AsyncSession(test_engine) as db:
        login = await db.scalar(
            select(Session).where(Session.user_id == UUID(key_holders["admin_id"]))
        )
        assert login is not None
        admin_id = str(login.user_id)
        await db.execute(delete(Administrator).where(Administrator.user_id == login.user_id))
        await db.commit()
    with client:
        assert await _api_key_page(admin_id, True, search="", offset=0, limit=10) is None
        assert not await _revoke_key(key_holders["user_key"], admin_id, True)
    async with AsyncSession(test_engine) as db:
        key = await db.get(APIKey, UUID(key_holders["user_key"]))
        assert key is not None and key.is_active


@pytest.mark.asyncio
@pytest.mark.parametrize("cutoff", ["revoked", "expired"])
async def test_reviewer_cannot_create_key_from_open_page(
    database: Forwarder,
    key_holders: dict[str, str],
    served_page: ServedPage,
    test_engine: AsyncEngine,
    cutoff: str,
) -> None:
    from uuid import UUID

    from openscientist.database.models import ReviewToken
    from openscientist.webapp_components.pages.admin import revoke_review_token
    from openscientist.webapp_components.pages.api_keys import _make_create_key_handler

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        login = await db.scalar(
            select(Session).where(Session.user_id == UUID(key_holders["user_id"]))
        )
        admin_login = await db.scalar(
            select(Session).where(Session.user_id == UUID(key_holders["admin_id"]))
        )
        assert login is not None and admin_login is not None
        token = ReviewToken(
            token_hash=uuid4().hex,
            label="Reviewer",
            created_by_id=admin_login.user_id,
            redeemed_by_id=login.user_id,
            redeemed_at=datetime.now(UTC),
        )
        db.add(token)
        await db.commit()
        user_id = login.user_id
    client, _ = await served_page(key_holders["user_token"], api_keys_page, _key_ids)
    if cutoff == "revoked":
        async with AsyncSession(test_engine) as db:
            await revoke_review_token(db, token.id)
    else:
        async with AsyncSession(test_engine) as db:
            stored_token = await db.get(ReviewToken, token.id)
            assert stored_token is not None
            stored_token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await db.commit()

    async def load_keys() -> None:
        pass

    with client:
        key_name = ui.input(value="forbidden")
        await _make_create_key_handler(
            dialog=ui.dialog(), key_name_input=key_name, user_id=str(user_id), load_keys=load_keys
        )()
    async with AsyncSession(test_engine) as db:
        keys = await db.scalars(
            select(APIKey).where(APIKey.user_id == user_id, APIKey.name == "forbidden")
        )
        assert list(keys) == []


@pytest.mark.asyncio
async def test_a_key_created_from_the_dialog_is_shown_once_and_listed(
    database: Forwarder, key_holders: dict[str, str]
) -> None:
    async with user_simulation(root=api_keys_page) as browser:
        browser.http_client.cookies.set("session_token", key_holders["user_token"])
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        browser.find(marker="open-create-key").click()
        [name] = browser.find(kind=ui.input, content="Key name").elements
        dialog = next(e for e in name.ancestors() if isinstance(e, ui.dialog))
        assert dialog.value

        browser.find(marker="create-key").click()
        await browser.should_see("Key name is required", retries=50)
        assert dialog.value

        name.set_value("ci-pipeline")
        browser.find(marker="create-key").click()
        await browser.should_see("API key created", retries=50)
        assert not dialog.value
        [created] = browser.find("API key created").elements
        # A dialog inside a closed one never shows.
        assert dialog not in created.ancestors()
        [table] = browser.find(ui.table).elements
        deadline = time.monotonic() + 5
        while "ci-pipeline" not in {row["name"] for row in table.rows}:
            assert time.monotonic() < deadline, f"the key is not listed: {table.rows}"
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_the_create_dialog_always_opens_empty_and_without_an_error(
    database: Forwarder, key_holders: dict[str, str]
) -> None:
    async with user_simulation(root=api_keys_page) as browser:
        browser.http_client.cookies.set("session_token", key_holders["user_token"])
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        opener = browser.find(marker="open-create-key")
        opener.click()
        [name] = browser.find(kind=ui.input, content="Key name").elements
        dialog = next(e for e in name.ancestors() if isinstance(e, ui.dialog))
        create = browser.find(marker="create-key")

        def reopened() -> tuple[bool, str | None, str | None]:
            opener.click()
            return dialog.value, name.value, name.error

        create.click()
        await browser.should_see("Key name is required", retries=50)
        assert name.error == "Required"
        browser.find(kind=ui.button, content="Cancel").click()
        assert not dialog.value
        assert reopened() == (True, "", None)

        name.set_value("user-script")
        create.click()
        await browser.should_see("A key with this name already exists", retries=50)
        assert (dialog.value, name.value) == (True, "user-script")
        # A click outside only reports the dialog as closed.
        dialog.set_value(False)
        assert reopened() == (True, "", None)

        name.set_value("ci-pipeline")
        create.click()
        await browser.should_see("API key created", retries=50)
        assert not dialog.value
        assert reopened() == (True, "", None)


def _tick(browser: SimulatedBrowser, *key_ids: str) -> None:
    """Tick ``key_ids`` as the browser reports it, active or not."""
    [table] = browser.find(ui.table).elements
    rows = {row["id"]: row for row in table.rows}
    browser.find(ui.table).trigger(
        "selection",
        {
            "added": True,
            "rows": [
                rows.get(key_id, {"id": key_id, "name": "forged", "is_active": True})
                for key_id in key_ids
            ],
            "keys": list(key_ids),
        },
    )


async def _add_keys(test_engine: AsyncEngine, user_id: str, **active: bool) -> dict[str, str]:
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        keys = {
            name: APIKey(
                user_id=UUID(user_id), name=name, key_hash=uuid4().hex, is_active=is_active
            )
            for name, is_active in active.items()
        }
        db.add_all(keys.values())
        await db.commit()
    return {name: str(key.id) for name, key in keys.items()}


async def _active(test_engine: AsyncEngine) -> set[str]:
    async with AsyncSession(test_engine) as db:
        return {str(i) for i in await db.scalars(select(APIKey.id).where(APIKey.is_active))}


@pytest.mark.asyncio
async def test_a_user_revokes_only_their_own_ticked_active_keys(
    database: Forwarder, key_holders: dict[str, str], test_engine: AsyncEngine
) -> None:
    keys = await _add_keys(test_engine, key_holders["user_id"], spare=True, kept=True, spent=False)
    async with user_simulation(root=api_keys_page) as browser:
        browser.http_client.cookies.set("session_token", key_holders["user_token"])
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        revoke = browser.find(kind=ui.button, marker="revoke-keys").elements.pop()
        _tick(browser, keys["spent"])
        assert not revoke.enabled
        _tick(browser, key_holders["user_key"], keys["spare"], key_holders["admin_key"], "no-id")
        assert revoke.enabled

        browser.find(marker="revoke-keys").click()
        await browser.should_see("Revoke these 2 API keys?")
        await browser.should_see(kind=ui.item_label, content="user-script")
        await browser.should_see(kind=ui.item_label, content="spare")
        await browser.should_not_see(kind=ui.item_label, content="spent")
        await browser.should_not_see(kind=ui.item_label, content="admin-script")
        browser.find("Revoke 2 API keys").click()
        await browser.should_see("Revoked 2 API keys", retries=50)
        [table] = browser.find(ui.table).elements
        assert len(table.rows) == 4
        assert table.selected == []
        assert not revoke.enabled
    assert await _active(test_engine) >= {keys["kept"], key_holders["admin_key"]}
    assert not await _active(test_engine) & {key_holders["user_key"], keys["spare"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["key", "session"])
async def test_a_tick_the_user_can_no_longer_revoke_asks_nothing(
    database: Forwarder, key_holders: dict[str, str], test_engine: AsyncEngine, ended: str
) -> None:
    """The key was revoked, or the user signed out, in another tab."""
    async with user_simulation(root=api_keys_page) as browser:
        browser.http_client.cookies.set("session_token", key_holders["user_token"])
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        [table] = browser.find(ui.table).elements
        _tick(browser, key_holders["user_key"])
        async with AsyncSession(test_engine) as db:
            if ended == "key":
                key = await db.get_one(APIKey, UUID(key_holders["user_key"]))
                key.is_active = False
            else:
                await db.execute(
                    delete(Session).where(Session.user_id == UUID(key_holders["user_id"]))
                )
            await db.commit()

        browser.find(marker="revoke-keys").click()
        deadline = time.monotonic() + 5
        while table.selected or (ended == "key" and table.rows[0]["is_active"]):
            assert time.monotonic() < deadline, f"still ticked or active: {table.rows}"
            await asyncio.sleep(0.02)
        await browser.should_not_see("This cannot be undone.")
    assert (key_holders["user_key"] in await _active(test_engine)) == (ended == "session")


@pytest.mark.asyncio
async def test_an_admin_sees_whose_keys_go_and_which_one_stayed(
    database: Forwarder,
    key_holders: dict[str, str],
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revoke_key = api_keys._revoke_key

    async def fail_for_the_users(key_id: str, requester_id: str, is_admin: bool) -> bool:
        if key_id == key_holders["user_key"]:
            raise RuntimeError("database gone")
        return await revoke_key(key_id, requester_id, is_admin)

    monkeypatch.setattr(api_keys, "_revoke_key", fail_for_the_users)
    async with user_simulation(root=api_keys_page) as browser:
        browser.http_client.cookies.set("session_token", key_holders["admin_token"])
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        _tick(browser, key_holders["user_key"], key_holders["admin_key"])
        browser.find(marker="revoke-keys").click()
        await browser.should_see(kind=ui.item_label, content="user-script, owned by User")
        await browser.should_see(kind=ui.item_label, content="admin-script, owned by Admin")
        browser.find("Revoke 2 API keys").click()
        await browser.should_see('Revoked 1 API key. Could not revoke "user-script"', retries=50)
    active = await _active(test_engine)
    assert key_holders["user_key"] in active and key_holders["admin_key"] not in active


@pytest.mark.asyncio
async def test_a_key_holder_pages_through_keys_in_the_order_clicked(
    database: Forwarder,
    key_holders: dict[str, str],
    served_page: ServedPage,
    test_engine: AsyncEngine,
) -> None:
    names = [f"key-{index:02d}" for index in range(60)]
    async with AsyncSession(test_engine) as db:
        await db.execute(
            insert(APIKey),
            [
                {"user_id": UUID(key_holders["user_id"]), "name": name, "key_hash": uuid4().hex}
                for name in names
            ],
        )
        await db.commit()

    client, sent = await served_page(key_holders["user_token"], api_keys_page, _key_ids)
    table = next(e for e in client.elements.values() if isinstance(e, ui.table))
    assert len(sent) == table.pagination["rowsPerPage"] == 10
    assert table.pagination["rowsNumber"] == len(names) + 1

    for page in (1, 3):
        pagination = {"page": page, "rowsPerPage": 25, "sortBy": "name", "descending": False}
        await _fire_table_event(table, "request", {"pagination": pagination}, client)

    assert [row["name"] for row in table.rows] == [*names[50:], "user-script"]
