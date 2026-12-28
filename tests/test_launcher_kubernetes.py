"""The Kubernetes runtime's Job templates, configuration and run phases, without a cluster."""

from __future__ import annotations

import json
import socket
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from kubernetes import client as k8s
from kubernetes.config import kube_config

from openscientist_launcher import kubernetes_backend
from openscientist_launcher.config import ConfigError, KubernetesRuntime, LauncherConfig
from openscientist_launcher.errors import ApiError
from openscientist_launcher.kubernetes_backend import Observed, Phase, classify, normalised_metrics
from openscientist_launcher.kubernetes_templates import (
    agent_job,
    environment_secret,
    executor_job,
)
from openscientist_launcher.templates import agent_environment
from openscientist_launcher.validation import validate_agent_request, validate_exec_request

JOB_ID = "11111111-2222-3333-4444-555555555555"
PRIOR_ID = "66666666-7777-8888-9999-000000000000"
LOGIN_ROLE = "agent_" + "a" * 32
AGENT_DIGEST = "sha256:" + "a" * 64
EXECUTOR_DIGEST = "sha256:" + "b" * 64
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def _env(jobs_root: Path, **overrides: str) -> dict[str, str]:
    env = {
        "LAUNCHER_BACKEND": "kubernetes",
        "JOBS_ROOT": str(jobs_root),
        "JOBS_NAMESPACE": "openscientist-jobs",
        "JOBS_CLAIM": "jobs",
        "JOBS_PENDING_TIMEOUT_SECONDS": "300",
        "AGENT_IMAGE": f"registry.example/agent@{AGENT_DIGEST}",
        "EXECUTOR_IMAGE": f"registry.example/executor@{EXECUTOR_DIGEST}",
        "AGENT_IMAGE_DIGESTS": AGENT_DIGEST,
        "EXECUTOR_IMAGE_DIGESTS": EXECUTOR_DIGEST,
        "LAUNCHER_INSTANCE_ID": "test",
        "AGENT_MAX_MEMORY_MIB": "8192",
        "AGENT_MAX_CPU": "4",
        "EXECUTOR_MAX_MEMORY_MIB": "2048",
        "EXECUTOR_MAX_CPU": "1",
        "MAX_LIFETIME_SECONDS": "3600",
    }
    env.update(overrides)
    return env


def _config(jobs_root: Path, **overrides: str) -> tuple[LauncherConfig, KubernetesRuntime]:
    cfg = LauncherConfig.from_env(_env(jobs_root, **overrides))
    assert isinstance(cfg.runtime, KubernetesRuntime)
    return cfg, cfg.runtime


@pytest.fixture()
def jobs_root(tmp_path: Path) -> Path:
    jobs = tmp_path / "jobs"
    (jobs / JOB_ID / "data").mkdir(parents=True)
    return jobs


def _agent_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "job_id": JOB_ID,
        "mode": "discovery",
        "lifetime_seconds": 600,
        "env": {"JOB_ID": JOB_ID},
        "db_login": LOGIN_ROLE,
        "egress_allow": ["openscientist:8081"],
        "memory_mib": 4096,
        "cpu": 2.0,
    }
    body.update(overrides)
    return body


def _exec_body(jobs_root: Path) -> dict[str, object]:
    return {
        "job_id": JOB_ID,
        "timeout_seconds": 120,
        "memory_mib": 1024,
        "cpu": 0.5,
        "airgapped": True,
        "input": {
            "code": "print(1)",
            "language": "python",
            "output_dir": str(jobs_root / JOB_ID / "out"),
            "timeout": 60,
            "iteration": 0,
        },
    }


def _claim_mounts(pod: dict[str, Any], volume: str = "jobs") -> list[tuple[str, str, bool]]:
    return [
        (mount["mountPath"], mount["subPath"], mount["readOnly"])
        for mount in pod["containers"][0]["volumeMounts"]
        if mount["name"] == volume
    ]


def _sources(jobs_root: Path) -> Path:
    """A dataset source with two keys beside ``jobs_root``, and an export of ``PRIOR_ID``."""
    root = jobs_root.parent / "datasets"
    for key in ("atlas-v1", "cohort-2026"):
        (root / key).mkdir(parents=True)
    (jobs_root / ".exports" / PRIOR_ID).mkdir(parents=True)
    return root


_DATASETS = [{"key": "atlas-v1", "slug": "atlas"}, {"key": "cohort-2026", "slug": "cohort"}]
_SOURCE_CLAIMS = [("DATASETS_ROOT", "DATASETS_CLAIM"), ("TOOLS_ROOT", "TOOLS_CLAIM")]


def _tools(jobs_root: Path) -> Path:
    """A tools root beside ``jobs_root`` holding two tools, a file and a symlinked directory."""
    root = jobs_root.parent / "tools"
    for name in ("phenix", "rosetta"):
        (root / name).mkdir(parents=True)
    (root / "README").write_text("not a tool", encoding="utf-8")
    (root / "linked").symlink_to(root / "phenix")
    return root


class TestConfiguration:
    @pytest.mark.parametrize("key", ["AGENT_IMAGE", "EXECUTOR_IMAGE"])
    @pytest.mark.parametrize(
        "image",
        ["registry.example/image:latest", f"registry.example/image@{AGENT_DIGEST}\n"],
        ids=["by-tag", "trailing-newline"],
    )
    def test_an_image_not_by_digest_is_refused(self, jobs_root: Path, key: str, image: str) -> None:
        with pytest.raises(ConfigError, match=key):
            _config(jobs_root, **{key: image})

    def test_the_pending_bound_has_no_default(self, jobs_root: Path) -> None:
        env = _env(jobs_root)
        del env["JOBS_PENDING_TIMEOUT_SECONDS"]
        with pytest.raises(ConfigError, match="JOBS_PENDING_TIMEOUT_SECONDS"):
            LauncherConfig.from_env(env)

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("JOBS_NAMESPACE", "Jobs_Namespace"),
            ("JOBS_CLAIM", "-jobs"),
            ("JOBS_PENDING_TIMEOUT_SECONDS", "0"),
            ("LAUNCHER_INSTANCE_ID", "a" * 64),
            ("LAUNCHER_INSTANCE_ID", "team/launcher"),
            # A value read from a file-made Secret or a YAML block keeps its newline.
            ("JOBS_NAMESPACE", "openscientist-jobs\n"),
            ("JOBS_CLAIM", "jobs\n"),
            ("LAUNCHER_INSTANCE_ID", "test\n"),
        ],
    )
    def test_malformed_settings_are_refused(self, jobs_root: Path, key: str, value: str) -> None:
        with pytest.raises(ConfigError, match=key):
            _config(jobs_root, **{key: value})

    def test_a_claim_name_may_hold_dots(self, jobs_root: Path) -> None:
        _cfg, runtime = _config(jobs_root, JOBS_CLAIM="jobs.openscientist")
        assert runtime.claim == "jobs.openscientist"

    @pytest.mark.parametrize(("root", "claim"), _SOURCE_CLAIMS, ids=["datasets", "tools"])
    def test_a_source_names_its_claim(self, jobs_root: Path, root: str, claim: str) -> None:
        cfg, runtime = _config(jobs_root, **{root: "/srv/source", claim: "source"})
        assert getattr(cfg, root.lower()) == Path("/srv/source")
        assert getattr(runtime, claim.lower()) == "source"

    @pytest.mark.parametrize(("root", "claim"), _SOURCE_CLAIMS, ids=["datasets", "tools"])
    @pytest.mark.parametrize(
        "given", ["root", "claim"], ids=["root-without-claim", "claim-without-root"]
    )
    def test_a_source_needs_both_its_root_and_its_claim(
        self, jobs_root: Path, root: str, claim: str, given: str
    ) -> None:
        """The launcher lists a source through its root and pods mount the claim,
        so either alone would start runs without what they were given."""
        overrides = {root: "/srv/source"} if given == "root" else {claim: "source"}
        with pytest.raises(ConfigError, match=f"{root} and {claim}"):
            _config(jobs_root, **overrides)

    @pytest.mark.parametrize(("root", "claim"), _SOURCE_CLAIMS, ids=["datasets", "tools"])
    def test_a_source_claim_is_a_claim_name(self, jobs_root: Path, root: str, claim: str) -> None:
        with pytest.raises(ConfigError, match=claim):
            _config(jobs_root, **{root: "/srv/source", claim: "Source/"})

    @pytest.mark.parametrize("claim", [claim for _, claim in _SOURCE_CLAIMS])
    def test_docker_refuses_a_source_claim(self, jobs_root: Path, claim: str) -> None:
        env = _env(jobs_root, LAUNCHER_BACKEND="docker", **{claim: "source"})
        with pytest.raises(ConfigError, match=claim):
            LauncherConfig.from_env(env)


class TestAgentJob:
    def test_the_job_dir_is_the_only_claim_path_and_its_data_is_read_only(
        self, jobs_root: Path
    ) -> None:
        cfg, runtime = _config(jobs_root)
        job = agent_job(
            cfg,
            runtime,
            validate_agent_request(_agent_body(), cfg),
            host_aliases={},
            environment_secret_name="run-environment",
        )
        pod = job["spec"]["template"]["spec"]
        mount = f"/agent/jobs/{JOB_ID}"
        assert _claim_mounts(pod) == [
            (mount, JOB_ID, False),
            (f"{mount}/data", f"{JOB_ID}/data", True),
        ]
        assert pod["volumes"][0] == {"name": "jobs", "persistentVolumeClaim": {"claimName": "jobs"}}
        assert job["spec"]["backoffLimit"] == 0
        assert pod["restartPolicy"] == "Never"
        assert pod["activeDeadlineSeconds"] == 600
        assert pod["terminationGracePeriodSeconds"] == 10
        assert pod["automountServiceAccountToken"] is False
        assert pod["enableServiceLinks"] is False
        assert pod["securityContext"] == {"seccompProfile": {"type": "RuntimeDefault"}}
        security = pod["containers"][0]["securityContext"]
        assert security["allowPrivilegeEscalation"] is False
        assert security["readOnlyRootFilesystem"] is True
        assert security["capabilities"] == {"add": ["NET_ADMIN"]}
        assert job["metadata"]["labels"]["openscientist.launcher"] == "test"

    def test_the_run_home_mounts_outside_the_job_dir(self, jobs_root: Path) -> None:
        home = jobs_root / ".run-homes" / LOGIN_ROLE
        home.mkdir(parents=True)
        cfg, runtime = _config(jobs_root)
        launch = validate_agent_request(_agent_body(run_home={"path": str(home)}), cfg)
        job = agent_job(
            cfg, runtime, launch, host_aliases={}, environment_secret_name="run-environment"
        )
        pod = job["spec"]["template"]["spec"]
        assert ("/agent/run-home", f".run-homes/{LOGIN_ROLE}", False) in _claim_mounts(pod)
        assert job["metadata"]["annotations"] == {"openscientist.run_home": str(home.resolve())}

    def test_airgapped_hosts_and_the_platform_pin_the_pod(self, jobs_root: Path) -> None:
        cfg, runtime = _config(jobs_root, LAUNCHER_AGENT_PLATFORM="linux/arm64")
        launch = validate_agent_request(_agent_body(airgapped=True), cfg)
        job = agent_job(
            cfg,
            runtime,
            launch,
            host_aliases={"openscientist": ["10.0.0.7", "10.0.0.8"]},
            environment_secret_name="run-environment",
        )
        pod = job["spec"]["template"]["spec"]
        assert pod["hostAliases"] == [
            {"ip": "10.0.0.7", "hostnames": ["openscientist"]},
            {"ip": "10.0.0.8", "hostnames": ["openscientist"]},
        ]
        assert pod["nodeSelector"] == {"kubernetes.io/os": "linux", "kubernetes.io/arch": "arm64"}

    def test_the_environment_lives_only_in_a_secret_the_job_owns(self, jobs_root: Path) -> None:
        """Anyone allowed to read Jobs or pods reads their plain `env` values,
        and the built-in `view` role reads Jobs and pods but not Secrets."""
        cfg, runtime = _config(jobs_root)
        password = "postgresql://agent:hunter2@postgres/openscientist"
        launch = validate_agent_request(
            _agent_body(env={"JOB_ID": JOB_ID, "DATABASE_URL": password}), cfg
        )
        job = agent_job(
            cfg, runtime, launch, host_aliases={}, environment_secret_name="run-environment"
        )
        container = job["spec"]["template"]["spec"]["containers"][0]
        assert "hunter2" not in json.dumps(job)
        assert container["envFrom"] == [{"secretRef": {"name": "run-environment"}}]
        created = {"metadata": {"name": job["metadata"]["name"], "uid": "job-uid"}}
        secret = environment_secret("run-environment", launch, created)
        assert secret["metadata"]["name"] == "run-environment"
        assert secret["metadata"]["ownerReferences"] == [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "name": job["metadata"]["name"],
                "uid": "job-uid",
            }
        ]
        assert secret["stringData"]["DATABASE_URL"] == password
        assert secret["stringData"]["OPENSCIENTIST_FIREWALL_MODE"] == "restrict"


class TestReadOnlyMounts:
    @pytest.mark.parametrize("agent", [True, False], ids=["agent", "executor"])
    def test_each_dataset_and_earlier_job_is_its_own_read_only_sub_path(
        self, jobs_root: Path, agent: bool
    ) -> None:
        root = _sources(jobs_root)
        cfg, runtime = _config(jobs_root, DATASETS_ROOT=str(root), DATASETS_CLAIM="datasets")
        if agent:
            launch = validate_agent_request(
                _agent_body(datasets=_DATASETS, prior_jobs=[PRIOR_ID]), cfg
            )
            job = agent_job(
                cfg, runtime, launch, host_aliases={}, environment_secret_name="run-environment"
            )
        else:
            (jobs_root / JOB_ID / "out").mkdir()
            body = {**_exec_body(jobs_root), "datasets": _DATASETS, "prior_jobs": [PRIOR_ID]}
            job = executor_job(cfg, runtime, validate_exec_request(body, cfg))
        pod = job["spec"]["template"]["spec"]
        assert _claim_mounts(pod, "datasets") == [
            ("/datasets/atlas", "atlas-v1", True),
            ("/datasets/cohort", "cohort-2026", True),
        ]
        assert (f"/agent/prior-jobs/{PRIOR_ID}", f".exports/{PRIOR_ID}", True) in _claim_mounts(pod)
        assert {
            "name": "datasets",
            "persistentVolumeClaim": {"claimName": "datasets", "readOnly": True},
        } in pod["volumes"]
        sub_paths = [sub_path for _, sub_path, _ in _claim_mounts(pod)]
        assert ".exports" not in sub_paths
        assert "" not in [sub_path for _, sub_path, _ in _claim_mounts(pod, "datasets")]

    @pytest.mark.parametrize("agent", [True, False], ids=["agent", "executor"])
    def test_each_tool_is_its_own_read_only_sub_path(self, jobs_root: Path, agent: bool) -> None:
        cfg, runtime = _config(jobs_root, TOOLS_ROOT=str(_tools(jobs_root)), TOOLS_CLAIM="tools")
        if agent:
            launch = validate_agent_request(_agent_body(), cfg)
            job = agent_job(
                cfg, runtime, launch, host_aliases={}, environment_secret_name="run-environment"
            )
            assert agent_environment(launch)["OPENSCIENTIST_TOOLS"] == "phenix,rosetta"
        else:
            (jobs_root / JOB_ID / "out").mkdir()
            job = executor_job(cfg, runtime, validate_exec_request(_exec_body(jobs_root), cfg))
        pod = job["spec"]["template"]["spec"]
        assert _claim_mounts(pod, "tools") == [
            ("/opt/phenix", "phenix", True),
            ("/opt/rosetta", "rosetta", True),
        ]
        assert {
            "name": "tools",
            "persistentVolumeClaim": {"claimName": "tools", "readOnly": True},
        } in pod["volumes"]

    def test_a_run_without_datasets_carries_no_dataset_volume(self, jobs_root: Path) -> None:
        root = _sources(jobs_root)
        cfg, runtime = _config(jobs_root, DATASETS_ROOT=str(root), DATASETS_CLAIM="datasets")
        launch = validate_agent_request(_agent_body(), cfg)
        job = agent_job(
            cfg, runtime, launch, host_aliases={}, environment_secret_name="run-environment"
        )
        pod = job["spec"]["template"]["spec"]
        assert [
            volume["name"] for volume in pod["volumes"] if "persistentVolumeClaim" in volume
        ] == ["jobs"]
        assert not [
            path for path, _, _ in _claim_mounts(pod) if path.startswith("/agent/prior-jobs")
        ]


class TestExecutorJob:
    def test_a_job_without_uploads_mounts_no_data(self, jobs_root: Path) -> None:
        (jobs_root / JOB_ID / "data").rmdir()
        (jobs_root / JOB_ID / "out").mkdir()
        cfg, runtime = _config(jobs_root)
        req = validate_exec_request(_exec_body(jobs_root), cfg)
        job = executor_job(cfg, runtime, req)
        pod = job["spec"]["template"]["spec"]
        assert _claim_mounts(pod) == [(f"/agent/jobs/{JOB_ID}", JOB_ID, False)]
        assert pod["activeDeadlineSeconds"] == 120
        assert pod["terminationGracePeriodSeconds"] == 0
        assert job["metadata"]["name"].startswith(f"openscientist-exec-{JOB_ID[:12]}-")
        env = {item["name"]: item["value"] for item in pod["containers"][0]["env"]}
        assert env["OPENSCIENTIST_FIREWALL_MODE"] == "airgap"

    def test_a_cpu_share_below_a_millicore_keeps_a_limit(self, jobs_root: Path) -> None:
        """The kubelet reads a zero CPU limit as no limit at all."""
        (jobs_root / JOB_ID / "out").mkdir()
        cfg, runtime = _config(jobs_root)
        req = validate_exec_request({**_exec_body(jobs_root), "cpu": 0.0004}, cfg)
        resources = executor_job(cfg, runtime, req)["spec"]["template"]["spec"]["containers"][0][
            "resources"
        ]
        assert resources["limits"]["cpu"] == "1m"


def _job(created: datetime, **spec: object) -> dict[str, Any]:
    return {
        "metadata": {"creationTimestamp": created.isoformat(), "annotations": {}},
        "spec": dict(spec),
        "status": {},
    }


def _pod(phase: str, **state: dict[str, Any]) -> dict[str, Any]:
    return {
        "metadata": {},
        "status": {"phase": phase, "containerStatuses": [{"name": "run", "state": state}]},
    }


def _deleting(pod: dict[str, Any]) -> dict[str, Any]:
    return {**pod, "metadata": {"deletionTimestamp": NOW.isoformat()}}


def _failed(job: dict[str, Any], **status: object) -> dict[str, Any]:
    return {**job, "status": status}


def _ended_by(pod: dict[str, Any], reason: str, *conditions: str) -> dict[str, Any]:
    status = {
        **pod["status"],
        "reason": reason,
        "conditions": [{"type": condition, "status": "True"} for condition in conditions],
    }
    return {**pod, "status": status}


RECENT = NOW - timedelta(seconds=10)
OLD = NOW - timedelta(seconds=400)


class TestClassify:
    @pytest.mark.parametrize(
        ("job", "pod", "expected"),
        [
            (_job(RECENT), None, Observed(Phase.CREATED)),
            (_job(OLD), None, Observed(Phase.OVERDUE)),
            (_job(OLD), _pod("Pending"), Observed(Phase.OVERDUE)),
            (
                _job(RECENT),
                _pod("Pending", waiting={"reason": "ImagePullBackOff"}),
                Observed(Phase.PULL_FAILED),
            ),
            (_job(OLD), _pod("Running", running={}), Observed(Phase.RUNNING)),
            (
                _job(RECENT),
                _pod("Failed", terminated={"exitCode": 137}),
                Observed(Phase.EXITED, 137),
            ),
            (_job(RECENT), _pod("Failed"), Observed(Phase.DEAD)),
            (_job(RECENT), _pod("Unknown"), Observed(Phase.DEAD)),
            (_job(RECENT, suspend=True), _pod("Running"), Observed(Phase.DEAD)),
            (_failed(_job(RECENT), failed=1), None, Observed(Phase.DEAD)),
            (
                _failed(_job(OLD), uncountedTerminatedPods={"failed": ["uid"]}),
                None,
                Observed(Phase.DEAD),
            ),
            (_job(OLD), _deleting(_pod("Running", running={})), Observed(Phase.DEAD)),
            (
                _job(RECENT),
                _deleting(_pod("Failed", terminated={"exitCode": 143})),
                Observed(Phase.DEAD),
            ),
            (_failed(_job(OLD), failed=1), _pod("Running", running={}), Observed(Phase.DEAD)),
            (
                _job(RECENT),
                _ended_by(
                    _pod("Failed", terminated={"exitCode": 137}), "Evicted", "DisruptionTarget"
                ),
                Observed(Phase.DEAD),
            ),
            (
                _job(RECENT),
                _ended_by(
                    _pod("Failed", terminated={"exitCode": 143}), "Terminated", "DisruptionTarget"
                ),
                Observed(Phase.DEAD),
            ),
            (
                _job(RECENT),
                _ended_by(_pod("Failed", terminated={"exitCode": 143}), "DeadlineExceeded"),
                Observed(Phase.EXITED, 143),
            ),
        ],
        ids=[
            "no-pod-yet",
            "no-pod-past-the-bound",
            "pending-past-the-bound",
            "pull-failing",
            "running-past-the-bound",
            "exited",
            "ended-without-a-status",
            "node-lost",
            "suspended",
            "pod-gone-job-failed",
            "pod-gone-failure-not-yet-counted",
            "running-pod-being-deleted",
            "pod-ended-by-its-deletion",
            "job-failed-under-a-silent-node",
            "evicted-under-node-pressure",
            "ended-for-a-node-shutdown",
            "ended-by-its-deadline",
        ],
    )
    def test_phase(
        self, job: dict[str, Any], pod: dict[str, Any] | None, expected: Observed
    ) -> None:
        assert classify(job, pod, NOW, 300) == expected

    def test_an_ended_run_keeps_its_reason(self) -> None:
        job = _job(RECENT, suspend=True)
        job["metadata"]["annotations"]["openscientist.ended"] = "pending_timeout"
        assert classify(job, None, NOW, 300) == Observed(Phase.DEAD, ended="pending_timeout")
        job["metadata"]["annotations"]["openscientist.ended"] = "image_missing"
        assert classify(job, None, NOW, 300).phase is Phase.IMAGE_MISSING


def test_an_observation_rereads_a_job_whose_pod_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pod removed between the Job read and the pod list is already counted
    on the Job, so a run past the pending bound reads as dead, not as overdue."""
    _use_kubeconfig("http://127.0.0.1:9", tmp_path, monkeypatch)
    cfg, runtime = _config(tmp_path / "jobs")
    backend = kubernetes_backend.KubernetesBackend(cfg, runtime)
    reads = iter([_job(OLD), _failed(_job(OLD), failed=1)])
    suspended: list[str] = []
    monkeypatch.setattr(backend, "_job", lambda name: next(reads))
    monkeypatch.setattr(
        backend, "_pods", lambda job: {"items": [], "metadata": {"resourceVersion": "1"}}
    )
    monkeypatch.setattr(backend, "_suspend", lambda name, ended=None: suspended.append(name))
    try:
        _job_read, pod, observed, _version = backend._observe("run")
    finally:
        backend.close()
    assert (pod, observed, suspended) == (None, Observed(Phase.DEAD), [])


def _use_kubeconfig(server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "clusters": [{"name": "silent", "cluster": {"server": server}}],
                "users": [{"name": "launcher", "user": {"token": "token"}}],
                "contexts": [
                    {"name": "silent", "context": {"cluster": "silent", "user": "launcher"}}
                ],
                "current-context": "silent",
            }
        )
    )
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(kube_config, "KUBE_CONFIG_DEFAULT_LOCATION", str(kubeconfig))
    monkeypatch.setattr(kubernetes_backend, "_REQUEST_TIMEOUT", (1, 1))


def _listener(answer: bytes | None) -> tuple[socket.socket, list[socket.socket]]:
    """A server accepting every connection, sending ``answer`` on each, then
    staying silent."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    accepted: list[socket.socket] = []

    def accept() -> None:
        while True:
            try:
                connection, _address = listener.accept()
            except OSError:
                return
            accepted.append(connection)
            if answer is not None:
                connection.recv(65536)
                connection.sendall(answer)

    Thread(target=accept, daemon=True).start()
    return listener, accepted


def test_a_silent_api_server_holds_a_call_for_one_read_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """urllib3 retries a read timeout of GET and DELETE three times by default,
    which held a worker thread past the web's own bound."""
    listener, accepted = _listener(None)
    _use_kubeconfig(f"http://127.0.0.1:{listener.getsockname()[1]}", tmp_path, monkeypatch)
    api = kubernetes_backend._api_client()
    batch = k8s.BatchV1Api(api)
    try:
        for call in (batch.read_namespaced_job, batch.delete_namespaced_job):
            started = time.monotonic()
            with pytest.raises(ApiError) as raised:
                kubernetes_backend._raw(call, "run", "jobs")
            # Four read timeouts with the default retries, one without.
            assert time.monotonic() - started < 2.5
            assert raised.value.status == 502
    finally:
        api.close()
        listener.close()
        for connection in accepted:
            connection.close()


def test_a_log_stream_cut_short_is_a_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A log is proxied from the kubelet, so its body can stall after the headers."""
    listener, accepted = _listener(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 1000\r\n\r\npartial"
    )
    _use_kubeconfig(f"http://127.0.0.1:{listener.getsockname()[1]}", tmp_path, monkeypatch)
    api = kubernetes_backend._api_client()
    try:
        with pytest.raises(ApiError) as raised:
            kubernetes_backend._body(
                k8s.CoreV1Api(api).read_namespaced_pod_log, "run", "jobs", container="run"
            )
        assert raised.value.status == 502
    finally:
        api.close()
        listener.close()
        for connection in accepted:
            connection.close()


def test_metrics_are_normalised_to_the_docker_shape() -> None:
    metrics = {"containers": [{"name": "run", "usage": {"cpu": "250m", "memory": "64Mi"}}]}
    pod = {"spec": {"containers": [{"resources": {"limits": {"memory": "1Gi"}}}]}}
    assert normalised_metrics(metrics, pod) == {
        "cpu_percent": 25.0,
        "memory_bytes": 64 * 1024**2,
        "memory_limit_bytes": 1024**3,
    }
