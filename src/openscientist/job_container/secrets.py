"""Secrets for the untrusted agent container: its derived settings key, and the
credentials one container run presents to the LLM proxy and the execution broker."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

#: The work one container run does, recorded at credential issuance so the
#: proxy can attribute a forwarded call without reading the database.
RunKind = Literal["discovery", "report", "chat"]

_JOB_SECRET_LABEL = "job_secret:"
_SEP = "."


def derive_job_secret(master_key: str, job_id: str) -> str:
    """Return HMAC-SHA256(master_key, "job_secret:" + job_id) as a 64-char hex digest.

    Keeps the master key out of the job container while satisfying the required
    Settings.secret_key field inside it.
    """
    message = f"{_JOB_SECRET_LABEL}{job_id}".encode()
    return hmac.new(master_key.encode(), message, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class RunDataset:
    """A dataset one run mounts, the source directory ``key`` at ``/datasets/<slug>``."""

    dataset_id: UUID
    name: str
    key: str
    slug: str


@dataclass(frozen=True)
class RunCredentials:
    """What one container run presents to the LLM proxy and to the execution
    broker, each ``"<job_id>.<random token>"``, for the run of ``job_id``
    whose kind is ``kind`` (discovery, report or chat). ``airgapped`` is the
    posture the run's firewall was built with, which the proxy enforces on the
    run's requests even if the setting changes while the run lives. The run
    was launched for ``user_id`` and mounts ``datasets`` and the earlier jobs
    ``prior_jobs``."""

    job_id: str
    kind: RunKind
    airgapped: bool
    llm_placeholder: str
    exec_token: str
    user_id: UUID | None
    datasets: tuple[RunDataset, ...]
    prior_jobs: tuple[UUID, ...]


# Kept by the web process, which runs the proxy, the broker and every container
# launch, so a restart, which ends every run, forgets them all.
_runs: dict[str, RunCredentials] = {}
_runs_lock = threading.Lock()


def issue_run_credentials(
    job_id: str,
    role: str,
    kind: RunKind,
    *,
    airgapped: bool,
    user_id: UUID | None = None,
    datasets: tuple[RunDataset, ...] = (),
    prior_jobs: tuple[UUID, ...] = (),
) -> RunCredentials:
    """New credentials for the air-gapped or open run of ``job_id`` whose
    database login is ``role`` and whose kind is ``kind``, launched for
    ``user_id`` with ``datasets`` and the earlier jobs ``prior_jobs``
    mounted, accepted until :func:`revoke_run_credentials` ends them."""
    credentials = RunCredentials(
        job_id=job_id,
        kind=kind,
        airgapped=airgapped,
        llm_placeholder=f"{job_id}{_SEP}{secrets.token_hex(32)}",
        exec_token=f"{job_id}{_SEP}{secrets.token_hex(32)}",
        user_id=user_id,
        datasets=datasets,
        prior_jobs=prior_jobs,
    )
    with _runs_lock:
        _runs[role] = credentials
    return credentials


def revoke_run_credentials(role: str) -> None:
    """End the credentials of the run whose database login is ``role``."""
    with _runs_lock:
        _runs.pop(role, None)


def held_run_roles() -> set[str]:
    """The database logins of every run whose credentials are still accepted."""
    with _runs_lock:
        return set(_runs)


def held_run_roles_of(job_id: str, kinds: Collection[RunKind]) -> list[str]:
    """The database logins of the runs of ``job_id`` whose kind is in ``kinds``
    and whose credentials are still accepted."""
    with _runs_lock:
        return [role for role, run in _runs.items() if run.job_id == job_id and run.kind in kinds]


def runs_mounting(dataset_id: UUID | None, user_id: UUID | None) -> dict[str, RunCredentials]:
    """The live runs mounting ``dataset_id``, or any dataset when it is None,
    by database login, only those launched for ``user_id`` unless it is None."""
    with _runs_lock:
        return {
            role: run
            for role, run in _runs.items()
            if any(dataset_id in (None, dataset.dataset_id) for dataset in run.datasets)
            and (user_id is None or run.user_id == user_id)
        }


def _live_runs() -> list[RunCredentials]:
    with _runs_lock:
        return list(_runs.values())


def _same(expected: str, presented: str) -> bool:
    return hmac.compare_digest(expected.encode(), presented.encode())


def proxy_run(placeholder: str) -> RunCredentials | None:
    """The live run whose LLM credential ``placeholder`` is, or None.

    Sibling of :func:`proxy_accepts`: it resolves the presented token to the
    run it belongs to, so the proxy attributes a forwarded call to its job
    and kind without reading the database."""
    for run in _live_runs():
        if _same(run.llm_placeholder, placeholder):
            return run
    return None


def proxy_accepts(placeholder: str) -> bool:
    """Whether ``placeholder`` is the LLM credential of a live run."""
    return proxy_run(placeholder) is not None


def broker_run(job_id: str, token: str) -> RunCredentials | None:
    """The live run of ``job_id`` whose execution credential ``token`` is, or None."""
    if token.rpartition(_SEP)[0] != job_id:
        return None
    for run in _live_runs():
        if _same(run.exec_token, token):
            return run
    return None


def broker_accepts(job_id: str, token: str) -> bool:
    """Whether ``token`` is the execution credential of a live run of ``job_id``."""
    return broker_run(job_id, token) is not None
