"""End-to-end stdio tests for the standalone `read_document` tool."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

import pymupdf  # type: ignore[import-untyped]
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import TextContent
from sqlalchemy import delete

from openscientist.database import async_session_local
from openscientist.database.models.job import Job
from openscientist_tools.document import read_document
from openscientist_tools.knowledge import read_knowledge_state
from openscientist_tools.state import STATE
from tests.bound_job import bound_job

type ReadDocument = Callable[[Path, str], Awaitable[str]]


def _make_pdf(path: Path, body: str) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), body, fontsize=11)
    doc.save(path)
    doc.close()


@pytest.fixture
def read_document_in(
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    _apply_migrations_once: None,
) -> ReadDocument:
    """Call the tool in a spawned server bound to a new job in ``job_dir``."""

    async def call(job_dir: Path, file_path: str) -> str:
        job_id = uuid4()
        async with async_session_local() as setup:
            setup.add(
                Job(
                    id=job_id,
                    research_question="read_document test",
                    llm_provider="mock",
                    llm_config={"model": "mock-model-v1"},
                    status="pending",
                )
            )
            await setup.commit()
        env = server_env(job_dir, OPENSCIENTIST_JOB_ID=str(job_id))
        env["DATABASE_URL"] = test_database_url
        env["OPENSCIENTIST_SECRET_KEY"] = os.environ["OPENSCIENTIST_SECRET_KEY"]
        try:
            async with stdio_client(server_params(env)) as (receive, send):
                async with ClientSession(receive, send) as session:
                    await session.initialize()
                    result = await session.call_tool("read_document", {"file_path": file_path})
                    (block,) = result.content
                    assert isinstance(block, TextContent)
                    return block.text
        finally:
            async with async_session_local() as cleanup:
                await cleanup.execute(delete(Job).where(Job.id == job_id))
                await cleanup.commit()

    return call


async def test_a_read_and_a_failed_read_are_logged_as_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _apply_migrations_once: None
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "note.txt").write_text("insider note 78")
    monkeypatch.setattr(STATE, "job_dir", tmp_path)
    async with bound_job(monkeypatch):
        await read_document("note.txt")
        await read_document("missing.pdf")
        listing = await read_knowledge_state(kind="runs")
        details = await read_knowledge_state(ids=["R001", "R002"])
    assert "R001 · iteration 1 · read_document · succeeded · Read note.txt" in listing
    assert "R002 · iteration 1 · read_document · failed · Read missing.pdf" in listing
    assert "insider note 78" in details
    assert "File not found: missing.pdf" in details


async def test_reads_absolute_path(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    pdf = tmp_path / "sample.pdf"
    _make_pdf(pdf, "hello standalone reader")
    text = await read_document_in(tmp_path, str(pdf))
    assert text.startswith("[PDF: ")
    assert "hello standalone reader" in text


async def test_reads_relative_path_from_job_data_dir(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    (tmp_path / "data").mkdir()
    _make_pdf(tmp_path / "data" / "sample.pdf", "content via relative path")
    text = await read_document_in(tmp_path, "sample.pdf")
    assert text.startswith("[PDF: ")
    assert "content via relative path" in text


async def test_relative_path_strips_nested_components(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    (tmp_path / "data").mkdir()
    _make_pdf(tmp_path / "data" / "sample.pdf", "basename-only resolution")
    text = await read_document_in(tmp_path, "ignored_subdir/sample.pdf")
    assert "basename-only resolution" in text


async def test_missing_file_lists_available_files(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "other.txt").write_text("present")
    text = await read_document_in(tmp_path, "missing.pdf")
    assert text.startswith("❌ File not found: missing.pdf")
    assert "  - other.txt" in text


async def test_missing_file_with_no_data_dir(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    text = await read_document_in(tmp_path, "missing.pdf")
    # The error names the missing file
    assert text.startswith("❌ File not found")
    assert "missing.pdf" in text


async def test_absolute_path_outside_job_dir_refused(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    job_dir = tmp_path / "job"
    (job_dir / "data").mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET-42")
    text = await read_document_in(job_dir, str(secret))
    assert "TOPSECRET-42" not in text
    assert text.startswith("❌")


async def test_traversal_path_outside_job_dir_refused(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    job_dir = tmp_path / "job"
    (job_dir / "data").mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET-43")
    text = await read_document_in(job_dir, f"{job_dir}/data/../../secret.txt")
    assert "TOPSECRET-43" not in text
    assert text.startswith("❌")


async def test_symlink_pointing_out_of_job_dir_refused(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    job_dir = tmp_path / "job"
    (job_dir / "data").mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET-44")
    (job_dir / "data" / "link.txt").symlink_to(secret)
    text = await read_document_in(job_dir, "link.txt")
    assert "TOPSECRET-44" not in text
    assert text.startswith("❌")


async def test_absolute_path_inside_job_dir_read(
    tmp_path: Path,
    read_document_in: ReadDocument,
) -> None:
    job_dir = tmp_path / "job"
    (job_dir / "data").mkdir(parents=True)
    note = job_dir / "data" / "note.txt"
    note.write_text("insider note 77")
    text = await read_document_in(job_dir, str(note))
    assert "insider note 77" in text
