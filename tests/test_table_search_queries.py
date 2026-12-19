"""The database searches behind the table search boxes: what each one matches,
and that each is served by an index rather than a scan of the whole table."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Select, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.approvals import admin_users_query
from openscientist.admin.orphan_jobs import _orphaned_jobs
from openscientist.database.models import (
    AdminSettingChange,
    APIKey,
    CostRecord,
    Job,
    JobShare,
    ReviewToken,
    User,
    UserFeedback,
)
from openscientist.database.search import contains
from openscientist.webapp_components.pages.admin import _review_tokens_query
from openscientist.webapp_components.pages.api_keys import _api_keys_query
from openscientist.webapp_components.pages.billing import _cost_records_query, _expenditure_by_user
from openscientist.webapp_components.pages.feedback_panel import _feedback_query
from openscientist.webapp_components.pages.jobs_list import _owned_jobs, _shared_jobs
from openscientist.webapp_components.pages.settings_panel import _history_query


def _marker() -> str:
    """A string no other row in the shared test database holds."""
    return uuid4().hex[:12]


async def _user(session: AsyncSession, *, name: str, email: str | None = None) -> User:
    user = User(email=email or f"{_marker()}@search.test", name=name)
    session.add(user)
    await session.flush()
    return user


async def _ids(session: AsyncSession, statement: Select[Any]) -> set[UUID]:
    return {row[0].id for row in (await session.execute(statement)).all()}


async def _plan(session: AsyncSession, statement: Select[Any]) -> str:
    """The plan PostgreSQL picks for ``statement`` when reading a whole table
    or a whole index is a last resort, so an index that can serve the search
    shows up even on a table this small, where walking all of it is cheaper."""
    for scan in ("seqscan", "indexscan", "indexonlyscan"):
        await session.execute(text(f"SET LOCAL enable_{scan} = off"))
    compiled = statement.compile(
        dialect=postgresql.asyncpg.dialect(), compile_kwargs={"literal_binds": True}
    )
    plan = await session.execute(text(f"EXPLAIN {compiled}"))
    return "\n".join(line for (line,) in plan)


@pytest.mark.asyncio
async def test_contains_ignores_case_and_matches_wildcards_literally(
    db_session: AsyncSession,
) -> None:
    marker = _marker()
    percent = await _user(db_session, name=f"{marker} 50% DONE")
    fifty = await _user(db_session, name=f"{marker} 50x done")
    underscore = await _user(db_session, name=f"{marker} a_b")
    await _user(db_session, name=f"{marker} axb")
    backslash = await _user(db_session, name=f"{marker} c\\d")

    async def matching(query: str) -> set[UUID]:
        statement = select(User).where(contains(User.name, marker), contains(User.name, query))
        return await _ids(db_session, statement)

    assert await matching("50%") == {percent.id}
    assert await matching("done") == {percent.id, fifty.id}
    assert await matching("a_b") == {underscore.id}
    assert await matching("c\\d") == {backslash.id}


@pytest.mark.asyncio
async def test_the_users_search_matches_name_or_email_and_hides_the_admin(
    db_session: AsyncSession,
) -> None:
    marker = _marker()
    admin = await _user(db_session, name=f"Admin {marker}")
    by_name = await _user(db_session, name=f"Ada {marker}")
    by_email = await _user(db_session, name="Grace", email=f"grace-{marker}@search.test")
    await _user(db_session, name="Unrelated")

    found = await _ids(db_session, admin_users_query(marker, "all", exclude=admin.id))

    assert found == {by_name.id, by_email.id}


@pytest.mark.asyncio
async def test_the_review_token_search_matches_the_label(db_session: AsyncSession) -> None:
    marker = _marker()
    admin = await _user(db_session, name="Admin")
    wanted = ReviewToken(token_hash=_marker(), label=f"Panel {marker}", created_by_id=admin.id)
    other = ReviewToken(token_hash=_marker(), label="Other panel", created_by_id=admin.id)
    db_session.add_all([wanted, other])
    await db_session.flush()

    assert await _ids(db_session, _review_tokens_query(marker.upper())) == {wanted.id}


def _cost(**fields: Any) -> CostRecord:
    defaults: dict[str, Any] = {
        "operation_type": "discovery",
        "provider": "anthropic",
        "model": "claude-opus-4-6",
        "input_tokens": 1,
        "output_tokens": 1,
        "cost_usd": 0.5,
    }
    return CostRecord(**(defaults | fields))


@pytest.mark.asyncio
async def test_the_cost_ledger_search_matches_job_id_model_or_provider(
    db_session: AsyncSession,
) -> None:
    owner = await _user(db_session, name="Owner")
    job = Job(owner_id=owner.id, research_question="Costed", status="completed")
    db_session.add(job)
    await db_session.flush()
    marker = _marker()
    by_job = _cost(job_id=job.id)
    by_model = _cost(model=f"model-{marker}")
    by_provider = _cost(provider=f"provider-{marker}")
    db_session.add_all([by_job, by_model, by_provider, _cost()])
    await db_session.flush()

    assert await _ids(db_session, _cost_records_query(str(job.id)[-8:])) == {by_job.id}
    assert await _ids(db_session, _cost_records_query(marker)) == {by_model.id, by_provider.id}


@pytest.mark.asyncio
async def test_the_expenditure_search_matches_the_spender(db_session: AsyncSession) -> None:
    marker = _marker()
    spender = await _user(db_session, name=f"Spender {marker}")
    other = await _user(db_session, name="Other spender")
    db_session.add_all(
        [_cost(user_id=spender.id), _cost(user_id=spender.id), _cost(user_id=other.id), _cost()]
    )
    await db_session.flush()

    rows = (await db_session.execute(_expenditure_by_user(marker))).all()

    assert [(user_id, cost) for user_id, _, _, cost in rows] == [(spender.id, 1.0)]


@pytest.mark.asyncio
async def test_the_settings_history_search_matches_setting_values_or_who(
    db_session: AsyncSession,
) -> None:
    marker = _marker()
    editor = await _user(db_session, name="Editor", email=f"editor-{marker}@search.test")
    by_editor = AdminSettingChange(changed_by=editor.id, setting="max_iterations")
    by_value = AdminSettingChange(setting="airgapped", old_value="false", new_value=marker)
    db_session.add_all([by_editor, by_value, AdminSettingChange(setting="max_file_size_mb")])
    await db_session.flush()

    assert await _ids(db_session, _history_query(marker)) == {by_editor.id, by_value.id}


@pytest.mark.asyncio
async def test_the_feedback_search_matches_message_or_sender_once_each(
    db_session: AsyncSession,
) -> None:
    marker = _marker()
    sender = await _user(db_session, name=f"Sender {marker}")
    from_sender = UserFeedback(user_id=sender.id, message="The page is slow to load")
    in_message = UserFeedback(user_id=None, message=f"A message that is about {marker}")
    in_both = UserFeedback(user_id=sender.id, message=f"Again a message about {marker}")
    db_session.add_all(
        [from_sender, in_message, in_both, UserFeedback(message="Unrelated message text")]
    )
    await db_session.flush()

    rows = (await db_session.execute(_feedback_query(marker))).all()

    assert sorted(str(row[0].id) for row in rows) == sorted(
        str(entry.id) for entry in (from_sender, in_message, in_both)
    )


@pytest.mark.asyncio
async def test_the_api_key_search_matches_key_or_owner_for_admins_and_own_keys_otherwise(
    db_session: AsyncSession,
) -> None:
    marker = _marker()
    owner = await _user(db_session, name="Owner", email=f"owner-{marker}@search.test")
    other = await _user(db_session, name="Other")
    owners_key = APIKey(user_id=owner.id, name="ci", key_hash=_marker())
    named_key = APIKey(user_id=other.id, name=f"script-{marker}", key_hash=_marker())
    db_session.add_all([owners_key, named_key, APIKey(user_id=other.id, name="x", key_hash="y")])
    await db_session.flush()

    assert await _ids(db_session, _api_keys_query(marker, None)) == {
        owners_key.id,
        named_key.id,
    }
    assert await _ids(db_session, _api_keys_query(marker, other.id)) == {named_key.id}


@pytest.mark.asyncio
async def test_the_jobs_list_searches_match_id_question_status_or_owner(
    db_session: AsyncSession,
) -> None:
    marker = _marker()
    owner = await _user(db_session, name=f"Owner {marker}")
    recipient = await _user(db_session, name="Recipient")
    by_question = Job(owner_id=owner.id, research_question="x" * 600 + marker.upper())
    by_owner = Job(owner_id=owner.id, research_question="Unrelated", status="failed")
    unshared = Job(owner_id=owner.id, research_question=marker)
    db_session.add_all([by_question, by_owner, unshared])
    await db_session.flush()
    db_session.add_all(
        JobShare(job_id=job.id, shared_with_user_id=recipient.id, permission_level="view")
        for job in (by_question, by_owner)
    )
    await db_session.flush()

    async def matching(statement: Select[tuple[UUID]]) -> set[UUID]:
        return set((await db_session.scalars(statement)).all())

    assert await matching(_owned_jobs(owner.id, marker)) == {by_question.id, unshared.id}
    assert await matching(_owned_jobs(owner.id, str(by_owner.id)[-12:])) == {by_owner.id}
    assert await matching(_owned_jobs(owner.id, "FAIL")) == {by_owner.id}
    assert await matching(_shared_jobs(recipient.id, marker)) == {by_question.id, by_owner.id}
    assert await matching(_shared_jobs(recipient.id, "")) == {by_question.id, by_owner.id}


SEARCHES_AND_INDEXES = [
    (lambda: _orphaned_jobs("needle"), {"ix_jobs_owner_id"}),
    (lambda: _owned_jobs(uuid4(), "needle"), {"ix_jobs_owner_id"}),
    (lambda: _shared_jobs(uuid4(), "needle"), {"ix_job_shares_shared_with_user_id"}),
    (
        lambda: admin_users_query("needle", "all"),
        {"ix_users_name_trgm", "ix_users_email_trgm"},
    ),
    (lambda: _cost_records_query("needle"), {"ix_cost_records_search_trgm"}),
    (
        lambda: _expenditure_by_user("needle"),
        {"ix_users_name_trgm", "ix_users_email_trgm", "ix_cost_records_user_id"},
    ),
    (
        lambda: _feedback_query("needle"),
        {"ix_user_feedback_message_trgm", "ix_users_name_trgm", "ix_users_email_trgm"},
    ),
    (
        lambda: _api_keys_query("needle", None),
        {"ix_api_keys_name_trgm", "ix_users_name_trgm", "ix_users_email_trgm"},
    ),
    (lambda: _api_keys_query("needle", uuid4()), {"ix_api_keys_user_id"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("search", "indexes"), SEARCHES_AND_INDEXES)
async def test_each_database_search_is_served_by_its_indexes(
    db_session: AsyncSession, search: Callable[[], Select[Any]], indexes: set[str]
) -> None:
    plan = await _plan(db_session, search())

    assert {index for index in indexes if index in plan} == indexes, plan
