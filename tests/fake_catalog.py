"""A launcher answering the dataset catalog contract from entries a test moves between states."""

from __future__ import annotations

import threading
from uuid import uuid4

from openscientist.job_container.launcher_client import (
    CatalogConflictError,
    CatalogEntry,
    CatalogEntryUnknownError,
    CatalogResponse,
    CatalogSpaceError,
    CatalogState,
    DatasetMeasureResponse,
    LauncherError,
)


def catalog_entry(
    name: str = "MONDO disease ontology", *, state: CatalogState = "absent", slug: str = ""
) -> CatalogEntry:
    """An entry whose key and path name are unique to the test."""
    slug = slug or f"mondo-{uuid4().hex[:10]}"
    return {
        "key": f"{slug}-2026-12-01",
        "slug": slug,
        "name": name,
        "description": "Diseases and their relations.",
        "agent_notes": f"# ENDPOINT: /datasets/{slug}",
        "release": "v2026-12-01",
        "licence": "CC BY 4.0",
        "source_url": "https://example.org/mondo.owl",
        "kind": "ontology",
        "download_bytes": 255_221_836,
        "disk_bytes": 700_000_000,
        "state": state,
        "received_bytes": None,
        "error": None,
    }


class FakeCatalog:
    """The launcher's catalog calls, answering as the launcher contract says."""

    def __init__(self, *entries: CatalogEntry, free_bytes: int = 10**12) -> None:
        self._lock = threading.Lock()
        self.entries = {entry["key"]: entry.copy() for entry in entries}
        self.available = True
        self.free_bytes = free_bytes
        self.lifetime_seconds = 3600
        self.outage: LauncherError | None = None
        self.download_outage: LauncherError | None = None
        self.measure_outage: LauncherError | None = None
        self.downloads: list[str] = []
        self.measures: list[str] = []

    def __call__(self) -> FakeCatalog:
        """Stands in for ``LauncherClient()``."""
        return self

    def move(
        self,
        key: str,
        state: CatalogState,
        *,
        received_bytes: int | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            entry = self.entries[key]
            entry["state"] = state
            entry["received_bytes"] = received_bytes
            entry["error"] = error

    def dataset_catalog(self) -> CatalogResponse:
        if self.outage is not None:
            raise self.outage
        with self._lock:
            entries = [entry.copy() for entry in self.entries.values()]
        return {
            "available": self.available,
            "free_bytes": self.free_bytes if self.available else 0,
            "lifetime_seconds": self.lifetime_seconds,
            "entries": entries,
        }

    def download_catalog_entry(self, key: str) -> None:
        if self.download_outage is not None:
            raise self.download_outage
        with self._lock:
            entry = self.entries.get(key)
            if entry is None:
                raise CatalogEntryUnknownError("not_found", f"not_found: no catalog entry {key}")
            if not self.available or entry["state"] in ("present", "downloading"):
                raise CatalogConflictError("catalog_busy", f"catalog_busy: {key} is busy")
            if entry["disk_bytes"] > self.free_bytes:
                raise CatalogSpaceError("storage_reserve", "storage_reserve: not enough space")
            entry["state"] = "downloading"
            entry["received_bytes"] = 0
            entry["error"] = None
            self.downloads.append(key)

    def measure_dataset(self, key: str) -> DatasetMeasureResponse:
        self.measures.append(key)
        if self.measure_outage is not None:
            raise self.measure_outage
        return {"key": key, "size_bytes": 431_517_230, "file_count": 12, "entries": ["oxigraph/"]}
