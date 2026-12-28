"""The two Job templates of the Kubernetes runtime, built from the same pieces
as the Docker templates."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from openscientist_launcher.config import KubernetesRuntime, LauncherConfig
from openscientist_launcher.datasets import DATASETS_MOUNT
from openscientist_launcher.templates import (
    FIREWALL_ENTRYPOINT,
    NET_ADMIN,
    PRIOR_JOBS_MOUNT,
    RUN_HOME_MOUNT,
    TOOLS_MOUNT,
    agent_environment,
    agent_labels,
    agent_name,
    executor_command,
    executor_firewall_environment,
    executor_labels,
    executor_name,
    job_mount,
)
from openscientist_launcher.validation import (
    EXPORTS_DIR,
    AgentLaunch,
    DatasetMount,
    ExecRequest,
    job_data_dir,
)

#: The one container of every pod.
CONTAINER = "run"
#: Agent and chat pods get this long between SIGTERM and SIGKILL, so a stop
#: asking for another grace period is refused.
AGENT_GRACE_SECONDS = 10
#: Records on the Job why the launcher ended it before its pod ran.
ENDED_ANNOTATION = "openscientist.ended"
ENDED_IMAGE_MISSING = "image_missing"
ENDED_PENDING_TIMEOUT = "pending_timeout"
#: A path, which no label value can hold.
RUN_HOME_ANNOTATION = "openscientist.run_home"
_JOBS_VOLUME = "jobs"
_DATASETS_VOLUME = "datasets"
_TOOLS_VOLUME = "tools"


def _resources(memory_mib: int, cpu: float) -> dict[str, dict[str, str]]:
    # The kubelet reads a zero CPU limit as no limit at all.
    quantities = {"memory": f"{memory_mib}Mi", "cpu": f"{math.ceil(cpu * 1000)}m"}
    return {"requests": quantities, "limits": dict(quantities)}


def _claim_mount(
    path: str, sub_path: str, *, read_only: bool, volume: str = _JOBS_VOLUME
) -> dict[str, Any]:
    return {"name": volume, "mountPath": path, "subPath": sub_path, "readOnly": read_only}


def _read_only_claim(name: str, claim: str | None) -> dict[str, Any]:
    assert claim is not None, "validation mounts nothing from a claim the launcher lacks"
    return {"name": name, "persistentVolumeClaim": {"claimName": claim, "readOnly": True}}


def _read_only_mounts(
    runtime: KubernetesRuntime,
    datasets: tuple[DatasetMount, ...],
    prior_jobs: tuple[str, ...],
    tools: tuple[str, ...],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The volumes and mounts of a run's datasets, earlier jobs and tools, each
    its own read-only ``subPath`` and never the datasets root, ``.exports`` or
    the tools root whole."""
    volumes = []
    mounts = [
        _claim_mount(f"{PRIOR_JOBS_MOUNT}/{prior}", f"{EXPORTS_DIR}/{prior}", read_only=True)
        for prior in prior_jobs
    ]
    if datasets:
        volumes.append(_read_only_claim(_DATASETS_VOLUME, runtime.datasets_claim))
        mounts.extend(
            _claim_mount(
                f"{DATASETS_MOUNT}/{dataset.slug}",
                dataset.key,
                read_only=True,
                volume=_DATASETS_VOLUME,
            )
            for dataset in datasets
        )
    if tools:
        volumes.append(_read_only_claim(_TOOLS_VOLUME, runtime.tools_claim))
        mounts.extend(
            _claim_mount(f"{TOOLS_MOUNT}/{tool}", tool, read_only=True, volume=_TOOLS_VOLUME)
            for tool in tools
        )
    return volumes, mounts


def _memory_volumes(sizes: dict[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """In-memory volumes at each path with its size limit, the counterpart of
    Docker's tmpfs mounts, and their mounts."""
    volumes = []
    mounts = []
    for index, (path, size) in enumerate(sizes.items()):
        name = f"memory-{index}"
        volumes.append({"name": name, "emptyDir": {"medium": "Memory", "sizeLimit": size}})
        mounts.append({"name": name, "mountPath": path})
    return volumes, mounts


def _node_selector(platform: str | None) -> dict[str, str]:
    if not platform:
        return {}
    os_name, _, rest = platform.partition("/")
    arch = rest.partition("/")[0]
    return {"kubernetes.io/os": os_name, "kubernetes.io/arch": arch} if arch else {}


def _job(
    name: str,
    labels: dict[str, str],
    annotations: dict[str, str],
    pod_spec: dict[str, Any],
) -> dict[str, Any]:
    """A Job that never retries, its pod carrying the Job's labels."""
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "labels": labels, "annotations": annotations},
        "spec": {
            "backoffLimit": 0,
            "template": {
                "metadata": {"labels": labels, "annotations": annotations},
                "spec": pod_spec,
            },
        },
    }


def _pod_spec(
    runtime: KubernetesRuntime,
    container: dict[str, Any],
    volumes: list[dict[str, Any]],
    *,
    deadline_seconds: int,
    grace_seconds: int,
    host_aliases: dict[str, list[str]],
    node_selector: dict[str, str],
) -> dict[str, Any]:
    """The hardening every pod shares. The container runs the firewall
    entrypoint as root with ``NET_ADMIN``, which drops to the run user."""
    container["imagePullPolicy"] = "IfNotPresent"
    container["command"] = FIREWALL_ENTRYPOINT
    container["securityContext"] = {
        "runAsUser": 0,
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"add": [NET_ADMIN]},
    }
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "activeDeadlineSeconds": deadline_seconds,
        "terminationGracePeriodSeconds": grace_seconds,
        "enableServiceLinks": False,
        "automountServiceAccountToken": False,
        "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [container],
        "volumes": [
            {"name": _JOBS_VOLUME, "persistentVolumeClaim": {"claimName": runtime.claim}},
            *volumes,
        ],
    }
    if host_aliases:
        spec["hostAliases"] = [
            {"ip": address, "hostnames": [host]}
            for host, addresses in host_aliases.items()
            for address in addresses
        ]
    if node_selector:
        spec["nodeSelector"] = node_selector
    return spec


def _environment(values: dict[str, str]) -> list[dict[str, str]]:
    return [{"name": name, "value": value} for name, value in values.items()]


def agent_job(
    cfg: LauncherConfig,
    runtime: KubernetesRuntime,
    launch: AgentLaunch,
    *,
    host_aliases: dict[str, list[str]],
    environment_secret_name: str,
) -> dict[str, Any]:
    """The Job of one agent or chat run, ``host_aliases`` pinning the
    allowlisted hosts of an air-gapped run. Its environment carries the run's
    credentials, so it comes from a Secret, which the built-in ``view`` role
    cannot read, where plain ``env`` values sit on the Job and its pod."""
    name, container_type = agent_name(launch)
    mount = job_mount(launch.job_id)
    job_data_dir(cfg.jobs_root / launch.job_id, required=True)
    mounts = [
        _claim_mount(mount, launch.job_id, read_only=False),
        _claim_mount(f"{mount}/data", f"{launch.job_id}/data", read_only=True),
    ]
    annotations: dict[str, str] = {}
    if launch.run_home is not None:
        sub_path = launch.run_home.relative_to(cfg.jobs_root.resolve())
        mounts.append(_claim_mount(RUN_HOME_MOUNT, str(sub_path), read_only=False))
        annotations[RUN_HOME_ANNOTATION] = str(launch.run_home)
    read_only_volumes, read_only_mounts = _read_only_mounts(
        runtime, launch.datasets, launch.prior_jobs, launch.tools
    )
    volumes, memory_mounts = _memory_volumes({"/tmp": "512Mi", "/home/agent": "512Mi"})
    container = {
        "name": CONTAINER,
        "image": cfg.agent_image,
        "envFrom": [{"secretRef": {"name": environment_secret_name}}],
        "volumeMounts": [*mounts, *read_only_mounts, *memory_mounts],
        "resources": _resources(launch.memory_mib, launch.cpu),
    }
    pod_spec = _pod_spec(
        runtime,
        container,
        [*read_only_volumes, *volumes],
        deadline_seconds=launch.lifetime_seconds,
        grace_seconds=AGENT_GRACE_SECONDS,
        host_aliases=host_aliases,
        node_selector=_node_selector(cfg.agent_platform),
    )
    return _job(name, agent_labels(cfg, launch, container_type), annotations, pod_spec)


def environment_secret(name: str, launch: AgentLaunch, job: Mapping[str, Any]) -> dict[str, Any]:
    """The Secret holding an agent run's environment, owned by its created
    ``job`` so that deleting the Job deletes it."""
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": name,
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "name": job["metadata"]["name"],
                    "uid": job["metadata"]["uid"],
                }
            ],
        },
        "type": "Opaque",
        "stringData": agent_environment(launch),
    }


def executor_job(
    cfg: LauncherConfig, runtime: KubernetesRuntime, req: ExecRequest
) -> dict[str, Any]:
    """The Job of one executor run. A pod has no network to leave out, so an
    air-gapped executor runs the firewall in air-gap mode with nothing allowed."""
    mount = job_mount(req.job_id)
    mounts = [_claim_mount(mount, req.job_id, read_only=False)]
    if job_data_dir(cfg.jobs_root / req.job_id) is not None:
        mounts.append(_claim_mount(f"{mount}/data", f"{req.job_id}/data", read_only=True))
    read_only_volumes, read_only_mounts = _read_only_mounts(
        runtime, req.datasets, req.prior_jobs, req.tools
    )
    volumes, memory_mounts = _memory_volumes({"/tmp": "1Gi", "/home/executor": "64Mi"})
    container = {
        "name": CONTAINER,
        "image": cfg.executor_image,
        "args": executor_command(cfg, req),
        "env": _environment(executor_firewall_environment(req)),
        "volumeMounts": [*mounts, *read_only_mounts, *memory_mounts],
        "resources": _resources(req.memory_mib, req.cpu),
    }
    pod_spec = _pod_spec(
        runtime,
        container,
        [*read_only_volumes, *volumes],
        deadline_seconds=req.timeout_seconds,
        # The Docker executor stops with SIGKILL.
        grace_seconds=0,
        host_aliases={},
        node_selector={},
    )
    return _job(executor_name(req.job_id), executor_labels(cfg, req), {}, pod_spec)
