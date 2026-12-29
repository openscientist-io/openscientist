"""The launcher lists and measures only plain directories directly under its dataset source."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from openscientist_launcher import api
from openscientist_launcher.catalog import DOWNLOADS_DIR
from openscientist_launcher.config import LauncherConfig
from openscientist_launcher.datasets import MEASURE_THREADS, measure_source, source_keys

_ENV = {
    "LAUNCHER_BACKEND": "docker",
    "JOBS_ROOT": "/srv/jobs",
    "AGENT_IMAGE": "agent",
    "EXECUTOR_IMAGE": "executor",
    "AGENT_IMAGE_DIGESTS": "sha256:" + "a" * 64,
    "EXECUTOR_IMAGE_DIGESTS": "sha256:" + "b" * 64,
    "LAUNCHER_INSTANCE_ID": "test",
    "AGENT_MAX_MEMORY_MIB": "1024",
    "EXECUTOR_MAX_MEMORY_MIB": "1024",
    "MAX_LIFETIME_SECONDS": "60",
    "AGENT_MAX_CPU": "1",
    "EXECUTOR_MAX_CPU": "1",
}


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "datasets"
    atlas = root / "mouse-liver-v1"
    (atlas / "raw").mkdir(parents=True)
    (atlas / "atlas.h5ad").write_bytes(b"x" * 1000)
    (atlas / "raw" / "counts.csv").write_bytes(b"y" * 24)
    (atlas / "outside").symlink_to(tmp_path / "secret.txt")
    (tmp_path / "secret.txt").write_bytes(b"z" * 5000)
    (atlas / "linked-dir").symlink_to(tmp_path, target_is_directory=True)
    (root / "tcga_brca.2026").mkdir()
    (root / ".hidden").mkdir()
    (root / "notes.txt").write_text("not a dataset")
    (root / "elsewhere").symlink_to(tmp_path, target_is_directory=True)
    return root


def test_only_plain_directories_with_valid_names_are_sources(source: Path) -> None:
    assert source_keys(source) == ["mouse-liver-v1", "tcga_brca.2026"]


def test_the_catalog_staging_directory_is_never_a_source(source: Path) -> None:
    (source / DOWNLOADS_DIR / "hg38-ucsc-2014-01").mkdir(parents=True)

    assert source_keys(source) == ["mouse-liver-v1", "tcga_brca.2026"]
    assert measure_source(source, DOWNLOADS_DIR) is None


def test_a_measure_counts_regular_files_and_never_follows_a_symlink(source: Path) -> None:
    assert measure_source(source, "mouse-liver-v1") == {
        "key": "mouse-liver-v1",
        "size_bytes": 1024,
        "file_count": 2,
        "entries": ["atlas.h5ad", "linked-dir", "outside", "raw/"],
    }


@pytest.mark.parametrize(
    "key", ["..", ".", "../datasets", "mouse-liver-v1/raw", "elsewhere", "notes.txt", "missing"]
)
def test_a_key_naming_anything_but_a_source_measures_nothing(source: Path, key: str) -> None:
    assert measure_source(source, key) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a directory of mode 000")
def test_an_unreadable_directory_fails_the_measure_instead_of_shrinking_it(
    source: Path,
) -> None:
    locked = source / "mouse-liver-v1" / "locked"
    locked.mkdir()
    (locked / "cells.h5ad").write_bytes(b"x" * 5000)
    locked.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            measure_source(source, "mouse-liver-v1")
    finally:
        locked.chmod(0o755)


def test_the_dataset_source_is_optional() -> None:
    assert LauncherConfig.from_env(_ENV).datasets_root is None
    configured = LauncherConfig.from_env({**_ENV, "DATASETS_ROOT": "/srv/datasets"})
    assert configured.datasets_root == Path("/srv/datasets")


class _SlowSource:
    """A launcher server whose measures block until released and whose executor runs return at once."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self._lock = threading.Lock()
        self.walking = 0
        self.most = 0

    def enforce_storage_reserve(self) -> None:
        return None

    def close(self) -> None:
        return None

    def run_exec(self, body: object) -> dict[str, object]:
        return {"ran": True}

    def measure_dataset(self, key: str) -> dict[str, object]:
        with self._lock:
            self.walking += 1
            self.most = max(self.most, self.walking)
        try:
            assert self.release.wait(10), "the test never released the measure"
        finally:
            with self._lock:
                self.walking -= 1
        return {"key": key, "size_bytes": 0, "file_count": 0, "entries": []}


def test_measures_queue_among_themselves_and_never_hold_up_an_executor_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _SlowSource()
    monkeypatch.setattr(api, "Server", lambda config: source)
    monkeypatch.setattr(api, "LONG_CALL_THREADS", 1)
    config = LauncherConfig.from_env({**_ENV, "DATASETS_ROOT": "/srv/datasets"})
    with TestClient(api.create_app(config)) as client:
        walkers = [
            threading.Thread(target=client.get, args=(f"/v1/datasets/sources/key-{number}",))
            for number in range(MEASURE_THREADS + 2)
        ]
        replies: list[object] = []
        executor = threading.Thread(
            target=lambda: replies.append(client.post("/v1/exec", json={}).json())
        )
        try:
            for walker in walkers:
                walker.start()
            deadline = time.monotonic() + 5
            while source.walking < MEASURE_THREADS:
                assert time.monotonic() < deadline, f"only {source.walking} measures started"
                time.sleep(0.01)
            executor.start()
            executor.join(5)
            assert replies == [{"ran": True}]
        finally:
            source.release.set()
            for walker in walkers:
                walker.join(10)
            if executor.ident is not None:
                executor.join(10)
    assert source.most == MEASURE_THREADS
