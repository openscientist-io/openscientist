"""Report PDFs rendered on request by WeasyPrint in a resource-limited child."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import cast

from openscientist.artifact_packager import MAX_ARTIFACT_FILE_SIZE_BYTES
from openscientist.report_pdf_worker import EXIT_REPORT_MISSING, EXIT_RESOURCE_LIMIT
from openscientist.settings import get_settings

logger = logging.getLogger(__name__)
_render_lock = threading.Lock()
#: Renders running in this web process, keyed by whether they are for a public reader.
_active_renders = {True: 0, False: 0}


class ReportPdfBusyError(Exception):
    """Every render slot of the viewer's pool is occupied."""


class ReportPdfLimitError(Exception):
    """The report exceeded the renderer's resource limits."""


@contextmanager
def _render_slot(public_reader: bool, limit: int) -> Iterator[None]:
    with _render_lock:
        if _active_renders[public_reader] >= limit:
            raise ReportPdfBusyError
        _active_renders[public_reader] += 1
    try:
        yield
    finally:
        with _render_lock:
            _active_renders[public_reader] -= 1


async def render_report_pdf_isolated(
    job_dir: Path,
    run_environment: str | None = None,
    *,
    public_reader: bool,
) -> bytes:
    """Render the job's report in a resource-limited child without caching it.

    A public reader's render takes a slot of the public pool, and anyone else's
    a slot of the pool for viewers with direct access."""
    limits = get_settings().report_pdf
    slots = limits.public_max_concurrent if public_reader else limits.owner_max_concurrent
    with (
        _render_slot(public_reader, slots),
        tempfile.TemporaryFile() as output,
        tempfile.TemporaryFile() as errors,
    ):
        async with asyncio.timeout(limits.timeout_seconds):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "openscientist.report_pdf_worker",
                str(limits.memory_mb),
                str(limits.cpu_seconds),
                str(MAX_ARTIFACT_FILE_SIZE_BYTES),
                json.dumps(
                    {
                        "job_dir": str(job_dir),
                        "run_environment": run_environment,
                        "public_reader": public_reader,
                    }
                ),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=output,
                stderr=errors,
                start_new_session=True,
            )
            try:
                returncode = await process.wait()
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await asyncio.wait_for(process.wait(), timeout=5)
        if returncode == EXIT_REPORT_MISSING:
            raise FileNotFoundError
        if returncode in (EXIT_RESOURCE_LIMIT, -signal.SIGKILL, -signal.SIGXCPU, -signal.SIGXFSZ):
            raise ReportPdfLimitError
        if returncode != 0:
            errors.seek(max(0, errors.tell() - 16 * 1024))
            logger.error(
                "Report PDF renderer failed for %s with status %s\n%s",
                job_dir.name,
                returncode,
                errors.read(16 * 1024).decode("utf-8", errors="replace"),
            )
            raise RuntimeError("Report PDF rendering failed")
        if output.tell() > MAX_ARTIFACT_FILE_SIZE_BYTES:
            raise ReportPdfLimitError
        output.seek(0)
        return output.read(MAX_ARTIFACT_FILE_SIZE_BYTES)


def render_report_pdf(
    job_dir: Path,
    run_environment: str | None = None,
    *,
    public_reader: bool,
) -> bytes:
    """Render the job's report without reading persisted reports or fetching
    external resources. ``public_reader`` leaves out the files the artifacts
    ZIP withholds from a reader who has the job only because it is public."""
    from weasyprint import HTML  # type: ignore[import-untyped]
    from weasyprint.urls import URLFetcher  # type: ignore[import-untyped]

    from openscientist.report.renderer import render_report_html

    html = render_report_html(
        job_dir / "final_report.md",
        job_dir,
        embed_images=True,
        run_environment=run_environment,
        public_reader=public_reader,
    )
    return cast(
        bytes, HTML(string=html, url_fetcher=URLFetcher(allowed_protocols={"data"})).write_pdf()
    )
