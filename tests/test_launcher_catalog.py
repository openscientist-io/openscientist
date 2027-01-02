"""The launcher lists the reference catalog, starts downloaders and installs or
discards what they leave."""

from __future__ import annotations

import dataclasses
import itertools
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from starlette.testclient import TestClient

from docker import errors as docker_errors
from openscientist_launcher import api, docker_backend, downloads
from openscientist_launcher.api import Server
from openscientist_launcher.catalog import (
    CATALOG,
    CATALOG_BY_KEY,
    COMPLETE_MARKER,
    DOWNLOAD_MOUNT,
    DOWNLOADS_DIR,
    Kind,
    pinned_relative_path,
)
from openscientist_launcher.datasets import DATASET_SLUG, SOURCE_KEY
from openscientist_launcher.templates import DOWNLOAD_LABEL, MARKER_LABEL
from tests.test_launcher_validation import _config

_HOSTNAME = Path("/etc/hostname").read_text(encoding="utf-8").strip()
_LAUNCHER_IMAGE = "sha256:" + "c" * 64
_KEY = "cl-2026-12-22"
_CONTRACT_KEYS = {
    "hg38-ucsc-2014-01": "hg38",
    "mm39-ucsc-2020-09": "mm39",
    "gencode-human-v50": "gencode-human",
    "gencode-mouse-vm39": "gencode-mouse",
    "clinvar-grch38-2026-12-15": "clinvar-grch38",
    "mondo-2026-12-01": "mondo",
    "hpo-2026-12-09": "hpo",
    "go-2026-08-05": "go",
    "uberon-2026-11-05": "uberon",
    "cl-2026-12-22": "cl",
    "chebi-rel257": "chebi",
    "open-targets-26.12": "open-targets-26-12",
    "gwas-gcst90704646": "gwas-gcst90704646",
    "pathway-identifiers-2026": "pathway-identifiers-2026",
    "string-intact-2026": "string-intact-2026",
    "alliance-models-9.0.0": "alliance-models-9-0-0",
    "mp-2026-12-17": "mp",
    "ado-2023-09-20": "ado",
}


class _FakeContainer:
    def __init__(self, daemon: _FakeDocker, container_id: str, labels: dict[str, str]) -> None:
        self.daemon = daemon
        self.id = container_id
        self.short_id = container_id[:12]
        self.name = f"container-{container_id}"
        self.labels = labels
        self.status = "running"
        self.exit_code = 0
        self.log = b""
        self.image = ""

    @property
    def attrs(self) -> dict[str, object]:
        return {
            "Image": self.image,
            "State": {"Status": self.status, "ExitCode": self.exit_code},
        }

    def start(self) -> None:
        return None

    def logs(self, **_kwargs: object) -> bytes:
        return self.log

    def remove(self, force: bool = False) -> None:
        self.daemon.items.pop(self.id, None)


class _FakeDocker:
    """The containers a launcher sees, held in memory."""

    def __init__(self, *, in_container: bool = True) -> None:
        self.items: dict[str, _FakeContainer] = {}
        self.created: list[dict[str, object]] = []
        self.in_container = in_container
        self._ids = (f"{number:064x}" for number in itertools.count(1))
        self.containers = self

    def add(self, labels: dict[str, str]) -> _FakeContainer:
        container = _FakeContainer(self, next(self._ids), labels)
        self.items[container.id] = container
        return container

    def create(self, **kwargs: object) -> _FakeContainer:
        self.created.append(kwargs)
        return self.add(cast("dict[str, str]", kwargs["labels"]))

    def get(self, ref: str) -> _FakeContainer:
        if ref in self.items:
            return self.items[ref]
        if ref == _HOSTNAME and self.in_container:
            launcher = _FakeContainer(self, "launcher", {})
            launcher.image = _LAUNCHER_IMAGE
            return launcher
        raise docker_errors.NotFound(ref)

    def list(self, **kwargs: object) -> list[_FakeContainer]:
        filters = cast("dict[str, list[str]]", kwargs.get("filters", {}))
        wanted = [label.split("=", 1) for label in filters.get("label", [])]
        return [
            container
            for container in self.items.values()
            if all(
                name in container.labels and (not value or container.labels[name] == value[0])
                for name, *value in wanted
            )
        ]

    def close(self) -> None:
        return None


@dataclasses.dataclass
class _Launcher:
    server: Server
    docker: _FakeDocker
    root: Path
    client: TestClient

    @property
    def staging(self) -> Path:
        return self.root / DOWNLOADS_DIR

    def downloader(self) -> _FakeContainer:
        (container,) = [c for c in self.docker.items.values() if DOWNLOAD_LABEL in c.labels]
        return container

    def entry(self, key: str = _KEY) -> dict[str, object]:
        listing = self.client.get("/v1/datasets/catalog").json()
        (entry,) = [entry for entry in listing["entries"] if entry["key"] == key]
        return cast("dict[str, object]", entry)


def _launcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    datasets: bool = True,
    in_container: bool = True,
    **overrides: object,
) -> _Launcher:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    root = tmp_path / "datasets"
    root.mkdir()
    fake = _FakeDocker(in_container=in_container)
    monkeypatch.setattr(docker_backend.docker, "from_env", lambda **_kwargs: fake)
    cfg = _config(jobs, datasets_root=root if datasets else None, **overrides)
    server = Server(cfg)
    monkeypatch.setattr(api, "Server", lambda config: server)
    return _Launcher(server, fake, root, TestClient(api.create_app(cfg)))


@pytest.fixture
def launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Launcher]:
    yield _launcher(tmp_path, monkeypatch)


def _download(launcher: _Launcher, key: str = _KEY) -> _FakeContainer:
    reply = launcher.client.post(f"/v1/datasets/catalog/{key}/download")
    assert reply.status_code == 202, reply.text
    assert reply.json() == {"state": "downloading"}
    return launcher.downloader()


def test_the_catalog_holds_the_contract_entries_within_the_registry_bounds() -> None:
    assert {entry.key: entry.slug for entry in CATALOG} == _CONTRACT_KEYS
    for entry in CATALOG:
        assert SOURCE_KEY.match(entry.key)
        assert DATASET_SLUG.match(entry.slug)
        assert 1 <= len(entry.name.strip()) <= 200
        assert 1 <= len(entry.description.strip()) <= 1024
        assert 0 < len(entry.agent_notes) <= 20000
        assert entry.disk_bytes > entry.download_bytes
        assert len({pinned_relative_path(entry, pinned) for pinned in entry.files}) == len(
            entry.files
        )
        for pinned in entry.files:
            assert pinned.url.startswith("https://")
            assert re.fullmatch(r"[0-9a-f]{64}", pinned.sha256)
        if entry.kind is Kind.ONTOLOGY:
            assert f"# ENDPOINT: /datasets/{entry.slug}\n" in entry.agent_notes


def test_every_entry_is_absent_on_a_fresh_source(launcher: _Launcher) -> None:
    listing = launcher.client.get("/v1/datasets/catalog").json()

    assert listing["available"] is True
    assert listing["free_bytes"] > 0
    assert listing["lifetime_seconds"] == 3600
    assert [entry["key"] for entry in listing["entries"]] == list(_CONTRACT_KEYS)
    entry = CATALOG_BY_KEY["clinvar-grch38-2026-12-15"]
    assert listing["entries"][4] == {
        "key": entry.key,
        "slug": "clinvar-grch38",
        "name": entry.name,
        "description": entry.description,
        "agent_notes": entry.agent_notes,
        "release": "2026-12-15",
        "licence": "Public domain",
        "source_url": entry.source_url,
        "kind": "files",
        "download_bytes": 202_011_395 + 611_564,
        "disk_bytes": entry.disk_bytes,
        "state": "absent",
        "received_bytes": None,
        "error": None,
    }


def test_a_directory_named_by_the_key_is_present(launcher: _Launcher) -> None:
    (launcher.root / _KEY).mkdir()

    assert launcher.entry()["state"] == "present"


def test_a_download_starts_a_confined_downloader(launcher: _Launcher) -> None:
    _download(launcher)

    (kwargs,) = launcher.docker.created
    directory = launcher.staging / _KEY
    info = launcher.root.stat()
    assert directory.is_dir()
    assert kwargs["image"] == _LAUNCHER_IMAGE
    assert kwargs["command"] == ["python", "-m", "openscientist_launcher.fetch", _KEY]
    assert kwargs["user"] == f"{info.st_uid}:{info.st_gid}"
    assert kwargs["mem_limit"] == "4g"
    assert kwargs["network"] == "bridge"
    assert kwargs["labels"] == {MARKER_LABEL: "test", DOWNLOAD_LABEL: _KEY}
    mounts = cast("list[dict[str, object]]", kwargs["mounts"])
    assert [(m["Source"], m["Target"], m["ReadOnly"]) for m in mounts] == [
        (str(directory), DOWNLOAD_MOUNT, False)
    ]
    assert "volumes" not in kwargs


def test_a_running_download_lists_the_bytes_received(launcher: _Launcher) -> None:
    _download(launcher)
    (launcher.staging / _KEY / "cl.owl.part").write_bytes(b"x" * 1234)

    entry = launcher.entry()

    assert (entry["state"], entry["received_bytes"], entry["error"]) == ("downloading", 1234, None)


@pytest.mark.parametrize("state", ["present", "downloading"])
def test_a_present_or_downloading_entry_is_refused(launcher: _Launcher, state: str) -> None:
    if state == "present":
        (launcher.root / _KEY).mkdir()
    else:
        _download(launcher)

    reply = launcher.client.post(f"/v1/datasets/catalog/{_KEY}/download")

    assert reply.status_code == 409
    assert reply.json()["error"] == f"download_conflict: {_KEY} is already {state}"
    assert len(launcher.docker.created) == (state == "downloading")


def test_an_unknown_key_is_not_found(launcher: _Launcher) -> None:
    for key in ("hg19", DOWNLOADS_DIR, "..%2Fjobs"):
        assert launcher.client.post(f"/v1/datasets/catalog/{key}/download").status_code == 404
    assert launcher.docker.created == []


def test_free_space_below_the_entry_and_reserve_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = _launcher(tmp_path, monkeypatch, jobs_free_space_reserve_mib=1024**3)

    reply = launcher.client.post(f"/v1/datasets/catalog/{_KEY}/download")

    assert reply.status_code == 507
    assert "MiB reserve" in reply.json()["error"]
    assert launcher.docker.created == []
    assert not (launcher.staging / _KEY).exists()


def test_free_space_counts_what_running_downloads_still_need(
    launcher: _Launcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = CATALOG_BY_KEY[_KEY]
    second = CATALOG_BY_KEY["hpo-2026-12-09"]
    reserve = launcher.server.cfg.jobs_free_space_reserve_mib * 1024**2
    monkeypatch.setattr(
        downloads, "_free_bytes", lambda root: first.disk_bytes + second.disk_bytes + reserve - 1
    )
    _download(launcher)

    reply = launcher.client.post(f"/v1/datasets/catalog/{second.key}/download")

    assert reply.status_code == 507
    assert len(launcher.docker.created) == 1


@pytest.mark.parametrize(
    "options", [{"datasets": False}, {"in_container": False}], ids=["no-source", "outside"]
)
def test_an_unavailable_catalog_lists_entries_and_refuses_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, bool]
) -> None:
    launcher = _launcher(tmp_path, monkeypatch, **options)

    listing = launcher.client.get("/v1/datasets/catalog").json()
    reply = launcher.client.post(f"/v1/datasets/catalog/{_KEY}/download")

    assert listing["available"] is False
    assert listing["lifetime_seconds"] == 3600
    assert {entry["state"] for entry in listing["entries"]} == {"absent"}
    assert len(listing["entries"]) == len(CATALOG)
    if not options.get("datasets", True):
        assert listing["free_bytes"] == 0
    assert reply.status_code == 409
    assert reply.json()["error"].startswith("catalog_unavailable")
    assert launcher.docker.created == []


def test_a_completed_download_is_renamed_into_place(launcher: _Launcher) -> None:
    container = _download(launcher)
    staged = launcher.staging / _KEY
    (staged / "cl.owl").write_bytes(b"owl")
    (staged / COMPLETE_MARKER).write_bytes(b"")
    container.status = "exited"

    launcher.server.monitor_downloads()

    assert sorted(path.name for path in (launcher.root / _KEY).iterdir()) == ["cl.owl"]
    assert not staged.exists()
    assert container.id not in launcher.docker.items
    assert launcher.entry()["state"] == "present"
    assert launcher.client.get("/v1/datasets/sources").json()["keys"] == [_KEY]


@pytest.mark.parametrize(
    ("exit_code", "log", "error"),
    [
        (1, b"downloading x\ndownload failed: cl.owl has SHA-256 1, expected 2\n\n", None),
        (0, b"downloading x\n", "downloading x"),
        (137, b"", "the downloader exited with code 137"),
    ],
    ids=["failure", "exit-without-marker", "killed-silently"],
)
def test_a_failed_download_records_its_last_line_and_removes_its_traces(
    launcher: _Launcher, exit_code: int, log: bytes, error: str | None
) -> None:
    container = _download(launcher)
    (launcher.staging / _KEY / "cl.owl.part").write_bytes(b"x")
    container.status, container.exit_code, container.log = "exited", exit_code, log

    launcher.server.monitor_downloads()

    entry = launcher.entry()
    assert entry["state"] == "failed"
    assert entry["error"] == (error or "download failed: cl.owl has SHA-256 1, expected 2")
    assert not (launcher.staging / _KEY).exists()
    assert not (launcher.root / _KEY).exists()
    assert container.id not in launcher.docker.items


def test_a_failed_entry_downloads_again(launcher: _Launcher) -> None:
    container = _download(launcher)
    container.status, container.exit_code = "exited", 1
    launcher.server.monitor_downloads()

    _download(launcher)

    assert launcher.entry()["state"] == "downloading"


def test_a_download_past_the_lifetime_cap_is_stopped_and_failed(
    launcher: _Launcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(downloads, "monotonic", lambda: now[0])
    container = _download(launcher)

    now[0] += 3600
    launcher.server.monitor_downloads()
    assert launcher.entry()["state"] == "downloading"

    now[0] += 1
    launcher.server.monitor_downloads()

    entry = launcher.entry()
    assert entry["state"] == "failed"
    assert entry["error"] == "the download ran past the launcher's lifetime cap of 3600 s"
    assert container.id not in launcher.docker.items
    assert not (launcher.staging / _KEY).exists()


def test_a_vanished_downloader_fails_the_download(launcher: _Launcher) -> None:
    container = _download(launcher)
    container.remove(force=True)

    launcher.server.monitor_downloads()

    assert launcher.entry()["error"] == "the downloader container disappeared"


def test_startup_discards_leftover_downloads_and_their_containers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = _launcher(tmp_path, monkeypatch)
    leftover = launcher.docker.add({MARKER_LABEL: "test", DOWNLOAD_LABEL: _KEY})
    job = launcher.docker.add({MARKER_LABEL: "test", "openscientist.job_id": "job"})
    foreign = launcher.docker.add({MARKER_LABEL: "other", DOWNLOAD_LABEL: _KEY})
    partial = launcher.staging / _KEY
    partial.mkdir(parents=True)
    (partial / "cl.owl.part").write_bytes(b"x")
    (launcher.staging / "stray").write_bytes(b"x")
    (launcher.root / "go-2026-08-05").mkdir()

    with launcher.client as client:
        listing = client.get("/v1/datasets/catalog").json()

    assert list(launcher.staging.iterdir()) == []
    assert set(launcher.docker.items) == {job.id, foreign.id}
    assert leftover.id not in launcher.docker.items
    states = {entry["key"]: entry["state"] for entry in listing["entries"]}
    assert states[_KEY] == "absent"
    assert states["go-2026-08-05"] == "present"


def test_the_staging_directory_is_never_a_source(launcher: _Launcher) -> None:
    _download(launcher)
    (launcher.root / "mondo-2026-12-01").mkdir()

    assert launcher.client.get("/v1/datasets/sources").json() == {
        "configured": True,
        "keys": ["mondo-2026-12-01"],
    }
    assert launcher.client.get(f"/v1/datasets/sources/{DOWNLOADS_DIR}").status_code == 404
    assert os.listdir(launcher.staging) == [_KEY]
