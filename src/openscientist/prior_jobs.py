"""Earlier jobs a job reads, each mounted read-only from an export the web writes.

A chat container of an earlier job mounts its job directory writable, so its
agent can swap any path there for a symlink, which the daemon would follow as
a bind source. A launch therefore never binds that directory. The web copies
the parts a later job reads into ``<jobs root>/.exports/<job_id>/``, which no
container mounts writable, reading the job directory by file descriptor so a
swapped path is skipped.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import secrets
import shutil
import stat
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import Row, select

from openscientist.agent.skills import PRIOR_JOB_SKILL_CATEGORY
from openscientist.database.models import Job, JobPriorJob, Skill
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.database.session import thread_safe_admin_session, thread_safe_user_session
from openscientist.job.types import JobStatus
from openscientist.job_container.identity import apply_job_ownership
from openscientist.knowledge_state import KnowledgeState

logger = logging.getLogger(__name__)

#: How many earlier jobs one job reads at most, the launcher's bound too.
MAX_PRIOR_JOBS = 20
#: Where containers see the earlier jobs, each at ``<mount>/<job_id>``.
PRIOR_JOBS_MOUNT = "/agent/prior-jobs"
#: The directory under the jobs root holding the exports, never mounted writable.
EXPORTS_DIR = ".exports"
#: The directories of an earlier job its export holds.
EXPORTED_DIRECTORIES = ("data", "provenance")
REPORT_FILE = "final_report.md"
#: The snapshot of the earlier job's hypotheses, findings and analysis log.
KNOWLEDGE_FILE = "knowledge_state.json"
#: The states an earlier job may be chosen in, whose files no run is writing.
ENDED_STATUSES = frozenset(
    status.value for status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)
)

_EXPORT_DIR_MODE = 0o2750
_EXPORT_FILE_MODE = 0o640


class PriorJobError(Exception):
    """A refused earlier job, whose message the job's owner reads."""


@dataclass(frozen=True)
class PriorJob:
    """An earlier job one run mounts."""

    id: UUID
    title: str
    research_question: str
    status: str


async def record_job_prior_jobs(
    job_id: UUID, owner_id: UUID, prior_job_ids: Sequence[UUID]
) -> None:
    """Record the earlier jobs a new job reads, each an ended job RLS shows its owner."""
    if not prior_job_ids:
        return
    if len(prior_job_ids) > MAX_PRIOR_JOBS:
        raise PriorJobError(f"A job may read at most {MAX_PRIOR_JOBS} earlier jobs")
    if len(set(prior_job_ids)) != len(prior_job_ids):
        raise PriorJobError("An earlier job is listed twice")
    if job_id in prior_job_ids:
        raise PriorJobError("A job cannot read itself as an earlier job")
    async with thread_safe_user_session(owner_id) as session:
        statuses = dict(
            (await session.execute(select(Job.id, Job.status).where(Job.id.in_(prior_job_ids))))
            .tuples()
            .all()
        )
    missing = [str(prior) for prior in prior_job_ids if prior not in statuses]
    if missing:
        raise PriorJobError(f"No job available to you has the id {', '.join(missing)}")
    running = [str(prior) for prior in prior_job_ids if statuses[prior] not in ENDED_STATUSES]
    if running:
        raise PriorJobError(f"An earlier job must have ended, and {', '.join(running)} has not")
    async with thread_safe_admin_session() as session:
        session.add_all(JobPriorJob(job_id=job_id, prior_job_id=prior) for prior in prior_job_ids)
        await session.commit()


async def visible_prior_jobs(job_id: str, user_id: UUID) -> list[PriorJob]:
    """The job's earlier jobs RLS shows ``user_id`` now, logging the ones it hides."""
    async with thread_safe_admin_session() as session:
        stored = len(
            (
                await session.scalars(
                    select(JobPriorJob.prior_job_id).where(JobPriorJob.job_id == UUID(job_id))
                )
            ).all()
        )
    if not stored:
        return []
    async with thread_safe_user_session(user_id) as session:
        rows = await session.execute(
            select(Job.id, Job.short_title, Job.research_question, Job.status)
            .join(JobPriorJob, JobPriorJob.prior_job_id == Job.id)
            .where(JobPriorJob.job_id == UUID(job_id))
            .order_by(Job.created_at, Job.id)
        )
        visible = [
            PriorJob(
                id=row.id,
                title=row.short_title or row.research_question,
                research_question=row.research_question,
                status=row.status,
            )
            for row in rows
        ]
    if len(visible) < stored:
        logger.info(
            "Job %s runs without %d of its %d earlier jobs, which its user no longer sees",
            job_id,
            stored - len(visible),
            stored,
        )
    return visible


@dataclass(frozen=True)
class PriorJobRow:
    """An earlier job as the New Job picker and the job page list it."""

    id: UUID
    title: str
    status: str
    ended_at: datetime | None


def _row(row: Row[tuple[UUID, str | None, str, str, datetime | None]]) -> PriorJobRow:
    job_id, short_title, research_question, status, ended_at = row
    return PriorJobRow(job_id, short_title or research_question, status, ended_at)


async def picker_prior_jobs(
    user_id: UUID, search: str, offset: int, limit: int
) -> tuple[list[PriorJobRow], int]:
    """One page, latest ended first, of the ended jobs RLS shows ``user_id``
    whose title or question holds ``search``, and the total."""
    listed = select(Job.id, Job.short_title, Job.research_question, Job.status, Job.ended_at).where(
        Job.status.in_(ENDED_STATUSES)
    )
    if search:
        listed = listed.where(
            contains(Job.short_title, search) | contains(Job.research_question, search)
        )
    async with thread_safe_user_session(user_id) as session:
        page = await session.execute(
            listed.order_by(Job.ended_at.desc().nulls_last(), Job.id.desc())
            .offset(offset)
            .limit(limit)
        )
        total = await count_rows(session, listed)
    return [_row(row) for row in page], total


async def job_prior_job_rows(
    user_id: UUID, job_id: UUID, offset: int, limit: int
) -> tuple[list[PriorJobRow], int]:
    """One page of the job's earlier jobs RLS shows ``user_id``, and the total."""
    listed = (
        select(Job.id, Job.short_title, Job.research_question, Job.status, Job.ended_at)
        .join(JobPriorJob, JobPriorJob.prior_job_id == Job.id)
        .where(JobPriorJob.job_id == job_id)
    )
    async with thread_safe_user_session(user_id) as session:
        page = await session.execute(
            listed.order_by(Job.created_at, Job.id).offset(offset).limit(limit)
        )
        total = await count_rows(session, listed)
    return [_row(row) for row in page], total


async def still_visible_prior_jobs(
    prior_jobs: tuple[UUID, ...], user_id: UUID | None
) -> tuple[UUID, ...]:
    """The ``prior_jobs`` RLS shows ``user_id`` now."""
    if not prior_jobs or user_id is None:
        return ()
    async with thread_safe_user_session(user_id) as session:
        visible = set(await session.scalars(select(Job.id).where(Job.id.in_(prior_jobs))))
    return tuple(prior for prior in prior_jobs if prior in visible)


async def export_run_prior_jobs(
    job_id: str, user_id: UUID | None, jobs_root: Path
) -> list[PriorJob]:
    """Bring the export of each earlier job a run for ``user_id`` mounts up to
    date, with the knowledge state RLS shows ``user_id``, and return those jobs."""
    if user_id is None:
        return []
    exported: list[PriorJob] = []
    for prior in await visible_prior_jobs(job_id, user_id):
        async with thread_safe_user_session(user_id) as session:
            knowledge = (await KnowledgeState.load_from_database(str(prior.id), session)).to_dict()
        try:
            await asyncio.to_thread(export_prior_job, jobs_root, prior.id, knowledge)
        except FileNotFoundError:
            logger.info(
                "Job %s runs without earlier job %s, whose files are gone", job_id, prior.id
            )
            continue
        exported.append(prior)
    return exported


def remove_export(jobs_root: Path, job_id: str) -> None:
    """Delete a job's export, which later runs then no longer mount."""
    shutil.rmtree(jobs_root / EXPORTS_DIR / job_id, ignore_errors=True)
    (jobs_root / EXPORTS_DIR / f".{job_id}.lock").unlink(missing_ok=True)


#: ``lockf`` locks belong to the process, so threads of the web also take these.
_EXPORT_LOCKS: dict[UUID, threading.Lock] = {}
_EXPORT_LOCKS_GUARD = threading.Lock()


def _export_lock(prior_id: UUID) -> threading.Lock:
    with _EXPORT_LOCKS_GUARD:
        return _EXPORT_LOCKS.setdefault(prior_id, threading.Lock())


def export_prior_job(jobs_root: Path, prior_id: UUID, knowledge: dict[str, Any]) -> None:
    """Bring ``<jobs root>/.exports/<prior_id>`` up to date with the job's
    report, data and provenance, and write its knowledge state.

    A changed file lands by rename and a vanished one is removed, so the
    directory a running job mounts is never replaced. Raises
    ``FileNotFoundError`` when the job directory is gone.
    """
    with _export_lock(prior_id):
        source_fd = os.open(jobs_root / str(prior_id), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            exports = _directory(jobs_root / EXPORTS_DIR)
            # Opened for writing, as an NFS client takes the lock as a byte-range lock.
            lock_fd = os.open(
                exports / f".{prior_id}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
            )
            try:
                fcntl.lockf(lock_fd, fcntl.LOCK_EX)
                _export_locked(source_fd, _directory(exports / str(prior_id)), knowledge)
            finally:
                os.close(lock_fd)
        finally:
            os.close(source_fd)


def _export_locked(source_fd: int, target: Path, knowledge: dict[str, Any]) -> None:
    """Fill ``target`` from the job directory ``source_fd``."""
    kept = {KNOWLEDGE_FILE}
    _export_file(source_fd, REPORT_FILE, target, REPORT_FILE, kept)
    for directory in EXPORTED_DIRECTORIES:
        _export_tree(source_fd, directory, target, kept)
    staging = target / f".{KNOWLEDGE_FILE}.{secrets.token_hex(4)}"
    staging.write_text(json.dumps(knowledge, indent=2, default=str), encoding="utf-8")
    staging.chmod(_EXPORT_FILE_MODE)
    staging.replace(target / KNOWLEDGE_FILE)
    _remove_unkept(target, kept)


def _directory(path: Path) -> Path:
    """``path`` as a directory the containers read, created when missing."""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        path.unlink()
    if not path.is_dir():
        path.mkdir()
        apply_job_ownership(path, dir_mode=_EXPORT_DIR_MODE, file_mode=_EXPORT_FILE_MODE)
    return path


def _export_tree(source_fd: int, directory: str, target: Path, kept: set[str]) -> None:
    """Mirror ``directory`` of the job into ``target``. ``os.fwalk`` without
    following symlinks descends only into directories that are still the ones
    it listed, so a swapped path is never entered."""
    try:
        if not stat.S_ISDIR(os.stat(directory, dir_fd=source_fd, follow_symlinks=False).st_mode):
            return
    except FileNotFoundError:
        return
    for dirpath, _, filenames, dir_fd in os.fwalk(
        directory, dir_fd=source_fd, follow_symlinks=False
    ):
        _directory(target / dirpath)
        kept.add(dirpath)
        for name in filenames:
            _export_file(dir_fd, name, target, f"{dirpath}/{name}", kept)


def _export_file(dir_fd: int, name: str, target: Path, relative: str, kept: set[str]) -> None:
    """Hardlink the regular file ``name`` of ``dir_fd`` to ``target/relative``,
    or copy it when ``fs.protected_hardlinks`` refuses the link, leaving any
    other kind of file out."""
    try:
        source = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(source.st_mode):
        return
    destination = target / relative
    try:
        current: os.stat_result | None = destination.lstat()
    except FileNotFoundError:
        current = None
    if current is not None and (
        os.path.samestat(current, source)
        or (current.st_size, current.st_mtime_ns) == (source.st_size, source.st_mtime_ns)
    ):
        kept.add(relative)
        return
    staging = destination.with_name(f".{destination.name}.{secrets.token_hex(4)}")
    try:
        os.link(name, staging, src_dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError:
        # Refused by fs.protected_hardlinks, or a share without hard links.
        if not _copy(dir_fd, name, staging, source):
            return
    staging.replace(destination)
    kept.add(relative)


def _copy(dir_fd: int, name: str, staging: Path, source: os.stat_result) -> bool:
    """Copy the regular file ``name`` of ``dir_fd`` to ``staging`` with its
    modification time, or return False when it cannot be read."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        logger.info("Leaving %s out of an export, which cannot be read", name)
        return False
    with os.fdopen(fd, "rb") as reader:
        if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
            return False
        with staging.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
    staging.chmod(_EXPORT_FILE_MODE)
    os.utime(staging, ns=(source.st_atime_ns, source.st_mtime_ns))
    return True


def _remove_unkept(target: Path, kept: set[str]) -> None:
    """Delete what the export holds and the job no longer does."""
    for dirpath, dirnames, filenames in os.walk(target, topdown=False):
        relative = Path(dirpath).relative_to(target)
        for name in filenames:
            if str(relative / name) not in kept:
                (Path(dirpath) / name).unlink()
        for name in dirnames:
            path = Path(dirpath) / name
            if str(relative / name) not in kept:
                if path.is_symlink():
                    path.unlink()
                else:
                    shutil.rmtree(path)


def prior_job_skill(prior: PriorJob) -> Skill:
    """The unsaved skill a run mounting ``prior`` gives its agent."""
    mount = f"{PRIOR_JOBS_MOUNT}/{prior.id}"
    lines = [
        f"# {prior.title}",
        "",
        f"An earlier job this job reads, {prior.status}, mounted read-only at `{mount}`. "
        "A run for someone who can no longer see that job does not have it mounted.",
        "",
        "## Research question",
        "",
        prior.research_question,
        "",
        "## Contents",
        "",
        f"- `{mount}/{REPORT_FILE}`, its final report, when it wrote one",
        f"- `{mount}/{KNOWLEDGE_FILE}`, its hypotheses, findings, literature and analysis log",
        f"- `{mount}/provenance/`, its analyses and figures",
        f"- `{mount}/data/`, the data it was given",
    ]
    return Skill(
        category=PRIOR_JOB_SKILL_CATEGORY,
        slug=str(prior.id),
        name=prior.title,
        description=f"Report, findings and data of the earlier job {prior.title}",
        content="\n".join(lines),
    )
