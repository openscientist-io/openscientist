"""Report downloads with viewer-specific input exclusions."""

import logging
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException, status
from fastapi.responses import Response

from openscientist.artifact_packager import MAX_ARTIFACT_FILE_SIZE_BYTES
from openscientist.job_files import job_file_exists, serve_job_file, try_open_job_file
from openscientist.report.pdf import (
    ReportPdfBusyError,
    ReportPdfLimitError,
    render_report_pdf_isolated,
)

logger = logging.getLogger(__name__)


def report_source_available(job_dir: Path) -> bool:
    """Whether the job's markdown report can be opened for rendering, which
    rules out a missing, linked or oversized file before any renderer starts."""
    source = try_open_job_file(job_dir, "final_report.md", max_size=MAX_ARTIFACT_FILE_SIZE_BYTES)
    if source is None:
        return False
    source.close()
    return True


async def render_report_pdf_for_download(
    job_dir: Path,
    run_environment: str | None,
    *,
    public_reader: bool,
) -> bytes:
    """Render the job's report PDF for the viewer, answering each renderer
    failure with its HTTP error."""
    try:
        return await render_report_pdf_isolated(
            job_dir, run_environment, public_reader=public_reader
        )
    except ReportPdfBusyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Report rendering is busy. Try again later.",
            headers={"Retry-After": "5"},
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="The report took too long to render.",
        ) from exc
    except ReportPdfLimitError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The report exceeds the rendering limits.",
        ) from exc
    except FileNotFoundError as exc:
        logger.warning(
            "Report PDF rendering failed for %s because the report source is missing or unreadable",
            job_dir.name,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Report not found"
        ) from exc
    except Exception as exc:
        logger.warning("Report PDF rendering failed for %s: %s", job_dir.name, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The report could not be rendered.",
        ) from exc


async def report_pdf_for_archive(
    job_dir: Path,
    run_environment: str | None,
    *,
    public_reader: bool,
) -> tuple[bytes | None, str | None]:
    """The report PDF an artifacts ZIP carries for the viewer, rendered now,
    and the reason when it cannot be rendered. A public reader's ZIP and a job
    without a markdown report carry none. A busy renderer still raises, since
    a retry gets the complete ZIP."""
    if public_reader or not report_source_available(job_dir):
        return None, None
    try:
        return (
            await render_report_pdf_for_download(job_dir, run_environment, public_reader=False),
            None,
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            raise
        return None, exc.detail


async def report_download_response(
    job_dir: Path,
    download_label: str,
    *,
    public_reader: bool = False,
    run_environment: str | None = None,
) -> Response:
    """Render the job's report PDF for the viewer, never caching it. A viewer
    with direct access to a job without a markdown report gets its saved
    HTML or legacy report instead."""
    if report_source_available(job_dir):
        rendered = await render_report_pdf_for_download(
            job_dir, run_environment, public_reader=public_reader
        )
        filename = quote(f"{download_label}_final_report.pdf")
        return Response(
            rendered,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename*=utf-8''{filename}"},
        )
    if public_reader:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    if job_file_exists(job_dir, "final_report.md"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The report is too large to download",
        )

    for name, media_type in (
        ("final_report.html", "text/html"),
        ("report.pdf", "application/pdf"),
        ("report.md", "text/markdown"),
    ):
        job_file = try_open_job_file(job_dir, name, max_size=MAX_ARTIFACT_FILE_SIZE_BYTES)
        if job_file is not None:
            return serve_job_file(
                job_file,
                media_type=media_type,
                filename=f"{download_label}_{name}",
            )

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
