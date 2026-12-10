"""The update folder the web and the host updater exchange files through."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openscientist.update_handoff import (
    Heartbeat,
    Phase,
    UpdateFolder,
    UpdateRequest,
    UpdateStatus,
    UpdateWaiting,
)

_AT = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)


def _folder(tmp_path: Path) -> UpdateFolder:
    folder = UpdateFolder(tmp_path)
    folder.request_dir.mkdir()
    return folder


def test_empty_folder_reads_nothing(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    assert folder.read_request() is None
    assert folder.read_waiting() is None
    assert folder.read_status() is None
    assert folder.read_heartbeat() is None


def test_second_request_is_refused_and_keeps_the_first(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    first = UpdateRequest(id="a1", tag="v0.3.0", requested_by="ada@lab.org", requested_at=_AT)
    second = UpdateRequest(id="b2", tag="v0.4.0", requested_by="bob@lab.org", requested_at=_AT)

    assert folder.create_request(first) is True
    assert folder.create_request(second) is False
    assert folder.read_request() == first
    assert list(folder.request_dir.iterdir()) == [folder.request_path]


def test_removed_request_can_be_created_again(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    request = UpdateRequest(id="a1", tag="v0.3.0", requested_by="ada@lab.org", requested_at=_AT)
    folder.create_request(request)
    folder.remove_request()
    folder.remove_request()

    assert folder.read_request() is None
    assert folder.create_request(request) is True


def test_second_wait_is_refused(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    first = UpdateWaiting(tag="v0.3.0", requested_by="ada@lab.org", requested_at=_AT)

    assert folder.create_waiting(first) is True
    assert folder.create_waiting(UpdateWaiting("v0.4.0", "bob@lab.org", _AT)) is False
    assert folder.read_waiting() == first
    folder.remove_waiting()
    assert folder.read_waiting() is None


def test_status_is_replaced_whole(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    started = UpdateStatus("a1", "v0.3.0", Phase.STARTED, "", "", _AT)
    failed = UpdateStatus("a1", "v0.3.0", Phase.FAILED, "Pulling failed", "line 1\nline 2", _AT)

    folder.write_status(started)
    folder.write_status(failed)

    assert folder.read_status() == failed
    assert failed.finished and not started.finished
    assert [path.name for path in tmp_path.iterdir() if path.is_file()] == ["status.json"]


def test_heartbeat_round_trips(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    folder.write_heartbeat(Heartbeat(version="0.2.0", beat_at=_AT))
    assert folder.read_heartbeat() == Heartbeat(version="0.2.0", beat_at=_AT)


def test_unreadable_file_reads_as_missing(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    folder.status_path.write_text("{not json", encoding="utf-8")
    folder.request_path.write_text('{"id": "a1"}', encoding="utf-8")

    assert folder.read_status() is None
    assert folder.read_request() is None


@pytest.mark.parametrize("value", [None, 42, ["v0.3.0"], {"tag": "v0.3.0"}])
def test_non_string_request_tag_is_rejected(tmp_path: Path, value: object) -> None:
    folder = _folder(tmp_path)
    folder.request_path.write_text(
        json.dumps(
            {
                "id": "a1",
                "tag": value,
                "requested_by": "ada@lab.org",
                "requested_at": _AT.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    assert folder.read_request() is None
