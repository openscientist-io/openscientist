"""The two server-side templates: everything the web cannot choose is fixed here."""

from __future__ import annotations

import base64
import json
import secrets
import socket
from collections.abc import Collection
from pathlib import Path, PurePosixPath
from typing import Any

from docker.types import LogConfig, Mount, Ulimit

from openscientist_launcher.catalog import DOWNLOAD_MOUNT, CatalogEntry
from openscientist_launcher.config import LauncherConfig
from openscientist_launcher.datasets import DATASETS_MOUNT
from openscientist_launcher.validation import (
    EXPORTS_DIR,
    AgentLaunch,
    DatasetMount,
    ExecRequest,
    job_data_dir,
)

AGENT_APP_DIR = "/agent"
#: The run home's mount target, outside the job mount so the daemon's
#: mountpoint never lands in the host job directory.
RUN_HOME_MOUNT = "/agent/run-home"
#: The env that names the run home's mount to the harness.
RUN_HOME_ENV = "OPENSCIENTIST_RUN_HOME"
#: Where containers see the earlier jobs, each at ``<mount>/<job_id>``.
PRIOR_JOBS_MOUNT = "/agent/prior-jobs"
#: The env that lists the mounted earlier jobs to the harness.
PRIOR_JOBS_ENV = "OPENSCIENTIST_PRIOR_JOBS"
#: Where containers see the tools, each at ``<mount>/<name>``.
TOOLS_MOUNT = "/opt"
#: The env that lists the mounted tools to the harness.
TOOLS_ENV = "OPENSCIENTIST_TOOLS"
MARKER_LABEL = "openscientist.launcher"
DOWNLOAD_LABEL = "openscientist.download"
DOWNLOADER_MEMORY = "4g"
FIREWALL_ENTRYPOINT = ["/agent-firewall-entrypoint.sh"]
NET_ADMIN = "NET_ADMIN"
FIREWALL_ALLOW_ENV = "OPENSCIENTIST_FIREWALL_ALLOW"
FIREWALL_MODE_ENV = "OPENSCIENTIST_FIREWALL_MODE"
FIREWALL_RUN_AS_ENV = "OPENSCIENTIST_FIREWALL_RUN_AS"
FIREWALL_MODE_AIRGAP = "airgap"
FIREWALL_MODE_RESTRICT = "restrict"


def _bind(source: str, target: str, *, read_only: bool) -> Mount:
    """A bind mount the daemon refuses when ``source`` is missing on the host,
    where a ``volumes`` entry would have it create an empty root-owned directory."""
    return Mount(target=target, source=source, type="bind", read_only=read_only)


def job_mount(job_id: str) -> str:
    """Where a container sees its job directory, the same path in the agent and the executor."""
    return f"{AGENT_APP_DIR}/jobs/{job_id}"


def _dataset_binds(cfg: LauncherConfig, datasets: tuple[DatasetMount, ...]) -> list[Mount]:
    """One read-only mount per dataset, never the datasets root."""
    if not datasets:
        return []
    assert cfg.datasets_root is not None, "validation refuses datasets without a source"
    return [
        _bind(
            str(cfg.datasets_root / dataset.key),
            f"{DATASETS_MOUNT}/{dataset.slug}",
            read_only=True,
        )
        for dataset in datasets
    ]


def _prior_job_binds(cfg: LauncherConfig, prior_jobs: tuple[str, ...]) -> list[Mount]:
    """One read-only mount per earlier job, of its export and never its job directory."""
    return [
        _bind(
            str(cfg.jobs_root / EXPORTS_DIR / prior),
            f"{PRIOR_JOBS_MOUNT}/{prior}",
            read_only=True,
        )
        for prior in prior_jobs
    ]


def _tool_binds(cfg: LauncherConfig, tools: tuple[str, ...]) -> list[Mount]:
    """One read-only mount per tool, never the tools root."""
    if not tools:
        return []
    assert cfg.tools_root is not None, "validation lists tools only under a tools root"
    return [
        _bind(str(cfg.tools_root / tool), f"{TOOLS_MOUNT}/{tool}", read_only=True) for tool in tools
    ]


def _labels(cfg: LauncherConfig, job_id: str, container_type: str) -> dict[str, str]:
    return {
        "openscientist.job_id": job_id,
        "openscientist.type": container_type,
        MARKER_LABEL: cfg.instance_id,
    }


def agent_name(launch: AgentLaunch) -> tuple[str, str]:
    """The name of one agent or chat run, and its ``openscientist.type``."""
    if launch.mode == "chat":
        return f"openscientist-chat-{launch.job_id[:12]}-{secrets.token_hex(4)}", "chat"
    return f"openscientist-agent-{launch.job_id[:12]}", "agent"


def agent_labels(cfg: LauncherConfig, launch: AgentLaunch, container_type: str) -> dict[str, str]:
    labels = _labels(cfg, launch.job_id, container_type)
    if launch.db_login:
        labels["openscientist.db_login"] = launch.db_login
    return labels


def agent_environment(launch: AgentLaunch) -> dict[str, str]:
    """The agent's environment, with the firewall's allow list and mode, which
    ride on every launch because the container starts behind the firewall in
    every mode."""
    env = dict(launch.env)
    if launch.mode == "chat" and launch.chat_turn is not None:
        env["OPENSCIENTIST_CHAT_TURN"] = launch.chat_turn
    env[FIREWALL_ALLOW_ENV] = ",".join(launch.egress_allow)
    env[FIREWALL_MODE_ENV] = FIREWALL_MODE_AIRGAP if launch.airgapped else FIREWALL_MODE_RESTRICT
    if launch.run_home is not None:
        env[RUN_HOME_ENV] = RUN_HOME_MOUNT
    if launch.prior_jobs:
        env[PRIOR_JOBS_ENV] = ",".join(launch.prior_jobs)
    if launch.tools:
        env[TOOLS_ENV] = ",".join(launch.tools)
    return env


def airgap_addresses(egress_allow: tuple[str, ...], known: Collection[str]) -> dict[str, list[str]]:
    """The IPv4 addresses of each allowlisted host not in ``known``, resolved
    here so an air-gapped run reaches them without DNS."""
    addresses: dict[str, list[str]] = {}
    for host in dict.fromkeys(entry.rsplit(":", 1)[0] for entry in egress_allow):
        if host in known:
            continue
        try:
            answers = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        except socket.gaierror:
            continue
        addresses[host] = sorted({str(answer[4][0]) for answer in answers})
    return addresses


def executor_name(job_id: str) -> str:
    return f"openscientist-exec-{job_id[:12]}-{secrets.token_hex(4)}"


def executor_labels(cfg: LauncherConfig, req: ExecRequest) -> dict[str, str]:
    return _labels(cfg, req.job_id, "executor")


def executor_command(cfg: LauncherConfig, req: ExecRequest) -> list[str]:
    """The shell pipe that hands the executor its payload, with every path
    remapped to the job mount."""
    job_dir = cfg.jobs_root / req.job_id
    mount = PurePosixPath(job_mount(req.job_id))

    def in_container(path: Path) -> str:
        return str(mount / path.relative_to(job_dir))

    payload = {
        "code": req.code,
        "language": req.language,
        "data_path": in_container(req.data_path) if req.data_path else None,
        "output_dir": in_container(req.output_dir),
        "timeout": req.payload_timeout,
        "description": req.description,
        "iteration": req.iteration,
        "data_files": [
            {**entry, "path": in_container(Path(str(entry["path"])))} for entry in req.data_files
        ],
    }
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    return ["sh", "-c", f"echo {encoded} | base64 -d | python -m openscientist_executor"]


def executor_firewall_environment(req: ExecRequest) -> dict[str, str]:
    """The firewall settings of an executor that drops to the executor user."""
    return {
        FIREWALL_ALLOW_ENV: "" if req.airgapped else ",".join(req.egress_allow),
        FIREWALL_MODE_ENV: FIREWALL_MODE_AIRGAP if req.airgapped else FIREWALL_MODE_RESTRICT,
        FIREWALL_RUN_AS_ENV: "executor",
    }


def agent_run_kwargs(cfg: LauncherConfig, launch: AgentLaunch, *, network: str) -> dict[str, Any]:
    """The docker run kwargs of one agent or chat container."""
    name, container_type = agent_name(launch)
    env = agent_environment(launch)

    mount = job_mount(launch.job_id)
    mounts = [_bind(str(cfg.jobs_root / launch.job_id), mount, read_only=False)]
    data_dir = job_data_dir(cfg.jobs_root / launch.job_id, required=True)
    mounts.append(_bind(str(data_dir), f"{mount}/data", read_only=True))
    mounts.extend(_dataset_binds(cfg, launch.datasets))
    mounts.extend(_prior_job_binds(cfg, launch.prior_jobs))
    mounts.extend(_tool_binds(cfg, launch.tools))
    if launch.run_home is not None:
        # Outside the job mount, so the daemon's mountpoint never lands in the
        # host job directory, and the env names the mount to the harness.
        mounts.append(_bind(str(launch.run_home), RUN_HOME_MOUNT, read_only=False))

    labels = agent_labels(cfg, launch, container_type)
    if launch.run_home is not None:
        labels["openscientist.run_home"] = str(launch.run_home)

    kwargs: dict[str, Any] = {
        "image": cfg.agent_image,
        "name": name,
        "detach": True,
        "environment": env,
        "mounts": mounts,
        "network": network,
        "mem_limit": f"{launch.memory_mib}m",
        "nano_cpus": int(launch.cpu * 1e9),
        "pids_limit": launch.pids_limit,
        "ulimits": [Ulimit(name="nofile", soft=65536, hard=65536)],
        "platform": cfg.agent_platform,
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "tmpfs": {
            "/tmp": "rw,exec,nosuid,nodev,size=512m,mode=1777",
            "/home/agent": "rw,exec,nosuid,nodev,size=512m,uid=1001,gid=1001,mode=700",
        },
        "log_config": LogConfig(type="json-file", config={"max-size": "10m", "max-file": "3"}),
        # The container reaches a host-local model endpoint through the gateway.
        "extra_hosts": {"host.docker.internal": "host-gateway"},
        "labels": labels,
    }
    # NET_ADMIN installs the firewall rules, then the entrypoint drops to the
    # agent user with it gone.
    kwargs["cap_add"] = [NET_ADMIN]
    kwargs["user"] = "root"
    kwargs["entrypoint"] = FIREWALL_ENTRYPOINT
    return kwargs


def downloader_run_kwargs(
    cfg: LauncherConfig,
    entry: CatalogEntry,
    directory: Path,
    *,
    image: str,
    user: str,
    network: str,
) -> dict[str, Any]:
    """The docker run kwargs of one catalog downloader, which sees only its own
    download directory and never the Docker socket."""
    return {
        "image": image,
        "name": f"openscientist-download-{entry.slug}-{secrets.token_hex(4)}",
        "detach": True,
        "command": ["python", "-m", "openscientist_launcher.fetch", entry.key],
        "user": user,
        "working_dir": DOWNLOAD_MOUNT,
        "environment": {"HOME": "/tmp"},
        "mounts": [_bind(str(directory), DOWNLOAD_MOUNT, read_only=False)],
        "network": network,
        "mem_limit": DOWNLOADER_MEMORY,
        "pids_limit": 256,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "tmpfs": {"/tmp": "rw,nosuid,nodev,size=256m,mode=1777"},
        "log_config": LogConfig(type="json-file", config={"max-size": "1m", "max-file": "1"}),
        "labels": {MARKER_LABEL: cfg.instance_id, DOWNLOAD_LABEL: entry.key},
    }


def executor_run_kwargs(cfg: LauncherConfig, req: ExecRequest, *, network: str) -> dict[str, Any]:
    """The docker run kwargs of one executor container, and its remapped payload."""
    # Both bind sources are mountpoints in the agent, so it cannot replace them.
    job_dir = cfg.jobs_root / req.job_id
    mount = job_mount(req.job_id)
    mounts = [_bind(str(job_dir), mount, read_only=False)]
    data_dir = job_data_dir(job_dir)
    if data_dir is not None:
        mounts.append(_bind(str(data_dir), f"{mount}/data", read_only=True))
    mounts.extend(_dataset_binds(cfg, req.datasets))
    mounts.extend(_prior_job_binds(cfg, req.prior_jobs))
    mounts.extend(_tool_binds(cfg, req.tools))

    kwargs: dict[str, Any] = {
        "image": cfg.executor_image,
        "name": executor_name(req.job_id),
        "stdin_open": True,
        "detach": True,
        "network": "none" if req.airgapped else network,
        "mem_limit": f"{req.memory_mib}m",
        "nano_cpus": int(req.cpu * 1e9),
        "pids_limit": req.pids_limit,
        "ulimits": [Ulimit(name="nofile", soft=65536, hard=65536)],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "tmpfs": {
            "/tmp": "rw,exec,nosuid,nodev,size=1g,mode=1777",
            "/home/executor": "rw,nosuid,nodev,size=64m,uid=1000,gid=1001,mode=700",
        },
        "log_config": LogConfig(type="json-file", config={"max-size": "10m", "max-file": "3"}),
        "user": "executor",
        "labels": executor_labels(cfg, req),
        "mounts": mounts,
        "stop_signal": "SIGKILL",
        # The image entrypoint is cleared so the shell pipe is the whole command.
        "entrypoint": [],
        "command": executor_command(cfg, req),
    }
    if not req.airgapped:
        # The firewall installs the egress rules as root, then drops to the
        # executor user with NET_ADMIN gone, so it cannot undo them.
        kwargs["cap_add"] = [NET_ADMIN]
        kwargs["user"] = "root"
        kwargs["entrypoint"] = FIREWALL_ENTRYPOINT
        kwargs["environment"] = executor_firewall_environment(req)
    return kwargs
