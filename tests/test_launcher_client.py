"""How the web's launcher client reports a launcher that gives no answer, and
how it reads the dataset catalog's refusals."""

from __future__ import annotations

import shutil
import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from openscientist.job_container import launcher_client
from openscientist.job_container.launcher_client import (
    CatalogConflictError,
    CatalogEntryUnknownError,
    CatalogResponse,
    CatalogSpaceError,
    LauncherClient,
    LauncherError,
    LauncherRuntimeError,
    LauncherUnavailableError,
)


@pytest.fixture
def socket_dir() -> Iterator[Path]:
    """A short directory, since a unix socket path is limited to 108 bytes."""
    path = Path(tempfile.mkdtemp(prefix="lc"))
    try:
        yield path
    finally:
        shutil.rmtree(path)


def test_a_launcher_that_accepts_but_never_answers_reads_as_a_timeout(
    socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launcher_client, "_CONTROL_TIMEOUT_SECONDS", 0.2)
    path = socket_dir / "launcher.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(1)
        with pytest.raises(LauncherUnavailableError) as raised:
            LauncherClient(path).health()
    assert raised.value.code == "unavailable"
    assert raised.value.message == f"the launcher at {path} did not answer within 0.2s"


def test_a_socket_nobody_listens_on_reads_as_unreachable(socket_dir: Path) -> None:
    path = socket_dir / "launcher.sock"
    with pytest.raises(LauncherUnavailableError) as raised:
        LauncherClient(path).health()
    assert raised.value.code == "unavailable"
    assert raised.value.message == f"the launcher at {path} could not be reached"


_CATALOG: CatalogResponse = {
    "available": True,
    "free_bytes": 10_000,
    "lifetime_seconds": 3600,
    "entries": [
        {
            "key": "mondo-2026-12-01",
            "slug": "mondo",
            "name": "MONDO disease ontology",
            "description": "Diseases.",
            "agent_notes": "# ENDPOINT: /datasets/mondo",
            "release": "v2026-12-01",
            "licence": "CC BY 4.0",
            "source_url": "https://example.org/mondo.owl",
            "kind": "ontology",
            "download_bytes": 255_221_836,
            "disk_bytes": 700_000_000,
            "state": "downloading",
            "received_bytes": 1000,
            "error": None,
        }
    ],
}


def test_the_catalog_reads_the_entries_and_a_download_starts_on_202() -> None:
    client = LauncherClient("/unused.sock")
    try:
        with patch("httpx.Client.request", return_value=httpx.Response(200, json=_CATALOG)) as sent:
            assert client.dataset_catalog() == _CATALOG
        assert sent.call_args.args == ("GET", "/v1/datasets/catalog")
        answer = httpx.Response(202, json={"state": "downloading"})
        with patch("httpx.Client.request", return_value=answer) as sent:
            client.download_catalog_entry("mondo-2026-12-01")
        assert sent.call_args.args == ("POST", "/v1/datasets/catalog/mondo-2026-12-01/download")
    finally:
        client._http.close()


@pytest.mark.parametrize(
    ("status", "error", "refusal"),
    [
        (404, "not_found: no catalog entry mondo", CatalogEntryUnknownError),
        (409, "catalog_busy: mondo is downloading", CatalogConflictError),
        (507, "storage_reserve: 10 B free", CatalogSpaceError),
        (502, "runtime_error: the runtime failed", LauncherRuntimeError),
    ],
)
def test_a_refused_download_raises_the_refusal_of_its_status(
    status: int, error: str, refusal: type[LauncherError]
) -> None:
    client = LauncherClient("/unused.sock")
    try:
        answer = httpx.Response(status, json={"error": error})
        with (
            patch("httpx.Client.request", return_value=answer),
            pytest.raises(LauncherError) as raised,
        ):
            client.download_catalog_entry("mondo-2026-12-01")
    finally:
        client._http.close()
    assert type(raised.value) is refusal
    assert (raised.value.code, raised.value.message) == (error.partition(":")[0], error)
