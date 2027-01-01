"""The downloader, ``python -m openscientist_launcher.fetch <key>``.

It runs in its own container with one directory mounted, fetches the entry's
pinned files there, checks their size and SHA-256, prepares them for agents
and writes the completion marker last. Its last output line is the reason
when it fails.
"""

from __future__ import annotations

import gzip
import hashlib
import mmap
import os
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, cast

import requests

from openscientist_launcher.catalog import (
    CATALOG_BY_KEY,
    COMPLETE_MARKER,
    DOWNLOAD_MOUNT,
    GZIP_SUFFIX,
    PARTIAL_SUFFIX,
    CatalogEntry,
    Kind,
    PinnedFile,
    genome_fasta_name,
    pinned_relative_path,
)

OXIGRAPH_DIR = "oxigraph"
ATTEMPTS = 10
FIRST_BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 60.0
CHUNK_BYTES = 1024**2
COPY_BYTES = 16 * 1024**2
TIMEOUT_SECONDS = (30, 120)
USER_AGENT = "OpenScientist/1.0 (+https://github.com/openscientist-io/openscientist)"


class FetchError(Exception):
    """A failure no retry can mend."""


class _InterruptedError(Exception):
    """A transfer that ended early and resumes from where it stopped."""


_RETRYABLE = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
    _InterruptedError,
)


def _say(message: str) -> None:
    print(message, flush=True)


def _transfer(session: requests.Session, pinned: PinnedFile, partial: Path) -> None:
    """Append the rest of ``pinned`` to ``partial``, resuming with ``Range``."""
    have = partial.stat().st_size if partial.exists() else 0
    if have > pinned.size:
        partial.unlink()
        have = 0
    if have == pinned.size:
        return
    headers = {"Accept-Encoding": "identity"}
    if have:
        headers["Range"] = f"bytes={have}-"
    with session.get(pinned.url, headers=headers, stream=True, timeout=TIMEOUT_SECONDS) as reply:
        if reply.status_code >= 500 or reply.status_code == 429:
            raise _InterruptedError(f"HTTP {reply.status_code}")
        if reply.status_code == 206 and have:
            mode = "ab"
        elif reply.status_code == 200:
            mode, have = "wb", 0
        else:
            raise FetchError(f"{pinned.url} answered HTTP {reply.status_code}")
        with partial.open(mode) as out:
            for chunk in reply.iter_content(CHUNK_BYTES):
                have += len(chunk)
                if have > pinned.size:
                    raise FetchError(f"{pinned.name} is larger than its pinned {pinned.size} bytes")
                out.write(chunk)
    if have < pinned.size:
        raise _InterruptedError(f"the transfer stopped at {have} of {pinned.size} bytes")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(COPY_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def download(
    session: requests.Session,
    pinned: PinnedFile,
    directory: Path,
    *,
    target: Path | None = None,
    attempts: int = ATTEMPTS,
    backoff_seconds: float = FIRST_BACKOFF_SECONDS,
) -> Path:
    """Fetch ``pinned`` into ``directory``, retrying a refused or broken
    connection with backoff, and return the verified file."""
    target = target or directory / pinned.name
    partial = target.with_name(f"{target.name}{PARTIAL_SUFFIX}")
    target.parent.mkdir(parents=True, exist_ok=True)
    _say(f"downloading {pinned.url}")
    for attempt in range(1, attempts + 1):
        try:
            _transfer(session, pinned, partial)
            break
        except _RETRYABLE as exc:
            if attempt == attempts:
                raise FetchError(f"{pinned.url} failed {attempts} times, last with {exc}") from exc
            delay = min(backoff_seconds * 2 ** (attempt - 1), MAX_BACKOFF_SECONDS)
            _say(f"retrying {pinned.name} in {delay:g} s after {exc}")
            time.sleep(delay)
    digest = _sha256(partial)
    if digest != pinned.sha256:
        partial.unlink()
        raise FetchError(f"{pinned.name} has SHA-256 {digest}, expected {pinned.sha256}")
    partial.rename(target)
    return target


def write_fasta_index(fasta: Path, index: Path) -> None:
    """Write the samtools faidx index of ``fasta``, whose sequences must have
    lines of one length except their last, ended by ``\\n``."""
    lines: list[str] = []
    with fasta.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        size = len(data)
        if size and data[0:1] != b">":
            raise FetchError(f"{fasta.name} does not start with a FASTA header")
        header = 0
        while header < size:
            header_end = data.find(b"\n", header)
            if header_end < 0:
                raise FetchError(f"{fasta.name} ends inside a header")
            name = data[header + 1 : header_end].split(maxsplit=1)
            if not name:
                raise FetchError(f"{fasta.name} has a header without a name at byte {header}")
            start = header_end + 1
            following = data.find(b"\n>", header_end)
            end = size if following < 0 else following + 1
            lines.append(_index_line(fasta.name, name[0].decode(), data[start:end], start))
            header = end
    index.write_text("".join(lines), encoding="utf-8")


def _index_line(file_name: str, name: str, block: bytes, offset: int) -> str:
    if not block:
        return f"{name}\t0\t{offset}\t0\t0\n"
    if not block.endswith(b"\n") or b"\r" in block:
        raise FetchError(f"{file_name} sequence {name} has lines not ended by a bare newline")
    line_bytes = block.index(b"\n") + 1
    line_bases = line_bytes - 1
    full_lines, remainder = divmod(len(block), line_bytes)
    newlines = block.count(b"\n")
    if newlines != full_lines + (1 if remainder else 0) or (
        block[line_bases::line_bytes] != b"\n" * full_lines
    ):
        raise FetchError(f"{file_name} sequence {name} has lines of different lengths")
    return f"{name}\t{len(block) - newlines}\t{offset}\t{line_bases}\t{line_bytes}\n"


def _prepare_genome(pinned: PinnedFile, directory: Path) -> None:
    compressed = directory / pinned.name
    fasta = directory / genome_fasta_name(pinned)
    _say(f"decompressing {compressed.name}")
    with gzip.open(compressed, "rb") as source, fasta.open("wb") as target:
        shutil.copyfileobj(source, target, COPY_BYTES)
    _say(f"indexing {fasta.name}")
    write_fasta_index(fasta, fasta.with_name(f"{fasta.name}.fai"))
    compressed.unlink()


def _build_store(owl: Path, directory: Path) -> None:
    import pyoxigraph

    _say(f"loading {owl.name} into an Oxigraph store")
    store = pyoxigraph.Store(str(directory / OXIGRAPH_DIR))
    if owl.name.endswith(GZIP_SUFFIX):
        with gzip.open(owl, "rb") as stream:
            store.bulk_load(input=cast("BinaryIO", stream), format=pyoxigraph.RdfFormat.RDF_XML)
    else:
        store.bulk_load(path=str(owl), format=pyoxigraph.RdfFormat.RDF_XML)
    store.optimize()
    store.flush()
    _say(f"the store holds {len(store)} triples")
    del store


def _open_permissions(directory: Path) -> None:
    """Make every directory 0755 and every file 0644."""
    directory.chmod(0o755)
    for parent, directories, files in os.walk(directory):
        for name in directories:
            os.chmod(os.path.join(parent, name), 0o755)
        for name in files:
            path = os.path.join(parent, name)
            os.chmod(path, 0o644)


def fetch(
    entry: CatalogEntry,
    directory: Path,
    *,
    session: requests.Session | None = None,
    attempts: int = ATTEMPTS,
    backoff_seconds: float = FIRST_BACKOFF_SECONDS,
) -> None:
    """Fetch and prepare ``entry`` in ``directory``, then write the marker."""
    with session or requests.Session() as client:
        client.headers["User-Agent"] = USER_AGENT
        for pinned in entry.files:
            download(
                client,
                pinned,
                directory,
                target=directory / pinned_relative_path(entry, pinned),
                attempts=attempts,
                backoff_seconds=backoff_seconds,
            )
    for pinned in entry.files:
        if entry.kind is Kind.GENOME:
            _prepare_genome(pinned, directory)
        elif entry.kind is Kind.ONTOLOGY:
            _build_store(directory / pinned.name, directory)
    _open_permissions(directory)
    marker = directory / COMPLETE_MARKER
    marker.write_bytes(b"")
    marker.chmod(0o644)
    _say(f"{entry.key} is complete")


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1 or arguments[0] not in CATALOG_BY_KEY:
        _say(f"usage: python -m openscientist_launcher.fetch <key>, got {arguments}")
        return 2
    os.umask(0o022)
    try:
        fetch(CATALOG_BY_KEY[arguments[0]], Path(DOWNLOAD_MOUNT))
    except Exception as exc:
        _say(f"download failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
