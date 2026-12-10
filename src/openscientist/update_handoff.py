"""The files the web and the host updater exchange in the checkout's update folder.

The web writes requests in ``request/``, which only it may write. The updater
writes the status and its heartbeat in the folder itself, which the web only
reads. Every write lands whole through a rename, and a create that finds the
file already there is refused, so two admins never both start an update.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

WEB_UPDATE_DIR = Path("update")
REQUEST_DIR = "request"

POLL_SECONDS = 5.0
HEARTBEAT_SECONDS = 60.0
HEARTBEAT_STALE_SECONDS = 180.0
#: The updater refuses an older request, and the web gives up on one after it,
#: so a request the web abandoned never runs.
REQUEST_ACK_SECONDS = 120.0
LOG_TAIL_LINES = 40


class Phase(StrEnum):
    """How far the updater got with a request."""

    STARTED = "started"
    DEPLOYING = "deploying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True)
class UpdateRequest:
    """An admin's request to run ``tag`` now, handed to the updater."""

    id: str
    tag: str
    requested_by: str
    requested_at: datetime


@dataclass(frozen=True)
class UpdateWaiting:
    """An admin's request to run ``tag`` once no job would be cancelled."""

    tag: str
    requested_by: str
    requested_at: datetime


@dataclass(frozen=True)
class UpdateStatus:
    """The updater's progress on the request ``request_id``."""

    request_id: str
    tag: str
    phase: Phase
    message: str
    log_tail: str
    updated_at: datetime

    @property
    def finished(self) -> bool:
        """Whether the updater is done with the request."""
        return self.phase in (Phase.SUCCEEDED, Phase.FAILED)


@dataclass(frozen=True)
class Heartbeat:
    """The running updater's version and the time it last checked in."""

    version: str
    beat_at: datetime


def _encode(record: Any) -> str:
    return json.dumps(
        {
            key: value.isoformat() if isinstance(value, datetime) else str(value)
            for key, value in asdict(record).items()
        }
    )


def _decode[T](path: Path, record: type[T]) -> T | None:
    """The record ``path`` holds, or None when it is missing or unreadable."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        fields = record.__dataclass_fields__  # type: ignore[attr-defined]
        values = {}
        for name, field in fields.items():
            value = raw[name]
            if field.type == "datetime":
                value = datetime.fromisoformat(value)
            elif field.type == "Phase":
                value = Phase(value)
            elif not isinstance(value, str):
                return None
            values[name] = value
        return record(**values)
    except (OSError, ValueError, KeyError, TypeError):
        return None


class UpdateFolder:
    """The update folder at ``root``, as either side sees it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.request_dir = root / REQUEST_DIR
        self.request_path = self.request_dir / "request.json"
        self.waiting_path = self.request_dir / "waiting.json"
        self.status_path = root / "status.json"
        self.heartbeat_path = root / "heartbeat.json"
        self.log_path = root / "deploy.log"

    def read_request(self) -> UpdateRequest | None:
        return _decode(self.request_path, UpdateRequest)

    def create_request(self, request: UpdateRequest) -> bool:
        """Write ``request`` unless one exists; whether it was written."""
        return _create(self.request_path, _encode(request))

    def remove_request(self) -> None:
        self.request_path.unlink(missing_ok=True)

    def read_waiting(self) -> UpdateWaiting | None:
        return _decode(self.waiting_path, UpdateWaiting)

    def create_waiting(self, waiting: UpdateWaiting) -> bool:
        """Write ``waiting`` unless one exists; whether it was written."""
        return _create(self.waiting_path, _encode(waiting))

    def remove_waiting(self) -> None:
        self.waiting_path.unlink(missing_ok=True)

    def read_status(self) -> UpdateStatus | None:
        return _decode(self.status_path, UpdateStatus)

    def write_status(self, status: UpdateStatus) -> None:
        _replace(self.status_path, _encode(status))

    def read_heartbeat(self) -> Heartbeat | None:
        return _decode(self.heartbeat_path, Heartbeat)

    def write_heartbeat(self, heartbeat: Heartbeat) -> None:
        _replace(self.heartbeat_path, _encode(heartbeat))


def _staged(path: Path, content: str) -> Path:
    """A readable temporary file beside ``path`` holding ``content``."""
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)
    staged = Path(name)
    staged.chmod(0o644)
    return staged


def _create(path: Path, content: str) -> bool:
    staged = _staged(path, content)
    try:
        os.link(staged, path)
    except FileExistsError:
        return False
    finally:
        staged.unlink()
    return True


def _replace(path: Path, content: str) -> None:
    os.replace(_staged(path, content), path)
