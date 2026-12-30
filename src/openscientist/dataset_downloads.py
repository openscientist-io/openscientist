"""Catalog entries the launcher downloads, each watched until it is registered
as a dataset version or fails.

A request writes a ``running`` row through the admin login and starts a
watcher in this process, which polls the launcher's catalog. Registration
claims the row with a conditional update, so racing watchers register once.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.async_tasks import create_background_task
from openscientist.database.models import DatasetDownload
from openscientist.database.session import thread_safe_admin_session, thread_safe_user_session
from openscientist.datasets import (
    CatalogRegistration,
    DatasetError,
    held_source_keys,
    register_catalog_entry,
)
from openscientist.job_container.launcher_client import (
    CatalogConflictError,
    CatalogEntry,
    CatalogResponse,
    CatalogSpaceError,
    DatasetMeasureResponse,
    LauncherClient,
    LauncherError,
    LauncherNotFoundError,
)
from openscientist.settings import get_settings
from openscientist.sizes import format_size

logger = logging.getLogger(__name__)

POLL_SECONDS = 5.0
#: How long past the launcher's lifetime cap the web waits for a download.
WATCH_MARGIN_SECONDS = 60
RESTART_ERROR = "Interrupted by a launcher restart"
DEADLINE_ERROR = "The launcher never finished the download"

_WATCHED: set[UUID] = set()


def _catalog() -> CatalogResponse:
    return LauncherClient().dataset_catalog()


def _download(key: str) -> None:
    LauncherClient().download_catalog_entry(key)


def _measure(key: str) -> DatasetMeasureResponse:
    return LauncherClient().measure_dataset(key)


def _entry(answer: CatalogResponse, key: str) -> CatalogEntry | None:
    return next((entry for entry in answer["entries"] if entry["key"] == key), None)


async def catalog_offered() -> bool:
    """Whether the admin tab offers the catalog, which needs no air-gap and a launcher with one."""
    if get_settings().airgap.enabled:
        return False
    try:
        answer = await asyncio.to_thread(_catalog)
    except LauncherError as exc:
        logger.warning("Cannot read the dataset catalog: %s", exc)
        return False
    return answer["available"]


async def request_download(session: AsyncSession, key: str, admin_id: UUID) -> UUID:
    """Ask the launcher to download the entry ``key``, record the request and
    start its watcher. Returns the request's id."""
    if get_settings().airgap.enabled:
        raise DatasetError("Catalog downloads are off under air-gap")
    answer = await asyncio.to_thread(_catalog)
    if not answer["available"]:
        raise DatasetError("The launcher has no catalog here")
    entry = _entry(answer, key)
    if entry is None:
        raise DatasetError(f"The catalog has no entry {key}")
    name = entry["name"]
    running = await session.scalar(
        select(DatasetDownload.id).where(
            DatasetDownload.catalog_key == key, DatasetDownload.state == "running"
        )
    )
    if running is not None:
        raise DatasetError(f"A download of {name} is already running")
    try:
        await asyncio.to_thread(_download, key)
    except CatalogSpaceError as exc:
        raise DatasetError(
            f"Not enough free space for {name}. It needs {format_size(entry['disk_bytes'])} "
            f"plus the launcher's reserve, and {format_size(answer['free_bytes'])} is free."
        ) from exc
    except CatalogConflictError as exc:
        held = "downloaded" if entry["state"] == "present" else "downloading"
        raise DatasetError(f"{name} is already {held}") from exc
    download = DatasetDownload(
        catalog_key=key,
        slug=entry["slug"],
        requested_by=admin_id,
        watch_until=datetime.now(UTC)
        + timedelta(seconds=answer["lifetime_seconds"] + WATCH_MARGIN_SECONDS),
    )
    session.add(download)
    await session.commit()
    start_watcher(download.id)
    return download.id


async def register_present_entry(
    session: AsyncSession, key: str, admin_id: UUID
) -> CatalogRegistration:
    """Register the downloaded entry ``key`` as a finished download would be."""
    entry = _entry(await asyncio.to_thread(_catalog), key)
    if entry is None:
        raise DatasetError(f"The catalog has no entry {key}")
    if entry["state"] != "present":
        raise DatasetError(f"{entry['name']} is not downloaded")
    measure = await asyncio.to_thread(_measure, key)
    return await register_catalog_entry(session, entry, measure, admin_id)


def start_watcher(download_id: UUID) -> None:
    """Watch the download in the background unless this process already does."""
    if download_id in _WATCHED:
        return
    _WATCHED.add(download_id)

    async def watch() -> None:
        try:
            await watch_download(download_id)
        finally:
            _WATCHED.discard(download_id)

    create_background_task(watch(), name=f"dataset download {download_id}", logger=logger)


async def resume_downloads() -> None:
    """Start a watcher per running download, which a web restart left unwatched."""
    async with thread_safe_admin_session() as session:
        running = list(
            await session.scalars(
                select(DatasetDownload.id).where(DatasetDownload.state == "running")
            )
        )
    for download_id in running:
        start_watcher(download_id)


async def watch_download(download_id: UUID) -> None:
    """Poll the catalog until the download is present, failed or gone, or until
    the row's ``watch_until``, the launcher's lifetime cap and a minute after the request."""
    async with thread_safe_admin_session() as session:
        download = await session.get(DatasetDownload, download_id)
    if download is None or download.state != "running":
        return
    deadline = time.monotonic() + (download.watch_until - datetime.now(UTC)).total_seconds()
    while time.monotonic() < deadline:
        try:
            entry = _entry(await asyncio.to_thread(_catalog), download.catalog_key)
        except LauncherError as exc:
            logger.warning("Cannot read the catalog for download %s: %s", download_id, exc)
        else:
            if await _settled(download, entry):
                return
        if not await _still_running(download_id):
            return
        await asyncio.sleep(max(0.0, min(POLL_SECONDS, deadline - time.monotonic())))
    await _fail(download_id, DEADLINE_ERROR)


async def _settled(download: DatasetDownload, entry: CatalogEntry | None) -> bool:
    """Act on the entry's state, and tell whether the watch is over."""
    if entry is None:
        await _fail(download.id, f"The catalog no longer lists {download.catalog_key}")
        return True
    if entry["state"] == "failed":
        await _fail(download.id, entry["error"] or "The download failed")
        return True
    if entry["state"] == "absent":
        await _fail(download.id, RESTART_ERROR)
        return True
    if entry["state"] == "present":
        return await _register(download, entry)
    return False


async def _register(download: DatasetDownload, entry: CatalogEntry) -> bool:
    """Register the present entry, and tell whether the watch is over."""
    try:
        measure = await asyncio.to_thread(_measure, entry["key"])
    except LauncherNotFoundError:
        await _fail(download.id, f"{entry['key']} is no longer in the dataset source")
        return True
    except LauncherError as exc:
        logger.warning("Cannot measure downloaded %s: %s", entry["key"], exc)
        return False
    try:
        async with thread_safe_admin_session() as session:
            await register_catalog_entry(session, entry, measure, download.requested_by)
    except DatasetError as exc:
        await _fail(download.id, str(exc))
    return True


async def _still_running(download_id: UUID) -> bool:
    async with thread_safe_admin_session() as session:
        state = await session.scalar(
            select(DatasetDownload.state).where(DatasetDownload.id == download_id)
        )
    return state == "running"


async def _fail(download_id: UUID, error: str) -> None:
    async with thread_safe_admin_session() as session:
        await session.execute(
            update(DatasetDownload)
            .where(DatasetDownload.id == download_id, DatasetDownload.state == "running")
            .values(state="failed", error=error, finished_at=func.now())
        )
        await session.commit()


@dataclass(frozen=True)
class CatalogRow:
    """A catalog entry as the Catalog dialog lists it."""

    key: str
    name: str
    source: str
    source_url: str
    release: str
    licence: str
    download_size: str
    disk_size: str
    state: str
    status: str
    error: str
    action: str


def _catalog_row(entry: CatalogEntry, running: bool, held: bool) -> CatalogRow:
    state = entry["state"]
    error = ""
    if state == "present" and held:
        status, action = "Registered", "registered"
    elif state == "present" and running:
        # The watcher registers a finished download on its next poll.
        status, action = "Registering", "progress"
    elif state == "present":
        status, action = "Downloaded", "register"
    elif state == "downloading":
        received = format_size(entry["received_bytes"] or 0)
        status = f"{received} of {format_size(entry['download_bytes'])}"
        action = "progress"
    elif running:
        status, action = "Requested", "progress"
    elif state == "failed":
        status, action, error = "Failed", "download", entry["error"] or ""
    else:
        status, action = "Not downloaded", "download"
    return CatalogRow(
        key=entry["key"],
        name=entry["name"],
        source=urlparse(entry["source_url"]).netloc,
        source_url=entry["source_url"],
        release=entry["release"],
        licence=entry["licence"],
        download_size=format_size(entry["download_bytes"]),
        disk_size=format_size(entry["disk_bytes"]),
        state=state,
        status=status,
        error=error,
        action=action,
    )


async def catalog_rows(admin_session: AsyncSession, user_id: UUID) -> list[CatalogRow]:
    """Every catalog entry with its state and the action it offers ``user_id``,
    an admin. The admin session reads only which directories are held."""
    answer = await asyncio.to_thread(_catalog)
    async with thread_safe_user_session(user_id) as session:
        running = set(
            await session.scalars(
                select(DatasetDownload.catalog_key).where(DatasetDownload.state == "running")
            )
        )
    held = await held_source_keys(admin_session)
    return [
        _catalog_row(entry, entry["key"] in running, entry["key"] in held)
        for entry in answer["entries"]
    ]
