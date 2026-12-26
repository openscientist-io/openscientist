"""Dataset grants constrain sharing and public visibility."""

from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.api.auth import get_current_user_from_api_key
from openscientist.api.endpoints.shares import router
from openscientist.database.models import DatasetVersion, Job, JobDataset, User
from openscientist.database.session import get_admin_session, get_session, thread_safe_user_session
from openscientist.datasets import delete_dataset, grant_dataset, revoke_dataset
from openscientist.share_service import create_or_update_share, set_job_public
from openscientist.webapp_components.components.dialogs import (
    _load_job_shares,
    _set_job_public_from_ui,
    _share_with_user,
)
from openscientist.webapp_components.share_routes import (
    get_current_user_from_session,
)
from openscientist.webapp_components.share_routes import (
    router as web_router,
)
from tests import test_datasets
from tests.test_datasets import _People
from tests.test_datasets_picked import _atlas_held_by_alice

people = test_datasets.people


async def job_with_dataset(people: _People, access: str, dataset: UUID | None) -> UUID:
    async with get_admin_session() as session:
        owner = await session.get(User, people.alice)
        assert owner is not None
        owner.is_approved = True
        job = Job(owner_id=people.alice, research_question="Dataset sharing", dataset_access=access)
        session.add(job)
        await session.flush()
        if dataset is not None:
            version = await session.scalar(
                select(DatasetVersion.id).where(DatasetVersion.dataset_id == dataset)
            )
            assert version is not None
            session.add(JobDataset(job_id=job.id, dataset_version_id=version))
        await session.commit()
        return job.id


async def recipient_email(recipient: UUID) -> str:
    async with get_admin_session() as session:
        email = await session.scalar(select(User.email).where(User.id == recipient))
    assert email is not None
    return email


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["picked", "all_granted"])
@pytest.mark.parametrize("recipient", ["granted", "missing", "admin", "empty"])
async def test_share_dataset_rules(people: _People, access: str, recipient: str) -> None:
    dataset = None if recipient == "empty" else await _atlas_held_by_alice(people)
    job = await job_with_dataset(people, access, dataset)
    recipient_id = people.admin if recipient == "admin" else people.bob
    if recipient == "granted":
        assert dataset is not None
        async with get_admin_session() as session:
            await grant_dataset(session, dataset, recipient_id, people.admin)
    email = await recipient_email(recipient_id)
    async with thread_safe_user_session(people.alice) as session:
        if access == "picked" and recipient == "missing":
            with pytest.raises(HTTPException) as refusal:
                await create_or_update_share(
                    session,
                    people.alice,
                    job_id=str(job),
                    shared_with_email=email,
                    permission_level="edit",
                    not_owned_detail="Owner only",
                )
            assert refusal.value.status_code == 400
            assert "Mouse liver atlas" in refusal.value.detail
        else:
            share, target = await create_or_update_share(
                session,
                people.alice,
                job_id=str(job),
                shared_with_email=email,
                permission_level="edit",
                not_owned_detail="Owner only",
            )
            assert share.job_id == job
            assert target.id == recipient_id
    success, message = await _share_with_user(str(job), email, "view", str(people.alice))
    assert success == (access != "picked" or recipient != "missing")
    if recipient == "missing":
        assert "Mouse liver atlas" in message
        if access == "all_granted":
            assert "chat questions run without" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["picked", "all_granted"])
@pytest.mark.parametrize("holds_dataset", [False, True])
async def test_public_dataset_rules(people: _People, access: str, holds_dataset: bool) -> None:
    dataset = await _atlas_held_by_alice(people) if holds_dataset else None
    job = await job_with_dataset(people, access, dataset)
    forbidden = access == "picked" and holds_dataset
    async with thread_safe_user_session(people.alice) as session:
        if forbidden:
            with pytest.raises(HTTPException) as refusal:
                await set_job_public(
                    session,
                    people.alice,
                    job_id=str(job),
                    is_public=True,
                    not_owned_detail="Owner only",
                )
            assert refusal.value.status_code == 400
            assert "dataset" in refusal.value.detail
        else:
            updated = await set_job_public(
                session,
                people.alice,
                job_id=str(job),
                is_public=True,
                not_owned_detail="Owner only",
            )
            assert updated.is_public
    success, message = await _set_job_public_from_ui(str(job), True, str(people.alice))
    assert success != forbidden
    if forbidden:
        assert "dataset" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("web", [False, True])
async def test_share_api_names_missing_datasets(people: _People, web: bool) -> None:
    dataset = await _atlas_held_by_alice(people)
    job = await job_with_dataset(people, "picked", dataset)
    async with get_admin_session() as session:
        owner = await session.get(User, people.alice)
    assert owner is not None

    async def current_user() -> User:
        return owner

    async def user_session() -> AsyncIterator[AsyncSession]:
        async with thread_safe_user_session(people.alice) as session:
            yield session

    app = FastAPI()
    app.include_router(web_router if web else router)
    app.dependency_overrides[
        get_current_user_from_session if web else get_current_user_from_api_key
    ] = current_user
    app.dependency_overrides[get_session] = user_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/web/shares/job/{job}" if web else "/shares",
            json={
                "job_id": str(job),
                "shared_with_email": await recipient_email(people.bob),
                "permission_level": "view",
            },
        )
    assert response.status_code == 400
    assert "Mouse liver atlas" in response.json()["detail"]


@pytest.mark.asyncio
async def test_share_list_marks_hidden_until_grant_returns(people: _People) -> None:
    dataset = await _atlas_held_by_alice(people)
    job = await job_with_dataset(people, "picked", dataset)
    async with get_admin_session() as session:
        await grant_dataset(session, dataset, people.bob, people.admin)
    assert (
        await _share_with_user(
            str(job), await recipient_email(people.bob), "edit", str(people.alice)
        )
    )[0]
    async with get_admin_session() as session:
        await revoke_dataset(session, dataset, people.bob)
    success, message = await _share_with_user(
        str(job), await recipient_email(people.bob), "view", str(people.alice)
    )
    assert not success
    assert "Mouse liver atlas" in message
    hidden = await _load_job_shares(str(job), str(people.alice), "", 0, 10)
    assert hidden.total == 1
    assert hidden.rows[0]["permission"] == "edit"
    assert hidden.rows[0]["dataset_notice"] == (
        "Hidden from them until they get access to Mouse liver atlas"
    )
    async with get_admin_session() as session:
        await grant_dataset(session, dataset, people.bob, people.admin)
    visible = await _load_job_shares(str(job), str(people.alice), "", 0, 10)
    assert visible.total == 1
    assert visible.rows[0]["dataset_notice"] == ""


@pytest.mark.asyncio
async def test_deleted_datasets_still_refuse_sharing(people: _People) -> None:
    dataset = await _atlas_held_by_alice(people)
    job = await job_with_dataset(people, "picked", dataset)
    async with get_admin_session() as session:
        await delete_dataset(session, dataset, people.admin)
    async with thread_safe_user_session(people.alice) as session:
        with pytest.raises(HTTPException) as refusal:
            await create_or_update_share(
                session,
                people.alice,
                job_id=str(job),
                shared_with_email=await recipient_email(people.bob),
                permission_level="view",
                not_owned_detail="Owner only",
            )
    assert "Mouse liver atlas" in refusal.value.detail
