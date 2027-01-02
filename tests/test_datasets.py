"""Who reads which dataset, and the registry's rules on path names, directories and versions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import (
    Administrator,
    Dataset,
    DatasetVersion,
    Job,
    JobDataset,
    User,
)
from openscientist.database.models.dataset import (
    AGENT_NOTES_MAX_LENGTH,
    DESCRIPTION_MAX_LENGTH,
    NAME_MAX_LENGTH,
)
from openscientist.database.session import get_admin_session, thread_safe_user_session
from openscientist.datasets import (
    DatasetError,
    DatasetText,
    add_version,
    dataset_holders,
    dataset_rows,
    dataset_skill_document,
    dataset_versions,
    dataset_view,
    delete_dataset,
    grant_dataset,
    grantable_users,
    job_dataset_rows,
    record_job_datasets,
    register_dataset,
    revoke_dataset,
    run_datasets,
    still_visible,
    suggested_slug,
    update_dataset,
    version_directories,
)
from openscientist.job_container.launcher_client import DatasetMeasureResponse
from openscientist.webapp_components.pages.job_detail.common import load_job_dataset_page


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
        await session.execute(delete(Job).where(Job.owner_id.in_([admin.id, alice.id, bob.id])))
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


async def _job_of(owner: UUID) -> UUID:
    """A new job of ``owner`` with the datasets it is created with."""
    async with get_admin_session() as session:
        job = Job(owner_id=owner, research_question="Which genes drive fibrosis?")
        session.add(job)
        await session.commit()
    await record_job_datasets(job.id, owner)
    return job.id


@pytest.mark.asyncio
async def test_a_new_job_gets_the_latest_version_of_each_dataset_its_owner_holds(
    people: _People,
) -> None:
    atlas = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    newer_key = _unique("atlas-v2")
    async with get_admin_session() as session:
        await add_version(session, atlas, _measure(newer_key), people.admin)
    cohort = await _register(people, _unique("cohort"), _unique("cohort-v1"))
    gone = await _register(people, _unique("gone"), _unique("gone-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)
        await grant_dataset(session, gone, people.alice, people.admin)
        await grant_dataset(session, cohort, people.bob, people.admin)
        await delete_dataset(session, gone, people.admin)

    job = await _job_of(people.alice)

    mounted = await run_datasets(str(job), people.alice)
    assert [(dataset.dataset_id, dataset.key) for dataset, _ in mounted] == [(atlas, newer_key)]
    assert "version 2" in mounted[0][1].content
    # An edit-share chat turn by a user without the grant runs without it.
    assert await run_datasets(str(job), people.bob) == []
    assert await run_datasets(str(job), None) == []


@pytest.mark.asyncio
async def test_a_removed_grant_or_dataset_leaves_the_runs_of_existing_jobs(
    people: _People,
) -> None:
    atlas = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    cohort = await _register(people, _unique("cohort"), _unique("cohort-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)
        await grant_dataset(session, cohort, people.alice, people.admin)
    job = await _job_of(people.alice)
    mounted = tuple(dataset for dataset, _ in await run_datasets(str(job), people.alice))
    assert {dataset.dataset_id for dataset in mounted} == {atlas, cohort}

    async with get_admin_session() as session:
        await revoke_dataset(session, atlas, people.alice)
    assert [dataset.dataset_id for dataset in await still_visible(mounted, people.alice)] == [
        cohort
    ]
    async with get_admin_session() as session:
        await delete_dataset(session, cohort, people.admin)
    assert await still_visible(mounted, people.alice) == ()
    assert await run_datasets(str(job), people.alice) == []


@pytest.mark.asyncio
async def test_a_job_lists_the_versions_it_uses_that_the_viewer_sees(people: _People) -> None:
    atlas_slug = _unique("atlas")
    atlas = await _register(people, atlas_slug, _unique("atlas-v1"))
    cohort = await _register(people, _unique("cohort"), _unique("cohort-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)
        await grant_dataset(session, cohort, people.alice, people.admin)
    job = await _job_of(people.alice)
    async with get_admin_session() as session:
        await add_version(session, atlas, _measure(_unique("atlas-v2")), people.admin)

    rows, total = await job_dataset_rows(people.alice, job, 0, 10)
    assert total == 2
    assert [(row.slug, row.version, row.latest) for row in rows if row.slug == atlas_slug] == [
        (atlas_slug, 1, 2)
    ]

    async with get_admin_session() as session:
        await revoke_dataset(session, cohort, people.alice)
    rows, total = await job_dataset_rows(people.alice, job, 0, 10)
    assert ([row.slug for row in rows], total) == ([atlas_slug], 1)
    assert await job_dataset_rows(people.bob, job, 0, 10) == ([], 0)


@pytest.mark.asyncio
async def test_a_job_page_names_the_version_only_when_a_newer_one_exists(
    people: _People,
) -> None:
    atlas_slug = _unique("atlas")
    cohort_slug = _unique("cohort")
    atlas = await _register(people, atlas_slug, _unique("atlas-v1"))
    cohort = await _register(people, cohort_slug, _unique("cohort-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)
        await grant_dataset(session, cohort, people.alice, people.admin)
    job = await _job_of(people.alice)
    async with get_admin_session() as session:
        await add_version(session, atlas, _measure(_unique("atlas-v2")), people.admin)

    page = await load_job_dataset_page(str(job), str(people.alice), "", 0, 10)
    shown = {row["slug"]: (row["label"], row["title"]) for row in page.rows}
    assert shown == {
        atlas_slug: (
            "Mouse liver atlas, version 1",
            f"Version 1, read-only at /datasets/{atlas_slug}",
        ),
        cohort_slug: ("Mouse liver atlas", f"Version 1, read-only at /datasets/{cohort_slug}"),
    }


@pytest.mark.asyncio
async def test_a_job_page_shows_each_dataset_with_the_icon_of_its_kind(people: _People) -> None:
    slugs = {kind: _unique(kind or "upload") for kind in ("genome", "ontology", "files", None)}
    for kind, slug in slugs.items():
        dataset = await _register(people, slug, _unique(f"{slug}-v1"))
        async with get_admin_session() as session:
            await session.execute(update(Dataset).where(Dataset.id == dataset).values(kind=kind))
            await grant_dataset(session, dataset, people.alice, people.admin)
    job = await _job_of(people.alice)

    page = await load_job_dataset_page(str(job), str(people.alice), "", 0, 10)
    icons = {row["slug"]: row["icon"] for row in page.rows}
    assert icons == {
        slugs["genome"]: "sym_o_genetics",
        slugs["ontology"]: "account_tree",
        slugs["files"]: "table_chart",
        slugs[None]: "dataset",
    }


@pytest.mark.asyncio
async def test_a_user_reads_the_datasets_of_only_the_jobs_they_see(people: _People) -> None:
    atlas = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)
    job = await _job_of(people.alice)

    async with thread_safe_user_session(people.alice) as session:
        assert len((await session.scalars(select(JobDataset.id))).all()) == 1
    async with thread_safe_user_session(people.bob) as session:
        assert (await session.scalars(select(JobDataset.id))).all() == []
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(insert(JobDataset).values(job_id=job, dataset_version_id=uuid4()))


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
async def test_an_admin_lists_opens_and_uses_every_live_dataset_without_a_grant(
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

    job = await _job_of(people.admin)
    mounted = {dataset.dataset_id for dataset, _ in await run_datasets(str(job), people.admin)}
    assert atlas in mounted and gone not in mounted


@pytest.mark.asyncio
async def test_an_admin_keeps_a_revoked_dataset_until_losing_admin_rights(
    people: _People, test_engine: AsyncEngine
) -> None:
    atlas = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    cohort = await _register(people, _unique("cohort"), _unique("cohort-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.admin, people.admin)
        await grant_dataset(session, cohort, people.admin, people.admin)
    job = await _job_of(people.admin)
    mounted = tuple(
        dataset
        for dataset, _ in await run_datasets(str(job), people.admin)
        if dataset.dataset_id in (atlas, cohort)
    )
    assert {dataset.dataset_id for dataset in mounted} == {atlas, cohort}

    async with get_admin_session() as session:
        await revoke_dataset(session, atlas, people.admin)
    assert await still_visible(mounted, people.admin) == mounted

    async with AsyncSession(test_engine) as session:
        await session.execute(delete(Administrator).where(Administrator.user_id == people.admin))
        await session.commit()
    assert [dataset.dataset_id for dataset in await still_visible(mounted, people.admin)] == [
        cohort
    ]
    assert [dataset.dataset_id for dataset, _ in await run_datasets(str(job), people.admin)] == [
        cohort
    ]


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

    gone = await _register(people, _unique("gone"), _unique("gone-v1"))
    bob_email = (await dataset_holders(people.admin, atlas, "bob", 0, 1))[0][0].email
    candidates, total = await grantable_users(people.admin, gone, bob_email.upper(), 0, 25)
    assert ([candidate.user_id for candidate in candidates], total) == ([people.bob], 1)


@pytest.mark.asyncio
async def test_granting_twice_and_revoking_a_user_without_access_are_refused(
    people: _People,
) -> None:
    atlas = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)
    async with get_admin_session() as session:
        with pytest.raises(DatasetError, match="already has access"):
            await grant_dataset(session, atlas, people.alice, people.admin)
    async with get_admin_session() as session:
        with pytest.raises(DatasetError, match="no longer has access"):
            await revoke_dataset(session, atlas, people.bob)
    holders, total = await dataset_holders(people.admin, atlas, "", 0, 25)
    assert ([holder.user_id for holder in holders], total) == ([people.alice], 1)


@pytest.mark.asyncio
async def test_a_search_matches_the_description_too(people: _People) -> None:
    slug = _unique("atlas")
    marker = uuid4().hex
    async with get_admin_session() as session:
        await register_dataset(
            session,
            slug=slug,
            text=DatasetText(name="Atlas", description=f"Hepatocytes {marker}", agent_notes=""),
            measure=_measure(_unique("atlas-v1")),
            admin_id=people.admin,
        )
    rows, total = await dataset_rows(people.admin, marker.upper(), 0, 25)
    assert ([row.slug for row in rows], total) == ([slug], 1)


_TOO_LONG = {
    "name": "x" * (NAME_MAX_LENGTH + 1),
    "description": "x" * (DESCRIPTION_MAX_LENGTH + 1),
    "agent_notes": "x" * (AGENT_NOTES_MAX_LENGTH + 1),
}


@pytest.mark.parametrize(
    ("slug", "text", "refusal"),
    [
        ("Mouse Atlas", _TEXT, "path name"),
        ("atlas", DatasetText(name="  ", description="Cells", agent_notes=""), "name"),
        ("atlas", DatasetText(name=_TOO_LONG["name"], description="Cells", agent_notes=""), "name"),
        ("atlas", DatasetText(name="Atlas", description=" ", agent_notes=""), "description"),
        (
            "atlas",
            DatasetText(name="Atlas", description=_TOO_LONG["description"], agent_notes=""),
            "description",
        ),
        (
            "atlas",
            DatasetText(name="Atlas", description="Cells", agent_notes=_TOO_LONG["agent_notes"]),
            "notes for the agent",
        ),
    ],
)
@pytest.mark.asyncio
async def test_registering_refuses_a_bad_path_name_or_text(
    people: _People, slug: str, text: DatasetText, refusal: str
) -> None:
    key = _unique("atlas-v1")
    async with get_admin_session() as session:
        with pytest.raises(DatasetError, match=refusal):
            await register_dataset(
                session, slug=slug, text=text, measure=_measure(key), admin_id=people.admin
            )
        held = await session.scalar(
            select(DatasetVersion.id).where(DatasetVersion.source_key == key)
        )
    assert held is None


@pytest.mark.asyncio
async def test_editing_saves_the_trimmed_text_and_refuses_an_empty_name(people: _People) -> None:
    slug = _unique("atlas")
    atlas = await _register(people, slug, _unique("atlas-v1"))
    async with get_admin_session() as session:
        await update_dataset(
            session,
            atlas,
            DatasetText(
                name="  Liver atlas ", description=" Hepatocytes. ", agent_notes="Use h5py"
            ),
        )
    async with get_admin_session() as session:
        with pytest.raises(DatasetError, match="name"):
            await update_dataset(
                session, atlas, DatasetText(name="", description="Cells", agent_notes="")
            )
    view = await dataset_view(people.admin, slug)
    assert view is not None
    assert (view.name, view.description, view.agent_notes) == (
        "Liver atlas",
        "Hepatocytes.",
        "Use h5py",
    )


@pytest.mark.asyncio
async def test_a_directory_another_version_holds_cannot_become_a_version(people: _People) -> None:
    key = _unique("atlas-v1")
    await _register(people, _unique("atlas"), key)
    other = await _register(people, _unique("other"), _unique("other-v1"))
    async with get_admin_session() as session:
        with pytest.raises(DatasetError, match="directory"):
            await add_version(session, other, _measure(key), people.admin)
    rows, _ = await dataset_rows(people.admin, "", 0, 500)
    assert {row.id: row.version for row in rows}[other] == 1


@pytest.mark.asyncio
async def test_the_skill_points_the_agent_at_the_mounted_files_and_notes(people: _People) -> None:
    slug = _unique("atlas")
    atlas = await _register(people, slug, _unique("atlas-v1"))
    async with get_admin_session() as session:
        await add_version(
            session, atlas, _measure(_unique("atlas-v2"), size=4_200_000), people.admin
        )
    view = await dataset_view(people.admin, slug)
    assert view is not None
    skill = dataset_skill_document(view)
    assert f"Mounted read-only at `/datasets/{slug}`, version 2 registered" in skill
    assert "4.0 MB in 3 files." in skill
    assert "Load with scanpy." in skill
    assert f"- `/datasets/{slug}/atlas.h5ad`" in skill
    assert f"- `/datasets/{slug}/raw/`" in skill
    assert _TEXT.description in skill


@pytest.mark.asyncio
async def test_a_skill_without_notes_or_entries_has_no_empty_sections(people: _People) -> None:
    slug = _unique("atlas")
    async with get_admin_session() as session:
        await register_dataset(
            session,
            slug=slug,
            text=DatasetText(name="Atlas", description="Cells", agent_notes="  "),
            measure={"key": _unique("atlas-v1"), "size_bytes": 10, "file_count": 0, "entries": []},
            admin_id=people.admin,
        )
    view = await dataset_view(people.admin, slug)
    assert view is not None
    skill = dataset_skill_document(view)
    assert "Top-level entries" not in skill
    assert skill.rstrip().endswith("does not have it mounted.")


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
