"""Catalog downloads into the dataset source, each run by a downloader container.

The files land in ``.downloads/<key>``, which no source key can name, and a
verified download is renamed to ``<key>``. A failed one leaves its reason in
memory until the next attempt or launcher restart.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Protocol, TypedDict

from openscientist_launcher.catalog import (
    CATALOG,
    CATALOG_BY_KEY,
    COMPLETE_MARKER,
    DOWNLOADS_DIR,
    CatalogEntry,
    received_bytes,
)
from openscientist_launcher.datasets import source_path
from openscientist_launcher.errors import (
    catalog_unavailable,
    download_conflict,
    download_space,
    not_found,
)

logger = logging.getLogger(__name__)

NOBODY = 65534


class CatalogListing(TypedDict):
    key: str
    slug: str
    name: str
    description: str
    agent_notes: str
    release: str
    licence: str
    source_url: str
    kind: str
    download_bytes: int
    disk_bytes: int
    state: str
    received_bytes: int | None
    error: str | None


class Catalog(TypedDict):
    """``lifetime_seconds`` is the cap after which a download fails."""

    available: bool
    free_bytes: int
    lifetime_seconds: int
    entries: list[CatalogListing]


class DownloadRunner(Protocol):
    """The container runtime side of a download."""

    def downloader_image(self) -> str | None:
        """The launcher's own image, or None when the launcher runs outside one."""

    def start_downloader(
        self, entry: CatalogEntry, directory: Path, image: str, user: str
    ) -> str: ...

    def downloader_exit(self, container_id: str) -> int | None:
        """The exit code, None while running. A container gone raises ``LookupError``."""

    def downloader_last_line(self, container_id: str) -> str: ...

    def remove_downloader(self, container_id: str) -> None: ...

    def remove_downloaders(self) -> None:
        """Remove every download container this launcher started, running or not."""


@dataclass(frozen=True)
class _Running:
    container_id: str
    started: float


def listing(
    entry: CatalogEntry, state: str, *, received: int | None = None, error: str | None = None
) -> CatalogListing:
    return {
        "key": entry.key,
        "slug": entry.slug,
        "name": entry.name,
        "description": entry.description,
        "agent_notes": entry.agent_notes,
        "release": entry.release,
        "licence": entry.licence,
        "source_url": entry.source_url,
        "kind": entry.kind.value,
        "download_bytes": entry.download_bytes,
        "disk_bytes": entry.disk_bytes,
        "state": state,
        "received_bytes": received,
        "error": error,
    }


def unavailable_catalog(lifetime_seconds: int) -> Catalog:
    return {
        "available": False,
        "free_bytes": 0,
        "lifetime_seconds": lifetime_seconds,
        "entries": [listing(entry, "absent") for entry in CATALOG],
    }


def _free_bytes(root: Path) -> int:
    stats = os.statvfs(root)
    return stats.f_bavail * stats.f_frsize


def _tree_bytes(directory: Path) -> int:
    total = 0
    for parent, _, names in os.walk(directory):
        for name in names:
            try:
                total += os.lstat(os.path.join(parent, name)).st_size
            except FileNotFoundError:
                continue
    return total


def _remove_tree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


class Downloads:
    """One lock orders requests and the monitor, so a key starts at most once."""

    def __init__(
        self, root: Path, runner: DownloadRunner, *, reserve_bytes: int, lifetime_seconds: int
    ) -> None:
        self.root = root
        self.runner = runner
        self.reserve_bytes = reserve_bytes
        self.lifetime_seconds = lifetime_seconds
        self._lock = Lock()
        self._running: dict[str, _Running] = {}
        self._failed: dict[str, str] = {}

    @property
    def staging(self) -> Path:
        return self.root / DOWNLOADS_DIR

    def _owner(self) -> tuple[int, int]:
        """The dataset source's owner, so finished files belong with the rest,
        or nobody when root owns it."""
        info = self.root.stat()
        if info.st_uid == 0:
            return NOBODY, NOBODY
        return info.st_uid, info.st_gid

    def catalog(self) -> Catalog:
        with self._lock:
            entries = [self._listing(entry) for entry in CATALOG]
        return {
            "available": self.runner.downloader_image() is not None,
            "free_bytes": _free_bytes(self.root),
            "lifetime_seconds": self.lifetime_seconds,
            "entries": entries,
        }

    def _listing(self, entry: CatalogEntry) -> CatalogListing:
        if entry.key in self._running:
            received = received_bytes(entry, self.staging / entry.key)
            return listing(entry, "downloading", received=received)
        if source_path(self.root, entry.key) is not None:
            return listing(entry, "present")
        if error := self._failed.get(entry.key):
            return listing(entry, "failed", error=error)
        return listing(entry, "absent")

    def start(self, key: str) -> None:
        entry = CATALOG_BY_KEY.get(key)
        if entry is None:
            raise not_found()
        with self._lock:
            image = self.runner.downloader_image()
            if image is None:
                raise catalog_unavailable()
            if key in self._running:
                raise download_conflict(f"{key} is already downloading")
            if source_path(self.root, key) is not None:
                raise download_conflict(f"{key} is already present")
            pending = sum(
                max(0, CATALOG_BY_KEY[running].disk_bytes - _tree_bytes(self.staging / running))
                for running in self._running
            )
            free = _free_bytes(self.root) - pending
            if free < entry.disk_bytes + self.reserve_bytes:
                raise download_space(
                    f"The dataset source has {max(0, free) // 1024**2} MiB available beside "
                    f"running downloads, and {key} needs {entry.disk_bytes // 1024**2} MiB plus "
                    f"the {self.reserve_bytes // 1024**2} MiB reserve"
                )
            directory = self.staging / key
            _remove_tree(directory)
            self.staging.mkdir(mode=0o755, exist_ok=True)
            directory.mkdir(mode=0o755)
            uid, gid = self._owner()
            try:
                os.chown(directory, uid, gid)
                container_id = self.runner.start_downloader(entry, directory, image, f"{uid}:{gid}")
            except BaseException:
                _remove_tree(directory)
                raise
            self._failed.pop(key, None)
            self._running[key] = _Running(container_id, monotonic())

    def monitor(self) -> None:
        """Install each finished download and record each failed one."""
        with self._lock:
            for key, run in list(self._running.items()):
                try:
                    exit_code = self.runner.downloader_exit(run.container_id)
                except LookupError:
                    self._fail(key, run, "the downloader container disappeared")
                    continue
                if exit_code is None:
                    if monotonic() - run.started > self.lifetime_seconds:
                        self._fail(
                            key,
                            run,
                            f"the download ran past the launcher's lifetime cap of "
                            f"{self.lifetime_seconds} s",
                        )
                    continue
                directory = self.staging / key
                if exit_code == 0 and (directory / COMPLETE_MARKER).is_file():
                    self._install(key, run)
                    continue
                last_line = self._last_line(run)
                if exit_code == 0:
                    reason = last_line or "the downloader exited without completing"
                else:
                    reason = last_line or f"the downloader exited with code {exit_code}"
                self._fail(key, run, reason)

    def _last_line(self, run: _Running) -> str:
        try:
            return self.runner.downloader_last_line(run.container_id)
        except Exception:
            logger.exception("Cannot read the logs of downloader %s", run.container_id)
            return ""

    def _install(self, key: str, run: _Running) -> None:
        directory = self.staging / key
        try:
            (directory / COMPLETE_MARKER).unlink()
            directory.rename(self.root / key)
        except OSError as exc:
            self._fail(key, run, f"cannot move the download into place: {exc}")
            return
        del self._running[key]
        self._remove_container(run)
        logger.info("Catalog entry %s is present", key)

    def _fail(self, key: str, run: _Running, reason: str) -> None:
        del self._running[key]
        self._remove_container(run)
        _remove_tree(self.staging / key)
        self._failed[key] = reason
        logger.warning("Catalog download %s failed: %s", key, reason)

    def _remove_container(self, run: _Running) -> None:
        try:
            self.runner.remove_downloader(run.container_id)
        except Exception:
            logger.exception("Cannot remove downloader %s", run.container_id)

    def discard(self) -> None:
        """Remove leftover download containers and partial downloads, as at start."""
        with self._lock:
            self.runner.remove_downloaders()
            self._running.clear()
            if self.staging.is_dir():
                for child in self.staging.iterdir():
                    if child.is_dir() and not child.is_symlink():
                        _remove_tree(child)
                    else:
                        child.unlink()
