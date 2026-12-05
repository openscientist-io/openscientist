"""Container dashboard data collection for the admin page.

Queries the container launcher and the database to build a real-time view of
every container the launcher has created (agent + executor) grouped by job.
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from openscientist.budget import job_spends
from openscientist.job_container.launcher_client import (
    ContainerEntry,
    LauncherClient,
    LauncherError,
    LauncherNotFoundError,
)

if TYPE_CHECKING:
    from openscientist.webapp_components.utils.permissions import AdminAccess

logger = logging.getLogger(__name__)

_LAUNCHER_DOWN_MESSAGE = "The container launcher is not reachable."


@dataclass
class ContainerInfo:
    """Information about a single container the launcher created."""

    container_id: str
    name: str
    container_type: str  # "agent" or "executor"
    job_id: str | None
    status: str  # Docker status: running, exited, created, restarting, dead, removing
    created_at: datetime | None
    uptime_seconds: float = 0.0
    cpu_percent: float = 0.0
    memory_mb: float = 0.0
    memory_limit_mb: float = 0.0


@dataclass
class JobContainerGroup:
    """All containers associated with a single job, plus DB metadata."""

    job_id: str
    title: str
    status: str
    owner_email: str
    current_iteration: int
    max_iterations: int
    agent_container: ContainerInfo | None = None
    executor_containers: list[ContainerInfo] = field(default_factory=list)
    spend_usd: float = 0.0


@dataclass
class DashboardTotals:
    """Aggregate stats for the summary row."""

    running_jobs: int = 0
    agent_containers: int = 0
    executor_containers: int = 0
    total_memory_mb: float = 0.0
    total_cpu_percent: float = 0.0


@dataclass
class DashboardData:
    """Complete payload for the containers dashboard."""

    docker_available: bool = False
    job_groups: list[JobContainerGroup] = field(default_factory=list)
    orphan_containers: list[ContainerInfo] = field(default_factory=list)
    totals: DashboardTotals = field(default_factory=DashboardTotals)
    error_message: str | None = None


def _get_launcher_client() -> LauncherClient | None:
    """One launcher client; None when the launcher or its daemon is down."""
    try:
        client = LauncherClient()
        client.health()
        return client
    except LauncherError:
        logger.debug("Container launcher unavailable", exc_info=True)
        return None


def _list_launcher_containers(client: LauncherClient) -> list[ContainerEntry]:
    """Every launcher-created container carrying an openscientist.type label."""
    return client.list_containers(["openscientist.type"])


def _get_container_stats(client: LauncherClient, container_id: str) -> dict[str, Any] | None:
    """Fetch one-shot stats for a container (blocks ~200ms)."""
    try:
        return dict(client.stats(container_id))
    except LauncherNotFoundError:
        logger.debug("Container %s disappeared before stats collection", container_id)
        return None
    except LauncherError:
        logger.debug("Failed to fetch stats for container %s", container_id, exc_info=True)
        return {}


def _parse_container_stats(stats: dict[str, Any]) -> tuple[float, float, float]:
    """Extract CPU %, memory MB, and memory limit MB from raw Docker stats.

    Returns:
        (cpu_percent, memory_mb, memory_limit_mb)
    """
    cpu_percent = 0.0
    memory_mb = 0.0
    memory_limit_mb = 0.0

    # CPU calculation
    cpu_stats = stats.get("cpu_stats", {})
    precpu_stats = stats.get("precpu_stats", {})

    cpu_delta = cpu_stats.get("cpu_usage", {}).get("total_usage", 0) - precpu_stats.get(
        "cpu_usage", {}
    ).get("total_usage", 0)
    system_delta = cpu_stats.get("system_cpu_usage", 0) - precpu_stats.get("system_cpu_usage", 0)

    if system_delta > 0 and cpu_delta >= 0:
        num_cpus = len(cpu_stats.get("cpu_usage", {}).get("percpu_usage", []) or [])
        if num_cpus == 0:
            num_cpus = cpu_stats.get("online_cpus", 1)
        cpu_percent = (cpu_delta / system_delta) * num_cpus * 100.0

    # Memory calculation
    mem_stats = stats.get("memory_stats", {})
    usage = mem_stats.get("usage", 0)
    cache = mem_stats.get("stats", {}).get("cache", 0)
    memory_mb = (usage - cache) / (1024 * 1024)
    if memory_mb < 0:
        memory_mb = usage / (1024 * 1024)

    memory_limit_mb = mem_stats.get("limit", 0) / (1024 * 1024)

    return cpu_percent, memory_mb, memory_limit_mb


def _build_container_info(
    entry: ContainerEntry,
    stats: dict[str, Any] | None = None,
) -> ContainerInfo:
    """Build a ContainerInfo from one launcher list entry."""
    labels = entry.get("labels") or {}
    created_at = None
    uptime_seconds = 0.0

    created_str = entry.get("created") or ""
    if created_str:
        try:
            created_at = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
            if entry["status"] == "running":
                uptime_seconds = (datetime.now(UTC) - created_at).total_seconds()
        except (ValueError, TypeError):
            pass

    cpu_percent = 0.0
    memory_mb = 0.0
    memory_limit_mb = 0.0
    if stats:
        cpu_percent, memory_mb, memory_limit_mb = _parse_container_stats(stats)

    return ContainerInfo(
        container_id=entry["id"],
        name=entry["name"],
        container_type=labels.get("openscientist.type", "unknown"),
        job_id=labels.get("openscientist.job_id"),
        status=entry["status"],
        created_at=created_at,
        uptime_seconds=uptime_seconds,
        cpu_percent=cpu_percent,
        memory_mb=memory_mb,
        memory_limit_mb=memory_limit_mb,
    )


async def collect_dashboard_data(access: AdminAccess, include_stats: bool = True) -> DashboardData:
    """Collect all data needed for the container dashboard.

    Args:
        access: The caller's rechecked admin rights, which open the job query's session.
        include_stats: Whether to fetch per-container CPU/memory stats.
            Set to False for faster polling when stats aren't needed.

    Returns:
        DashboardData with containers grouped by job.
    """
    data = DashboardData()

    client = await _prepare_dashboard_client(data)
    if client is None:
        return data

    fetch_result = await _fetch_dashboard_sources(client, access)
    if fetch_result is None:
        data.error_message = "Error collecting container data. Check server logs."
        return data
    containers_list, job_map = fetch_result

    stats_map = await _collect_running_container_stats(client, containers_list, include_stats)
    container_infos = _build_container_infos(containers_list, stats_map)
    data.job_groups, data.orphan_containers = _group_containers_by_job(container_infos, job_map)
    data.totals = _compute_dashboard_totals(data.job_groups, data.orphan_containers)
    return data


async def _prepare_dashboard_client(data: DashboardData) -> LauncherClient | None:
    client = await asyncio.to_thread(_get_launcher_client)
    if client is None:
        data.error_message = _LAUNCHER_DOWN_MESSAGE
        return None

    data.docker_available = True
    return client


async def _fetch_dashboard_sources(
    client: LauncherClient, access: AdminAccess
) -> tuple[list[ContainerEntry], dict[str, dict[str, Any]]] | None:
    try:
        containers_list, job_map = await asyncio.gather(
            asyncio.to_thread(_list_launcher_containers, client),
            _get_active_jobs_map(access),
        )
    except Exception as exc:
        logger.error("Failed to collect dashboard data: %s", exc, exc_info=True)
        return None
    return containers_list, job_map


async def _collect_running_container_stats(
    client: LauncherClient,
    containers_list: list[ContainerEntry],
    include_stats: bool,
) -> dict[str, dict[str, Any] | None]:
    stats_map: dict[str, dict[str, Any] | None] = {}
    if not include_stats or not containers_list:
        return stats_map

    running = [c for c in containers_list if c["status"] == "running"]
    if not running:
        return stats_map

    with ThreadPoolExecutor(max_workers=min(len(running), 8)) as pool:
        loop = asyncio.get_running_loop()
        futures = {
            c["id"]: loop.run_in_executor(pool, _get_container_stats, client, c["id"])
            for c in running
        }
        for cid, fut in futures.items():
            try:
                stats_map[cid] = await fut
            except Exception:
                stats_map[cid] = {}
    return stats_map


def _build_container_infos(
    containers_list: list[ContainerEntry],
    stats_map: dict[str, dict[str, Any] | None],
) -> list[ContainerInfo]:
    return [
        _build_container_info(container, stats_map.get(container["id"]))
        for container in containers_list
        if container["id"] not in stats_map or stats_map[container["id"]] is not None
    ]


def _build_group(job_id: str, job_info: dict[str, Any]) -> JobContainerGroup:
    return JobContainerGroup(
        job_id=job_id,
        title=job_info["title"],
        status=job_info["status"],
        owner_email=job_info["owner_email"],
        current_iteration=job_info["current_iteration"],
        max_iterations=job_info["max_iterations"],
        spend_usd=float(job_info.get("spend_usd", 0.0)),
    )


def _group_containers_by_job(
    container_infos: list[ContainerInfo],
    job_map: dict[str, dict[str, Any]],
) -> tuple[list[JobContainerGroup], list[ContainerInfo]]:
    groups: dict[str, JobContainerGroup] = {}
    orphans: list[ContainerInfo] = []

    for ci in container_infos:
        if ci.job_id is None:
            orphans.append(ci)
            continue

        group = groups.get(ci.job_id)
        if group is None:
            job_info = job_map.get(ci.job_id)
            if job_info is None:
                orphans.append(ci)
                continue
            group = _build_group(ci.job_id, job_info)
            groups[ci.job_id] = group

        if ci.container_type == "agent":
            group.agent_container = ci
        else:
            group.executor_containers.append(ci)

    return list(groups.values()), orphans


def _compute_dashboard_totals(
    job_groups: list[JobContainerGroup],
    orphan_containers: list[ContainerInfo],
) -> DashboardTotals:
    totals = DashboardTotals(running_jobs=len(job_groups))
    for group in job_groups:
        if group.agent_container:
            totals.agent_containers += 1
            totals.total_memory_mb += group.agent_container.memory_mb
            totals.total_cpu_percent += group.agent_container.cpu_percent
        for ec in group.executor_containers:
            totals.executor_containers += 1
            totals.total_memory_mb += ec.memory_mb
            totals.total_cpu_percent += ec.cpu_percent
    for orphan in orphan_containers:
        totals.total_memory_mb += orphan.memory_mb
        totals.total_cpu_percent += orphan.cpu_percent
    return totals


async def _get_active_jobs_map(access: AdminAccess) -> dict[str, dict[str, Any]]:
    """Query the database for running/queued/pending jobs.

    Returns:
        Mapping from job_id (str) to a dict with title, status, etc.
    """
    from sqlalchemy import select

    from openscientist.database.models import Job, User

    result_map: dict[str, dict[str, Any]] = {}

    try:
        async with access.session() as session:
            stmt = (
                select(Job, User.email)
                .outerjoin(User, Job.owner_id == User.id)
                .where(Job.status.in_(["running", "queued", "pending"]))
            )
            rows = await session.execute(stmt)

            for job, email in rows:
                result_map[str(job.id)] = {
                    "title": job.research_question,
                    "status": job.status,
                    "owner_email": email or "unassigned",
                    "current_iteration": job.current_iteration,
                    "max_iterations": job.max_iterations,
                }
            if result_map:
                spends = await job_spends(session, [UUID(job_id) for job_id in result_map])
                for job_id, spend in spends.items():
                    result_map[str(job_id)]["spend_usd"] = spend
    except Exception as exc:
        logger.error("Failed to query active jobs: %s", exc, exc_info=True)

    return result_map
