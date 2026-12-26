from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.api.auth import get_current_user_from_api_key
from openscientist.api.router import api_router
from openscientist.database.models import (
    AdminSettings,
    Dataset,
    DatasetVersion,
    Job,
    JobDataset,
    User,
)
from openscientist.database.session import get_admin_session, get_session, thread_safe_user_session
from openscientist.datasets import (
    DatasetError,
    UnavailableDatasetsError,
    add_version,
    picked_dataset_ids,
    picker_datasets,
    record_job_datasets,
    revoke_dataset,
)
from tests import test_datasets
from tests.admin_row import reset_admin_settings_row
from tests.test_datasets import _measure, _People, _unique
from tests.test_datasets_picked import _atlas_held_by_alice
from tests.test_job_manager import _new_manager

people = test_datasets.people


@pytest_asyncio.fixture(autouse=True)
async def restore_rule(test_engine: AsyncEngine, people: _People) -> AsyncIterator[None]:
    async with get_admin_session() as session:
        await session.execute(
            update(User).where(User.id.in_([people.alice, people.bob])).values(is_approved=True)
        )
        await session.commit()
    yield
    await reset_admin_settings_row(test_engine)


async def _rule(value: str) -> None:
    async with get_admin_session() as session:
        await session.execute(update(AdminSettings).values(dataset_access=value))
        await session.commit()


async def _held(job_id: UUID) -> set[UUID]:
    async with get_admin_session() as session:
        return set(
            await session.scalars(
                select(DatasetVersion.dataset_id)
                .join(JobDataset, JobDataset.dataset_version_id == DatasetVersion.id)
                .where(JobDataset.job_id == job_id)
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["all_granted", "picked"])
async def test_creation_stores_current_rule(people: _People, tmp_path: Path, rule: str) -> None:
    atlas = await _atlas_held_by_alice(people)
    await _rule(rule)
    manager = _new_manager(tmp_path)
    job_id = uuid4()
    await manager.create_job(
        str(job_id),
        "Which cells are present?",
        [],
        owner_id=str(people.alice),
        auto_start=False,
        picked_datasets=[],
    )
    async with get_admin_session() as session:
        assert await session.scalar(select(Job.dataset_access).where(Job.id == job_id)) == rule
    assert await _held(job_id) == ({atlas} if rule == "all_granted" else set())


@pytest.mark.asyncio
async def test_picker_last_use_ignores_other_owners_and_sorts_unused_last(people: _People) -> None:
    atlas = await _atlas_held_by_alice(people)
    other = await _atlas_held_by_alice(people)
    now = datetime.now(UTC)
    async with get_admin_session() as session:
        own = Job(
            owner_id=people.alice, research_question="Own use", created_at=now - timedelta(days=2)
        )
        foreign = Job(owner_id=people.admin, research_question="Other use", created_at=now)
        session.add_all([own, foreign])
        await session.commit()
    await record_job_datasets(own.id, people.alice, [atlas])
    await record_job_datasets(foreign.id, people.admin, [other])
    rows, total = await picker_datasets(people.alice, "", 0, 10)
    assert total == 2
    assert [row.id for row in rows] == [atlas, other]
    assert rows[0].last_used == own.created_at
    assert rows[1].last_used is None
    rows, total = await picker_datasets(people.alice, "", 0, 10, picked=[other])
    assert total == 1
    assert [row.id for row in rows] == [other]
    assert await picker_datasets(people.bob, "", 0, 10) == ([], 0)
    async with get_admin_session() as session:
        await session.execute(update(Dataset).where(Dataset.id == atlas).values(name="Zebra"))
        await session.execute(update(Dataset).where(Dataset.id == other).values(name="Alpha"))
        await session.commit()
        await add_version(session, atlas, _measure(_unique("atlas-v2"), 9999), people.admin)
    rows, _ = await picker_datasets(people.alice, "", 0, 10, sort="name")
    assert [row.id for row in rows] == [other, atlas]
    rows, _ = await picker_datasets(people.alice, "", 0, 10, sort="size")
    assert [row.id for row in rows] == [atlas, other]
    assert rows[0].version == 2
    rows, total = await picker_datasets(people.alice, "hepatocytes", 1, 1)
    assert total == 2
    assert [row.id for row in rows] == [other]
    rows, total = await picker_datasets(people.alice, "zebra", 0, 10)
    assert total == 1
    assert [row.id for row in rows] == [atlas]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule", "selection", "expected"),
    [
        ("picked", "visible", 201),
        ("picked", "absent", 201),
        ("picked", "empty", 201),
        ("picked", "unknown", 400),
        ("picked", "invisible", 400),
        ("all_granted", "visible", 400),
        ("all_granted", "empty", 400),
        ("all_granted", "null", 400),
        ("all_granted", "absent", 201),
    ],
)
async def test_api_dataset_selection(
    people: _People, tmp_path: Path, rule: str, selection: str, expected: int
) -> None:
    atlas = await _atlas_held_by_alice(people)
    await _rule(rule)
    async with get_admin_session() as session:
        slug = await session.scalar(select(Dataset.slug).where(Dataset.id == atlas))
        user = await session.get(User, people.bob if selection == "invisible" else people.alice)
    assert user is not None
    assert slug is not None
    app = FastAPI()

    async def current_user() -> User:
        return user

    async def current_session() -> AsyncIterator[AsyncSession]:
        async with thread_safe_user_session(user.id) as session:
            yield session

    app.dependency_overrides[get_current_user_from_api_key] = current_user
    app.dependency_overrides[get_session] = current_session
    app.include_router(api_router)
    payload: dict[str, object] = {"research_question": "Which cells are present?"}
    if selection != "absent":
        payload["datasets"] = (
            None
            if selection == "null"
            else []
            if selection == "empty"
            else ["unknown-atlas"]
            if selection == "unknown"
            else [slug]
        )
    manager = _new_manager(tmp_path)
    with (
        patch("openscientist.api.endpoints.jobs._get_job_manager", return_value=manager),
        patch.object(manager, "start_job"),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/jobs", json=payload)
    assert response.status_code == expected, response.text
    if expected == 201:
        job_id = UUID(response.json()["id"])
        assert await _held(job_id) == (
            {atlas} if selection == "visible" or rule == "all_granted" else set()
        )
    elif selection in {"unknown", "invisible"}:
        assert ("unknown-atlas" if selection == "unknown" else slug) in response.text


@pytest.mark.asyncio
async def test_api_names_a_slug_revoked_after_resolution(people: _People, tmp_path: Path) -> None:
    atlas = await _atlas_held_by_alice(people)
    await _rule("picked")
    async with get_admin_session() as session:
        slug = await session.scalar(select(Dataset.slug).where(Dataset.id == atlas))
    assert slug is not None

    async def resolve_then_revoke(user_id: UUID, slugs: list[str]) -> list[UUID]:
        identifiers = await picked_dataset_ids(user_id, slugs)
        async with get_admin_session() as session:
            await revoke_dataset(session, atlas, user_id)
        return identifiers

    manager = _new_manager(tmp_path)
    job_id = uuid4()
    with (
        patch("openscientist.job_manager.picked_dataset_ids", resolve_then_revoke),
        pytest.raises(DatasetError, match=slug),
    ):
        await manager.create_job(
            str(job_id),
            "Which cells are present?",
            [],
            owner_id=str(people.alice),
            auto_start=False,
            dataset_slugs=[slug, slug],
        )
    async with get_admin_session() as session:
        assert await session.get(Job, job_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("picked", [True, False])
async def test_records_only_picked_datasets(people: _People, picked: bool) -> None:
    atlas = await _atlas_held_by_alice(people)
    await _atlas_held_by_alice(people)
    async with get_admin_session() as session:
        job = Job(
            owner_id=people.alice, research_question="Dataset selection", dataset_access="picked"
        )
        session.add(job)
        await session.commit()
    await record_job_datasets(job.id, people.alice, [atlas] if picked else [])
    async with get_admin_session() as session:
        rows = list(await session.scalars(select(JobDataset).where(JobDataset.job_id == job.id)))
    assert len(rows) == int(picked)
    assert await _held(job.id) == ({atlas} if picked else set())


@pytest.mark.asyncio
async def test_invisible_pick_refuses_without_recording(people: _People) -> None:
    atlas = await _atlas_held_by_alice(people)
    async with get_admin_session() as session:
        job = Job(
            owner_id=people.bob, research_question="Invisible dataset", dataset_access="picked"
        )
        session.add(job)
        await session.commit()
    with pytest.raises(UnavailableDatasetsError, match="no longer available") as refusal:
        await record_job_datasets(job.id, people.bob, [atlas])
    assert refusal.value.dataset_ids == {atlas}
    with pytest.raises(DatasetError, match="dataset"):
        await record_job_datasets(job.id, people.bob, [uuid4()])
    async with get_admin_session() as session:
        assert await session.scalar(select(JobDataset).where(JobDataset.job_id == job.id)) is None
