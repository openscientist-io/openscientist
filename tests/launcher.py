"""Start the real launcher process on a temp unix socket, the way compose does.

The launcher tests and the web-side cutover tests both drive the production
``openscientist_launcher`` module as a subprocess; this is the one place that
knows how.
"""

from __future__ import annotations

import base64
import functools
import itertools
import json
import os
import subprocess
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
import urllib3
from kubernetes import client as k8s
from kubernetes import config as k8s_config
from kubernetes.client.exceptions import ApiException

import docker
from openscientist_launcher.templates import FIREWALL_ENTRYPOINT, MARKER_LABEL

REPO_ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = REPO_ROOT / ".venv" / "bin" / "python"

#: The marker label value every container a test launcher creates carries.
#: One per pytest process, so parallel sessions on the shared daemon never
#: list each other's containers.
LAUNCHER_INSTANCE_ID = f"test-instance-{os.getpid()}"

#: The executor image the tests run: the tag `uv run openscientist` builds,
#: unless OPENSCIENTIST_TEST_EXECUTOR_IMAGE names another build.
EXECUTOR_IMAGE = os.environ.get("OPENSCIENTIST_TEST_EXECUTOR_IMAGE") or (
    "openscientist-executor:latest"
)


@functools.cache
def executor_image_problem() -> str | None:
    """Why the executor image cannot run this checkout's tests, or None.

    A build older than the checkout lacks the firewall entrypoint the launcher
    starts every networked executor behind, so it is reported here instead of
    failing inside the launcher.
    """
    try:
        client = docker.from_env()
        client.ping()
    except docker.errors.DockerException as exc:
        return f"Docker daemon not reachable: {exc}"
    rebuild = "Rebuild it with 'uv run openscientist' or set OPENSCIENTIST_TEST_EXECUTOR_IMAGE."
    try:
        client.images.get(EXECUTOR_IMAGE)
    except docker.errors.ImageNotFound:
        return f"{EXECUTOR_IMAGE} is not built. {rebuild}"
    entrypoint = FIREWALL_ENTRYPOINT[0]
    probe = client.containers.create(
        EXECUTOR_IMAGE,
        command=["true"],
        entrypoint=[],
        labels={MARKER_LABEL: LAUNCHER_INSTANCE_ID},
    )
    try:
        probe.get_archive(entrypoint)
    except docker.errors.NotFound:
        return f"{EXECUTOR_IMAGE} predates this checkout, it has no {entrypoint}. {rebuild}"
    finally:
        probe.remove(force=True)
    return None


def remove_instance_containers(docker_client: docker.DockerClient) -> None:
    """Remove every container this process's test launchers labelled,
    including ones created but never started."""
    for container in docker_client.containers.list(
        all=True, filters={"label": f"{MARKER_LABEL}={LAUNCHER_INSTANCE_ID}"}
    ):
        try:
            container.remove(force=True)
        except docker.errors.NotFound:
            pass


def image_digest(docker_client, tag: str) -> str:
    return str(docker_client.images.get(tag).attrs["Id"])


#: The kubeconfig context of the cluster the Kubernetes launcher tests run on.
KUBE_CONTEXT = os.environ.get("OPENSCIENTIST_TEST_KUBE_CONTEXT", "")
#: The registry the tests push their images to, named as the cluster's nodes pull from it.
REGISTRY = os.environ.get("OPENSCIENTIST_TEST_REGISTRY", "")
#: A host directory mounted into the cluster's nodes at the same path, which
#: holds every jobs root the Kubernetes tests use.
SHARED_DIR = os.environ.get("OPENSCIENTIST_TEST_KUBERNETES_SHARED_DIR", "")
_UNREACHABLE = (k8s_config.ConfigException, ApiException, urllib3.exceptions.HTTPError, OSError)


@functools.cache
def kubernetes_problem() -> str | None:
    """Why the Kubernetes launcher tests cannot run here, or None."""
    unset = [
        name
        for name, value in (
            ("OPENSCIENTIST_TEST_KUBE_CONTEXT", KUBE_CONTEXT),
            ("OPENSCIENTIST_TEST_REGISTRY", REGISTRY),
            ("OPENSCIENTIST_TEST_KUBERNETES_SHARED_DIR", SHARED_DIR),
        )
        if not value
    ]
    if unset:
        return f"{', '.join(unset)} not set"
    try:
        with closing(k8s_config.new_client_from_config(context=KUBE_CONTEXT)) as api:
            k8s.VersionApi(api).get_code(_preload_content=False)
    except _UNREACHABLE as exc:
        return f"the cluster of context {KUBE_CONTEXT} does not answer: {exc}"
    return executor_image_problem()


#: The launcher's Role, as the plan grants it in the jobs namespace.
LAUNCHER_RULES = [
    {
        "apiGroups": ["batch"],
        "resources": ["jobs"],
        "verbs": ["create", "get", "list", "watch", "patch", "delete"],
    },
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch", "patch"]},
    {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
    {"apiGroups": [""], "resources": ["secrets"], "verbs": ["create"]},
    {"apiGroups": ["metrics.k8s.io"], "resources": ["pods"], "verbs": ["get"]},
]


def api_call(method: Callable[..., Any], *args: object, **kwargs: object) -> dict[str, Any]:
    """One Kubernetes API call's JSON answer."""
    response = method(*args, _preload_content=False, **kwargs)
    decoded: dict[str, Any] = json.loads(response.data)
    return decoded


class KubernetesCluster:
    """One namespace of the test cluster for this pytest process, a launcher
    ServiceAccount bound to the plan's Role, an unbound one, and the test
    images pushed to the cluster's registry."""

    LAUNCHER = "launcher"
    UNBOUND = "unbound"

    def __init__(self, workdir: Path) -> None:
        self.workdir = workdir
        self.api = k8s_config.new_client_from_config(context=KUBE_CONTEXT)
        self.core = k8s.CoreV1Api(self.api)
        self.batch = k8s.BatchV1Api(self.api)
        self.namespace = f"openscientist-test-{os.getpid()}"
        self._claims = itertools.count()
        self._pushed: dict[str, str] = {}
        self._kubeconfigs: dict[str, Path] = {}
        api_call(
            self.core.create_namespace,
            {
                "metadata": {
                    "name": self.namespace,
                    "labels": {"pod-security.kubernetes.io/enforce": "privileged"},
                }
            },
        )
        rbac = k8s.RbacAuthorizationV1Api(self.api)
        for account in (self.LAUNCHER, self.UNBOUND):
            api_call(
                self.core.create_namespaced_service_account,
                self.namespace,
                {"metadata": {"name": account}},
            )
        api_call(
            rbac.create_namespaced_role,
            self.namespace,
            {"metadata": {"name": self.LAUNCHER}, "rules": LAUNCHER_RULES},
        )
        api_call(
            rbac.create_namespaced_role_binding,
            self.namespace,
            {
                "metadata": {"name": self.LAUNCHER},
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "Role",
                    "name": self.LAUNCHER,
                },
                "subjects": [
                    {"kind": "ServiceAccount", "name": self.LAUNCHER, "namespace": self.namespace}
                ],
            },
        )

    def kubeconfig(self, account: str) -> Path:
        """A kubeconfig that authenticates as ``account`` with a token minted for it."""
        if account in self._kubeconfigs:
            return self._kubeconfigs[account]
        token = api_call(
            self.core.create_namespaced_service_account_token,
            account,
            self.namespace,
            {"spec": {"expirationSeconds": 4 * 3600}},
        )["status"]["token"]
        configuration = self.api.configuration
        authority = Path(configuration.ssl_ca_cert).read_bytes()
        path = self.workdir / f"{account}.kubeconfig"
        path.write_text(
            json.dumps(
                {
                    "apiVersion": "v1",
                    "kind": "Config",
                    "clusters": [
                        {
                            "name": "test",
                            "cluster": {
                                "server": configuration.host,
                                "certificate-authority-data": base64.b64encode(authority).decode(),
                            },
                        }
                    ],
                    "users": [{"name": account, "user": {"token": token}}],
                    "contexts": [
                        {
                            "name": "test",
                            "context": {
                                "cluster": "test",
                                "user": account,
                                "namespace": self.namespace,
                            },
                        }
                    ],
                    "current-context": "test",
                }
            ),
            encoding="utf-8",
        )
        self._kubeconfigs[account] = path
        return path

    def push(self, docker_client: docker.DockerClient, tag: str) -> str:
        """Push a local image to the registry and return its reference by digest."""
        if tag in self._pushed:
            return self._pushed[tag]
        repository = f"{REGISTRY}/{tag.partition(':')[0]}"
        image = docker_client.images.get(tag)
        image.tag(repository, "test")
        for line in docker_client.images.push(repository, "test", stream=True, decode=True):
            if "error" in line:
                raise RuntimeError(f"pushing {tag} to {repository} failed: {line['error']}")
        image.reload()
        reference: str = next(
            entry for entry in image.attrs["RepoDigests"] if entry.startswith(f"{repository}@")
        )
        self._pushed[tag] = reference
        return reference

    def warm(self, docker_client: docker.DockerClient, tags: list[str], seconds: float) -> None:
        """Pull the images onto every node, so no run's deadline counts a pull."""
        references = [self.push(docker_client, tag) for tag in tags]
        nodes = api_call(self.core.list_node)["items"]
        names = []
        for number, node in enumerate(nodes):
            name = f"warm-{number}"
            api_call(
                self.core.create_namespaced_pod,
                self.namespace,
                {
                    "metadata": {"name": name},
                    "spec": {
                        "nodeName": node["metadata"]["name"],
                        "restartPolicy": "Never",
                        "containers": [
                            {"name": f"image-{index}", "image": reference, "command": ["true"]}
                            for index, reference in enumerate(references)
                        ],
                    },
                },
            )
            names.append(name)
        deadline = time.monotonic() + seconds
        for name in names:
            while (
                phase := api_call(self.core.read_namespaced_pod, name, self.namespace)[
                    "status"
                ].get("phase")
            ) != "Succeeded":
                if phase == "Failed" or time.monotonic() > deadline:
                    raise RuntimeError(f"warming the node with pod {name} ended {phase}")
                time.sleep(1)
            api_call(self.core.delete_namespaced_pod, name, self.namespace)

    def claim(self, root: Path, prefix: str = "jobs") -> str:
        """A claim named ``<prefix>-<n>``, bound to a hostPath volume of
        ``root``, which the cluster's nodes see at the same path."""
        number = next(self._claims)
        claim = f"{prefix}-{number}"
        volume = f"{self.namespace}-{number}"
        api_call(
            self.core.create_persistent_volume,
            {
                "metadata": {"name": volume, "labels": {"openscientist.test": self.namespace}},
                "spec": {
                    "capacity": {"storage": "1Gi"},
                    "accessModes": ["ReadWriteMany"],
                    "persistentVolumeReclaimPolicy": "Retain",
                    "storageClassName": "",
                    "hostPath": {"path": str(root), "type": "Directory"},
                    "claimRef": {"namespace": self.namespace, "name": claim},
                },
            },
        )
        api_call(
            self.core.create_namespaced_persistent_volume_claim,
            self.namespace,
            {
                "metadata": {"name": claim},
                "spec": {
                    "accessModes": ["ReadWriteMany"],
                    "storageClassName": "",
                    "volumeName": volume,
                    "resources": {"requests": {"storage": "1Gi"}},
                },
            },
        )
        return claim

    def release(self, claim: str) -> None:
        """Delete every Job of the namespace, then the claim and its volume."""
        api_call(
            self.batch.delete_collection_namespaced_job,
            self.namespace,
            propagation_policy="Background",
        )
        api_call(self.core.delete_namespaced_persistent_volume_claim, claim, self.namespace)
        volume = f"{self.namespace}-{claim.rpartition('-')[2]}"
        api_call(self.core.delete_persistent_volume, volume)

    def launcher_env(
        self,
        docker_client: docker.DockerClient,
        jobs_root: Path,
        *,
        agent_image: str,
        account: str = LAUNCHER,
    ) -> dict[str, str]:
        """The environment of a Kubernetes launcher on a fresh claim of ``jobs_root``."""
        agent = self.push(docker_client, agent_image)
        executor = self.push(docker_client, EXECUTOR_IMAGE)
        return {
            "LAUNCHER_BACKEND": "kubernetes",
            "KUBECONFIG": str(self.kubeconfig(account)),
            "JOBS_NAMESPACE": self.namespace,
            "JOBS_CLAIM": self.claim(jobs_root),
            "JOBS_PENDING_TIMEOUT_SECONDS": "300",
            "AGENT_IMAGE": agent,
            "AGENT_IMAGE_DIGESTS": agent.partition("@")[2],
            "EXECUTOR_IMAGE": executor,
            "EXECUTOR_IMAGE_DIGESTS": executor.partition("@")[2],
        }

    def close(self) -> None:
        api_call(self.core.delete_namespace, self.namespace)
        api_call(
            self.core.delete_collection_persistent_volume,
            label_selector=f"openscientist.test={self.namespace}",
        )
        self.api.close()


class Launcher:
    """A launcher subprocess on a unix socket, started like compose would."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        socket_path: Path,
        env: dict[str, str],
        log: Path,
    ) -> None:
        self.proc = proc
        self.socket_path = socket_path
        self.env = env
        self.log = log

    @staticmethod
    def start(
        tmp_path: Path, jobs_root: Path, *, wait_healthy: bool = True, **env_overrides: str
    ) -> "Launcher":
        env = {
            "PATH": os.environ.get("PATH", ""),
            "JOBS_ROOT": str(jobs_root),
            # The executor tag stands in for the agent image by default; the
            # launcher tests override it with their slim test image.
            "AGENT_IMAGE": EXECUTOR_IMAGE,
            "EXECUTOR_IMAGE": EXECUTOR_IMAGE,
            "AGENT_IMAGE_DIGESTS": "",
            "EXECUTOR_IMAGE_DIGESTS": "",
            "LAUNCHER_BACKEND": "docker",
            "LAUNCHER_INSTANCE_ID": LAUNCHER_INSTANCE_ID,
            "LAUNCHER_WEB_UID": str(os.getuid()),
            "LAUNCHER_WEB_GID": str(os.getgid()),
            "LAUNCHER_SOCKET_PATH": str(tmp_path / "launcher.sock"),
            "LAUNCHER_NETWORK": "bridge",
            "AGENT_MAX_MEMORY_MIB": "8192",
            "AGENT_MAX_CPU": "4",
            "EXECUTOR_MAX_MEMORY_MIB": "2048",
            "EXECUTOR_MAX_CPU": "1",
            "MAX_LIFETIME_SECONDS": "3600",
            "MAX_EGRESS_ENTRIES": "8",
        }
        env.update(env_overrides)
        log = tmp_path / "launcher.log"
        proc = subprocess.Popen(
            [str(VENV_PYTHON), "-m", "openscientist_launcher"],
            cwd=REPO_ROOT,
            env=env,
            stdout=log.open("wb"),
            stderr=subprocess.STDOUT,
        )
        launcher = Launcher(proc, Path(env["LAUNCHER_SOCKET_PATH"]), env, log)
        if wait_healthy:
            launcher._wait_healthy()
        return launcher

    def client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.HTTPTransport(uds=str(self.socket_path)),
            base_url="http://launcher",
            timeout=120,
        )

    def _wait_healthy(self) -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                pytest.fail(f"launcher exited early:\n{self.log.read_text(errors='replace')}")
            try:
                response = self.client().get("/v1/health")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.2)
        pytest.fail(f"launcher never became healthy:\n{self.log.read_text(errors='replace')}")

    def wait_socket(self) -> None:
        # A launcher whose web uid is not ours refuses every connection, so the
        # socket file itself is the only observable "up" signal.
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                pytest.fail(f"launcher exited early:\n{self.log.read_text(errors='replace')}")
            if self.socket_path.exists():
                return
            time.sleep(0.2)
        pytest.fail(f"launcher socket never appeared:\n{self.log.read_text(errors='replace')}")

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
