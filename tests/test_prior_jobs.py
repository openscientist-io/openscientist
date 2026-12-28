"""Which earlier jobs a job reads, and the export a run mounts of each."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.api.auth import get_current_user_from_api_key
from openscientist.api.router import api_router
from openscientist.database.models import Job, JobShare, User
from openscientist.database.session import get_admin_session, get_session, thread_safe_user_session
from openscientist.prior_jobs import (
    KNOWLEDGE_FILE,
    MAX_PRIOR_JOBS,
    PriorJobError,
    export_prior_job,
    export_run_prior_jobs,
    job_prior_job_rows,
    picker_prior_jobs,
    record_job_prior_jobs,
    remove_export,
    still_visible_prior_jobs,
    visible_prior_jobs,
)
from tests.test_job_manager import _new_manager


@dataclass(frozen=True)
class _People:
    alice: UUID
    bob: UUID


@pytest_asyncio.fixture
async def people(web_login: None, test_engine: AsyncEngine) -> AsyncIterator[_People]:
    """Two users, whose jobs the test deletes when done."""
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        alice = User(email=f"alice-{uuid4().hex}@prior.test", name="Alice", is_approved=True)
        bob = User(email=f"bob-{uuid4().hex}@prior.test", name="Bob", is_approved=True)
        session.add_all([alice, bob])
        await session.commit()
    yield _People(alice=alice.id, bob=bob.id)
    async with AsyncSession(test_engine) as session:
        await session.execute(delete(Job).where(Job.owner_id.in_([alice.id, bob.id])))
        await session.execute(delete(User).where(User.id.in_([alice.id, bob.id])))
        await session.commit()


async def _job(owner: UUID, status: str = "completed", title: str | None = None) -> UUID:
    async with get_admin_session() as session:
        job = Job(
            owner_id=owner,
            research_question="Which genes drive fibrosis?",
            short_title=title,
            status=status,
        )
        session.add(job)
        await session.commit()
    return job.id


async def _share(job_id: UUID, user_id: UUID) -> None:
    async with get_admin_session() as session:
        session.add(JobShare(job_id=job_id, shared_with_user_id=user_id, permission_level="edit"))
        await session.commit()


async def _unshare(job_id: UUID) -> None:
    async with get_admin_session() as session:
        await session.execute(delete(JobShare).where(JobShare.job_id == job_id))
        await session.commit()


@pytest.mark.asyncio
async def test_a_job_reads_the_ended_jobs_its_owner_sees(people: _People) -> None:
    own = await _job(people.alice, title="Own")
    shared = await _job(people.bob, status="failed", title="Shared")
    await _share(shared, people.alice)
    public = await _job(people.bob, status="cancelled", title="Public")
    async with get_admin_session() as session:
        await session.execute(update(Job).where(Job.id == public).values(is_public=True))
        await session.commit()
    job = await _job(people.alice, status="pending")

    await record_job_prior_jobs(job, people.alice, [own, shared, public])

    assert {prior.id for prior in await visible_prior_jobs(str(job), people.alice)} == {
        own,
        shared,
        public,
    }
    # An edit-share chat turn by bob mounts only what bob sees.
    await _share(job, people.bob)
    assert {prior.id for prior in await visible_prior_jobs(str(job), people.bob)} == {
        shared,
        public,
    }


@pytest.mark.asyncio
async def test_an_unseen_running_repeated_or_own_earlier_job_is_refused(people: _People) -> None:
    foreign = await _job(people.bob)
    running = await _job(people.alice, status="running")
    ended = await _job(people.alice)
    job = await _job(people.alice, status="pending")

    with pytest.raises(PriorJobError, match=str(foreign)):
        await record_job_prior_jobs(job, people.alice, [ended, foreign])
    with pytest.raises(PriorJobError, match=f"{running} has not"):
        await record_job_prior_jobs(job, people.alice, [running])
    with pytest.raises(PriorJobError, match="listed twice"):
        await record_job_prior_jobs(job, people.alice, [ended, ended])
    with pytest.raises(PriorJobError, match="itself"):
        await record_job_prior_jobs(job, people.alice, [job])
    with pytest.raises(PriorJobError, match=f"at most {MAX_PRIOR_JOBS}"):
        await record_job_prior_jobs(job, people.alice, [uuid4() for _ in range(21)])
    assert await visible_prior_jobs(str(job), people.alice) == []


@pytest.mark.asyncio
async def test_a_revoked_share_leaves_the_later_runs(people: _People) -> None:
    shared = await _job(people.bob)
    await _share(shared, people.alice)
    job = await _job(people.alice, status="pending")
    await record_job_prior_jobs(job, people.alice, [shared])
    assert await still_visible_prior_jobs((shared,), people.alice) == (shared,)

    await _unshare(shared)

    assert await visible_prior_jobs(str(job), people.alice) == []
    assert await still_visible_prior_jobs((shared,), people.alice) == ()
    assert await still_visible_prior_jobs((shared,), None) == ()


@pytest.mark.asyncio
async def test_a_run_exports_each_earlier_job_with_its_knowledge(
    people: _People, tmp_path: Path
) -> None:
    prior = await _job(people.alice, title="Fibrosis drivers")
    gone = await _job(people.alice)
    job = await _job(people.alice, status="pending")
    await record_job_prior_jobs(job, people.alice, [prior, gone])
    (tmp_path / str(prior) / "provenance").mkdir(parents=True)
    (tmp_path / str(prior) / "final_report.md").write_text("# Report")

    exported = await export_run_prior_jobs(str(job), people.alice, tmp_path)

    assert [(entry.id, entry.title) for entry in exported] == [(prior, "Fibrosis drivers")]
    export = tmp_path / ".exports" / str(prior)
    assert (export / "final_report.md").read_text() == "# Report"
    assert "findings" in json.loads((export / KNOWLEDGE_FILE).read_text())
    assert not (tmp_path / ".exports" / str(gone)).exists()
    assert await export_run_prior_jobs(str(job), None, tmp_path) == []


def _job_dir(root: Path, job_id: UUID) -> Path:
    job_dir = root / str(job_id)
    (job_dir / "data").mkdir(parents=True)
    (job_dir / "provenance" / "iteration_1").mkdir(parents=True)
    (job_dir / "data" / "counts.csv").write_text("gene,count\nCOL1A1,9\n")
    (job_dir / "provenance" / "iteration_1" / "plot.png").write_bytes(b"png")
    (job_dir / "final_report.md").write_text("# Report")
    (job_dir / ".codex").mkdir()
    (job_dir / ".codex" / "auth.json").write_text("operator login")
    (job_dir / "agent-error.txt").write_text("trace")
    return job_dir


def test_an_export_holds_only_the_report_data_provenance_and_knowledge(tmp_path: Path) -> None:
    prior = uuid4()
    job_dir = _job_dir(tmp_path, prior)

    export_prior_job(tmp_path, prior, {"findings": []})

    export = tmp_path / ".exports" / str(prior)
    assert sorted(str(path.relative_to(export)) for path in export.rglob("*")) == [
        "data",
        "data/counts.csv",
        "final_report.md",
        "knowledge_state.json",
        "provenance",
        "provenance/iteration_1",
        "provenance/iteration_1/plot.png",
    ]
    assert (export / "data" / "counts.csv").samefile(job_dir / "data" / "counts.csv")
    assert json.loads((export / KNOWLEDGE_FILE).read_text()) == {"findings": []}


def test_an_export_never_follows_a_symlink_the_agent_planted(tmp_path: Path) -> None:
    """A chat agent of the earlier job can swap any path of its job directory
    for a symlink. The export leaves each out, so no host path reaches it."""
    prior = uuid4()
    job_dir = _job_dir(tmp_path, prior)
    secret = tmp_path / ".run-homes"
    secret.mkdir()
    (secret / "auth.json").write_text("operator login")
    (job_dir / "final_report.md").unlink()
    (job_dir / "final_report.md").symlink_to(secret / "auth.json")
    (job_dir / "provenance" / "iteration_1" / "login").symlink_to(secret)
    (job_dir / "provenance" / "iteration_1" / "login.json").symlink_to(secret / "auth.json")
    os.rename(job_dir / "data", job_dir / "data-moved")
    (job_dir / "data").symlink_to(secret)

    export_prior_job(tmp_path, prior, {})

    export = tmp_path / ".exports" / str(prior)
    assert sorted(str(path.relative_to(export)) for path in export.rglob("*")) == [
        "knowledge_state.json",
        "provenance",
        "provenance/iteration_1",
        "provenance/iteration_1/plot.png",
    ]


def test_a_refresh_follows_the_job_in_place(tmp_path: Path) -> None:
    """A running job mounts the export directory itself, so a refresh changes
    its contents and never replaces it."""
    prior = uuid4()
    job_dir = _job_dir(tmp_path, prior)
    (job_dir / "data" / "draft.csv").write_text("gene\n")
    export_prior_job(tmp_path, prior, {"iteration": 1})
    export = tmp_path / ".exports" / str(prior)
    inode = export.stat().st_ino
    counts = (export / "data" / "counts.csv").stat().st_ino

    shutil.rmtree(job_dir / "provenance" / "iteration_1")
    (job_dir / "data" / "draft.csv").unlink()
    (job_dir / "provenance" / "iteration_2").mkdir()
    (job_dir / "provenance" / "iteration_2" / "table.csv").write_text("a\n")
    (job_dir / "final_report.md").unlink()
    (job_dir / "final_report.md").write_text("# Regenerated report")
    export_prior_job(tmp_path, prior, {"iteration": 2})

    assert export.stat().st_ino == inode
    assert (export / "final_report.md").read_text() == "# Regenerated report"
    assert (export / "provenance" / "iteration_2" / "table.csv").read_text() == "a\n"
    assert not (export / "provenance" / "iteration_1").exists()
    assert not (export / "data" / "draft.csv").exists()
    assert (export / "data" / "counts.csv").stat().st_ino == counts
    assert json.loads((export / KNOWLEDGE_FILE).read_text()) == {"iteration": 2}


def test_a_job_that_failed_before_writing_anything_exports_its_knowledge(tmp_path: Path) -> None:
    prior = uuid4()
    job_dir = _job_dir(tmp_path, prior)
    shutil.rmtree(job_dir / "data")
    shutil.rmtree(job_dir / "provenance")
    (job_dir / "final_report.md").unlink()

    export_prior_job(tmp_path, prior, {"findings": []})

    export = tmp_path / ".exports" / str(prior)
    assert [path.name for path in export.iterdir()] == [KNOWLEDGE_FILE]


@pytest.mark.parametrize(
    "refusal",
    [
        PermissionError(errno.EPERM, "protected_hardlinks or no hard links on the filesystem"),
        OSError(errno.EOPNOTSUPP, "no hard links on the share"),
        OSError(errno.EXDEV, "another filesystem"),
    ],
    ids=["eperm", "eopnotsupp", "exdev"],
)
def test_a_file_the_filesystem_refuses_to_link_is_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: OSError
) -> None:
    prior = uuid4()
    job_dir = _job_dir(tmp_path, prior)

    def refuse(*args: object, **kwargs: object) -> None:
        raise refusal

    monkeypatch.setattr(os, "link", refuse)
    export_prior_job(tmp_path, prior, {})

    copied = tmp_path / ".exports" / str(prior) / "data" / "counts.csv"
    assert copied.read_text() == "gene,count\nCOL1A1,9\n"
    assert not copied.samefile(job_dir / "data" / "counts.csv")


def test_an_export_locks_where_exclusive_locks_need_a_writable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The NFS client takes ``flock`` as a byte-range lock, which refuses an
    exclusive lock on a file not opened for writing (``flock(2)``)."""
    prior = uuid4()
    _job_dir(tmp_path, prior)
    locked: list[int] = []

    def nfs_lock(real: Any) -> Any:
        def lock(fd: int, operation: int, *args: Any) -> Any:
            if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                raise OSError(errno.EBADF, "Bad file descriptor")
            locked.append(fd)
            return real(fd, operation, *args)

        return lock

    monkeypatch.setattr(fcntl, "flock", nfs_lock(fcntl.flock))
    monkeypatch.setattr(fcntl, "lockf", nfs_lock(fcntl.lockf))
    export_prior_job(tmp_path, prior, {"findings": []})

    assert locked
    assert (tmp_path / ".exports" / str(prior) / KNOWLEDGE_FILE).is_file()


def test_a_deleted_job_has_no_export(tmp_path: Path) -> None:
    prior = uuid4()
    _job_dir(tmp_path, prior)
    export_prior_job(tmp_path, prior, {})

    remove_export(tmp_path, str(prior))

    assert sorted(path.name for path in (tmp_path / ".exports").iterdir()) == []
    with pytest.raises(FileNotFoundError):
        export_prior_job(tmp_path, uuid4(), {})


@pytest.mark.asyncio
async def test_the_picker_lists_the_ended_jobs_the_user_sees(people: _People) -> None:
    own = await _job(people.alice, title=f"Fibrosis {uuid4().hex}")
    await _job(people.alice, status="running", title="Still running")
    foreign = await _job(people.bob, title="Bob's private job")
    shared = await _job(people.bob, status="failed", title=f"Shared fibrosis {uuid4().hex}")
    await _share(shared, people.alice)

    rows, total = await picker_prior_jobs(people.alice, "", 0, 50)
    listed = {row.id for row in rows}
    assert {own, shared} <= listed
    assert foreign not in listed
    assert all(row.status in {"completed", "failed", "cancelled"} for row in rows)
    assert total == len(rows)

    rows, total = await picker_prior_jobs(people.alice, "fibrosis", 0, 50)
    assert {row.id for row in rows} >= {own, shared}
    assert all("fibrosis" in row.title.lower() for row in rows)


@pytest.mark.asyncio
async def test_the_job_page_lists_the_earlier_jobs_its_viewer_sees(people: _People) -> None:
    shared = await _job(people.bob, title="Shared")
    await _share(shared, people.alice)
    own = await _job(people.alice, title="Own")
    job = await _job(people.alice, status="pending")
    await record_job_prior_jobs(job, people.alice, [own, shared])
    await _share(job, people.bob)

    rows, total = await job_prior_job_rows(people.alice, job, 0, 10)
    assert ({row.title for row in rows}, total) == ({"Own", "Shared"}, 2)
    rows, total = await job_prior_job_rows(people.bob, job, 0, 10)
    assert ([row.title for row in rows], total) == (["Shared"], 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [True, False])
async def test_api_creates_a_job_reading_earlier_jobs(
    people: _People, tmp_path: Path, visible: bool
) -> None:
    prior = await _job(people.alice if visible else people.bob)
    async with get_admin_session() as session:
        user = await session.get(User, people.alice)
    assert user is not None
    app = FastAPI()

    async def current_user() -> User:
        return user

    async def current_session() -> AsyncIterator[AsyncSession]:
        async with thread_safe_user_session(user.id) as session:
            yield session

    app.dependency_overrides[get_current_user_from_api_key] = current_user
    app.dependency_overrides[get_session] = current_session
    app.include_router(api_router)
    manager = _new_manager(tmp_path)
    payload = {"research_question": "What did fibrosis look like?", "prior_jobs": [str(prior)]}
    with (
        patch("openscientist.api.endpoints.jobs._get_job_manager", return_value=manager),
        patch.object(manager, "start_job"),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/jobs", json=payload)
    if visible:
        assert response.status_code == 201, response.text
        rows, _ = await job_prior_job_rows(people.alice, UUID(response.json()["id"]), 0, 10)
        assert [row.id for row in rows] == [prior]
    else:
        assert response.status_code == 400, response.text
        assert str(prior) in response.text
