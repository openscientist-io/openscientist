"""Who reads which dataset, and the registry's rules on path names, directories and versions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, Dataset, DatasetVersion, User
from openscientist.database.session import get_admin_session, thread_safe_user_session
from openscientist.datasets import (
    DatasetError,
    DatasetText,
    add_version,
    dataset_holders,
    dataset_rows,
    dataset_versions,
    dataset_view,
    delete_dataset,
    grant_dataset,
    grantable_users,
    register_dataset,
    revoke_dataset,
    suggested_slug,
    version_directories,
)
from openscientist.job_container.launcher_client import DatasetMeasureResponse


@dataclass(frozen=True)
class _People:
    admin: UUID
    alice: UUID
    bob: UUID


@pytest_asyncio.fixture
async def people(web_login: None, test_engine: AsyncEngine) -> AsyncIterator[_People]:
    """An admin and two users, whose datasets the test deletes when done."""
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        admin = User(email=f"admin-{uuid4().hex}@datasets.test", name="Admin")
        alice = User(email=f"alice-{uuid4().hex}@datasets.test", name="Alice")
        bob = User(email=f"bob-{uuid4().hex}@datasets.test", name="Bob")
        session.add_all([admin, alice, bob])
        await session.flush()
        session.add(Administrator(user_id=admin.id))
        await session.commit()
    yield _People(admin=admin.id, alice=alice.id, bob=bob.id)
    async with AsyncSession(test_engine) as session:
        await session.execute(delete(Dataset).where(Dataset.created_by == admin.id))
        await session.execute(delete(User).where(User.id.in_([admin.id, alice.id, bob.id])))
        await session.commit()


def _measure(key: str, size: int = 2048) -> DatasetMeasureResponse:
    return {"key": key, "size_bytes": size, "file_count": 3, "entries": ["atlas.h5ad", "raw/"]}


_TEXT = DatasetText(
    name="Mouse liver atlas",
    description="Single-cell RNA-seq of mouse hepatocytes.",
    agent_notes="Load with scanpy.",
)


async def _register(people: _People, slug: str, key: str) -> UUID:
    async with get_admin_session() as session:
        dataset = await register_dataset(
            session, slug=slug, text=_TEXT, measure=_measure(key), admin_id=people.admin
        )
    return dataset.id


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


@pytest.mark.asyncio
async def test_a_user_lists_and_opens_only_the_datasets_granted_to_them(people: _People) -> None:
    slug = _unique("atlas")
    dataset_id = await _register(people, slug, _unique("atlas-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, dataset_id, people.alice, people.admin)

    rows, total = await dataset_rows(people.alice, "", 0, 25)
    assert (total, [row.slug for row in rows]) == (1, [slug])
    assert await dataset_rows(people.bob, "", 0, 25) == ([], 0)

    assert await dataset_view(people.alice, slug) is not None
    assert await dataset_view(people.bob, slug) is None


@pytest.mark.asyncio
async def test_an_admin_lists_and_opens_every_live_dataset_without_a_grant(
    people: _People,
) -> None:
    slug = _unique("atlas")
    atlas = await _register(people, slug, _unique("atlas-v1"))
    gone_slug = _unique("gone")
    gone = await _register(people, gone_slug, _unique("gone-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)
        await grant_dataset(session, atlas, people.bob, people.admin)
        await delete_dataset(session, gone, people.admin)

    admin_rows = {row.slug: row for row in (await dataset_rows(people.admin, "", 0, 500))[0]}
    assert admin_rows[slug].users == 2 and gone_slug not in admin_rows
    alice_rows = {row.slug: row for row in (await dataset_rows(people.alice, "", 0, 500))[0]}
    assert alice_rows[slug].users == 1
    assert await dataset_view(people.admin, slug) is not None
    holders, total = await dataset_holders(people.admin, atlas, "", 0, 25)
    assert [holder.user_id for holder in holders] == [people.alice, people.bob]
    assert total == 2
    holders, total = await dataset_holders(people.alice, atlas, "", 0, 25)
    assert [holder.user_id for holder in holders] == [people.alice]
    assert total == 1


@pytest.mark.asyncio
async def test_the_access_lists_page_search_and_offer_only_users_without_access(
    people: _People,
) -> None:
    atlas = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)

    candidates, _ = await grantable_users(people.admin, atlas, "", 0, 100_000)
    offered = {candidate.user_id for candidate in candidates}
    assert people.bob in offered
    assert people.alice not in offered and people.admin not in offered

    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.bob, people.admin)
    holders, total = await dataset_holders(people.admin, atlas, "", 1, 1)
    assert ([holder.user_id for holder in holders], total) == ([people.bob], 2)
    holders, total = await dataset_holders(people.admin, atlas, "ALI", 0, 25)
    assert ([holder.user_id for holder in holders], total) == ([people.alice], 1)


@pytest.mark.asyncio
async def test_revoking_hides_the_dataset_again(people: _People) -> None:
    slug = _unique("atlas")
    dataset_id = await _register(people, slug, _unique("atlas-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, dataset_id, people.alice, people.admin)
    async with get_admin_session() as session:
        await revoke_dataset(session, dataset_id, people.alice)
    assert await dataset_view(people.alice, slug) is None


@pytest.mark.asyncio
async def test_a_deleted_dataset_is_hidden_from_its_users_and_admins(people: _People) -> None:
    slug = _unique("atlas")
    dataset_id = await _register(people, slug, _unique("atlas-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, dataset_id, people.alice, people.admin)
    async with get_admin_session() as session:
        await delete_dataset(session, dataset_id, people.admin)
    assert await dataset_view(people.alice, slug) is None
    assert await dataset_view(people.admin, slug) is None
    assert await dataset_rows(people.alice, "", 0, 25) == ([], 0)
    assert slug not in {row.slug for row in (await dataset_rows(people.admin, "", 0, 500))[0]}


@pytest.mark.asyncio
async def test_deleting_frees_the_path_name_and_directories(people: _People) -> None:
    slug = _unique("atlas")
    key = _unique("atlas-v1")
    first = await _register(people, slug, key)
    with pytest.raises(DatasetError, match="path name"):
        await _register(people, slug, _unique("other"))
    with pytest.raises(DatasetError, match="directory"):
        await _register(people, _unique("other"), key)
    async with get_admin_session() as session:
        await delete_dataset(session, first, people.admin)
    second = await _register(people, slug, key)
    assert second != first


@pytest.mark.parametrize(
    ("directory", "suggested"),
    [
        ("mouse-liver-atlas-2024", "mouse-liver-atlas"),
        ("UK_Biobank_2024_06", "uk-biobank"),
        ("gtex-v8", "gtex"),
        ("tcga-brca-v2-2025", "tcga-brca"),
        ("covid-19-cohort", "covid-19-cohort"),
        ("cohort-20241234", "cohort-20241234"),
        ("2024", "2024"),
    ],
)
def test_the_suggested_path_name_drops_a_trailing_year_or_version(
    directory: str, suggested: str
) -> None:
    """Every version of a dataset shares its path, so a year or version in the
    first directory's name would mislabel the later ones."""
    assert suggested_slug(directory) == suggested


@pytest.mark.asyncio
async def test_versions_count_up_and_users_keep_access_to_the_latest(people: _People) -> None:
    slug = _unique("atlas")
    first_key = _unique("atlas-v1")
    dataset_id = await _register(people, slug, first_key)
    async with get_admin_session() as session:
        await grant_dataset(session, dataset_id, people.alice, people.admin)
    async with get_admin_session() as session:
        number = await add_version(
            session, dataset_id, _measure(_unique("atlas-v2"), size=4096), people.admin
        )
    assert number == 2
    view = await dataset_view(people.alice, slug)
    assert view is not None
    assert view.latest.number == 2
    versions, total = await dataset_versions(people.alice, slug, 1, 1)
    assert ([version.number for version in versions], total) == ([1], 2)
    async with get_admin_session() as session:
        directories = await version_directories(session, [version.id for version in versions])
    assert directories == {versions[0].id: first_key}
    rows, _ = await dataset_rows(people.alice, "", 0, 25)
    assert [(row.version, row.size_bytes) for row in rows] == [(2, 4096)]


@pytest.mark.asyncio
async def test_a_deleted_dataset_takes_no_version_and_no_grant(people: _People) -> None:
    dataset_id = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    async with get_admin_session() as session:
        await delete_dataset(session, dataset_id, people.admin)
    async with get_admin_session() as session:
        with pytest.raises(DatasetError, match="deleted"):
            await add_version(session, dataset_id, _measure(_unique("atlas-v2")), people.admin)
    async with get_admin_session() as session:
        with pytest.raises(DatasetError, match="deleted"):
            await grant_dataset(session, dataset_id, people.alice, people.admin)


@pytest.mark.asyncio
async def test_a_user_session_never_reads_a_source_directory(people: _People) -> None:
    dataset_id = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, dataset_id, people.alice, people.admin)
    async with thread_safe_user_session(people.alice) as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(
                select(DatasetVersion.source_key).where(DatasetVersion.dataset_id == dataset_id)
            )


@pytest.mark.asyncio
async def test_a_user_session_cannot_grant_itself_a_dataset(people: _People) -> None:
    dataset_id = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    async with thread_safe_user_session(people.alice) as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(
                text("INSERT INTO dataset_grants (dataset_id, user_id) VALUES (:d, :u)"),
                {"d": dataset_id, "u": people.alice},
            )


@pytest.mark.asyncio
async def test_a_path_name_outside_the_pattern_is_refused_by_the_table(people: _People) -> None:
    async with get_admin_session() as session:
        with pytest.raises(DBAPIError, match="ck_datasets_slug"):
            await session.execute(
                insert(Dataset).values(
                    slug="../etc", name="Bad", description="Bad", created_by=people.admin
                )
            )
