"""The jobs filesystem's free-space reserve, which stops every run when breached."""

from __future__ import annotations

import os
from collections.abc import Callable
from threading import Lock
from typing import TypeVar

from openscientist_launcher.config import LauncherConfig
from openscientist_launcher.errors import ApiError, storage_reserve

_T = TypeVar("_T")


class StorageReserve:
    """Refuses launches below the reserve and remembers which runs it stopped.

    ``kill_all`` stops every container the launcher created and returns their ids.
    """

    def __init__(self, cfg: LauncherConfig, kill_all: Callable[[], list[str]]) -> None:
        self._cfg = cfg
        self._kill_all = kill_all
        self._lock = Lock()
        self._failures: dict[str, ApiError] = {}

    def _problem(self) -> ApiError | None:
        try:
            stats = os.statvfs(self._cfg.jobs_root)
        except OSError:
            return storage_reserve("Cannot read free space on the jobs filesystem")
        free = stats.f_bavail * stats.f_frsize
        reserve_mib = self._cfg.jobs_free_space_reserve_mib
        if free < reserve_mib * 1024**2:
            return storage_reserve(
                f"The jobs filesystem has {free // 1024**2} MiB available, below its "
                f"{reserve_mib} MiB reserve"
            )
        return None

    def _stop_all(self, error: ApiError) -> None:
        for container_id in self._kill_all():
            self._failures[container_id] = error

    def enforce(self) -> None:
        with self._lock:
            if error := self._problem():
                self._stop_all(error)

    def start(self, start: Callable[[], _T]) -> _T:
        """Run ``start`` unless the reserve is breached, which stops every run instead."""
        with self._lock:
            if error := self._problem():
                self._stop_all(error)
                raise error
            return start()

    def raise_if_stopped(self, container_id: str) -> None:
        with self._lock:
            if error := self._failures.get(container_id):
                raise error

    def forget(self, container_id: str) -> None:
        with self._lock:
            self._failures.pop(container_id, None)
