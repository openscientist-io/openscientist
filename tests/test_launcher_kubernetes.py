"""The Kubernetes runtime's Job templates, configuration and run phases, without a cluster."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from openscientist_launcher.config import ConfigError, KubernetesRuntime, LauncherConfig
from openscientist_launcher.kubernetes_backend import Observed, Phase, classify, normalised_metrics
from openscientist_launcher.kubernetes_templates import agent_job, executor_job
from openscientist_launcher.validation import validate_agent_request, validate_exec_request

JOB_ID = "11111111-2222-3333-4444-555555555555"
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


def _claim_mounts(pod: dict[str, Any]) -> list[tuple[str, str, bool]]:
    return [
        (mount["mountPath"], mount["subPath"], mount["readOnly"])
        for mount in pod["containers"][0]["volumeMounts"]
        if mount["name"] == "jobs"
    ]


class TestConfiguration:
    @pytest.mark.parametrize("key", ["AGENT_IMAGE", "EXECUTOR_IMAGE"])
    def test_an_image_by_tag_is_refused(self, jobs_root: Path, key: str) -> None:
        with pytest.raises(ConfigError, match=key):
            _config(jobs_root, **{key: "registry.example/image:latest"})

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("JOBS_NAMESPACE", "Jobs_Namespace"),
            ("JOBS_CLAIM", "-jobs"),
            ("JOBS_PENDING_TIMEOUT_SECONDS", "0"),
            ("LAUNCHER_INSTANCE_ID", "a" * 64),
            ("LAUNCHER_INSTANCE_ID", "team/launcher"),
        ],
    )
    def test_malformed_settings_are_refused(self, jobs_root: Path, key: str, value: str) -> None:
        with pytest.raises(ConfigError, match=key):
            _config(jobs_root, **{key: value})

    def test_a_claim_name_may_hold_dots(self, jobs_root: Path) -> None:
        _cfg, runtime = _config(jobs_root, JOBS_CLAIM="jobs.openscientist")
        assert runtime.claim == "jobs.openscientist"

    def test_phenix_is_never_mounted(self, jobs_root: Path) -> None:
        cfg, _runtime = _config(jobs_root, PHENIX_HOST_PATH="/srv/phenix")
        assert cfg.phenix_host_path is None


class TestAgentJob:
    def test_the_job_dir_is_the_only_claim_path_and_its_data_is_read_only(
        self, jobs_root: Path
    ) -> None:
        cfg, runtime = _config(jobs_root)
        job = agent_job(cfg, runtime, validate_agent_request(_agent_body(), cfg), host_aliases={})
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
        assert pod["automountServiceAccountToken"] is False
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
        job = agent_job(cfg, runtime, launch, host_aliases={})
        pod = job["spec"]["template"]["spec"]
        assert ("/agent/run-home", f".run-homes/{LOGIN_ROLE}", False) in _claim_mounts(pod)
        assert job["metadata"]["annotations"] == {"openscientist.run_home": str(home.resolve())}

    def test_airgapped_hosts_and_the_platform_pin_the_pod(self, jobs_root: Path) -> None:
        cfg, runtime = _config(jobs_root, LAUNCHER_AGENT_PLATFORM="linux/arm64")
        launch = validate_agent_request(_agent_body(airgapped=True), cfg)
        job = agent_job(
            cfg, runtime, launch, host_aliases={"openscientist": ["10.0.0.7", "10.0.0.8"]}
        )
        pod = job["spec"]["template"]["spec"]
        assert pod["hostAliases"] == [
            {"ip": "10.0.0.7", "hostnames": ["openscientist"]},
            {"ip": "10.0.0.8", "hostnames": ["openscientist"]},
        ]
        assert pod["nodeSelector"] == {"kubernetes.io/os": "linux", "kubernetes.io/arch": "arm64"}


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


def test_metrics_are_normalised_to_the_docker_shape() -> None:
    metrics = {"containers": [{"name": "run", "usage": {"cpu": "250m", "memory": "64Mi"}}]}
    pod = {"spec": {"containers": [{"resources": {"limits": {"memory": "1Gi"}}}]}}
    assert normalised_metrics(metrics, pod) == {
        "cpu_percent": 25.0,
        "memory_bytes": 64 * 1024**2,
        "memory_limit_bytes": 1024**3,
    }
