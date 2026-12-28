"""The launcher's configuration, read entirely from its environment."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_DIGEST_REFERENCE = re.compile(r"^[^@\s]+@(sha256:[0-9a-f]{64})$")
#: A DNS-1123 label, the shape of a namespace.
_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
#: A DNS-1123 subdomain, the shape of a claim name.
_DNS_SUBDOMAIN = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$"
)
#: A label value, which every Job carries the instance id as.
_LABEL_VALUE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")


class ConfigError(Exception):
    """The launcher's environment is missing or malformed; it must not start."""


def _require(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "")
    if not value:
        raise ConfigError(f"{key} is not set")
    return value


def _int(env: Mapping[str, str], key: str, *, default: str | None = None) -> int:
    raw = env.get(key, "") if env.get(key) else default
    if raw is None:
        raise ConfigError(f"{key} is not set")
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} is not an integer") from exc


def _float(env: Mapping[str, str], key: str) -> float:
    raw = env.get(key, "")
    if not raw:
        raise ConfigError(f"{key} is not set")
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} is not a number") from exc


def _digests(env: Mapping[str, str], key: str) -> frozenset[str]:
    raw = _require(env, key)
    entries = [entry.strip() for entry in raw.split(",") if entry.strip()]
    if not entries or any(not _DIGEST.match(entry) for entry in entries):
        raise ConfigError(f"{key} is not a comma-separated set of sha256 digests")
    return frozenset(entries)


def _matching(env: Mapping[str, str], key: str, pattern: re.Pattern[str], shape: str) -> str:
    value = _require(env, key)
    if not pattern.fullmatch(value):
        raise ConfigError(f"{key} is not {shape}")
    return value


def reference_digest(image: str) -> str | None:
    """The digest an image reference pins, as in ``repo@sha256:...``, or None."""
    match = _DIGEST_REFERENCE.fullmatch(image)
    return match.group(1) if match else None


@dataclass(frozen=True)
class DockerRuntime:
    """The settings only the Docker backend reads."""

    network: str | None
    phenix_host_path: str | None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "DockerRuntime":
        return cls(
            network=env.get("LAUNCHER_NETWORK") or None,
            phenix_host_path=env.get("PHENIX_HOST_PATH") or None,
        )


@dataclass(frozen=True)
class KubernetesRuntime:
    """The settings only the Kubernetes backend reads. The claim holds the jobs
    root, which the launcher mounts at ``JOBS_ROOT``, and the datasets claim the
    dataset source, which it mounts at ``DATASETS_ROOT``."""

    namespace: str
    claim: str
    pending_timeout_seconds: int
    datasets_claim: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "KubernetesRuntime":
        pending_timeout_seconds = _int(env, "JOBS_PENDING_TIMEOUT_SECONDS")
        if pending_timeout_seconds <= 0:
            raise ConfigError("JOBS_PENDING_TIMEOUT_SECONDS must be positive")
        for key in ("AGENT_IMAGE", "EXECUTOR_IMAGE"):
            if reference_digest(_require(env, key)) is None:
                raise ConfigError(f"{key} must be a reference by digest, repo@sha256:...")
        _matching(env, "LAUNCHER_INSTANCE_ID", _LABEL_VALUE, "a Kubernetes label value")
        if bool(env.get("DATASETS_ROOT")) != bool(env.get("DATASETS_CLAIM")):
            raise ConfigError("DATASETS_ROOT and DATASETS_CLAIM are set together or not at all")
        return cls(
            namespace=_matching(env, "JOBS_NAMESPACE", _DNS_LABEL, "a Kubernetes namespace name"),
            claim=_matching(env, "JOBS_CLAIM", _DNS_SUBDOMAIN, "a Kubernetes claim name"),
            pending_timeout_seconds=pending_timeout_seconds,
            datasets_claim=(
                _matching(env, "DATASETS_CLAIM", _DNS_SUBDOMAIN, "a Kubernetes claim name")
                if env.get("DATASETS_CLAIM")
                else None
            ),
        )


_RUNTIMES: dict[str, type[DockerRuntime] | type[KubernetesRuntime]] = {
    "docker": DockerRuntime,
    "kubernetes": KubernetesRuntime,
}


@dataclass(frozen=True)
class LauncherConfig:
    """Every bound the launcher enforces comes from here, never from a request."""

    runtime: DockerRuntime | KubernetesRuntime
    jobs_root: Path
    agent_image: str
    executor_image: str
    agent_image_digests: frozenset[str]
    executor_image_digests: frozenset[str]
    instance_id: str
    web_uid: int
    web_gid: int
    socket_path: Path
    agent_platform: str | None
    agent_max_memory_mib: int
    agent_max_cpu: float
    executor_max_memory_mib: int
    executor_max_cpu: float
    max_lifetime_seconds: int
    max_egress_entries: int
    jobs_free_space_reserve_mib: int = 1024
    agent_max_pids: int = 4096
    executor_max_pids: int = 4096
    datasets_root: Path | None = None

    @property
    def phenix_host_path(self) -> str | None:
        """Phenix is a host path, so only the Docker runtime can mount it."""
        return self.runtime.phenix_host_path if isinstance(self.runtime, DockerRuntime) else None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LauncherConfig":
        env = dict(os.environ if env is None else env)
        web_uid = _int(env, "LAUNCHER_WEB_UID", default="0")
        web_gid = _int(env, "LAUNCHER_WEB_GID", default="0")
        if web_uid < 0 or web_gid < 0:
            raise ConfigError("LAUNCHER_WEB_UID and LAUNCHER_WEB_GID must be non-negative")
        agent_max_memory_mib = _int(env, "AGENT_MAX_MEMORY_MIB")
        executor_max_memory_mib = _int(env, "EXECUTOR_MAX_MEMORY_MIB")
        max_lifetime_seconds = _int(env, "MAX_LIFETIME_SECONDS")
        max_egress_entries = _int(env, "MAX_EGRESS_ENTRIES", default="64")
        reserve_mib = _int(env, "JOBS_FREE_SPACE_RESERVE_MIB", default="1024")
        if reserve_mib <= 0:
            raise ConfigError("JOBS_FREE_SPACE_RESERVE_MIB must be positive")
        if agent_max_memory_mib <= 0 or executor_max_memory_mib <= 0:
            raise ConfigError("the memory bounds must be positive MiB values")
        if max_lifetime_seconds <= 0 or max_egress_entries <= 0:
            raise ConfigError("MAX_LIFETIME_SECONDS and MAX_EGRESS_ENTRIES must be positive")
        agent_max_cpu = _float(env, "AGENT_MAX_CPU")
        executor_max_cpu = _float(env, "EXECUTOR_MAX_CPU")
        if agent_max_cpu <= 0 or executor_max_cpu <= 0:
            raise ConfigError("the CPU bounds must be positive")
        agent_max_pids = _int(env, "AGENT_MAX_PIDS", default="4096")
        executor_max_pids = _int(env, "EXECUTOR_MAX_PIDS", default="4096")
        if agent_max_pids <= 0 or executor_max_pids <= 0:
            raise ConfigError("the PID bounds must be positive")
        backend = _require(env, "LAUNCHER_BACKEND")
        runtime = _RUNTIMES.get(backend)
        if runtime is None:
            raise ConfigError(f"LAUNCHER_BACKEND must be one of {', '.join(sorted(_RUNTIMES))}")
        if runtime is DockerRuntime and env.get("DATASETS_CLAIM"):
            raise ConfigError("DATASETS_CLAIM is read only by the Kubernetes backend")
        return cls(
            runtime=runtime.from_env(env),
            jobs_root=Path(_require(env, "JOBS_ROOT")),
            agent_image=_require(env, "AGENT_IMAGE"),
            executor_image=_require(env, "EXECUTOR_IMAGE"),
            agent_image_digests=_digests(env, "AGENT_IMAGE_DIGESTS"),
            executor_image_digests=_digests(env, "EXECUTOR_IMAGE_DIGESTS"),
            instance_id=_require(env, "LAUNCHER_INSTANCE_ID"),
            web_uid=web_uid,
            web_gid=web_gid,
            socket_path=Path(env.get("LAUNCHER_SOCKET_PATH", "/run/launcher/launcher.sock")),
            agent_platform=env.get("LAUNCHER_AGENT_PLATFORM") or None,
            agent_max_memory_mib=agent_max_memory_mib,
            agent_max_cpu=agent_max_cpu,
            executor_max_memory_mib=executor_max_memory_mib,
            executor_max_cpu=executor_max_cpu,
            agent_max_pids=agent_max_pids,
            executor_max_pids=executor_max_pids,
            max_lifetime_seconds=max_lifetime_seconds,
            max_egress_entries=max_egress_entries,
            jobs_free_space_reserve_mib=reserve_mib,
            datasets_root=Path(env["DATASETS_ROOT"]) if env.get("DATASETS_ROOT") else None,
        )
