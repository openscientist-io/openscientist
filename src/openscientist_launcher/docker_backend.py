"""The Docker runtime: containers built from the templates, through the daemon socket."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypeVar, cast

import requests
from docker.models.containers import Container

import docker
from docker import errors as docker_errors
from openscientist_launcher.backend import (
    LONG_CALL_THREADS,
    Created,
    Entry,
    ExecOutcome,
    Health,
    State,
    Stats,
    WaitOutcome,
)
from openscientist_launcher.catalog import CatalogEntry
from openscientist_launcher.config import DockerRuntime, LauncherConfig
from openscientist_launcher.downloads import Downloads
from openscientist_launcher.errors import (
    bad_request,
    image_missing,
    not_found,
    runtime_error,
)
from openscientist_launcher.host_paths import check_jobs_root
from openscientist_launcher.images import image_available
from openscientist_launcher.storage import StorageReserve
from openscientist_launcher.templates import (
    DOWNLOAD_LABEL,
    MARKER_LABEL,
    agent_run_kwargs,
    airgap_addresses,
    downloader_run_kwargs,
    executor_run_kwargs,
)
from openscientist_launcher.validation import AgentLaunch, ExecRequest, ValidationError

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_DOCKER_POOL_SIZE = LONG_CALL_THREADS + 40


def _guard(fn: Callable[..., _T]) -> Callable[..., _T]:
    """Run one docker call, translating its exceptions to API errors."""

    def wrapper(*args: object, **kwargs: object) -> _T:
        try:
            return fn(*args, **kwargs)
        except docker_errors.NotFound as exc:
            raise not_found() from exc
        except docker_errors.ImageNotFound as exc:
            raise image_missing("the requested image") from exc
        except docker_errors.DockerException as exc:
            raise runtime_error(exc) from exc

    return wrapper


def _templated(fn: Callable[[], _T]) -> _T:
    try:
        return fn()
    except ValidationError as exc:
        raise bad_request(str(exc)) from exc


def _own_image(client: docker.DockerClient) -> str | None:
    """The image id of the launcher's own container, found by /etc/hostname as
    the network lookup finds it, or None outside a container."""
    try:
        hostname = Path("/etc/hostname").read_text(encoding="utf-8").strip()
        image = client.containers.get(hostname).attrs.get("Image")
    except (docker_errors.DockerException, OSError):
        return None
    return image if isinstance(image, str) and image else None


def _resolve_network(client: docker.DockerClient, configured: str | None) -> str:
    """The launcher's own network, or auto-detected from the launcher container."""
    if configured:
        return configured
    try:
        hostname = Path("/etc/hostname").read_text(encoding="utf-8").strip()
        container = client.containers.get(hostname)
        networks = container.attrs.get("NetworkSettings", {}).get("Networks", {})
        for name in networks:
            if name != "bridge":
                return str(name)
    except (docker_errors.DockerException, OSError):
        logger.warning("Auto-detecting the launcher network failed; using bridge")
    return "bridge"


def _airgap_hosts(egress_allow: tuple[str, ...], extra_hosts: dict[str, str]) -> list[str]:
    """Pin allowlisted IPv4 addresses while retaining launcher-owned host mappings."""
    hosts = [f"{host}:{address}" for host, address in extra_hosts.items()]
    for host, addresses in airgap_addresses(egress_allow, extra_hosts).items():
        hosts.extend(f"{host}:{address}" for address in addresses)
    return hosts


def _wait_timed_out(exc: BaseException) -> bool:
    # The unix socket adapter surfaces a read timeout as a ConnectionError.
    return isinstance(exc, requests.exceptions.ReadTimeout) or (
        isinstance(exc, requests.exceptions.ConnectionError) and "timed out" in str(exc)
    )


def _create_started(client: docker.DockerClient, kwargs: dict[str, object]) -> Container:
    """Create a container and start it, removing it again when it does not
    start, so an image the daemon cannot run leaves no container behind."""
    container = _guard(client.containers.create)(**kwargs)
    try:
        _guard(container.start)()
    except BaseException:
        _remove_forced(container)
        raise
    return container


def _remove_forced(container: Container) -> None:
    try:
        _guard(container.remove)(force=True)
    except docker_errors.NotFound:
        pass


def _section(raw: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = raw.get(key)
    return value if isinstance(value, dict) else {}


def _count(raw: Mapping[str, object], key: str) -> int:
    value = raw.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def normalised_stats(raw: Mapping[str, object]) -> Stats:
    """CPU share across the container's CPUs, and memory without the page cache."""
    cpu = _section(raw, "cpu_stats")
    precpu = _section(raw, "precpu_stats")
    usage = _section(cpu, "cpu_usage")
    cpu_delta = _count(usage, "total_usage") - _count(_section(precpu, "cpu_usage"), "total_usage")
    system_delta = _count(cpu, "system_cpu_usage") - _count(precpu, "system_cpu_usage")
    cpu_percent = 0.0
    if system_delta > 0 and cpu_delta >= 0:
        per_cpu = usage.get("percpu_usage")
        cpus = len(per_cpu) if isinstance(per_cpu, list) and per_cpu else 0
        cpus = cpus or _count(cpu, "online_cpus") or 1
        cpu_percent = cpu_delta / system_delta * cpus * 100.0

    memory = _section(raw, "memory_stats")
    used = _count(memory, "usage")
    cache = _count(_section(memory, "stats"), "cache")
    return {
        "cpu_percent": cpu_percent,
        "memory_bytes": used - cache if used >= cache else used,
        "memory_limit_bytes": _count(memory, "limit"),
    }


class DockerBackend:
    """Its methods block on the Docker daemon and run in worker threads. The one
    client is shared by them, since each docker-py call builds its own request
    and the unix socket adapter hands out pooled connections under a lock."""

    def __init__(self, cfg: LauncherConfig, runtime: DockerRuntime) -> None:
        self.cfg = cfg
        self.runtime = runtime
        self.client = docker.from_env(max_pool_size=_DOCKER_POOL_SIZE)
        self._storage = StorageReserve(cfg, self._kill_all)
        self._image: str | None = None
        self.downloads = (
            Downloads(
                cfg.datasets_root,
                self,
                reserve_bytes=cfg.jobs_free_space_reserve_mib * 1024**2,
                lifetime_seconds=cfg.max_lifetime_seconds,
            )
            if cfg.datasets_root is not None
            else None
        )

    def configuration_problem(self) -> str | None:
        return check_jobs_root(self.cfg, self.client)

    def _kill_all(self) -> list[str]:
        containers = _guard(self.client.containers.list)(
            filters={"label": f"{MARKER_LABEL}={self.cfg.instance_id}"}
        )
        killed: list[str] = []
        for container in containers:
            killed.append(cast("str", container.id))
            try:
                container.kill()
            except docker_errors.NotFound:
                pass
            except docker_errors.DockerException:
                logger.exception(
                    "Cannot stop container %s for the jobs filesystem reserve", container.id
                )
        return killed

    def _start(self, kwargs: dict[str, object]) -> Container:
        return self._storage.start(lambda: _create_started(self.client, kwargs))

    def _remove(self, container: Container) -> None:
        _remove_forced(container)
        self._storage.forget(cast("str", container.id))

    def _resolve(self, ref: str) -> Container:
        """The container behind an id or name, or a uniform 404."""
        container = _guard(self.client.containers.get)(ref)
        if container.labels.get(MARKER_LABEL) != self.cfg.instance_id:
            raise not_found()
        return container

    def create_agent(self, launch: AgentLaunch) -> Created:
        if not image_available(self.client, self.cfg.agent_image, self.cfg.agent_image_digests):
            raise image_missing(self.cfg.agent_image)
        network = _resolve_network(self.client, self.runtime.network)
        kwargs = _templated(lambda: agent_run_kwargs(self.cfg, launch, network=network))
        if launch.airgapped:
            kwargs["extra_hosts"] = _airgap_hosts(launch.egress_allow, kwargs["extra_hosts"])
        container = self._start(kwargs)
        return {
            "id": cast("str", container.id),
            "short_id": container.short_id,
            "name": cast("str", container.name),
            "status": container.status,
        }

    def run_exec(self, req: ExecRequest) -> ExecOutcome:
        if not image_available(
            self.client, self.cfg.executor_image, self.cfg.executor_image_digests
        ):
            raise image_missing(self.cfg.executor_image)
        network = _resolve_network(self.client, self.runtime.network)
        container = self._start(
            _templated(lambda: executor_run_kwargs(self.cfg, req, network=network))
        )
        exit_code: int | None
        try:
            outcome: object = _guard(container.wait)(timeout=req.timeout_seconds)
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as exc:
            if not _wait_timed_out(exc):
                raise
            # Cut at the wall-clock bound; the SIGKILL stop signal does the rest.
            exit_code = None
            try:
                _guard(container.kill)()
            except docker_errors.NotFound:
                pass
        else:
            code = outcome.get("StatusCode") if isinstance(outcome, dict) else None
            exit_code = code if isinstance(code, int) else 1
        try:
            self._storage.raise_if_stopped(cast("str", container.id))
            raw = cast("bytes", _guard(container.logs)(stdout=True, stderr=True, stream=False))
            return {"stdout": raw.decode("utf-8", "replace"), "exit_code": exit_code}
        finally:
            self._remove(container)

    def inspect(self, ref: str) -> State:
        container = self._resolve(ref)
        _guard(container.reload)()
        self._storage.raise_if_stopped(cast("str", container.id))
        state = container.attrs.get("State", {})
        exit_code = None if state.get("Running") else state.get("ExitCode")
        return {"status": container.status, "exit_code": exit_code}

    def stop(self, ref: str, timeout_seconds: int) -> None:
        _guard(self._resolve(ref).stop)(timeout=timeout_seconds)

    def remove(self, ref: str) -> None:
        self._remove(self._resolve(ref))

    def logs(self, ref: str) -> str:
        container = self._resolve(ref)
        raw = cast("bytes", _guard(container.logs)(stdout=True, stderr=True, stream=False))
        return raw.decode("utf-8", "replace")

    def wait(self, ref: str, timeout_seconds: int) -> WaitOutcome:
        container = self._resolve(ref)
        try:
            outcome: object = _guard(container.wait)(timeout=timeout_seconds)
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as exc:
            if not _wait_timed_out(exc):
                raise
            return {"exit_code": None, "timeout": True}
        code = outcome.get("StatusCode") if isinstance(outcome, dict) else None
        self._storage.raise_if_stopped(cast("str", container.id))
        return {"exit_code": code if isinstance(code, int) else 1, "timeout": False}

    def stats(self, ref: str) -> Stats:
        container = self._resolve(ref)
        try:
            raw: object = _guard(container.stats)(stream=False)
        except requests.exceptions.JSONDecodeError as exc:
            raise not_found() from exc
        return normalised_stats(raw if isinstance(raw, dict) else {})

    def list(self, labels: list[str]) -> list[Entry]:
        filters = {"label": [f"{MARKER_LABEL}={self.cfg.instance_id}", *labels]}
        containers = _guard(self.client.containers.list)(
            all=True, filters=filters, ignore_removed=True
        )
        return [
            {
                "id": cast("str", container.id),
                "name": cast("str", container.name),
                "status": container.status,
                "created": container.attrs.get("Created", ""),
                "labels": {
                    key: value
                    for key, value in container.labels.items()
                    if key.startswith("openscientist.")
                },
            }
            for container in containers
        ]

    def health(self) -> Health:
        try:
            self.client.ping()
        except (docker_errors.DockerException, requests.exceptions.RequestException):
            return {"runtime": False, "images": {"agent": False, "executor": False}}
        return {
            "runtime": True,
            "images": {
                "agent": self._image_ok(self.cfg.agent_image, self.cfg.agent_image_digests),
                "executor": self._image_ok(
                    self.cfg.executor_image, self.cfg.executor_image_digests
                ),
            },
        }

    def _image_ok(self, image: str, digests: frozenset[str]) -> bool:
        try:
            return image_available(self.client, image, digests)
        except (docker_errors.DockerException, requests.exceptions.RequestException):
            return False

    def enforce_storage_reserve(self) -> None:
        self._storage.enforce()

    def downloader_image(self) -> str | None:
        if self._image is None:
            self._image = _own_image(self.client)
        return self._image

    def start_downloader(self, entry: CatalogEntry, directory: Path, image: str, user: str) -> str:
        network = _resolve_network(self.client, self.runtime.network)
        kwargs = downloader_run_kwargs(
            self.cfg, entry, directory, image=image, user=user, network=network
        )
        return cast("str", self._start(kwargs).id)

    def _downloader(self, container_id: str) -> Container:
        try:
            container = self.client.containers.get(container_id)
        except docker_errors.NotFound as exc:
            raise LookupError(container_id) from exc
        except docker_errors.DockerException as exc:
            raise runtime_error(exc) from exc
        if DOWNLOAD_LABEL not in container.labels:
            raise LookupError(container_id)
        return container

    def downloader_exit(self, container_id: str) -> int | None:
        state = self._downloader(container_id).attrs.get("State", {})
        if state.get("Status") in ("created", "running", "restarting"):
            return None
        code = state.get("ExitCode")
        return code if isinstance(code, int) else 1

    def downloader_last_line(self, container_id: str) -> str:
        container = self._downloader(container_id)
        raw = cast("bytes", _guard(container.logs)(stdout=True, stderr=True, tail=20))
        lines = [line.strip() for line in raw.decode("utf-8", "replace").splitlines()]
        return next((line for line in reversed(lines) if line), "")[:1000]

    def remove_downloader(self, container_id: str) -> None:
        try:
            _remove_forced(self._downloader(container_id))
        except LookupError:
            pass

    def remove_downloaders(self) -> None:
        containers = _guard(self.client.containers.list)(
            all=True,
            filters={"label": [f"{MARKER_LABEL}={self.cfg.instance_id}", DOWNLOAD_LABEL]},
        )
        for container in containers:
            _remove_forced(container)

    def close(self) -> None:
        self.client.close()
