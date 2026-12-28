"""The dataset source, a directory whose top-level directories are dataset versions.

The web names a version by its source key, the directory's name, and never by a
path. Only a plain directory directly under the root is a source.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import TypedDict

#: A source key is one path component, so it can never leave the root.
SOURCE_KEY = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,254}$")
#: How many top-level entries a measure lists.
ENTRY_LIMIT = 200
#: How many sources the launcher walks at once, apart from executor runs and waits.
MEASURE_THREADS = 4
#: A dataset's path name, which containers see as ``/datasets/<slug>``.
DATASET_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
#: Where containers see the datasets.
DATASETS_MOUNT = "/datasets"
#: How many datasets one container mounts at most.
MAX_DATASETS = 500


class Measure(TypedDict):
    key: str
    size_bytes: int
    file_count: int
    entries: list[str]


def source_keys(root: Path) -> list[str]:
    """The keys of the plain directories directly under ``root``, sorted."""
    with os.scandir(root) as listing:
        return sorted(
            entry.name
            for entry in listing
            if SOURCE_KEY.match(entry.name) and entry.is_dir(follow_symlinks=False)
        )


def source_path(root: Path, key: str) -> Path | None:
    """The directory ``key`` names under ``root``, or None for anything else."""
    if not SOURCE_KEY.match(key):
        return None
    path = root / key
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    return path if stat.S_ISDIR(mode) else None


def _refuse(error: OSError) -> None:
    raise error


def measure_source(root: Path, key: str) -> Measure | None:
    """The size, file count and top-level entries of the source ``key``, or None
    when ``root`` holds no such source. Symlinks count as entries, never
    followed. A directory it cannot read raises ``OSError``."""
    path = source_path(root, key)
    if path is None:
        return None
    size = 0
    files = 0
    for directory, _, names in os.walk(path, onerror=_refuse):
        for name in names:
            info = os.lstat(os.path.join(directory, name))
            if stat.S_ISREG(info.st_mode):
                size += info.st_size
                files += 1
    with os.scandir(path) as listing:
        entries = sorted(
            f"{entry.name}/" if entry.is_dir(follow_symlinks=False) else entry.name
            for entry in listing
        )
    return {
        "key": key,
        "size_bytes": size,
        "file_count": files,
        "entries": entries[:ENTRY_LIMIT],
    }
