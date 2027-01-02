"""
Artifact packager for OpenScientist jobs.

Provides utilities for packaging job artifacts (reports, plots, logs, data)
into downloadable archives in various formats (ZIP, Markdown, JSON).
"""

import json
import logging
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from openscientist.image_previews import FIGURE_VIEW_DIR
from openscientist.job_files import JobFile, JobFileError, open_job_file, try_open_job_file

logger = logging.getLogger(__name__)

EXCLUDED_FILES_MANIFEST = "EXCLUDED_FILES.txt"
PERSISTED_REPORT_FILES = frozenset({"final_report.html", "report.pdf", "report.html"})
#: The report PDF, rendered on request. A stored copy is never shipped, since
#: it shows the report as an older renderer drew it.
REPORT_PDF_FILE = "final_report.pdf"

# The run's recorded environment, written from the database at the archive root.
# The job directory is agent-writable, so a file there under this name is never
# shipped in its place.
PROVENANCE_FILE = "provenance.json"

# A reader who has the job only because it is public never receives the owner's
# uploads, their viewing copies, saved reports that may inline them, the
# agent's raw tool output, which carries uploaded files verbatim, or the agent
# container's log and final error.
PUBLIC_WITHHELD_DIRS = frozenset({"data", "previews"})
ITERATION_LOG_FILE = "claude_iterations.log"
AGENT_CONTAINER_LOG_FILE = "agent-container.log"
AGENT_ERROR_FILE = "agent-error.txt"
TRANSCRIPT_SUFFIX = "_transcript.json"

# Agent working directories are never artifacts, and most hold credentials: the
# per-job MCP config, session transcripts, and the copied omp credential vault.
_EXCLUDE_DIRS = {
    FIGURE_VIEW_DIR,
    ".agents",
    ".claude",
    ".codex",
    ".omp",
    ".omp-home",
    ".git",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
}
_EXCLUDE_FILES = {"config.json", EXCLUDED_FILES_MANIFEST}

# Chat turn files exchange one turn's conversation between the web and the chat
# container. The request holds the owner's prior messages and the context holds
# the job's knowledge snapshot, so no viewer may download them.
_EXCLUDE_FILE_PREFIXES = (".chat_request_", ".chat_response_", ".chat_context_")

MAX_ARTIFACT_FILE_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB


def _shown_dir(dir_path: Path) -> bool:
    """Whether a directory of a job may hold artifacts. Linked directories are
    never followed, since they could lead outside the job directory."""
    return dir_path.name not in _EXCLUDE_DIRS and not dir_path.is_symlink()


def _shown_file(file_path: Path) -> bool:
    """Whether a file of a job is an artifact. Job directories are agent-writable,
    so a file link could smuggle credentials or files from elsewhere in."""
    name = file_path.name
    if name in _EXCLUDE_FILES:
        return False
    if any(name.startswith(prefix) for prefix in _EXCLUDE_FILE_PREFIXES):
        return False
    return not file_path.is_symlink()


def _iter_artifact_files(
    job_dir: Path,
    excluded_paths: set[Path] | None = None,
    public_reader: bool = False,
) -> Iterator[tuple[Path, Path]]:
    """Yield (absolute_path, archive_relative_path) pairs for artifact files."""
    excluded_paths = excluded_paths or set()
    for root, dirnames, filenames in job_dir.walk(top_down=True, follow_symlinks=False):
        # Prune before descent so linked directories are never traversed.
        dirnames[:] = [
            dirname
            for dirname in dirnames
            if _shown_dir(root / dirname)
            and (root / dirname).resolve() not in excluded_paths
            and not (public_reader and root == job_dir and dirname in PUBLIC_WITHHELD_DIRS)
        ]
        for filename in filenames:
            file_path = root / filename
            if root == job_dir and filename == PROVENANCE_FILE:
                continue
            if _shown_file(file_path) and file_path.resolve() not in excluded_paths:
                yield file_path, file_path.relative_to(job_dir)


def _withheld_from_public(parts: tuple[str, ...]) -> bool:
    """Whether the file is one a reader who has the job only because it is
    public never receives."""
    if parts[0] in PUBLIC_WITHHELD_DIRS:
        return True
    if len(parts) == 1:
        return parts[0] in PERSISTED_REPORT_FILES or parts[0] in (
            ITERATION_LOG_FILE,
            AGENT_CONTAINER_LOG_FILE,
            AGENT_ERROR_FILE,
        )
    return len(parts) == 2 and parts[0] == "provenance" and parts[1].endswith(TRANSCRIPT_SUFFIX)


def _artifact_allowed(parts: tuple[str, ...], public_reader: bool) -> bool:
    """Whether the parts name a file the artifacts ZIP may ship, before any
    file is opened."""
    if not parts or any(part in ("", ".", "..", "/") or "\\" in part for part in parts):
        return False
    if parts in ((PROVENANCE_FILE,), (REPORT_PDF_FILE,)):
        return False
    if public_reader and _withheld_from_public(parts):
        return False
    if (
        any(part in _EXCLUDE_DIRS for part in parts[:-1])
        or parts[-1] in _EXCLUDE_FILES
        or any(parts[-1].startswith(prefix) for prefix in _EXCLUDE_FILE_PREFIXES)
    ):
        return False
    return True


def artifact_file(
    job_dir: Path,
    relative: str,
    public_reader: bool = False,
) -> JobFile | None:
    """The opened file at ``relative`` in ``job_dir`` when the artifacts ZIP
    would include it, or None. Every component is opened with O_NOFOLLOW, so
    a link planted at any level is refused, and the returned handle is the
    regular file it reads. Files over the size cap are refused here, since
    the single-file route would not ship them."""
    parts = PurePosixPath(relative).parts
    if not _artifact_allowed(parts, public_reader):
        return None
    return try_open_job_file(job_dir, relative, max_size=MAX_ARTIFACT_FILE_SIZE_BYTES)


def _open_artifact_files(
    job_dir: Path,
    files: Iterator[tuple[Path, Path]],
    public_reader: bool,
) -> Iterator[tuple[JobFile, Path]]:
    """The walk's candidates, opened through the symlink-safe walk. A file
    that a link replaced between the walk and the open is skipped. The size
    cap is left to the partition, so an oversized file still lands in the
    exclusion manifest."""
    for _, arcname in files:
        parts = PurePosixPath(arcname.as_posix()).parts
        if not _artifact_allowed(parts, public_reader):
            continue
        try:
            job_file = open_job_file(job_dir, arcname)
        except JobFileError:
            continue
        yield job_file, arcname


def _partition_by_size(
    files: Iterator[tuple[JobFile, Path]],
) -> tuple[list[tuple[JobFile, Path]], list[tuple[Path, int]]]:
    included: list[tuple[JobFile, Path]] = []
    oversized: list[tuple[Path, int]] = []
    for job_file, arcname in files:
        if job_file.size > MAX_ARTIFACT_FILE_SIZE_BYTES:
            job_file.close()
            oversized.append((arcname, job_file.size))
        else:
            included.append((job_file, arcname))
    return included, oversized


def _format_excluded_manifest(oversized: list[tuple[Path, int]]) -> str:
    lines = [
        "The following files were left out of this archive because they exceed "
        f"{MAX_ARTIFACT_FILE_SIZE_BYTES // (1024 * 1024)} MB. Large files here are "
        "often reference datasets used as analysis input rather than report "
        "outputs; check the job's data sources if you need one of these.",
        "",
    ]
    for arcname, size in sorted(oversized, key=lambda pair: pair[1], reverse=True):
        lines.append(f"{size / (1024 * 1024):>10.1f} MB  {arcname.as_posix()}")
    return "\n".join(lines) + "\n"


def _write_artifacts_zip(
    zip_file: zipfile.ZipFile,
    job_dir: Path,
    excluded_paths: set[Path] | None = None,
    public_reader: bool = False,
    report_pdf_problem: str | None = None,
) -> int:
    """Write job artifacts into an open zip file and return number of files
    written. Each file is read from the fd the walk opened, so a file the
    agent links out between the walk and the write cannot land in the
    archive."""
    included, oversized = _partition_by_size(
        _open_artifact_files(
            job_dir,
            _iter_artifact_files(
                job_dir,
                excluded_paths=excluded_paths,
                public_reader=public_reader,
            ),
            public_reader,
        )
    )

    written = 0
    for job_file, arcname in included:
        try:
            zinfo = zipfile.ZipInfo(
                filename=arcname.as_posix(),
                date_time=time.localtime(job_file.stat.st_mtime)[:6],
            )
            zinfo.compress_type = zip_file.compression
            zip_file.writestr(zinfo, job_file.read_all())
            written += 1
        except Exception as e:
            logger.warning("Failed to add %s to archive: %s", arcname, e)
        finally:
            job_file.close()

    notes = []
    if report_pdf_problem:
        notes.append(
            f"{REPORT_PDF_FILE} was left out of this archive. {report_pdf_problem} "
            "The report's text is in final_report.md.\n"
        )
    if oversized:
        notes.append(_format_excluded_manifest(oversized))
    if notes:
        zip_file.writestr(EXCLUDED_FILES_MANIFEST, "\n".join(notes))

    if oversized:
        logger.info(
            "Excluded %d oversized file(s) from artifacts archive (over %d MB): %s",
            len(oversized),
            MAX_ARTIFACT_FILE_SIZE_BYTES // (1024 * 1024),
            ", ".join(arcname.as_posix() for arcname, _ in oversized),
        )

    return written


def create_artifacts_zip_file(
    job_dir: Path,
    archive_path: Path,
    job_id: str,
    version_info: dict[str, str] | None = None,
    public_reader: bool = False,
    report_pdf: bytes | None = None,
    report_pdf_problem: str | None = None,
) -> int:
    """Create an artifacts ZIP archive on disk and return number of files written.

    ``version_info`` is the environment the run recorded, written as
    ``provenance.json`` when the run recorded one. ``report_pdf`` is the
    report rendered for the viewer, written as ``final_report.pdf``, and
    ``report_pdf_problem`` says why it could not be rendered."""
    excluded_paths: set[Path] = set()
    archive_path_resolved = archive_path.resolve()
    if archive_path_resolved.is_relative_to(job_dir.resolve()):
        excluded_paths.add(archive_path_resolved)

    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zip_file:
        written = _write_artifacts_zip(
            zip_file,
            job_dir,
            excluded_paths=excluded_paths,
            public_reader=public_reader,
            report_pdf_problem=report_pdf_problem,
        )
        if version_info:
            zip_file.writestr(
                PROVENANCE_FILE, json.dumps(version_info, indent=2, sort_keys=True) + "\n"
            )
            written += 1
        if report_pdf is not None:
            zip_file.writestr(REPORT_PDF_FILE, report_pdf)
            written += 1
    logger.info(
        "Created artifacts ZIP file for job %s at %s (%d files)",
        job_id,
        archive_path,
        written,
    )
    return written
