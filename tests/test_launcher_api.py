"""Launcher API tests against the real launcher process, on Docker and on Kubernetes.

Each test starts the launcher as a subprocess on a unix socket (the same code
path as compose) and talks to it with httpx over that socket. The agent template
tests run against a slim stand-in image that sleeps; the executor tests run
against the real executor image. The contract tests run on both backends, the
template tests on the backend whose objects they read.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread
from typing import Any

import httpx
import pytest
import requests
from docker.models.containers import Container
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import stream
from starlette.testclient import TestClient

import docker
from openscientist.job_container.launcher_client import LauncherClient
from openscientist.job_container.runner import JobContainerRunner
from openscientist_launcher import api
from openscientist_launcher.api import Server
from openscientist_launcher.config import ConfigError, LauncherConfig
from openscientist_launcher.errors import ApiError
from openscientist_launcher.templates import agent_run_kwargs, executor_run_kwargs
from openscientist_launcher.validation import validate_agent_request, validate_exec_request
from tests.launcher import (
    EXECUTOR_IMAGE,
    LAUNCHER_INSTANCE_ID,
    REGISTRY,
    SHARED_DIR,
    VENV_PYTHON,
    KubernetesCluster,
    Launcher,
    api_call,
    image_digest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.requires_executor_image

TEST_IMAGE = "openscientist-launcher-test:latest"
JOB_ID = "11111111-2222-3333-4444-555555555555"
LOGIN_ROLE = "agent_" + "a" * 32
INSTANCE_ID = LAUNCHER_INSTANCE_ID
STAND_IN_LOG = "agent stand-in started\n"

_KUBERNETES = pytest.param("kubernetes", marks=pytest.mark.requires_kubernetes)
#: Runs a contract test once per backend.
both_backends = pytest.mark.parametrize("launcher_backend", ["docker", _KUBERNETES], indirect=True)
kubernetes_only = pytest.mark.parametrize("launcher_backend", [_KUBERNETES], indirect=True)


def _build_test_agent_image(client: docker.DockerClient) -> str:
    """Build the slim agent stand-in image from the files in the tree."""
    import tempfile

    dockerfile = (REPO_ROOT / "docker" / "Dockerfile.launcher-test").read_text(encoding="utf-8")
    entrypoint = (REPO_ROOT / "docker" / "agent-firewall-entrypoint.sh").read_bytes()
    tar_path = Path(tempfile.mkstemp(suffix=".tar", dir=REPO_ROOT / "docker")[1])
    try:
        with tarfile.open(tar_path, "w") as tar:
            for name, data in (
                ("Dockerfile", dockerfile.encode()),
                ("docker/agent-firewall-entrypoint.sh", entrypoint),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        with tar_path.open("rb") as tar_file:
            client.images.build(fileobj=tar_file, tag=TEST_IMAGE, rm=True, custom_context=True)
    finally:
        tar_path.unlink(missing_ok=True)
    return TEST_IMAGE


@pytest.fixture(scope="module")
def docker_client() -> Iterator[docker.DockerClient]:
    try:
        client = docker.from_env()
        client.ping()
    except docker.errors.DockerException as exc:
        pytest.skip(f"Docker not available: {exc}")
    yield client


@pytest.fixture(scope="module")
def test_agent_image(docker_client: docker.DockerClient) -> str:
    return _build_test_agent_image(docker_client)


@pytest.fixture()
def launcher_backend(request: pytest.FixtureRequest) -> str:
    """The backend a test's launcher runs on, Docker unless the test is
    parametrised with ``both_backends`` or ``kubernetes_only``."""
    backend: str = getattr(request, "param", "docker")
    return backend


@pytest.fixture(scope="module")
def kubernetes_cluster(
    tmp_path_factory: pytest.TempPathFactory,
    docker_client: docker.DockerClient,
    test_agent_image: str,
) -> Iterator[KubernetesCluster]:
    cluster = KubernetesCluster(tmp_path_factory.mktemp("kubernetes"))
    try:
        cluster.warm(docker_client, [test_agent_image, EXECUTOR_IMAGE], seconds=1200)
        yield cluster
    finally:
        cluster.close()


@pytest.fixture()
def jobs_root(tmp_path: Path, launcher_backend: str) -> Iterator[Path]:
    """A jobs root holding one job. On Kubernetes it lies in the directory the
    cluster's nodes share with this host."""
    base = Path(tempfile.mkdtemp(dir=SHARED_DIR)) if launcher_backend == "kubernetes" else tmp_path
    jobs = base / "jobs"
    (jobs / JOB_ID / "data").mkdir(parents=True)
    try:
        yield jobs
    finally:
        if base != tmp_path:
            # The pods' users own what they wrote, so some of it may stay.
            shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(autouse=True)
def _clear_stale_agent(docker_client: docker.DockerClient) -> Iterator[None]:
    # The agent name is deterministic per job, so a crashed earlier run can
    # hold the name; the web would remove its own agent before relaunching.
    for container in docker_client.containers.list(
        all=True, filters={"name": f"openscientist-agent-{JOB_ID[:12]}"}
    ):
        container.remove(force=True)
    yield


def _agent_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "job_id": JOB_ID,
        "mode": "discovery",
        "lifetime_seconds": 600,
        "env": {
            "JOB_ID": JOB_ID,
            "JOB_DIR": f"/agent/jobs/{JOB_ID}",
            "DATABASE_URL": "postgresql://w:p@db:5432/os",
        },
        "db_login": LOGIN_ROLE,
        "egress_allow": ["openscientist:8081", "openscientist:8082"],
        "memory_mib": 4096,
        "cpu": 2.0,
    }
    chat_turn = overrides.pop("chat_turn", None)
    body.update(overrides)
    if chat_turn is not None:
        body["chat_turn"] = str(chat_turn)
    return body


@contextmanager
def _kubernetes_launcher(
    cluster: KubernetesCluster,
    docker_client: docker.DockerClient,
    jobs_root: Path,
    *,
    account: str = KubernetesCluster.LAUNCHER,
    wait_healthy: bool = True,
    **overrides: str,
) -> Iterator[Launcher]:
    """A Kubernetes launcher on its own claim of ``jobs_root``, as ``account``."""
    env = cluster.launcher_env(docker_client, jobs_root, agent_image=TEST_IMAGE, account=account)
    claim = env["JOBS_CLAIM"]
    env.update(overrides)
    try:
        started = Launcher.start(
            jobs_root, jobs_root, wait_healthy=wait_healthy, MAX_EGRESS_ENTRIES="8", **env
        )
        try:
            yield started
        finally:
            started.close()
    finally:
        cluster.release(claim)


@pytest.fixture()
def launcher(
    request: pytest.FixtureRequest,
    launcher_backend: str,
    docker_client: docker.DockerClient,
    test_agent_image: str,
    jobs_root: Path,
) -> Iterator[Launcher]:
    if launcher_backend == "kubernetes":
        cluster: KubernetesCluster = request.getfixturevalue("kubernetes_cluster")
        with _kubernetes_launcher(cluster, docker_client, jobs_root) as started:
            yield started
        return
    started = Launcher.start(
        jobs_root,
        jobs_root,
        AGENT_IMAGE=test_agent_image,
        AGENT_IMAGE_DIGESTS=image_digest(docker_client, test_agent_image),
        EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, EXECUTOR_IMAGE),
        MAX_EGRESS_ENTRIES="8",
    )
    try:
        yield started
    finally:
        started.close()


def _await_status(client: httpx.Client, name: str, status: str, seconds: float = 180) -> None:
    """Poll the run until it reports ``status``. A pod may wait for its image."""
    deadline = time.monotonic() + seconds
    while True:
        response = client.get(f"/v1/containers/{name}")
        if response.status_code == 200 and response.json()["status"] == status:
            return
        if time.monotonic() > deadline:
            pytest.fail(f"{name} never reached {status}: {response.status_code} {response.text}")
        time.sleep(0.2)


def _await_log(client: httpx.Client, name: str, text: str, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while True:
        logs = client.get(f"/v1/containers/{name}/logs").json()["logs"]
        if text in logs:
            return
        if time.monotonic() > deadline:
            pytest.fail(f"{name} never logged {text!r}: {logs!r}")
        time.sleep(0.2)


def _inspect(docker_client: docker.DockerClient, name: str) -> dict[str, Any]:
    # Docker inspect output is untyped at depth; the tests index it freely.
    return docker_client.containers.get(name).attrs


def _host_binds(host_config: dict[str, Any]) -> list[tuple[str, str, bool]]:
    """(source, target, read-only) of each mount, all of them bind mounts, which
    the daemon refuses for a source missing on the host."""
    mounts = host_config.get("Mounts") or []
    assert all(mount["Type"] == "bind" for mount in mounts)
    return [(mount["Source"], mount["Target"], bool(mount.get("ReadOnly"))) for mount in mounts]


class TestHealth:
    @both_backends
    def test_health_reports_daemon_and_images(self, launcher: Launcher) -> None:
        with launcher.client() as client:
            response = client.get("/v1/health")
        assert response.status_code == 200
        assert response.json() == {"runtime": True, "images": {"agent": True, "executor": True}}


class TestAgentCreate:
    @pytest.mark.parametrize("limit", [None, 128, 4096])
    def test_process_limit_applied(
        self, launcher: Launcher, docker_client: docker.DockerClient, limit: int | None
    ) -> None:
        body = _agent_body()
        if limit is not None:
            body["pids_limit"] = limit
        with launcher.client() as client:
            response = client.post("/v1/containers/agent", json=body)
            assert response.status_code == 200, response.text
            name = response.json()["name"]
            try:
                host = _inspect(docker_client, name)["HostConfig"]
                assert host["PidsLimit"] == (limit or 4096)
                assert host["Ulimits"] == [{"Name": "nofile", "Soft": 65536, "Hard": 65536}]
            finally:
                client.post(f"/v1/containers/{name}/remove")

    @both_backends
    @pytest.mark.parametrize("limit", [0, -1, 4097, True, 1.5, "512"])
    def test_process_limit_outside_bounds_refused(self, launcher: Launcher, limit: object) -> None:
        with launcher.client() as client:
            response = client.post("/v1/containers/agent", json=_agent_body(pids_limit=limit))
        assert response.status_code == 400, response.text
        assert "pids_limit" in response.json()["error"]

    @pytest.mark.parametrize("mode", ["discovery", "report_only", "chat"])
    def test_agent_cannot_swap_the_executor_data_mount(
        self, launcher: Launcher, docker_client: docker.DockerClient, jobs_root: Path, mode: str
    ) -> None:
        job_dir = jobs_root / JOB_ID
        job_dir.chmod(0o777)
        (job_dir / "data" / "input.txt").write_text("original")
        (job_dir / "out").mkdir()
        body = _agent_body(mode=mode, **({"chat_turn": "hello"} if mode == "chat" else {}))
        with launcher.client() as client:
            response = client.post("/v1/containers/agent", json=body)
            assert response.status_code == 200, response.text
            name = response.json()["name"]
            try:
                cfg = LauncherConfig.from_env(launcher.env)
                validate_exec_request(
                    {
                        "job_id": JOB_ID,
                        "timeout_seconds": 60,
                        "memory_mib": 1024,
                        "cpu": 0.5,
                        "airgapped": True,
                        "input": {
                            "code": "print(1)",
                            "language": "python",
                            "output_dir": str(job_dir / "out"),
                            "timeout": 30,
                            "iteration": 0,
                        },
                    },
                    cfg,
                )
                container = docker_client.containers.get(name)
                mount = f"/agent/jobs/{JOB_ID}"
                swap = container.exec_run(
                    ["sh", "-c", f"mv {mount}/data {mount}/moved && ln -s /etc {mount}/data"],
                    user="1001:1001",
                )
                assert swap.exit_code != 0, swap.output
                assert b"Device or resource busy" in swap.output
                assert not (job_dir / "moved").exists()
                write = container.exec_run(["touch", f"{mount}/data/new"], user="1001:1001")
                assert write.exit_code != 0
                assert b"Read-only file system" in write.output
                output = container.exec_run(["touch", f"{mount}/output"], user="1001:1001")
                assert output.exit_code == 0, output.output
            finally:
                client.post(f"/v1/containers/{name}/remove")

    def test_valid_request_creates_the_template_container(
        self, launcher: Launcher, docker_client: docker.DockerClient, jobs_root: Path
    ) -> None:
        with launcher.client() as client:
            response = client.post("/v1/containers/agent", json=_agent_body())
        assert response.status_code == 200, response.text
        body = response.json()
        name = f"openscientist-agent-{JOB_ID[:12]}"
        assert body["name"] == name
        assert body["id"] and body["short_id"]
        assert body["status"] in {"created", "running"}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if _inspect(docker_client, name)["State"]["Status"] == "running":
                break
            time.sleep(0.05)
        else:
            pytest.fail("agent container never reached running")

        attrs = _inspect(docker_client, name)
        config = attrs["Config"]
        host = attrs["HostConfig"]
        # The open agent starts behind the restrict firewall, so the web sees
        # root and NET_ADMIN at creation, and the entrypoint drops to the
        # agent user.
        assert config["User"] == "root"
        assert config["Entrypoint"] == ["/agent-firewall-entrypoint.sh"]
        assert host["Privileged"] is False
        assert host["CapAdd"] == ["NET_ADMIN"]
        assert host.get("Binds") is None
        assert _host_binds(host) == [
            (str(jobs_root / JOB_ID), f"/agent/jobs/{JOB_ID}", False),
            (str(jobs_root / JOB_ID / "data"), f"/agent/jobs/{JOB_ID}/data", True),
        ]
        assert host["NetworkMode"] == "bridge"
        assert host["SecurityOpt"] == ["no-new-privileges:true"]
        assert host["Memory"] == 4096 * 1024**2
        assert host["NanoCpus"] == 2_000_000_000
        assert host["ExtraHosts"] == ["host.docker.internal:host-gateway"]
        assert config["Labels"] == {
            "openscientist.job_id": JOB_ID,
            "openscientist.type": "agent",
            "openscientist.db_login": LOGIN_ROLE,
            "openscientist.launcher": INSTANCE_ID,
        }
        env = dict(item.split("=", 1) for item in config["Env"] if "=" in item)
        assert env["DATABASE_URL"] == "postgresql://w:p@db:5432/os"
        assert env["OPENSCIENTIST_FIREWALL_ALLOW"] == "openscientist:8081,openscientist:8082"
        assert env["OPENSCIENTIST_FIREWALL_MODE"] == "restrict"

        with launcher.client() as client:
            assert client.get(f"/v1/containers/{name}").json() == {
                "status": "running",
                "exit_code": None,
            }
            assert client.post(f"/v1/containers/{name}/stop", json={}).status_code == 200
            assert client.get(f"/v1/containers/{name}").json()["status"] == "exited"
            assert client.post(f"/v1/containers/{name}/remove").status_code == 200
            assert client.get(f"/v1/containers/{name}").status_code == 404

    def test_chat_mode_names_and_labels(
        self, launcher: Launcher, docker_client: docker.DockerClient
    ) -> None:
        with launcher.client() as client:
            response = client.post(
                "/v1/containers/agent", json=_agent_body(mode="chat", chat_turn="hello there")
            )
        assert response.status_code == 200, response.text
        name = response.json()["name"]
        assert name.startswith(f"openscientist-chat-{JOB_ID[:12]}")
        attrs = _inspect(docker_client, name)
        assert attrs["Config"]["Labels"]["openscientist.type"] == "chat"
        env = dict(item.split("=", 1) for item in attrs["Config"]["Env"] if "=" in item)
        assert env["OPENSCIENTIST_CHAT_TURN"] == "hello there"
        with launcher.client() as client:
            client.post(f"/v1/containers/{name}/remove")

    def test_airgapped_firewall_trio(
        self, launcher: Launcher, docker_client: docker.DockerClient
    ) -> None:
        body = _agent_body(airgapped=True, egress_allow=["postgres:5432", "api.openai.com:443"])
        with launcher.client() as client:
            response = client.post("/v1/containers/agent", json=body)
        assert response.status_code == 200, response.text
        attrs = _inspect(docker_client, response.json()["name"])
        assert attrs["HostConfig"]["CapAdd"] == ["NET_ADMIN"]
        assert attrs["Config"]["User"] == "root"
        assert attrs["Config"]["Entrypoint"] == ["/agent-firewall-entrypoint.sh"]
        env = dict(item.split("=", 1) for item in attrs["Config"]["Env"] if "=" in item)
        assert env["OPENSCIENTIST_FIREWALL_ALLOW"] == "postgres:5432,api.openai.com:443"
        assert env["OPENSCIENTIST_FIREWALL_MODE"] == "airgap"
        with launcher.client() as client:
            client.post(f"/v1/containers/{response.json()['name']}/remove")

    @both_backends
    @pytest.mark.parametrize(
        "field", ["privileged", "cap_add", "volumes", "network", "user", "image", "extra_hosts"]
    )
    def test_injection_fields_refused(self, launcher: Launcher, field: str) -> None:
        with launcher.client() as client:
            response = client.post("/v1/containers/agent", json=_agent_body(**{field: "injected"}))
        assert response.status_code == 400, response.text
        assert response.json()["error"].startswith("bad_request")

    @both_backends
    @pytest.mark.parametrize(
        "overrides",
        [
            {"run_home": {"path": "/tmp/outside-jobs"}},
            {"phenix": True},
        ],
        ids=["run-home-outside", "phenix-unconfigured"],
    )
    def test_host_mounts_refused(self, launcher: Launcher, overrides: dict[str, object]) -> None:
        with launcher.client() as client:
            response = client.post("/v1/containers/agent", json=_agent_body(**overrides))
        assert response.status_code == 400, response.text
        assert response.json()["error"].startswith("bad_request")

    def test_gcp_credentials_never_mounted_into_an_agent(
        self,
        docker_client: docker.DockerClient,
        test_agent_image: str,
        jobs_root: Path,
        tmp_path: Path,
    ) -> None:
        """An operator's GCP service account never enters an agent container."""
        creds = tmp_path / "service-account.json"
        creds.write_text("{}", encoding="utf-8")
        started = Launcher.start(
            jobs_root,
            jobs_root,
            AGENT_IMAGE=TEST_IMAGE,
            AGENT_IMAGE_DIGESTS=image_digest(docker_client, test_agent_image),
            EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, EXECUTOR_IMAGE),
            GCP_CREDENTIALS_HOST_PATH=str(creds),
        )
        try:
            with started.client() as client:
                response = client.post(
                    "/v1/containers/agent", json=_agent_body(gcp_credentials=True)
                )
        finally:
            started.close()
        assert response.status_code == 400, response.text
        assert response.json()["error"].startswith("bad_request")
        assert not docker_client.containers.list(
            all=True, filters={"name": f"openscientist-agent-{JOB_ID[:12]}"}
        )

    def test_a_bind_source_missing_on_the_host_is_refused_and_never_created(
        self,
        docker_client: docker.DockerClient,
        test_agent_image: str,
        jobs_root: Path,
        tmp_path: Path,
    ) -> None:
        """Docker refuses the launch rather than creating the missing source as
        an empty root-owned directory."""
        missing = tmp_path / "no-phenix-here"
        started = Launcher.start(
            jobs_root,
            jobs_root,
            AGENT_IMAGE=TEST_IMAGE,
            AGENT_IMAGE_DIGESTS=image_digest(docker_client, test_agent_image),
            EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, EXECUTOR_IMAGE),
            PHENIX_HOST_PATH=str(missing),
        )
        try:
            with started.client() as client:
                response = client.post("/v1/containers/agent", json=_agent_body(phenix=True))
        finally:
            started.close()
        assert response.status_code == 502, response.text
        assert response.json()["error"].startswith("runtime_error")
        assert not missing.exists()
        assert not docker_client.containers.list(
            all=True, filters={"name": f"openscientist-agent-{JOB_ID[:12]}"}
        )

    @both_backends
    @pytest.mark.parametrize("entry", ["db :5432", "db\n:5432", "nft add table x", "db:5432:extra"])
    def test_bad_egress_entry_refused(self, launcher: Launcher, entry: str) -> None:
        with launcher.client() as client:
            response = client.post(
                "/v1/containers/agent",
                json=_agent_body(airgapped=True, egress_allow=[entry]),
            )
        assert response.status_code == 400, response.text
        assert response.json()["error"].startswith("bad_request")

    @both_backends
    def test_resource_values_above_bounds_refused(self, launcher: Launcher) -> None:
        with launcher.client() as client:
            memory = client.post("/v1/containers/agent", json=_agent_body(memory_mib=8193))
            cpu = client.post("/v1/containers/agent", json=_agent_body(cpu=4.1))
            lifetime = client.post("/v1/containers/agent", json=_agent_body(lifetime_seconds=3601))
        for response in (memory, cpu, lifetime):
            assert response.status_code == 400, response.text
            assert response.json()["error"].startswith("bad_request")

    def test_resource_values_at_the_bound_apply(
        self, launcher: Launcher, docker_client: docker.DockerClient
    ) -> None:
        with launcher.client() as client:
            response = client.post(
                "/v1/containers/agent",
                json=_agent_body(memory_mib=8192, cpu=4.0, lifetime_seconds=3600),
            )
        assert response.status_code == 200, response.text
        attrs = _inspect(docker_client, response.json()["name"])
        assert attrs["HostConfig"]["Memory"] == 8192 * 1024**2
        assert attrs["HostConfig"]["NanoCpus"] == 4_000_000_000
        with launcher.client() as client:
            client.post(f"/v1/containers/{response.json()['name']}/remove")


class TestRunHome:
    """The run home mounts outside the job mount, so the daemon's mountpoint
    never lands in the host job directory."""

    def test_the_run_home_mount_stays_out_of_the_job_directory(
        self,
        launcher: Launcher,
        docker_client: docker.DockerClient,
        jobs_root: Path,
    ) -> None:
        home = jobs_root / ".run-homes" / LOGIN_ROLE
        home.mkdir(parents=True)
        try:
            os.chown(home, -1, 1001)
        except PermissionError:
            pytest.skip("cannot give the test run home the jobs group")
        home.chmod(0o770)
        (jobs_root / JOB_ID / "keep").write_text("keep", encoding="utf-8")
        with launcher.client() as client:
            response = client.post(
                "/v1/containers/agent", json=_agent_body(run_home={"path": str(home)})
            )
        assert response.status_code == 200, response.text
        name = response.json()["name"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if _inspect(docker_client, name)["State"]["Status"] == "running":
                break
            time.sleep(0.05)
        else:
            pytest.fail("agent container never reached running")
        try:
            job_dir = jobs_root / JOB_ID
            assert sorted(os.listdir(job_dir)) == ["data", "keep"], sorted(os.listdir(job_dir))
            attrs = _inspect(docker_client, name)
            binds = _host_binds(attrs["HostConfig"])
            assert (str(home), "/agent/run-home", False) in binds
            assert not any(
                source == str(home) and target.startswith(f"/agent/jobs/{JOB_ID}/")
                for source, target, _ in binds
            )
            env = dict(item.split("=", 1) for item in attrs["Config"]["Env"] if "=" in item)
            assert env["OPENSCIENTIST_RUN_HOME"] == "/agent/run-home"
            result = docker_client.containers.get(name).exec_run(
                ["touch", "/agent/run-home/probe"], user="1001:1001"
            )
            assert result.exit_code == 0, result.output
            assert (home / "probe").stat().st_gid == 1001
        finally:
            with launcher.client() as client:
                client.post(f"/v1/containers/{name}/remove")


class TestImageRefusals:
    def test_missing_image_refused(
        self, docker_client: docker.DockerClient, jobs_root: Path
    ) -> None:
        launcher = Launcher.start(
            jobs_root,
            jobs_root,
            AGENT_IMAGE="no-such-image:nope",
            AGENT_IMAGE_DIGESTS=image_digest(docker_client, TEST_IMAGE),
            EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, EXECUTOR_IMAGE),
        )
        try:
            with launcher.client() as client:
                health = client.get("/v1/health")
                create = client.post("/v1/containers/agent", json=_agent_body())
            assert health.json() == {
                "runtime": True,
                "images": {"agent": False, "executor": True},
            }
            assert create.status_code == 409, create.text
            assert create.json()["error"].startswith("image_missing")
        finally:
            launcher.close()

    def test_unknown_image_digest_refused(
        self, docker_client: docker.DockerClient, jobs_root: Path
    ) -> None:
        launcher = Launcher.start(
            jobs_root,
            jobs_root,
            AGENT_IMAGE_DIGESTS="sha256:" + "0" * 64,
            EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, EXECUTOR_IMAGE),
        )
        try:
            with launcher.client() as client:
                health = client.get("/v1/health")
                create = client.post("/v1/containers/agent", json=_agent_body())
            assert health.json()["images"] == {"agent": False, "executor": True}
            assert create.status_code == 409, create.text
            assert create.json()["error"].startswith("image_missing")
        finally:
            launcher.close()


NO_ENTRYPOINT_IMAGE = "openscientist-launcher-test-noentry:latest"


@pytest.fixture(scope="module")
def no_entrypoint_image(docker_client: docker.DockerClient) -> str:
    """An image without the firewall entrypoint, so the daemon creates a
    container from it and then refuses to start it."""
    docker_client.images.build(
        fileobj=io.BytesIO(b"FROM python:3.12-slim-bookworm\n"), tag=NO_ENTRYPOINT_IMAGE, rm=True
    )
    return NO_ENTRYPOINT_IMAGE


class TestFailedStart:
    """A container the daemon creates but cannot start is removed again, so a
    broken image leaves nothing labelled with the launcher behind."""

    @staticmethod
    def _left_behind(docker_client: docker.DockerClient, name: str) -> list[Container]:
        return docker_client.containers.list(
            all=True, filters={"label": f"openscientist.launcher={INSTANCE_ID}", "name": name}
        )

    def test_an_agent_that_cannot_start_leaves_no_container(
        self, docker_client: docker.DockerClient, jobs_root: Path, no_entrypoint_image: str
    ) -> None:
        launcher = Launcher.start(
            jobs_root,
            jobs_root,
            AGENT_IMAGE=no_entrypoint_image,
            AGENT_IMAGE_DIGESTS=image_digest(docker_client, no_entrypoint_image),
            EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, EXECUTOR_IMAGE),
        )
        try:
            with launcher.client() as client:
                create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 502, create.text
            assert self._left_behind(docker_client, f"openscientist-agent-{JOB_ID[:12]}") == []
        finally:
            launcher.close()

    def test_an_executor_that_cannot_start_leaves_no_container(
        self, docker_client: docker.DockerClient, jobs_root: Path, no_entrypoint_image: str
    ) -> None:
        (jobs_root / JOB_ID / "out").mkdir()
        launcher = Launcher.start(
            jobs_root,
            jobs_root,
            AGENT_IMAGE=TEST_IMAGE,
            AGENT_IMAGE_DIGESTS=image_digest(docker_client, TEST_IMAGE),
            EXECUTOR_IMAGE=no_entrypoint_image,
            EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, no_entrypoint_image),
        )
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 60,
            "memory_mib": 1024,
            "cpu": 0.5,
            "egress_allow": ["openscientist:8081"],
            "input": {
                "code": "print(1)",
                "language": "python",
                "data_path": None,
                "output_dir": str(jobs_root / JOB_ID / "out"),
                "timeout": 30,
                "description": "",
                "iteration": 0,
                "data_files": [],
            },
        }
        try:
            with launcher.client() as client:
                run = client.post("/v1/exec", json=body)
            assert run.status_code == 502, run.text
            assert self._left_behind(docker_client, f"openscientist-exec-{JOB_ID[:12]}-") == []
        finally:
            launcher.close()


class TestForeignContainers:
    def test_foreign_ids_get_uniform_404(
        self, launcher: Launcher, docker_client: docker.DockerClient
    ) -> None:
        foreign: list[Container] = [
            docker_client.containers.run(
                "hello-world",
                detach=True,
                labels={"openscientist.type": "agent", "openscientist.job_id": JOB_ID},
            ),
            docker_client.containers.run(
                "hello-world",
                detach=True,
                labels={
                    "openscientist.type": "agent",
                    "openscientist.job_id": JOB_ID,
                    "openscientist.launcher": "other-instance",
                },
            ),
        ]
        try:
            with launcher.client() as client:
                create = client.post("/v1/containers/agent", json=_agent_body())
                assert create.status_code == 200, create.text
                listing = client.get(
                    "/v1/containers", params={"label": f"openscientist.job_id={JOB_ID}"}
                )
                assert listing.status_code == 200
                listed = [entry["id"] for entry in listing.json()]
                assert create.json()["id"] in listed
                for container in foreign:
                    assert container.id not in listed

                for ref in (container.id for container in foreign):
                    assert client.post(f"/v1/containers/{ref}/stop").status_code == 404
                    assert client.post(f"/v1/containers/{ref}/remove").status_code == 404
                    assert client.get(f"/v1/containers/{ref}").status_code == 404
                    assert client.get(f"/v1/containers/{ref}/logs").status_code == 404
                    assert (
                        client.post(
                            f"/v1/containers/{ref}/wait", json={"timeout_seconds": 1}
                        ).status_code
                        == 404
                    )
                    assert client.get(f"/v1/containers/{ref}/stats").status_code == 404
                    for response in (client.get(f"/v1/containers/{ref}"),):
                        assert response.json()["error"].startswith("not_found")

                client.post(f"/v1/containers/{create.json()['name']}/remove")
        finally:
            for container in foreign:
                container.remove(force=True)

    @both_backends
    def test_list_and_container_scoped_endpoints(
        self, launcher: Launcher, launcher_backend: str
    ) -> None:
        with launcher.client() as client:
            create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 200, create.text
            name = create.json()["name"]
            _await_status(client, name, "running")
            entry = next(
                item
                for item in client.get(
                    "/v1/containers",
                    params=[
                        ("label", "openscientist.type=agent"),
                        ("label", f"openscientist.job_id={JOB_ID}"),
                    ],
                ).json()
                if item["name"] == name
            )
            assert entry["id"] == create.json()["id"]
            assert entry["status"] == "running"
            assert entry["created"]
            assert set(entry["labels"]) == {
                "openscientist.job_id",
                "openscientist.type",
                "openscientist.db_login",
                "openscientist.launcher",
            }
            stats = client.get(f"/v1/containers/{name}/stats")
            if launcher_backend == "docker":
                assert stats.status_code == 200
                assert set(stats.json()) == {"cpu_percent", "memory_bytes", "memory_limit_bytes"}
                assert stats.json()["memory_bytes"] > 0
            else:
                # The test cluster runs no metrics-server.
                assert stats.status_code == 404, stats.text
            wait = client.post(f"/v1/containers/{name}/wait", json={"timeout_seconds": 1})
            assert wait.json() == {"exit_code": None, "timeout": True}
            _await_log(client, name, STAND_IN_LOG)
            stop = client.post(f"/v1/containers/{name}/stop", json={})
            assert stop.status_code == 200, stop.text
            waited = client.post(f"/v1/containers/{name}/wait", json={"timeout_seconds": 5})
            # The stand-in is PID 1 and ignores SIGTERM (143), so the stop ends
            # with SIGKILL (137) after the grace period.
            assert waited.json()["timeout"] is False
            assert waited.json()["exit_code"] in {143, 137}
            assert client.get(f"/v1/containers/{name}").json()["status"] == "exited"
            assert STAND_IN_LOG in client.get(f"/v1/containers/{name}/logs").json()["logs"]
            assert client.post(f"/v1/containers/{name}/remove").status_code == 200
            assert client.get(f"/v1/containers/{name}").status_code == 404


class TestStats:
    @pytest.mark.parametrize(
        ("body", "docker_status", "expected_status"),
        [
            (b"", 200, 404),
            (b"not json", 200, 404),
            (b'{"memory_stats": {"usage": 1024}}', 200, 200),
            (b'{"message": "daemon failure"}', 500, 502),
        ],
    )
    def test_stats_response(
        self,
        docker_client: docker.DockerClient,
        jobs_root: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        body: bytes,
        docker_status: int,
        expected_status: int,
    ) -> None:
        config = LauncherConfig.from_env(
            {
                "LAUNCHER_BACKEND": "docker",
                "JOBS_ROOT": str(jobs_root),
                "AGENT_IMAGE": EXECUTOR_IMAGE,
                "EXECUTOR_IMAGE": EXECUTOR_IMAGE,
                "AGENT_IMAGE_DIGESTS": image_digest(docker_client, EXECUTOR_IMAGE),
                "EXECUTOR_IMAGE_DIGESTS": image_digest(docker_client, EXECUTOR_IMAGE),
                "LAUNCHER_INSTANCE_ID": INSTANCE_ID,
                "AGENT_MAX_MEMORY_MIB": "2048",
                "AGENT_MAX_CPU": "1",
                "EXECUTOR_MAX_MEMORY_MIB": "2048",
                "EXECUTOR_MAX_CPU": "1",
                "MAX_LIFETIME_SECONDS": "3600",
            }
        )
        container = docker_client.containers.run(
            EXECUTOR_IMAGE,
            entrypoint=["/bin/true"],
            detach=True,
            labels={"openscientist.launcher": INSTANCE_ID, "openscientist.type": "executor"},
        )
        original_send = requests.Session.send

        def docker_send(
            session: requests.Session, request: requests.PreparedRequest, **keywords: Any
        ) -> requests.Response:
            url = request.url or ""
            if url.partition("?")[0].endswith(f"/containers/{container.id}/stats"):
                response = requests.Response()
                response.status_code = docker_status
                response._content = body
                response.url = url
                return response
            return original_send(session, request, **keywords)

        try:
            assert container.id is not None
            container.wait(timeout=30)
            monkeypatch.setattr(requests.Session, "send", docker_send)
            caplog.set_level(logging.DEBUG)
            with TestClient(api.create_app(config), raise_server_exceptions=False) as client:
                response = client.get(f"/v1/containers/{container.id}/stats")
                assert response.status_code == expected_status
                if expected_status == 404:
                    assert response.json() == {"error": "not_found: container not found"}
                elif expected_status == 200:
                    assert response.json() == {
                        "cpu_percent": 0.0,
                        "memory_bytes": 1024,
                        "memory_limit_bytes": 0,
                    }
                else:
                    assert response.json()["error"].startswith("runtime_error:")
                assert not [record for record in caplog.records if record.exc_info]
        finally:
            container.remove(force=True)


class TestPeerCred:
    def test_wrong_uid_is_refused(
        self, docker_client: docker.DockerClient, jobs_root: Path, tmp_path: Path
    ) -> None:
        launcher = Launcher.start(
            tmp_path,
            jobs_root,
            AGENT_IMAGE_DIGESTS=image_digest(docker_client, TEST_IMAGE),
            EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, EXECUTOR_IMAGE),
            LAUNCHER_WEB_UID=str(os.getuid() + 4096),
            wait_healthy=False,
        )
        launcher.wait_socket()
        try:
            with launcher.client() as client:
                with pytest.raises(httpx.HTTPError):
                    client.get("/v1/health")
        finally:
            launcher.close()

    def test_wrong_gid_is_refused(
        self, docker_client: docker.DockerClient, jobs_root: Path, tmp_path: Path
    ) -> None:
        launcher = Launcher.start(
            tmp_path,
            jobs_root,
            AGENT_IMAGE_DIGESTS=image_digest(docker_client, TEST_IMAGE),
            EXECUTOR_IMAGE_DIGESTS=image_digest(docker_client, EXECUTOR_IMAGE),
            LAUNCHER_WEB_GID=str(os.getgid() + 4096),
            wait_healthy=False,
        )
        launcher.wait_socket()
        try:
            with launcher.client() as client:
                with pytest.raises(httpx.HTTPError):
                    client.get("/v1/health")
        finally:
            launcher.close()


class TestHealthCheck:
    @staticmethod
    def _health(launcher: Launcher) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(VENV_PYTHON), "-m", "openscientist_launcher.health"],
            cwd=REPO_ROOT,
            env=launcher.env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    @both_backends
    def test_passes_when_the_web_reaches_the_socket(self, launcher: Launcher) -> None:
        result = self._health(launcher)
        assert result.returncode == 0, result.stderr

    @both_backends
    def test_fails_when_the_web_cannot_open_the_socket(self, launcher: Launcher) -> None:
        """A socket file the web's uid may not open fails the check, though the file exists."""
        launcher.socket_path.chmod(0)
        result = self._health(launcher)
        assert result.returncode == 1
        assert "cannot use the socket" in result.stderr


class TestExecutor:
    @both_backends
    def test_default_process_limit_allows_128_python_threads(
        self, launcher: Launcher, jobs_root: Path
    ) -> None:
        out_dir = jobs_root / JOB_ID / "out"
        out_dir.mkdir(mode=0o777)
        out_dir.chmod(0o777)
        script = (
            "import threading\n"
            "release = threading.Event()\n"
            "threads = [threading.Thread(target=release.wait, args=(15,)) for _ in range(128)]\n"
            "try:\n"
            "    for thread in threads:\n"
            "        thread.start()\n"
            "    assert sum(thread.is_alive() for thread in threads) == 128\n"
            "    with open('thread-count.txt', 'w') as result:\n"
            "        result.write('128')\n"
            "finally:\n"
            "    release.set()\n"
            "    for thread in threads:\n"
            "        if thread.ident is not None:\n"
            "            thread.join(timeout=5)\n"
        )
        command = f"python -c {shlex.quote(script)}"
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 1024,
            "cpu": 0.5,
            "airgapped": True,
            "input": {
                "code": f"import os\nassert os.system({command!r}) == 0\n",
                "language": "python",
                "output_dir": str(out_dir),
                "timeout": 60,
                "iteration": 0,
            },
        }
        with launcher.client() as client:
            response = client.post("/v1/exec", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["exit_code"] == 0
        result = json.loads(response.json()["stdout"].splitlines()[-1])
        assert result["success"], result
        assert (out_dir / "thread-count.txt").read_text() == "128"

    @both_backends
    @pytest.mark.parametrize("data_kind", ["directory", "missing", "symlink", "file"])
    def test_executor_uploads_are_read_only(
        self, launcher: Launcher, jobs_root: Path, tmp_path: Path, data_kind: str
    ) -> None:
        job_dir = jobs_root / JOB_ID
        data_dir = job_dir / "data"
        data_dir.rmdir()
        out_dir = job_dir / "out"
        out_dir.mkdir(mode=0o777)
        out_dir.chmod(0o777)
        if data_kind == "directory":
            data_dir.mkdir()
            (data_dir / "input.txt").write_text("original")
        elif data_kind == "symlink":
            data_dir.symlink_to(tmp_path, target_is_directory=True)
        elif data_kind == "file":
            data_dir.touch()
        code = (
            "import os\n"
            f"data = '/agent/jobs/{JOB_ID}/data'\n"
            "with open('output.txt', 'w') as output:\n"
            "    output.write('output')\n"
            "if os.path.isdir(data):\n"
            "    with open(data + '/input.txt') as source:\n"
            "        assert source.read() == 'original'\n"
            "    for operation in [lambda: open(data + '/input.txt', 'w'), "
            "lambda: os.unlink(data + '/input.txt'), "
            "lambda: open(data + '/new.txt', 'w')]:\n"
            "        try:\n"
            "            operation()\n"
            "        except OSError as exc:\n"
            "            assert exc.errno == 30, exc\n"
            "        else:\n"
            "            raise AssertionError('input data was writable')\n"
        )
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 1024,
            "cpu": 0.5,
            "airgapped": True,
            "input": {
                "code": code,
                "language": "python",
                "output_dir": str(out_dir),
                "timeout": 60,
                "iteration": 0,
            },
        }
        with launcher.client() as client:
            response = client.post("/v1/exec", json=body)
        if data_kind in {"symlink", "file"}:
            assert response.status_code == 400, response.text
            assert "data" in response.json()["error"]
            return
        assert response.status_code == 200, response.text
        result = json.loads(response.json()["stdout"].splitlines()[-1])
        assert result["success"], result
        assert (out_dir / "output.txt").read_text() == "output"
        if data_kind == "directory":
            assert (data_dir / "input.txt").read_text() == "original"

    def test_valid_executor_run_roundtrip(
        self, launcher: Launcher, docker_client: docker.DockerClient, jobs_root: Path
    ) -> None:
        job_dir = jobs_root / JOB_ID
        out_dir = job_dir / "out"
        out_dir.mkdir()
        (job_dir / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        code = "import time\ntime.sleep(3)\nprint('executor-alive')"
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 1024,
            "cpu": 0.5,
            "egress_allow": ["openscientist:8081", "openscientist:8082"],
            "input": {
                "code": code,
                "language": "python",
                "data_path": str(job_dir / "data.csv"),
                "output_dir": str(out_dir),
                "timeout": 60,
                "description": "test",
                "iteration": 0,
                "data_files": [{"path": str(job_dir / "data.csv"), "name": "data.csv"}],
            },
        }
        # The run removes its container on completion, so a second thread
        # inspects the config while it is still alive.
        inspected: dict[str, Any] = {}
        watch_errors: list[str] = []

        def _watch() -> None:
            try:
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    # Other test launchers share the daemon, so the instance
                    # marker keeps the watcher on this run's container.
                    containers = docker_client.containers.list(
                        filters={
                            "label": [
                                "openscientist.type=executor",
                                f"openscientist.launcher={LAUNCHER_INSTANCE_ID}",
                                f"openscientist.job_id={JOB_ID}",
                            ]
                        }
                    )
                    if containers:
                        inspected["attrs"] = containers[0].attrs
                        return
                    time.sleep(0.2)
            except Exception as exc:
                watch_errors.append(f"watcher: {exc}")

        watcher = Thread(target=_watch, daemon=True)
        watcher.start()
        with launcher.client() as client:
            response = client.post("/v1/exec", json=body)
        watcher.join(timeout=120)
        assert not watch_errors, watch_errors
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["exit_code"] == 0
        assert "executor-alive" in result["stdout"]
        last_line = [line for line in result["stdout"].splitlines() if line.startswith("{")][-1]
        assert json.loads(last_line)["success"] is True

        attrs = inspected["attrs"]
        config = attrs["Config"]
        host = attrs["HostConfig"]
        # The open-network executor starts behind the restrict firewall, the
        # same launch shape the web's direct path used to build.
        assert config["User"] == "root"
        assert config["Entrypoint"] == ["/agent-firewall-entrypoint.sh"]
        assert config["StopSignal"] == "SIGKILL"
        assert host["SecurityOpt"] == ["no-new-privileges:true"]
        assert host["NetworkMode"] == "bridge"
        assert host["CapAdd"] == ["NET_ADMIN"]
        assert host["Memory"] == 1024 * 1024**2
        assert host["NanoCpus"] == 500_000_000
        assert host["PidsLimit"] == 4096
        assert host["Ulimits"] == [{"Name": "nofile", "Soft": 65536, "Hard": 65536}]
        assert host.get("Binds") is None
        job_mount = f"/agent/jobs/{JOB_ID}"
        assert _host_binds(host) == [
            (str(job_dir), job_mount, False),
            (str(job_dir / "data"), f"{job_mount}/data", True),
        ]
        env = dict(item.split("=", 1) for item in config["Env"] if "=" in item)
        assert env["OPENSCIENTIST_FIREWALL_MODE"] == "restrict"
        assert env["OPENSCIENTIST_FIREWALL_RUN_AS"] == "executor"
        assert env["OPENSCIENTIST_FIREWALL_ALLOW"] == "openscientist:8081,openscientist:8082"
        assert config["Labels"]["openscientist.type"] == "executor"
        assert config["Labels"]["openscientist.launcher"] == INSTANCE_ID
        payload = {
            "code": code,
            "language": "python",
            "data_path": f"{job_mount}/data.csv",
            "output_dir": f"{job_mount}/out",
            "timeout": 60,
            "description": "test",
            "iteration": 0,
            "data_files": [{"path": f"{job_mount}/data.csv", "name": "data.csv"}],
        }
        b64 = base64.b64encode(json.dumps(payload).encode()).decode()
        assert config["Cmd"] == [
            "sh",
            "-c",
            f"echo {b64} | base64 -d | python -m openscientist_executor",
        ]
        with launcher.client() as client:
            listing = client.get(
                "/v1/containers", params={"label": f"openscientist.job_id={JOB_ID}"}
            ).json()
        assert not [
            entry for entry in listing if entry["labels"].get("openscientist.type") == "executor"
        ]

    @pytest.mark.parametrize("swapped", ["output", "data"])
    def test_a_path_swapped_for_a_symlink_after_validation_stays_inside_the_job(
        self,
        launcher: Launcher,
        docker_client: docker.DockerClient,
        jobs_root: Path,
        tmp_path: Path,
        swapped: str,
    ) -> None:
        """The agent owns its job directory, so between the launcher's check
        and the executor's mount it can replace a checked directory with a
        symlink to somewhere else on the host. The executor must still see
        only the job's own files."""
        outside = tmp_path / "another-job"
        outside.mkdir()
        (outside / "secret.txt").write_text("another job's data", encoding="utf-8")
        (outside / "rows.csv").write_text("a\n1\n", encoding="utf-8")
        job_dir = jobs_root / JOB_ID
        (job_dir / "out").mkdir()
        (job_dir / "inputs").mkdir()
        (job_dir / "inputs" / "rows.csv").write_text("a\n1\n", encoding="utf-8")
        code = (
            "import os\n"
            "print('listing', sorted(os.listdir('.')))\n"
            "print('listing', sorted(os.listdir(os.path.dirname(data_files[0]['path']))))\n"
        )
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 1024,
            "cpu": 0.5,
            "egress_allow": ["openscientist:8081", "openscientist:8082"],
            "input": {
                "code": code,
                "language": "python",
                "output_dir": str(job_dir / "out"),
                "timeout": 60,
                "description": "swap",
                "iteration": 0,
                "data_files": [{"path": str(job_dir / "inputs" / "rows.csv"), "name": "rows.csv"}],
            },
        }
        cfg = LauncherConfig.from_env(launcher.env)
        req = validate_exec_request(body, cfg)
        # The agent's move, inside the window the launcher leaves open.
        target = job_dir / ("out" if swapped == "output" else "inputs")
        shutil.rmtree(target)
        target.symlink_to(outside, target_is_directory=True)
        container = docker_client.containers.run(**executor_run_kwargs(cfg, req, network="bridge"))
        try:
            container.wait(timeout=120)
            logs = container.logs(stdout=True, stderr=True).decode("utf-8", "replace")
        finally:
            container.remove(force=True)
        assert "secret.txt" not in logs
        assert sorted(p.name for p in outside.iterdir()) == ["rows.csv", "secret.txt"]

    @both_backends
    def test_executor_bounds_and_refusals(
        self, launcher: Launcher, jobs_root: Path, tmp_path: Path
    ) -> None:
        job_dir = jobs_root / JOB_ID
        (job_dir / "out").mkdir()

        def _exec(**overrides: object) -> dict[str, object]:
            body: dict[str, object] = {
                "job_id": JOB_ID,
                "timeout_seconds": 60,
                "memory_mib": 1024,
                "cpu": 0.5,
                "egress_allow": ["openscientist:8081", "openscientist:8082"],
                "input": {
                    "code": "print(1)",
                    "language": "python",
                    "data_path": None,
                    "output_dir": str(job_dir / "out"),
                    "timeout": 30,
                    "description": "",
                    "iteration": 0,
                    "data_files": [],
                },
            }
            allow = overrides.pop("egress_allow", "keep")
            body.update(overrides)
            if allow is None:
                body.pop("egress_allow")
            elif allow != "keep":
                body["egress_allow"] = allow
            return body

        with launcher.client() as client:
            memory = client.post("/v1/exec", json=_exec(memory_mib=2049))
            assert memory.status_code == 400
            cpu = client.post("/v1/exec", json=_exec(cpu=1.1))
            assert cpu.status_code == 400
            for limit in (0, -1, 4097, True, 1.5, "512"):
                response = client.post("/v1/exec", json=_exec(pids_limit=limit))
                assert response.status_code == 400, response.text
                assert "pids_limit" in response.json()["error"]
            outside = tmp_path / "out"
            outside.mkdir()
            mount = client.post(
                "/v1/exec",
                json=_exec(
                    **{
                        "input": {
                            "code": "print(1)",
                            "language": "python",
                            "data_path": None,
                            "output_dir": str(outside),
                            "timeout": 30,
                            "description": "",
                            "iteration": 0,
                            "data_files": [],
                        }
                    }
                ),
            )
            assert mount.status_code == 400
            assert mount.json()["error"].startswith("bad_request")
            # The open run needs its allow-list; the air-gapped run takes none.
            missing_allow = client.post("/v1/exec", json=_exec(egress_allow=None))
            assert missing_allow.status_code == 400
            airgapped_with_allow = client.post("/v1/exec", json=_exec(airgapped=True))
            assert airgapped_with_allow.status_code == 400
            bad_entry = client.post("/v1/exec", json=_exec(egress_allow=["nft add table x"]))
            assert bad_entry.status_code == 400
            too_many = client.post(
                "/v1/exec", json=_exec(egress_allow=[f"h:{i}" for i in range(9)])
            )
            assert too_many.status_code == 400
            ok = client.post("/v1/exec", json=_exec())
        assert ok.status_code == 200, ok.text
        assert ok.json()["exit_code"] == 0

    def test_executor_airgapped_uses_no_network(
        self, launcher: Launcher, docker_client: docker.DockerClient, jobs_root: Path
    ) -> None:
        job_dir = jobs_root / JOB_ID
        out_dir = job_dir / "out"
        out_dir.mkdir()
        code = "import time\ntime.sleep(3)"
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 512,
            "cpu": 0.25,
            "airgapped": True,
            "input": {
                "code": code,
                "language": "python",
                "data_path": None,
                "output_dir": str(out_dir),
                "timeout": 60,
                "description": "",
                "iteration": 0,
                "data_files": [],
            },
        }
        inspected: dict[str, Any] = {}
        watch_errors: list[str] = []

        def _watch() -> None:
            try:
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    # Other test launchers share the daemon, so the instance
                    # marker keeps the watcher on this run's container.
                    containers = docker_client.containers.list(
                        filters={
                            "label": [
                                "openscientist.type=executor",
                                f"openscientist.launcher={LAUNCHER_INSTANCE_ID}",
                                f"openscientist.job_id={JOB_ID}",
                            ]
                        }
                    )
                    if containers:
                        inspected["attrs"] = containers[0].attrs
                        return
                    time.sleep(0.2)
            except Exception as exc:
                watch_errors.append(f"watcher: {exc}")

        watcher = Thread(target=_watch, daemon=True)
        watcher.start()
        with launcher.client() as client:
            response = client.post("/v1/exec", json=body)
        watcher.join(timeout=120)
        assert not watch_errors, watch_errors
        assert response.status_code == 200, response.text
        assert response.json()["exit_code"] == 0
        attrs = inspected["attrs"]
        assert attrs["HostConfig"]["NetworkMode"] == "none"
        # With no network there is nothing to filter, so the executor keeps
        # its own user and entrypoint and takes no firewall environment.
        assert attrs["Config"]["User"] == "executor"
        assert not (attrs["HostConfig"].get("CapAdd") or [])
        env = {item.split("=", 1)[0] for item in attrs["Config"]["Env"]}
        assert not any(name.startswith("OPENSCIENTIST_FIREWALL_") for name in env)

    @both_backends
    def test_executor_root_is_read_only_and_scratch_is_bounded(
        self, launcher: Launcher, jobs_root: Path
    ) -> None:
        out_dir = jobs_root / JOB_ID / "out"
        out_dir.mkdir(mode=0o777)
        out_dir.chmod(0o777)
        code = """import os
try:
    os.close(os.open('/usr/local/cargo/root-write-proof', os.O_CREAT | os.O_WRONLY, 0o600))
except OSError as error:
    assert error.errno == 30, error
else:
    raise RuntimeError('container root is writable')
for path, cap in [('/tmp', 1024**3), ('/home/executor', 64 * 1024**2)]:
    stats = os.statvfs(path)
    assert stats.f_blocks * stats.f_frsize <= cap, (path, stats)
    probe = path + '/write-proof'
    fd = os.open(probe, os.O_CREAT | os.O_WRONLY, 0o600)
    os.write(fd, b'scratch works')
    os.close(fd)
    os.unlink(probe)
print('bounded scratch and read-only root')
"""
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 512,
            "cpu": 0.25,
            "airgapped": True,
            "input": {
                "code": code,
                "language": "python",
                "data_path": None,
                "output_dir": str(out_dir),
                "timeout": 60,
                "description": "",
                "iteration": 0,
                "data_files": [],
            },
        }
        with launcher.client() as client:
            response = client.post("/v1/exec", json=body)
        assert response.status_code == 200, response.text
        assert '"success": true' in response.json()["stdout"], response.text
        assert "bounded scratch and read-only root" in response.json()["stdout"]

    @both_backends
    def test_rust_executor_compiles_seeded_dependencies_offline(
        self, launcher: Launcher, jobs_root: Path
    ) -> None:
        out_dir = jobs_root / JOB_ID / "rust-out"
        out_dir.mkdir(mode=0o777)
        out_dir.chmod(0o777)
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 300,
            "memory_mib": 512,
            "cpu": 1.0,
            "airgapped": True,
            "input": {
                "code": 'fn main() { let x = ndarray::arr1(&[1, 2, 3]); println!("seeded sum {}", x.sum()); }',
                "language": "rust",
                "data_path": None,
                "output_dir": str(out_dir),
                "timeout": 240,
                "description": "",
                "iteration": 0,
                "data_files": [],
            },
        }
        with launcher.client() as client:
            response = client.post("/v1/exec", json=body, timeout=320)
        assert response.status_code == 200, response.text
        assert '"success": true' in response.json()["stdout"], response.text
        assert "seeded sum 6" in response.json()["stdout"]
        assert not list(out_dir.iterdir())


def _server(launcher: Launcher, monkeypatch: pytest.MonkeyPatch, **overrides: str) -> Server:
    """A launcher server in this process, on the backend ``launcher`` runs on."""
    if "KUBECONFIG" in launcher.env:
        monkeypatch.setenv("KUBECONFIG", launcher.env["KUBECONFIG"])
    return Server(LauncherConfig.from_env({**launcher.env, **overrides}))


class TestStorageReserve:
    @pytest.mark.parametrize("reserve", ["0", "-1", "nan"])
    def test_invalid_reserve_refuses_startup(self, launcher: Launcher, reserve: str) -> None:
        with pytest.raises(ConfigError, match="JOBS_FREE_SPACE_RESERVE_MIB"):
            LauncherConfig.from_env({**launcher.env, "JOBS_FREE_SPACE_RESERVE_MIB": reserve})

    @both_backends
    def test_configured_reserve_accepts_exact_threshold(
        self, launcher: Launcher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = _server(launcher, monkeypatch, JOBS_FREE_SPACE_RESERVE_MIB="2")
        monkeypatch.setattr(
            os,
            "statvfs",
            lambda path: os.statvfs_result((4096, 4096, 512, 512, 512, 1, 1, 1, 0, 255)),
        )
        try:
            created = server.create_agent(_agent_body())
            server.remove(str(created["id"]))
        finally:
            server.close()

    @both_backends
    def test_low_space_refuses_launches_and_recovers(
        self,
        launcher: Launcher,
        docker_client: docker.DockerClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server = _server(launcher, monkeypatch)
        real_statvfs = os.statvfs
        try:
            monkeypatch.setattr(
                os,
                "statvfs",
                lambda path: os.statvfs_result((4096, 4096, 1, 0, 0, 1, 1, 1, 0, 255)),
            )
            with pytest.raises(ApiError, match="jobs filesystem"):
                server.create_agent(_agent_body())
            monkeypatch.setattr(os, "statvfs", real_statvfs)
            created = server.create_agent(_agent_body())
            server.remove(str(created["id"]))
        finally:
            for container in docker_client.containers.list(
                all=True, filters={"label": f"openscientist.launcher={INSTANCE_ID}"}
            ):
                container.remove(force=True)
            server.close()

    def test_reserve_stops_active_runs_with_reason(
        self,
        launcher: Launcher,
        docker_client: docker.DockerClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server = Server(LauncherConfig.from_env(launcher.env))
        created = server.create_agent(_agent_body())
        ref = str(created["id"])
        try:
            monkeypatch.setattr(
                os,
                "statvfs",
                lambda path: os.statvfs_result((4096, 4096, 1, 0, 0, 1, 1, 1, 0, 255)),
            )
            server.enforce_storage_reserve()
            container = docker_client.containers.get(ref)
            assert container.status == "exited"
            with pytest.raises(ApiError, match="jobs filesystem"):
                server.inspect(ref)
            with pytest.raises(ApiError, match="jobs filesystem"):
                server.wait(ref, b'{"timeout_seconds": 1}')
        finally:
            server.remove(ref)
            server.close()

    @both_backends
    def test_unreadable_filesystem_refuses_launch(
        self,
        launcher: Launcher,
        docker_client: docker.DockerClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server = _server(launcher, monkeypatch)

        def unavailable(path: object) -> os.statvfs_result:
            raise OSError("filesystem unavailable")

        monkeypatch.setattr(os, "statvfs", unavailable)
        try:
            with pytest.raises(ApiError, match="jobs filesystem"):
                server.create_agent(_agent_body())
        finally:
            for container in docker_client.containers.list(
                all=True, filters={"label": f"openscientist.launcher={INSTANCE_ID}"}
            ):
                container.remove(force=True)
            server.close()

    @pytest.mark.parametrize("unreadable", [False, True])
    def test_monitor_stops_agent_chat_and_executor(
        self,
        launcher: Launcher,
        jobs_root: Path,
        docker_client: docker.DockerClient,
        monkeypatch: pytest.MonkeyPatch,
        unreadable: bool,
    ) -> None:
        cfg = LauncherConfig.from_env(launcher.env)
        server = Server(cfg)
        low = Event()
        real_statvfs = os.statvfs

        def sample(path: object) -> os.statvfs_result:
            if low.is_set():
                if unreadable:
                    raise OSError("filesystem unavailable")
                return os.statvfs_result((4096, 4096, 1, 0, 0, 1, 1, 1, 0, 255))
            return real_statvfs(cfg.jobs_root)

        monkeypatch.setattr(os, "statvfs", sample)
        monkeypatch.setattr(api, "Server", lambda config: server)
        out_dir = jobs_root / JOB_ID / "out"
        out_dir.mkdir()
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 512,
            "cpu": 0.25,
            "airgapped": True,
            "input": {
                "code": "import time\ntime.sleep(60)",
                "language": "python",
                "data_path": None,
                "output_dir": str(out_dir),
                "timeout": 60,
                "description": "",
                "iteration": 0,
                "data_files": [],
            },
        }
        replies: dict[str, tuple[int, str]] = {}
        foreign = docker_client.containers.run(
            TEST_IMAGE, entrypoint=["sleep", "60"], detach=True, network="none"
        )
        try:
            with TestClient(api.create_app(cfg)) as client:
                agent = client.post("/v1/containers/agent", json=_agent_body())
                chat = client.post(
                    "/v1/containers/agent", json=_agent_body(mode="chat", chat_turn="hello")
                )
                assert agent.status_code == chat.status_code == 200

                def execute() -> None:
                    response = client.post("/v1/exec", json=body)
                    replies["executor"] = response.status_code, response.text

                executor = Thread(target=execute, daemon=True)
                executor.start()
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    active = docker_client.containers.list(
                        filters={
                            "label": [
                                f"openscientist.launcher={INSTANCE_ID}",
                                "openscientist.type=executor",
                            ]
                        }
                    )
                    if active:
                        break
                    time.sleep(0.05)
                assert active, "executor did not start within 15s"
                low.set()
                executor.join(timeout=15)
                assert not executor.is_alive()
                status, response_body = replies["executor"]
                assert status == 507
                assert "jobs filesystem" in json.loads(response_body)["error"]
                for created in (agent, chat):
                    ref = created.json()["id"]
                    response = client.get(f"/v1/containers/{ref}")
                    assert response.status_code == 507, response.text
                    assert docker_client.containers.get(ref).status == "exited"
                    assert client.get(f"/v1/containers/{ref}/logs").status_code == 200
                    assert client.post(f"/v1/containers/{ref}/remove").status_code == 200
                refused = client.post("/v1/containers/agent", json=_agent_body())
                assert refused.status_code == 507
                foreign.reload()
                assert foreign.status == "running"
                low.clear()
                recovered = client.post("/v1/containers/agent", json=_agent_body())
                assert recovered.status_code == 200, recovered.text
                client.post(f"/v1/containers/{recovered.json()['id']}/remove")
        finally:
            foreign.remove(force=True)
            for container in docker_client.containers.list(
                all=True, filters={"label": f"openscientist.launcher={INSTANCE_ID}"}
            ):
                container.remove(force=True)


def test_rotated_agent_log_is_saved_on_cleanup(
    launcher: Launcher, jobs_root: Path, docker_client: docker.DockerClient
) -> None:
    cfg = LauncherConfig.from_env(launcher.env)
    launch = validate_agent_request(_agent_body(), cfg)
    kwargs = agent_run_kwargs(cfg, launch, network="none")
    kwargs["labels"].pop("openscientist.db_login")
    kwargs["user"] = "agent"
    kwargs["entrypoint"] = [
        "python",
        "-c",
        "import sys\n"
        "print('discarded-start', flush=True)\n"
        "for _ in range(10240):\n"
        "    sys.stdout.write('x' * 4095 + '\\n')\n"
        "print('retained-end', flush=True)\n",
    ]
    kwargs["command"] = []
    container = docker_client.containers.run(**kwargs)
    runner = JobContainerRunner()
    runner._client = LauncherClient(launcher.socket_path)
    try:
        assert container.wait(timeout=30)["StatusCode"] == 0
        job_dir = jobs_root / JOB_ID
        runner.cleanup(JOB_ID, log_dir=job_dir)
        saved = (job_dir / "agent-container.log").read_text()
        assert saved.endswith("retained-end\n")
        assert "discarded-start" not in saved
        assert len(saved.encode()) <= 30 * 1024**2
    finally:
        runner.client._http.close()
        try:
            container.remove(force=True)
        except docker.errors.NotFound:
            pass


@kubernetes_only
class TestKubernetes:
    """What only the Kubernetes runtime does: Jobs the scheduler holds back,
    images the node cannot pull, pods lost under a run, and the launcher's
    own permissions."""

    @staticmethod
    def _job(cluster: KubernetesCluster, name: str) -> dict[str, Any]:
        return api_call(cluster.batch.read_namespaced_job, name, cluster.namespace)

    @pytest.mark.parametrize(
        ("airgapped", "target"),
        [(True, "http://1.1.1.1/"), (False, "https://10.96.0.1/version")],
        ids=["airgap-internet", "restrict-cluster"],
    )
    def test_an_executor_reaches_nothing_its_posture_blocks(
        self, launcher: Launcher, jobs_root: Path, airgapped: bool, target: str
    ) -> None:
        """A pod has no network to leave out, so the in-pod firewall is the
        executor's only isolation."""
        out_dir = jobs_root / JOB_ID / "out"
        out_dir.mkdir()
        code = (
            "import requests\n"
            "try:\n"
            f"    requests.get({target!r}, timeout=4, verify=False)\n"
            "    print('reached')\n"
            "except requests.RequestException:\n"
            "    print('blocked')\n"
        )
        body: dict[str, object] = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 512,
            "cpu": 0.25,
            "airgapped": airgapped,
            "input": {
                "code": code,
                "language": "python",
                "data_path": None,
                "output_dir": str(out_dir),
                "timeout": 60,
                "description": "",
                "iteration": 0,
                "data_files": [],
            },
        }
        if not airgapped:
            body["egress_allow"] = ["openscientist:8081"]
        with launcher.client() as client:
            response = client.post("/v1/exec", json=body, timeout=180)
        assert response.status_code == 200, response.text
        assert "blocked" in response.json()["stdout"], response.text

    def test_an_executor_reads_its_datasets_and_earlier_jobs_and_writes_neither(
        self,
        kubernetes_cluster: KubernetesCluster,
        docker_client: docker.DockerClient,
        test_agent_image: str,
        jobs_root: Path,
    ) -> None:
        """The kubelet mounts each dataset and export as a read-only ``subPath``."""
        prior = "66666666-7777-8888-9999-000000000000"
        datasets_root = jobs_root.parent / "datasets"
        (datasets_root / "atlas-v1").mkdir(parents=True)
        (datasets_root / "atlas-v1" / "genes.csv").write_text("gene\nCOL1A1\n")
        (datasets_root / "atlas-v1" / "genes.csv").chmod(0o644)
        (jobs_root / ".exports" / prior).mkdir(parents=True)
        (jobs_root / ".exports" / prior / "final_report.md").write_text("# Fibrosis\n")
        for directory in (datasets_root, datasets_root / "atlas-v1", jobs_root / ".exports"):
            directory.chmod(0o755)
        (jobs_root / ".exports" / prior).chmod(0o755)
        out_dir = jobs_root / JOB_ID / "out"
        out_dir.mkdir()
        code = (
            "for path in ('/datasets/atlas/genes.csv', "
            f"'/agent/prior-jobs/{prior}/final_report.md'):\n"
            "    print(open(path).read().splitlines()[-1])\n"
            "    try:\n"
            "        open(path + '.new', 'w').close()\n"
            "        print('wrote')\n"
            "    except OSError as error:\n"
            "        print(type(error).__name__, error.errno)\n"
        )
        body: dict[str, object] = {
            "job_id": JOB_ID,
            "timeout_seconds": 120,
            "memory_mib": 512,
            "cpu": 0.25,
            "airgapped": True,
            "datasets": [{"key": "atlas-v1", "slug": "atlas"}],
            "prior_jobs": [prior],
            "input": {
                "code": code,
                "language": "python",
                "data_path": None,
                "output_dir": str(out_dir),
                "timeout": 60,
                "description": "",
                "iteration": 0,
                "data_files": [],
            },
        }
        cluster = kubernetes_cluster
        claim = cluster.claim(datasets_root, prefix="datasets")
        try:
            with (
                _kubernetes_launcher(
                    cluster,
                    docker_client,
                    jobs_root,
                    DATASETS_ROOT=str(datasets_root),
                    DATASETS_CLAIM=claim,
                ) as launcher,
                launcher.client() as client,
            ):
                response = client.post("/v1/exec", json=body, timeout=180)
        finally:
            cluster.release(claim)
        assert response.status_code == 200, response.text
        result = json.loads(response.json()["stdout"].splitlines()[-1])
        assert result["output"].splitlines() == [
            "COL1A1",
            "OSError 30",
            "# Fibrosis",
            "OSError 30",
        ], result

    def test_the_environment_reaches_the_agent_through_a_secret_the_job_owns(
        self, launcher: Launcher, kubernetes_cluster: KubernetesCluster
    ) -> None:
        """Plain `env` values are readable by anyone allowed to read Jobs or pods."""
        cluster = kubernetes_cluster
        password = "postgresql://w:p@db:5432/os"
        with launcher.client() as client:
            create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 200, create.text
            name = create.json()["name"]
            _await_status(client, name, "running")
            job = self._job(cluster, name)
            assert password not in json.dumps(job)
            secret_name = job["spec"]["template"]["spec"]["containers"][0]["envFrom"][0][
                "secretRef"
            ]["name"]
            secret = api_call(cluster.core.read_namespaced_secret, secret_name, cluster.namespace)
            owners = secret["metadata"]["ownerReferences"]
            assert [(owner["kind"], owner["uid"]) for owner in owners] == [
                ("Job", job["metadata"]["uid"])
            ]
            pod = api_call(
                cluster.core.list_namespaced_pod,
                cluster.namespace,
                label_selector=f"batch.kubernetes.io/job-name={name}",
            )["items"][0]
            assert password not in json.dumps(pod)
            # An exec gets the container's environment as the kubelet resolved it.
            environment = stream(
                cluster.core.connect_get_namespaced_pod_exec,
                pod["metadata"]["name"],
                cluster.namespace,
                command=["env"],
                stderr=True,
                stdin=False,
                stdout=True,
                tty=False,
            )
            assert f"DATABASE_URL={password}" in environment.splitlines()
            assert client.post(f"/v1/containers/{name}/remove").status_code == 200
        deadline = time.monotonic() + 30
        while True:
            try:
                api_call(cluster.core.read_namespaced_secret, secret_name, cluster.namespace)
            except ApiException as exc:
                assert exc.status == 404, exc
                break
            assert time.monotonic() < deadline, "the Secret outlived its Job"
            time.sleep(0.5)

    def test_a_run_on_a_node_that_stopped_answering_is_replaced(
        self, launcher: Launcher, kubernetes_cluster: KubernetesCluster
    ) -> None:
        """A Node object whose kubelet never answers stands in for a partitioned
        VM, which keeps an evicted pod in deletion and its Job with it."""
        cluster = kubernetes_cluster
        node = f"{cluster.namespace}-silent"
        name = f"openscientist-agent-{JOB_ID[:12]}"
        labels = {
            "openscientist.launcher": LAUNCHER_INSTANCE_ID,
            "openscientist.job_id": JOB_ID,
            "openscientist.type": "agent",
        }
        api_call(
            cluster.core.create_node,
            {
                "metadata": {"name": node},
                "spec": {
                    "taints": [
                        {"key": "openscientist.test", "value": "silent", "effect": "NoSchedule"}
                    ]
                },
            },
        )
        try:
            now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            api_call(
                cluster.core.patch_node_status,
                node,
                {
                    "status": {
                        "addresses": [{"type": "InternalIP", "address": "10.255.255.1"}],
                        "daemonEndpoints": {"kubeletEndpoint": {"Port": 10250}},
                        "conditions": [
                            {
                                "type": "Ready",
                                "status": "True",
                                "reason": "KubeletReady",
                                "message": "stand-in",
                                "lastHeartbeatTime": now,
                                "lastTransitionTime": now,
                            }
                        ],
                    }
                },
            )
            api_call(
                cluster.batch.create_namespaced_job,
                cluster.namespace,
                {
                    "metadata": {"name": name, "labels": labels},
                    "spec": {
                        "backoffLimit": 0,
                        "template": {
                            "metadata": {"labels": labels},
                            "spec": {
                                "restartPolicy": "Never",
                                "nodeName": node,
                                "terminationGracePeriodSeconds": 10,
                                "tolerations": [
                                    {"key": "openscientist.test", "operator": "Exists"}
                                ],
                                "containers": [{"name": "run", "image": TEST_IMAGE}],
                            },
                        },
                    },
                },
            )
            selector = f"batch.kubernetes.io/job-name={name}"
            deadline = time.monotonic() + 30
            while not (
                pods := api_call(
                    cluster.core.list_namespaced_pod, cluster.namespace, label_selector=selector
                )["items"]
            ):
                assert time.monotonic() < deadline, "the Job never made its pod"
                time.sleep(0.2)
            pod_name = pods[0]["metadata"]["name"]
            api_call(
                cluster.core.patch_namespaced_pod_status,
                pod_name,
                cluster.namespace,
                {
                    "status": {
                        "phase": "Running",
                        "startTime": now,
                        "containerStatuses": [
                            {
                                "name": "run",
                                "image": TEST_IMAGE,
                                "imageID": "",
                                "ready": True,
                                "restartCount": 0,
                                "state": {"running": {"startedAt": now}},
                            }
                        ],
                    }
                },
            )
            # What the taint manager does once the node is unreachable.
            api_call(cluster.core.delete_namespaced_pod, pod_name, cluster.namespace)
            with launcher.client() as client:
                assert client.get(f"/v1/containers/{name}").json() == {
                    "status": "dead",
                    "exit_code": None,
                }
                logs = client.get(f"/v1/containers/{name}/logs")
                assert logs.status_code == 200, logs.text
                assert logs.json()["logs"] == ""
                started = time.monotonic()
                removed = client.post(f"/v1/containers/{name}/remove")
                assert removed.status_code == 200, removed.text
                # The web gives up on a control call after 30 s.
                assert time.monotonic() - started < 30
                # No pod of the relaunch exists while the evicted one lingers.
                api_call(
                    cluster.core.create_namespaced_resource_quota,
                    cluster.namespace,
                    {"metadata": {"name": "no-pods"}, "spec": {"hard": {"pods": "0"}}},
                )
                create = client.post("/v1/containers/agent", json=_agent_body())
                assert create.status_code == 200, create.text
                assert create.json()["name"] == name
                assert client.get(f"/v1/containers/{name}").json() == {
                    "status": "created",
                    "exit_code": None,
                }
                listed = client.get(
                    "/v1/containers", params={"label": f"openscientist.job_id={JOB_ID}"}
                )
                assert [entry["status"] for entry in listed.json()] == ["created"]
                assert client.post(f"/v1/containers/{name}/remove").status_code == 200
        finally:
            with suppress(ApiException):
                cluster.core.delete_namespaced_resource_quota("no-pods", cluster.namespace)
            for pod in api_call(
                cluster.core.list_namespaced_pod,
                cluster.namespace,
                field_selector=f"spec.nodeName={node}",
            )["items"]:
                with suppress(ApiException):
                    cluster.core.delete_namespaced_pod(
                        pod["metadata"]["name"], cluster.namespace, grace_period_seconds=0
                    )
            api_call(cluster.core.delete_node, node)

    def test_a_run_pending_past_the_bound_is_dead(
        self,
        kubernetes_cluster: KubernetesCluster,
        docker_client: docker.DockerClient,
        test_agent_image: str,
        jobs_root: Path,
    ) -> None:
        """No node matches the platform, so the pod stays Pending until the
        launcher gives up on it."""
        with (
            _kubernetes_launcher(
                kubernetes_cluster,
                docker_client,
                jobs_root,
                LAUNCHER_AGENT_PLATFORM="linux/s390x",
                JOBS_PENDING_TIMEOUT_SECONDS="5",
            ) as launcher,
            launcher.client() as client,
        ):
            create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 200, create.text
            name = create.json()["name"]
            assert client.get(f"/v1/containers/{name}").json() == {
                "status": "created",
                "exit_code": None,
            }
            _await_status(client, name, "dead", seconds=30)
            job = self._job(kubernetes_cluster, name)
            assert job["spec"]["suspend"] is True
            assert job["metadata"]["annotations"]["openscientist.ended"] == "pending_timeout"
            waited = client.post(f"/v1/containers/{name}/wait", json={"timeout_seconds": 5})
            assert waited.json() == {"exit_code": None, "timeout": False}
            assert client.post(f"/v1/containers/{name}/remove").status_code == 200

    def test_an_image_the_node_cannot_pull_is_missing(
        self,
        kubernetes_cluster: KubernetesCluster,
        docker_client: docker.DockerClient,
        test_agent_image: str,
        jobs_root: Path,
    ) -> None:
        digest = "sha256:" + "0" * 64
        with (
            _kubernetes_launcher(
                kubernetes_cluster,
                docker_client,
                jobs_root,
                AGENT_IMAGE=f"{REGISTRY}/openscientist-missing@{digest}",
                AGENT_IMAGE_DIGESTS=digest,
            ) as launcher,
            launcher.client() as client,
        ):
            create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 200, create.text
            name = create.json()["name"]
            deadline = time.monotonic() + 120
            while (inspect := client.get(f"/v1/containers/{name}")).status_code == 200:
                assert inspect.json()["status"] == "created", inspect.text
                assert time.monotonic() < deadline, "the pull never failed"
                time.sleep(0.5)
            assert inspect.status_code == 409, inspect.text
            assert inspect.json()["error"].startswith("image_missing")
            waited = client.post(f"/v1/containers/{name}/wait", json={"timeout_seconds": 5})
            assert waited.status_code == 409, waited.text
            listed = client.get("/v1/containers", params={"label": "openscientist.type=agent"})
            assert [entry["status"] for entry in listed.json()] == ["dead"]
            assert self._job(kubernetes_cluster, name)["spec"]["suspend"] is True
            assert client.post(f"/v1/containers/{name}/remove").status_code == 200

    @pytest.mark.parametrize("grace_period_seconds", [0, None], ids=["forced", "graceful"])
    def test_a_run_whose_pod_is_lost_is_dead(
        self,
        launcher: Launcher,
        kubernetes_cluster: KubernetesCluster,
        grace_period_seconds: int | None,
    ) -> None:
        """Deleting the running pod stands in for losing its node. A graceful
        deletion ends the run while its pod still terminates, as an eviction
        or a drain does."""
        with launcher.client() as client:
            create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 200, create.text
            name = create.json()["name"]
            _await_status(client, name, "running")
            selector = f"batch.kubernetes.io/job-name={name}"
            api_call(
                kubernetes_cluster.core.delete_collection_namespaced_pod,
                kubernetes_cluster.namespace,
                label_selector=selector,
                grace_period_seconds=grace_period_seconds,
            )
            _await_status(client, name, "dead", seconds=5 if grace_period_seconds is None else 60)
            assert client.get(f"/v1/containers/{name}").json()["exit_code"] is None
            if grace_period_seconds is None:
                pods = api_call(
                    kubernetes_cluster.core.list_namespaced_pod,
                    kubernetes_cluster.namespace,
                    label_selector=selector,
                )["items"]
                assert [pod["metadata"].get("deletionTimestamp") is not None for pod in pods] == [
                    True
                ]
            assert client.post(f"/v1/containers/{name}/remove").status_code == 200

    def test_stop_refuses_a_timeout_other_than_the_grace_period(self, launcher: Launcher) -> None:
        with launcher.client() as client:
            create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 200, create.text
            name = create.json()["name"]
            stop = client.post(f"/v1/containers/{name}/stop", json={"timeout_seconds": 5})
            assert stop.status_code == 400, stop.text
            assert "timeout_seconds must be 10" in stop.json()["error"]
            assert client.post(f"/v1/containers/{name}/remove").status_code == 200

    def test_stopping_a_run_still_pending_ends_it(
        self,
        kubernetes_cluster: KubernetesCluster,
        docker_client: docker.DockerClient,
        test_agent_image: str,
        jobs_root: Path,
    ) -> None:
        with (
            _kubernetes_launcher(
                kubernetes_cluster,
                docker_client,
                jobs_root,
                LAUNCHER_AGENT_PLATFORM="linux/s390x",
            ) as launcher,
            launcher.client() as client,
        ):
            create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 200, create.text
            name = create.json()["name"]
            assert client.get(f"/v1/containers/{name}").json()["status"] == "created"
            assert client.post(f"/v1/containers/{name}/stop", json={}).status_code == 200
            assert client.get(f"/v1/containers/{name}").json() == {
                "status": "dead",
                "exit_code": None,
            }
            assert self._job(kubernetes_cluster, name)["spec"]["suspend"] is True
            assert client.post(f"/v1/containers/{name}/remove").status_code == 200

    def test_an_executor_pending_past_the_bound_fails(
        self,
        kubernetes_cluster: KubernetesCluster,
        docker_client: docker.DockerClient,
        test_agent_image: str,
        jobs_root: Path,
    ) -> None:
        """A claim no volume binds holds the pod back from every node."""
        out_dir = jobs_root / JOB_ID / "out"
        out_dir.mkdir()
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": 60,
            "memory_mib": 512,
            "cpu": 0.25,
            "airgapped": True,
            "input": {
                "code": "print(1)",
                "language": "python",
                "data_path": None,
                "output_dir": str(out_dir),
                "timeout": 30,
                "description": "",
                "iteration": 0,
                "data_files": [],
            },
        }
        with (
            _kubernetes_launcher(
                kubernetes_cluster,
                docker_client,
                jobs_root,
                JOBS_CLAIM="jobs-unbound",
                JOBS_PENDING_TIMEOUT_SECONDS="5",
            ) as launcher,
            launcher.client() as client,
        ):
            started = time.monotonic()
            response = client.post("/v1/exec", json=body, timeout=60)
            assert time.monotonic() - started < 30
            assert response.status_code == 502, response.text
            assert "JOBS_PENDING_TIMEOUT_SECONDS" in response.json()["error"]
            jobs = api_call(
                kubernetes_cluster.batch.list_namespaced_job,
                kubernetes_cluster.namespace,
                label_selector="openscientist.type=executor",
            )["items"]
            assert all(job["metadata"].get("deletionTimestamp") for job in jobs)

    def test_the_reserve_stops_running_and_pending_runs(
        self,
        launcher: Launcher,
        kubernetes_cluster: KubernetesCluster,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server = _server(launcher, monkeypatch)
        pending_server = _server(launcher, monkeypatch, LAUNCHER_AGENT_PLATFORM="linux/s390x")
        running = str(server.create_agent(_agent_body())["id"])
        pending = str(pending_server.create_agent(_agent_body(mode="chat", chat_turn="hi"))["id"])
        try:
            deadline = time.monotonic() + 60
            while STAND_IN_LOG not in str(server.logs(running)["logs"]):
                assert time.monotonic() < deadline, "the agent never ran"
                time.sleep(0.2)
            assert server.inspect(pending)["status"] == "created"
            monkeypatch.setattr(
                os,
                "statvfs",
                lambda path: os.statvfs_result((4096, 4096, 1, 0, 0, 1, 1, 1, 0, 255)),
            )
            server.enforce_storage_reserve()
            for ref in (running, pending):
                with pytest.raises(ApiError, match="jobs filesystem"):
                    server.inspect(ref)
                with pytest.raises(ApiError, match="jobs filesystem"):
                    server.wait(ref, b'{"timeout_seconds": 30}')
            # D5 ends the running pod with its deadline, so its log and exit code stay.
            ended = pending_server.wait(running, b'{"timeout_seconds": 30}')
            assert ended["timeout"] is False and ended["exit_code"] in {137, 143}, ended
            assert STAND_IN_LOG in str(pending_server.logs(running)["logs"])
            assert pending_server.wait(pending, b'{"timeout_seconds": 30}') == {
                "exit_code": None,
                "timeout": False,
            }
            assert self._job(kubernetes_cluster, pending)["spec"]["suspend"] is True
        finally:
            for ref in (running, pending):
                server.remove(ref)
            server.close()
            pending_server.close()

    def test_a_run_the_reserve_ended_leaves_no_mark_on_its_relaunch(
        self,
        launcher: Launcher,
        kubernetes_cluster: KubernetesCluster,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Agent Job names repeat per job, so a reserve ending outliving its Job
        would fail every later run of that job."""
        server = _server(launcher, monkeypatch)
        real_statvfs = os.statvfs
        name = str(server.create_agent(_agent_body())["id"])
        try:
            monkeypatch.setattr(
                os,
                "statvfs",
                lambda path: os.statvfs_result((4096, 4096, 1, 0, 0, 1, 1, 1, 0, 255)),
            )
            server.enforce_storage_reserve()
            with pytest.raises(ApiError, match="jobs filesystem"):
                server.inspect(name)
            monkeypatch.setattr(os, "statvfs", real_statvfs)
            api_call(
                kubernetes_cluster.batch.delete_namespaced_job,
                name,
                kubernetes_cluster.namespace,
                propagation_policy="Background",
            )
            deadline = time.monotonic() + 30
            while True:
                try:
                    server.inspect(name)
                except ApiError as exc:
                    if exc.status == 404:
                        break
                    assert exc.status == 507, exc.message
                assert time.monotonic() < deadline, "the Job was never deleted"
                time.sleep(0.2)
            assert server.create_agent(_agent_body())["id"] == name
            assert server.inspect(name)["status"] in {"created", "running"}
        finally:
            with suppress(ApiError):
                server.remove(name)
            server.close()

    def test_foreign_jobs_get_uniform_404(
        self, launcher: Launcher, kubernetes_cluster: KubernetesCluster
    ) -> None:
        labels = {"openscientist.type": "agent", "openscientist.job_id": JOB_ID}
        foreign = {
            "foreign-unmarked": labels,
            "foreign-other": {**labels, "openscientist.launcher": "other-instance"},
        }
        for name, job_labels in foreign.items():
            api_call(
                kubernetes_cluster.batch.create_namespaced_job,
                kubernetes_cluster.namespace,
                {
                    "metadata": {"name": name, "labels": job_labels},
                    "spec": {
                        "suspend": True,
                        "template": {
                            "spec": {
                                "restartPolicy": "Never",
                                "containers": [{"name": "run", "image": TEST_IMAGE}],
                            }
                        },
                    },
                },
            )
        with launcher.client() as client:
            create = client.post("/v1/containers/agent", json=_agent_body())
            assert create.status_code == 200, create.text
            listed = client.get(
                "/v1/containers", params={"label": f"openscientist.job_id={JOB_ID}"}
            )
            assert [entry["id"] for entry in listed.json()] == [create.json()["id"]]
            for ref in foreign:
                assert client.post(f"/v1/containers/{ref}/stop", json={}).status_code == 404
                assert client.post(f"/v1/containers/{ref}/remove").status_code == 404
                assert client.get(f"/v1/containers/{ref}").status_code == 404
                assert client.get(f"/v1/containers/{ref}/logs").status_code == 404
                assert client.get(f"/v1/containers/{ref}/stats").status_code == 404
                waited = client.post(f"/v1/containers/{ref}/wait", json={"timeout_seconds": 1})
                assert waited.status_code == 404
                assert waited.json()["error"].startswith("not_found")
            assert client.post(f"/v1/containers/{create.json()['name']}/remove").status_code == 200
        for name in foreign:
            assert self._job(kubernetes_cluster, name)["spec"]["suspend"] is True

    def test_a_launcher_that_may_not_create_jobs_refuses_to_start(
        self,
        kubernetes_cluster: KubernetesCluster,
        docker_client: docker.DockerClient,
        test_agent_image: str,
        jobs_root: Path,
    ) -> None:
        with _kubernetes_launcher(
            kubernetes_cluster,
            docker_client,
            jobs_root,
            account=KubernetesCluster.UNBOUND,
            wait_healthy=False,
        ) as launcher:
            assert launcher.proc.wait(timeout=60) == 2
            assert "may not create Jobs" in launcher.log.read_text()
