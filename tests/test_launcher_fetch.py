"""The downloader fetches pinned files, verifies them and prepares them for agents."""

from __future__ import annotations

import gzip
import hashlib
import stat
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from openscientist.code_executor import execute_sparql_code
from openscientist_launcher import fetch as fetch_module
from openscientist_launcher.catalog import (
    COMPLETE_MARKER,
    CatalogEntry,
    Kind,
    PinnedFile,
    pinned_relative_path,
    received_bytes,
)
from openscientist_launcher.fetch import FetchError, fetch, write_fasta_index

_FASTA = (
    b">chr1 first contig\nACGTACGTAC\nGTacgtNNNN\nACG\n>chr2\nTTTTTTTTTT\nGGGGGGGGGG\n>chrM\nGATC\n"
)

# What samtools 1.21 faidx writes for _FASTA.
_FASTA_INDEX = "chr1\t23\t19\t10\t11\nchr2\t20\t51\t10\t11\nchrM\t4\t79\t4\t5\n"

_OWL = b"""<?xml version="1.0"?>
<rdf:RDF xmlns="http://purl.obolibrary.org/obo/test.owl#"
     xmlns:owl="http://www.w3.org/2002/07/owl#"
     xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
     xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#"
     xmlns:oboInOwl="http://www.geneontology.org/formats/oboInOwl#">
    <owl:Ontology rdf:about="http://purl.obolibrary.org/obo/test.owl"/>
    <owl:Class rdf:about="http://purl.obolibrary.org/obo/CL_0000000">
        <rdfs:label>cell</rdfs:label>
    </owl:Class>
    <owl:Class rdf:about="http://purl.obolibrary.org/obo/CL_0000084">
        <rdfs:subClassOf rdf:resource="http://purl.obolibrary.org/obo/CL_0000000"/>
        <rdfs:label>T cell</rdfs:label>
        <oboInOwl:hasExactSynonym>T lymphocyte</oboInOwl:hasExactSynonym>
    </owl:Class>
</rdf:RDF>
"""


@dataclass
class _Files:
    """What the server serves, and the Range header of every request it got."""

    bodies: dict[str, bytes] = field(default_factory=dict)
    drop_first: set[str] = field(default_factory=set)
    ranges: list[str | None] = field(default_factory=list)
    gzip_paths: set[str] = field(default_factory=set)


@pytest.fixture
def served() -> Iterator[tuple[str, _Files]]:
    files = _Files()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return None

        def do_GET(self) -> None:
            body = files.bodies.get(self.path)
            requested = self.headers.get("Range")
            files.ranges.append(requested)
            if body is None:
                self.send_error(404)
                return
            use_gzip = self.path in files.gzip_paths and "gzip" in self.headers.get(
                "Accept-Encoding", ""
            )
            if use_gzip:
                body = gzip.compress(body)
            start = int(requested.removeprefix("bytes=").rstrip("-")) if requested else 0
            self.send_response(206 if requested else 200)
            if requested:
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            self.send_header("Content-Length", str(len(body) - start))
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            if self.path in files.drop_first:
                files.drop_first.discard(self.path)
                self.wfile.write(body[start : start + len(body) // 2])
                self.wfile.flush()
                self.close_connection = True
                return
            self.wfile.write(body[start:])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", files
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _pinned(base: str, files: _Files, name: str, body: bytes) -> PinnedFile:
    files.bodies[f"/{name}"] = body
    return PinnedFile(url=f"{base}/{name}", size=len(body), sha256=hashlib.sha256(body).hexdigest())


def _entry(kind: Kind, *pinned: PinnedFile) -> CatalogEntry:
    return CatalogEntry(
        key="test-entry-1",
        slug="test-entry",
        name="Test entry",
        description="A test entry.",
        agent_notes="",
        release="1",
        licence="CC0",
        source_url="http://127.0.0.1/",
        kind=kind,
        files=pinned,
        disk_bytes=1,
    )


def _fetch(entry: CatalogEntry, directory: Path) -> None:
    fetch(entry, directory, attempts=3, backoff_seconds=0.01)


def _modes(directory: Path) -> set[tuple[str, int]]:
    return {
        ("dir" if path.is_dir() else "file", stat.S_IMODE(path.stat().st_mode))
        for path in [directory, *directory.rglob("*")]
    }


def test_plain_files_are_verified_and_kept_with_the_marker_last(
    served: tuple[str, _Files], tmp_path: Path
) -> None:
    base, files = served
    vcf = _pinned(base, files, "variants.vcf.gz", b"v" * 5000)
    index = _pinned(base, files, "variants.vcf.gz.tbi", b"i" * 100)
    entry = _entry(Kind.FILES, vcf, index)

    _fetch(entry, tmp_path)

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        COMPLETE_MARKER,
        "variants.vcf.gz",
        "variants.vcf.gz.tbi",
    ]
    assert (tmp_path / "variants.vcf.gz").read_bytes() == b"v" * 5000
    assert received_bytes(entry, tmp_path) == entry.download_bytes
    assert _modes(tmp_path) == {("dir", 0o755), ("file", 0o644)}


def test_files_tree_preserves_paths_when_basenames_repeat(
    served: tuple[str, _Files], tmp_path: Path
) -> None:
    base, files = served
    first_body = b"first"
    second_body = b"second"
    first = PinnedFile(
        url=f"{base}/one/00000000.parquet",
        size=len(first_body),
        sha256=hashlib.sha256(first_body).hexdigest(),
        path="one/00000000.parquet",
    )
    second = PinnedFile(
        url=f"{base}/two/00000000.parquet",
        size=len(second_body),
        sha256=hashlib.sha256(second_body).hexdigest(),
        path="two/00000000.parquet",
    )
    files.bodies["/one/00000000.parquet"] = first_body
    files.bodies["/two/00000000.parquet"] = second_body

    entry = _entry(Kind.FILES_TREE, first, second)
    (tmp_path / "one").mkdir()
    (tmp_path / "one/00000000.parquet.part").write_bytes(first_body[:2])
    assert received_bytes(entry, tmp_path) == 2

    _fetch(entry, tmp_path)

    assert (tmp_path / "one/00000000.parquet").read_bytes() == first_body
    assert (tmp_path / "two/00000000.parquet").read_bytes() == second_body
    assert received_bytes(entry, tmp_path) == entry.download_bytes
    assert (tmp_path / COMPLETE_MARKER).exists()


@pytest.mark.parametrize("path", ["/tmp/escape", "../escape", "one/../../escape"])
def test_files_tree_rejects_unsafe_paths(path: str) -> None:
    entry = _entry(
        Kind.FILES_TREE,
        PinnedFile(url="https://example.test/file", size=1, sha256="0" * 64, path=path),
    )

    with pytest.raises(ValueError, match="invalid pinned path"):
        pinned_relative_path(entry, entry.files[0])


def test_download_requests_identity_instead_of_transparent_gzip(
    served: tuple[str, _Files], tmp_path: Path
) -> None:
    base, files = served
    body = b"0123456789abcdef" * 100
    pinned = _pinned(base, files, "encoded.owl", body)
    files.gzip_paths.add("/encoded.owl")
    (tmp_path / "encoded.owl.part").write_bytes(body[:10])

    with requests.Session() as session:
        result = fetch_module.download(session, pinned, tmp_path, attempts=1, backoff_seconds=0)

    assert result.read_bytes() == body


def test_a_checksum_mismatch_fails_without_the_marker(
    served: tuple[str, _Files], tmp_path: Path
) -> None:
    base, files = served
    pinned = _pinned(base, files, "annotation.gtf.gz", b"a" * 1000)
    files.bodies["/annotation.gtf.gz"] = b"b" * 1000

    with pytest.raises(FetchError, match="SHA-256"):
        _fetch(_entry(Kind.FILES, pinned), tmp_path)

    assert list(tmp_path.iterdir()) == []


def test_a_dropped_connection_resumes_with_a_range_request(
    served: tuple[str, _Files], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fetch_module, "CHUNK_BYTES", 1024)
    base, files = served
    body = bytes(range(256)) * 40
    pinned = _pinned(base, files, "ontology.owl.gz", body)
    files.drop_first.add("/ontology.owl.gz")

    _fetch(_entry(Kind.FILES, pinned), tmp_path)

    assert files.ranges == [None, f"bytes={len(body) // 2}-"]
    assert (tmp_path / "ontology.owl.gz").read_bytes() == body


def test_a_refused_connection_fails_after_its_retries(tmp_path: Path) -> None:
    pinned = PinnedFile(url="http://127.0.0.1:9/gone.owl", size=10, sha256="0" * 64)

    with pytest.raises(FetchError, match="failed 3 times"):
        _fetch(_entry(Kind.FILES, pinned), tmp_path)


def test_a_missing_file_fails_at_once(served: tuple[str, _Files], tmp_path: Path) -> None:
    base, files = served
    pinned = PinnedFile(url=f"{base}/missing.owl", size=10, sha256="0" * 64)

    with pytest.raises(FetchError, match="HTTP 404"):
        _fetch(_entry(Kind.FILES, pinned), tmp_path)

    assert files.ranges == [None]


def test_a_genome_is_decompressed_and_indexed_as_samtools_would(
    served: tuple[str, _Files], tmp_path: Path
) -> None:
    base, files = served
    entry = _entry(Kind.GENOME, _pinned(base, files, "genome.fa.gz", gzip.compress(_FASTA)))

    _fetch(entry, tmp_path)

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        COMPLETE_MARKER,
        "genome.fa",
        "genome.fa.fai",
    ]
    assert (tmp_path / "genome.fa").read_bytes() == _FASTA
    assert (tmp_path / "genome.fa.fai").read_text(encoding="utf-8") == _FASTA_INDEX
    assert received_bytes(entry, tmp_path) == entry.download_bytes
    assert _modes(tmp_path) == {("dir", 0o755), ("file", 0o644)}


@pytest.mark.parametrize(
    "fasta",
    [b">chr1\nACGT\nAC\nACGT\n", b">chr1\nACGT\nACGTA\n", b">chr1\nACGT\nAC", b">chr1\r\nAC\r\n"],
    ids=["short-inner-line", "long-last-line", "no-final-newline", "crlf"],
)
def test_an_irregular_fasta_is_refused(tmp_path: Path, fasta: bytes) -> None:
    (tmp_path / "genome.fa").write_bytes(fasta)

    with pytest.raises(FetchError):
        write_fasta_index(tmp_path / "genome.fa", tmp_path / "genome.fa.fai")


@pytest.mark.parametrize("compressed", [False, True], ids=["owl", "owl.gz"])
def test_an_ontology_gets_a_store_that_the_sparql_language_answers_from(
    served: tuple[str, _Files], tmp_path: Path, compressed: bool
) -> None:
    base, files = served
    name, body = ("cl.owl.gz", gzip.compress(_OWL)) if compressed else ("cl.owl", _OWL)
    dataset = tmp_path / "cl"
    dataset.mkdir()

    _fetch(_entry(Kind.ONTOLOGY, _pinned(base, files, name, body)), dataset)

    assert {path.name for path in dataset.iterdir()} == {COMPLETE_MARKER, name, "oxigraph"}
    assert _modes(dataset) <= {("dir", 0o755), ("file", 0o644)}
    query = (
        f"# ENDPOINT: {dataset}\n"
        "PREFIX obo: <http://purl.obolibrary.org/obo/>\n"
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
        "PREFIX oboInOwl: <http://www.geneontology.org/formats/oboInOwl#>\n"
        "SELECT ?label ?synonym WHERE {\n"
        "  ?cell rdfs:subClassOf+ obo:CL_0000000 ; rdfs:label ?label ;\n"
        "        oboInOwl:hasExactSynonym ?synonym .\n"
        "}"
    )
    result = execute_sparql_code(query, tmp_path)
    assert result["success"], result["error"]
    assert "T cell" in result["output"]
    assert "T lymphocyte" in result["output"]


def test_the_command_reports_its_failure_on_its_last_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing(entry: CatalogEntry, directory: Path) -> None:
        raise FetchError("cl.owl has SHA-256 abc, expected def")

    monkeypatch.setattr(fetch_module, "fetch", failing)

    assert fetch_module.main(["cl-2026-12-22"]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == (
        "download failed: cl.owl has SHA-256 abc, expected def"
    )


def test_the_command_refuses_a_key_outside_the_catalog() -> None:
    assert fetch_module.main(["../etc"]) == 2
