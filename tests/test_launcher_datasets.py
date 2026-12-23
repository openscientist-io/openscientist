"""The launcher lists and measures only plain directories directly under its dataset source."""

from __future__ import annotations

from pathlib import Path

import pytest

from openscientist_launcher.config import LauncherConfig
from openscientist_launcher.datasets import measure_source, source_keys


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


def test_the_dataset_source_is_optional() -> None:
    env = {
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
    assert LauncherConfig.from_env(env).datasets_root is None
    configured = LauncherConfig.from_env({**env, "DATASETS_ROOT": "/srv/datasets"})
    assert configured.datasets_root == Path("/srv/datasets")
