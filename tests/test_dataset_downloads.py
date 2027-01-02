"""Catalog downloads: the request row, the watcher and the registration of a
finished download, along the web column of the catalog state table."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import dataset_downloads
from openscientist.database.models import (
    Administrator,
    Dataset,
    DatasetDownload,
    DatasetGrant,
    DatasetVersion,
    User,
)
from openscientist.database.session import get_admin_session, thread_safe_user_session
from openscientist.dataset_downloads import (
    DEADLINE_ERROR,
    RESTART_ERROR,
    CatalogRow,
    catalog_rows,
    register_present_entry,
    request_download,
    resume_downloads,
    start_watcher,
    watch_download,
)
from openscientist.datasets import (
    DatasetError,
    DatasetText,
    delete_dataset,
    register_catalog_entry,
    register_dataset,
)
from openscientist.job_container.launcher_client import (
    CatalogEntry,
    DatasetMeasureResponse,
    LauncherNotFoundError,
    LauncherUnavailableError,
)
from openscientist.settings import get_settings
from tests.fake_catalog import FakeCatalog, catalog_entry


@pytest_asyncio.fixture
async def admin(web_login: None, test_engine: AsyncEngine) -> AsyncIterator[UUID]:
    """An admin, whose downloads and datasets the test deletes when done."""
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        user = User(email=f"admin-{uuid4().hex}@catalog.test", name="Admin", is_approved=True)
        session.add(user)
        await session.flush()
        session.add(Administrator(user_id=user.id))
        await session.commit()
    yield user.id
    async with AsyncSession(test_engine) as session:
        await session.execute(
            delete(DatasetDownload).where(DatasetDownload.requested_by == user.id)
        )
        await session.execute(delete(Dataset).where(Dataset.created_by == user.id))
        await session.execute(delete(User).where(User.id == user.id))
        await session.commit()


@pytest.fixture(autouse=True)
def quick_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dataset_downloads, "POLL_SECONDS", 0.02)


def _launcher(monkeypatch: pytest.MonkeyPatch, *entries: CatalogEntry) -> FakeCatalog:
    fake = FakeCatalog(*entries)
    monkeypatch.setattr(dataset_downloads, "LauncherClient", fake)
    return fake


async def _request(key: str, admin: UUID) -> UUID:
    async with get_admin_session() as session:
        return await request_download(session, key, admin)


async def _download(download_id: UUID) -> DatasetDownload:
    async with get_admin_session() as session:
        found = await session.get(DatasetDownload, download_id)
    assert found is not None
    return found


async def _settled(download_id: UUID) -> DatasetDownload:
    """The download once its watcher moved it out of ``running``."""
    deadline = time.monotonic() + 10
    while True:
        found = await _download(download_id)
        if found.state != "running":
            return found
        assert time.monotonic() < deadline, "the watcher never settled the download"
        await asyncio.sleep(0.02)


async def _rows_for(key: str) -> list[DatasetDownload]:
    async with get_admin_session() as session:
        return list(
            await session.scalars(select(DatasetDownload).where(DatasetDownload.catalog_key == key))
        )


async def _running_row(
    entry: CatalogEntry, admin: UUID, *, watch_for: timedelta = timedelta(hours=1)
) -> UUID:
    """A ``running`` row left by an earlier web process, watched for ``watch_for`` more."""
    async with get_admin_session() as session:
        row = DatasetDownload(
            catalog_key=entry["key"],
            slug=entry["slug"],
            requested_by=admin,
            watch_until=datetime.now(UTC) + watch_for,
        )
        session.add(row)
        await session.commit()
    return row.id


async def _catalog_rows(admin: UUID) -> list[CatalogRow]:
    async with get_admin_session() as session:
        return await catalog_rows(session, admin)


async def _live_dataset(slug: str) -> Dataset | None:
    async with get_admin_session() as session:
        dataset: Dataset | None = await session.scalar(
            select(Dataset).where(Dataset.slug == slug, Dataset.deleted_at.is_(None))
        )
    return dataset


async def _versions(dataset_id: UUID) -> list[DatasetVersion]:
    async with get_admin_session() as session:
        return list(
            await session.scalars(
                select(DatasetVersion)
                .where(DatasetVersion.dataset_id == dataset_id)
                .order_by(DatasetVersion.number)
            )
        )


async def _register_by_hand(slug: str, key: str, admin: UUID) -> UUID:
    async with get_admin_session() as session:
        dataset = await register_dataset(
            session,
            slug=slug,
            text=DatasetText(name="Older MONDO", description="Diseases.", agent_notes=""),
            measure={"key": key, "size_bytes": 10, "file_count": 1, "entries": []},
            admin_id=admin,
        )
    return dataset.id


@pytest.mark.asyncio
async def test_a_finished_download_registers_a_new_dataset_with_no_grants(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry()
    launcher = _launcher(monkeypatch, entry)
    launcher.lifetime_seconds = 7200
    requested = datetime.now(UTC)
    download_id = await _request(entry["key"], admin)
    assert launcher.downloads == [entry["key"]]
    running = await _download(download_id)
    assert running.state == "running"
    watched = (running.watch_until - requested).total_seconds()
    assert 7200 + dataset_downloads.WATCH_MARGIN_SECONDS <= watched < 7200 + 120

    launcher.move(entry["key"], "present")
    settled = await _settled(download_id)

    dataset = await _live_dataset(entry["slug"])
    assert dataset is not None
    assert (
        dataset.name,
        dataset.description,
        dataset.agent_notes,
        dataset.kind,
        dataset.created_by,
    ) == (entry["name"], entry["description"], entry["agent_notes"], "ontology", admin)
    [version] = await _versions(dataset.id)
    assert (version.source_key, version.size_bytes, version.number) == (
        entry["key"],
        431_517_230,
        1,
    )
    assert (settled.state, settled.dataset_version_id, settled.error) == (
        "registered",
        version.id,
        None,
    )
    assert settled.finished_at is not None
    async with get_admin_session() as session:
        grants = await session.scalar(
            select(func.count()).where(DatasetGrant.dataset_id == dataset.id)
        )
    assert grants == 0


@pytest.mark.asyncio
async def test_a_finished_download_becomes_the_next_version_of_the_live_dataset_with_its_slug(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    older = await _register_by_hand(entry["slug"], f"older-{uuid4().hex[:8]}", admin)
    _launcher(monkeypatch, entry)
    download_id = await _running_row(entry, admin)

    await watch_download(download_id)

    first, second = await _versions(older)
    assert (second.number, second.source_key) == (2, entry["key"])
    settled = await _download(download_id)
    assert (settled.state, settled.dataset_version_id) == ("registered", second.id)
    dataset = await _live_dataset(entry["slug"])
    assert dataset is not None
    assert (dataset.name, dataset.kind) == ("Older MONDO", "ontology")


@pytest.mark.asyncio
async def test_a_key_already_registered_marks_the_row_registered_and_adds_nothing(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    other_slug = f"by-hand-{uuid4().hex[:8]}"
    held = await _register_by_hand(other_slug, entry["key"], admin)
    _launcher(monkeypatch, entry)
    download_id = await _running_row(entry, admin)

    await watch_download(download_id)

    [version] = await _versions(held)
    settled = await _download(download_id)
    assert (settled.state, settled.dataset_version_id) == ("registered", version.id)
    assert await _live_dataset(entry["slug"]) is None


@pytest.mark.parametrize(
    ("state", "error", "told"),
    [
        ("failed", "sha256 mismatch for mondo.owl", "sha256 mismatch for mondo.owl"),
        ("absent", None, RESTART_ERROR),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_or_vanished_download_fails_the_row_and_offers_download_again(
    admin: UUID,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    error: str | None,
    told: str,
) -> None:
    entry = catalog_entry()
    launcher = _launcher(monkeypatch, entry)
    download_id = await _request(entry["key"], admin)
    launcher.move(entry["key"], "failed" if state == "failed" else "absent", error=error)

    settled = await _settled(download_id)

    assert (settled.state, settled.error, settled.dataset_version_id) == ("failed", told, None)
    assert settled.finished_at is not None
    assert await _live_dataset(entry["slug"]) is None
    [row] = await _catalog_rows(admin)
    assert row.action == "download"


@pytest.mark.asyncio
async def test_the_watcher_fails_the_row_once_its_deadline_passes(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry()
    launcher = _launcher(monkeypatch, entry)
    launcher.outage = LauncherUnavailableError("unavailable", "the launcher is gone")
    download_id = await _running_row(entry, admin, watch_for=timedelta(seconds=0.3))

    await watch_download(download_id)

    settled = await _download(download_id)
    assert (settled.state, settled.error) == ("failed", DEADLINE_ERROR)
    assert settled.finished_at is not None
    assert settled.finished_at >= settled.watch_until


@pytest.mark.asyncio
async def test_a_resumed_watcher_keeps_the_deadline_of_the_request(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="downloading")
    _launcher(monkeypatch, entry)
    download_id = await _running_row(entry, admin, watch_for=-timedelta(seconds=1))

    await watch_download(download_id)

    settled = await _download(download_id)
    assert (settled.state, settled.error) == ("failed", DEADLINE_ERROR)


@pytest.mark.asyncio
async def test_web_startup_resumes_a_watcher_per_running_row(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished = catalog_entry(state="present")
    running = catalog_entry(state="downloading")
    launcher = _launcher(monkeypatch, finished, running)
    finished_id = await _running_row(finished, admin)
    running_id = await _running_row(running, admin)

    await resume_downloads()

    assert (await _settled(finished_id)).state == "registered"
    assert (await _download(running_id)).state == "running"
    launcher.move(running["key"], "present")
    assert (await _settled(running_id)).state == "registered"


@pytest.mark.asyncio
async def test_two_watchers_of_one_row_register_it_once(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    _launcher(monkeypatch, entry)
    download_id = await _running_row(entry, admin)

    await asyncio.gather(watch_download(download_id), watch_download(download_id))

    dataset = await _live_dataset(entry["slug"])
    assert dataset is not None
    [version] = await _versions(dataset.id)
    settled = await _download(download_id)
    assert (settled.state, settled.dataset_version_id) == ("registered", version.id)


@pytest.mark.asyncio
async def test_registration_runs_after_the_requester_loses_admin_rights_and_under_air_gap(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry()
    launcher = _launcher(monkeypatch, entry)
    download_id = await _request(entry["key"], admin)
    async with get_admin_session() as session:
        await session.execute(delete(Administrator).where(Administrator.user_id == admin))
        await session.commit()
    monkeypatch.setenv("OPENSCIENTIST_AIRGAPPED", "true")
    get_settings.cache_clear()
    try:
        launcher.move(entry["key"], "present")
        settled = await _settled(download_id)
    finally:
        get_settings.cache_clear()

    assert settled.state == "registered"
    dataset = await _live_dataset(entry["slug"])
    assert dataset is not None and dataset.created_by == admin


@pytest.mark.parametrize(
    ("state", "told"),
    [
        ("downloading", "is already downloading"),
        ("present", "is already downloaded"),
    ],
)
@pytest.mark.asyncio
async def test_a_download_the_launcher_refuses_as_busy_leaves_no_row(
    admin: UUID, monkeypatch: pytest.MonkeyPatch, state: str, told: str
) -> None:
    entry = catalog_entry(state="downloading" if state == "downloading" else "present")
    launcher = _launcher(monkeypatch, entry)
    with pytest.raises(DatasetError, match=told):
        await _request(entry["key"], admin)
    assert launcher.downloads == []
    assert await _rows_for(entry["key"]) == []


@pytest.mark.asyncio
async def test_a_download_short_of_space_says_what_it_needs_and_leaves_no_row(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry()
    launcher = _launcher(monkeypatch, entry)
    launcher.free_bytes = 1_000_000
    with pytest.raises(DatasetError) as refused:
        await _request(entry["key"], admin)
    assert str(refused.value) == (
        "Not enough free space for MONDO disease ontology. It needs 667.6 MB "
        "plus the launcher's reserve, and 976.6 KB is free."
    )
    assert await _rows_for(entry["key"]) == []


@pytest.mark.asyncio
async def test_a_download_is_refused_under_air_gap_and_without_a_catalog(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry()
    launcher = _launcher(monkeypatch, entry)
    monkeypatch.setenv("OPENSCIENTIST_AIRGAPPED", "true")
    get_settings.cache_clear()
    try:
        with pytest.raises(DatasetError, match="air-gap"):
            await _request(entry["key"], admin)
    finally:
        monkeypatch.delenv("OPENSCIENTIST_AIRGAPPED")
        get_settings.cache_clear()
    launcher.available = False
    with pytest.raises(DatasetError, match="no catalog"):
        await _request(entry["key"], admin)
    assert launcher.downloads == []
    assert await _rows_for(entry["key"]) == []


@pytest.mark.asyncio
async def test_a_second_request_while_a_row_runs_is_refused(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry()
    _launcher(monkeypatch, entry)
    await _running_row(entry, admin)
    with pytest.raises(DatasetError, match="already running"):
        await _request(entry["key"], admin)
    assert len(await _rows_for(entry["key"])) == 1


@pytest.mark.asyncio
async def test_register_after_a_deletion_registers_a_new_dataset_like_a_finished_download(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    deleted = await _register_by_hand(entry["slug"], entry["key"], admin)
    async with get_admin_session() as session:
        await delete_dataset(session, deleted, admin)
    _launcher(monkeypatch, entry)
    [row] = await _catalog_rows(admin)
    assert row.action == "register"

    async with get_admin_session() as session:
        registration = await register_present_entry(session, entry["key"], admin)

    dataset = await _live_dataset(entry["slug"])
    assert dataset is not None and dataset.id != deleted
    assert dataset.name == entry["name"]
    [version] = await _versions(dataset.id)
    assert (registration.version_id, registration.added) == (version.id, True)
    assert await _rows_for(entry["key"]) == []
    [row] = await _catalog_rows(admin)
    assert row.action == "registered"


@pytest.mark.asyncio
async def test_the_dialog_rows_offer_each_action_by_state(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = catalog_entry("Absent")
    downloading = catalog_entry("Downloading", state="downloading")
    failed = catalog_entry("Failed", state="failed")
    present = catalog_entry("Present", state="present")
    held = catalog_entry("Held", state="present")
    waiting = catalog_entry("Waiting")
    finished = catalog_entry("Finished", state="present")
    launcher = _launcher(monkeypatch, absent, downloading, failed, present, held, waiting, finished)
    launcher.move(downloading["key"], "downloading", received_bytes=1024)
    launcher.move(failed["key"], "failed", error="connection refused")
    await _register_by_hand(held["slug"], held["key"], admin)
    await _running_row(waiting, admin)
    await _running_row(finished, admin)

    rows = {row.name: row for row in await _catalog_rows(admin)}

    assert {name: row.action for name, row in rows.items()} == {
        "Absent": "download",
        "Downloading": "progress",
        "Failed": "download",
        "Present": "register",
        "Held": "registered",
        "Waiting": "progress",
        "Finished": "progress",
    }
    assert rows["Finished"].status == "Registering"
    assert rows["Downloading"].status == "1.0 KB of 243.4 MB"
    assert (rows["Failed"].status, rows["Failed"].error) == ("Failed", "connection refused")
    assert rows["Waiting"].status == "Requested"
    assert rows["Absent"].status == "Not downloaded"


@pytest.mark.asyncio
async def test_a_user_session_never_reads_downloads(
    admin: UUID, monkeypatch: pytest.MonkeyPatch, test_engine: AsyncEngine
) -> None:
    entry = catalog_entry()
    await _running_row(entry, admin)
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        user = User(email=f"user-{uuid4().hex}@catalog.test", name="User", is_approved=True)
        session.add(user)
        await session.commit()
    try:
        async with thread_safe_user_session(user.id) as session:
            seen = await session.scalar(
                select(func.count()).where(DatasetDownload.catalog_key == entry["key"])
            )
        async with thread_safe_user_session(admin) as session:
            admin_seen = await session.scalar(
                select(func.count()).where(DatasetDownload.catalog_key == entry["key"])
            )
            with pytest.raises(Exception, match="permission denied"):
                await session.execute(
                    update(DatasetDownload)
                    .where(DatasetDownload.catalog_key == entry["key"])
                    .values(state="failed")
                )
    finally:
        async with AsyncSession(test_engine) as session:
            await session.execute(delete(User).where(User.id == user.id))
            await session.commit()
    assert (seen, admin_seen) == (0, 1)


@pytest.mark.asyncio
async def test_a_key_the_catalog_lacks_or_an_entry_not_downloaded_is_refused(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = catalog_entry()
    _launcher(monkeypatch, absent)

    with pytest.raises(DatasetError, match="^The catalog has no entry hg19$"):
        await _request("hg19", admin)
    async with get_admin_session() as session:
        with pytest.raises(DatasetError, match="^The catalog has no entry hg19$"):
            await register_present_entry(session, "hg19", admin)
        with pytest.raises(DatasetError, match=f"^{absent['name']} is not downloaded$"):
            await register_present_entry(session, absent["key"], admin)
    assert await _rows_for("hg19") == []
    assert await _live_dataset(absent["slug"]) is None


@pytest.mark.asyncio
async def test_a_row_is_watched_once_however_often_its_watcher_starts(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="downloading")
    launcher = _launcher(monkeypatch, entry)
    download_id = await _running_row(entry, admin)
    watched: list[UUID] = []
    watch = dataset_downloads.watch_download

    async def counted(download: UUID) -> None:
        watched.append(download)
        await watch(download)

    monkeypatch.setattr(dataset_downloads, "watch_download", counted)

    start_watcher(download_id)
    start_watcher(download_id)
    launcher.move(entry["key"], "present")

    assert (await _settled(download_id)).state == "registered"
    assert watched == [download_id]


@pytest.mark.asyncio
async def test_a_watcher_leaves_a_row_another_watcher_settled(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="downloading")
    launcher = _launcher(monkeypatch, entry)
    download_id = await _running_row(entry, admin)
    watching = asyncio.create_task(watch_download(download_id))
    await asyncio.sleep(0.1)
    async with get_admin_session() as session:
        await session.execute(
            update(DatasetDownload)
            .where(DatasetDownload.id == download_id)
            .values(state="failed", error="settled elsewhere", finished_at=func.now())
        )
        await session.commit()

    await asyncio.wait_for(watching, timeout=10)
    launcher.move(entry["key"], "present")
    await watch_download(download_id)

    settled = await _download(download_id)
    assert (settled.state, settled.error) == ("failed", "settled elsewhere")
    assert launcher.measures == []
    assert await _live_dataset(entry["slug"]) is None


@pytest.mark.asyncio
async def test_a_key_the_catalog_stops_listing_fails_its_row(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = catalog_entry()
    unlisted = catalog_entry()
    _launcher(monkeypatch, listed)
    download_id = await _running_row(unlisted, admin)

    await watch_download(download_id)

    settled = await _download(download_id)
    assert (settled.state, settled.error) == (
        "failed",
        f"The catalog no longer lists {unlisted['key']}",
    )


@pytest.mark.asyncio
async def test_a_download_gone_from_the_source_before_its_measure_fails_its_row(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    launcher = _launcher(monkeypatch, entry)
    launcher.measure_outage = LauncherNotFoundError("not_found", "no such source")
    download_id = await _running_row(entry, admin)

    await watch_download(download_id)

    settled = await _download(download_id)
    assert (settled.state, settled.error) == (
        "failed",
        f"{entry['key']} is no longer in the dataset source",
    )
    assert await _live_dataset(entry["slug"]) is None


@pytest.mark.asyncio
async def test_a_measure_the_launcher_cannot_answer_is_retried_until_it_does(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    launcher = _launcher(monkeypatch, entry)
    launcher.measure_outage = LauncherUnavailableError("unavailable", "the launcher is gone")
    download_id = await _running_row(entry, admin)
    watching = asyncio.create_task(watch_download(download_id))

    deadline = time.monotonic() + 10
    while len(launcher.measures) < 2:
        assert time.monotonic() < deadline, "the watcher never measured twice"
        await asyncio.sleep(0.02)
    assert (await _download(download_id)).state == "running"
    launcher.measure_outage = None
    await asyncio.wait_for(watching, timeout=10)

    assert (await _download(download_id)).state == "registered"


@pytest.mark.asyncio
async def test_an_entry_whose_text_the_registry_refuses_fails_its_row(
    admin: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry("x" * 201, state="present")
    _launcher(monkeypatch, entry)
    download_id = await _running_row(entry, admin)

    await watch_download(download_id)

    settled = await _download(download_id)
    assert (settled.state, settled.error, settled.dataset_version_id) == (
        "failed",
        "The name must have 1 to 200 characters",
        None,
    )
    assert await _live_dataset(entry["slug"]) is None


@pytest.mark.asyncio
async def test_a_dataset_registered_meanwhile_under_the_slug_refuses_the_registration(
    admin: UUID, test_engine: AsyncEngine
) -> None:
    entry = catalog_entry(state="present")
    measure: DatasetMeasureResponse = {
        "key": entry["key"],
        "size_bytes": 1,
        "file_count": 1,
        "entries": [],
    }
    async with AsyncSession(test_engine) as racing:
        racing.add(
            Dataset(
                slug=entry["slug"],
                name="Racing",
                description="Registered at the same time.",
                agent_notes="",
                created_by=admin,
            )
        )
        await racing.flush()

        async def register() -> None:
            async with get_admin_session() as session:
                await register_catalog_entry(session, entry, measure, admin)

        registering = asyncio.create_task(register())
        deadline = time.monotonic() + 10
        async with AsyncSession(test_engine) as observer:
            while not await observer.scalar(
                text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
            ):
                assert time.monotonic() < deadline, "the registration never waited on the slug"
                await asyncio.sleep(0.02)
        await racing.commit()

    with pytest.raises(DatasetError, match="^Another dataset already uses this path name$"):
        await asyncio.wait_for(registering, timeout=10)
    dataset = await _live_dataset(entry["slug"])
    assert dataset is not None
    assert dataset.name == "Racing"
    assert await _versions(dataset.id) == []
