"""The error an agent container leaves for the web when it exits with a failure.

The web's worker sees only the container's exit code, so the container writes
its final error into the job directory, which both sides mount."""

from __future__ import annotations

import traceback
from pathlib import Path

from openscientist.artifact_packager import AGENT_ERROR_FILE, MAX_ARTIFACT_FILE_SIZE_BYTES
from openscientist.exceptions import OpenScientistError
from openscientist.job_files import read_job_file_text


def write_agent_error(job_dir: Path, error: str) -> None:
    (job_dir / AGENT_ERROR_FILE).write_text(error, encoding="utf-8")


def describe_exception(error: BaseException) -> str:
    """The message of an ``OpenScientistError``, which is written for the user,
    or else the exception's type, message and the innermost frame that raised
    it, so an unexpected failure can be told apart from the database row alone."""
    message = str(error)
    if isinstance(error, OpenScientistError):
        return message
    described = f"{type(error).__name__}: {message}" if message else type(error).__name__
    frames = traceback.extract_tb(error.__traceback__)
    if not frames:
        return described
    frame = frames[-1]
    return f"{described} (raised in {frame.name} at {Path(frame.filename).name}:{frame.lineno})"


def take_agent_error(job_dir: Path) -> str | None:
    """The error the container left in ``job_dir``, removed so a later run
    cannot report it again. The job directory is agent-writable, so the error
    is only read through the symlink-safe walk, and a link planted at the name
    is removed and reported as no error."""
    error = read_job_file_text(job_dir, AGENT_ERROR_FILE, max_size=MAX_ARTIFACT_FILE_SIZE_BYTES)
    (job_dir / AGENT_ERROR_FILE).unlink(missing_ok=True)
    return error.strip() if error is not None else None
