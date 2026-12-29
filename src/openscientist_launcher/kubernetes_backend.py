"""The Kubernetes runtime: one Job per run in the jobs namespace, through the API server.

A run's ref is its Job's name. The Job never retries, so it has at most one
pod, and the run's state is read from that pod and the Job together. Objects
are read as the API server's JSON, the shape the templates write.
"""

from __future__ import annotations

import enum
import json
import logging
import secrets
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar

import urllib3
from kubernetes import client as k8s
from kubernetes import config as k8s_config
from kubernetes import watch
from kubernetes.client.exceptions import ApiException
from kubernetes.utils import parse_quantity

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
from openscientist_launcher.config import KubernetesRuntime, LauncherConfig, reference_digest
from openscientist_launcher.downloads import Downloads
from openscientist_launcher.errors import (
    ApiError,
    bad_request,
    image_missing,
    not_found,
    runtime_error,
)
from openscientist_launcher.host_paths import jobs_root_problem
from openscientist_launcher.kubernetes_templates import (
    AGENT_GRACE_SECONDS,
    CONTAINER,
    ENDED_ANNOTATION,
    ENDED_IMAGE_MISSING,
    ENDED_PENDING_TIMEOUT,
    RUN_HOME_ANNOTATION,
    agent_job,
    environment_secret,
    executor_job,
)
from openscientist_launcher.storage import StorageReserve
from openscientist_launcher.templates import MARKER_LABEL, airgap_addresses
from openscientist_launcher.validation import AgentLaunch, ExecRequest, ValidationError

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
Obj = Mapping[str, Any]

_POOL_SIZE = LONG_CALL_THREADS + 40
#: Selects the pods of one Job object, where the Job name label also matches
#: the lingering pod of a deleted Job of the same name.
_CONTROLLER_UID_LABEL = "batch.kubernetes.io/controller-uid"
_PULL_FAILURES = frozenset(
    {"ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull"}
)
#: The longest a wait blocks on pod events before reading the Job again, since
#: a Job's own changes, such as failing after its pod was deleted, raise none.
_WATCH_SLICE_SECONDS = 5
#: How long a stopped pod may take past its grace period to end.
_SETTLE_SECONDS = 30
#: How long a removed Job may take past its pod's grace period to go, before
#: its pod is left to the garbage collector. A pod on a node that stopped
#: answering never goes, and ``remove`` has to answer within the web's 30 s.
_REMOVE_SETTLE_SECONDS = 5
#: Connect and read bounds of every API call, so a connection a load balancer
#: dropped without a word fails instead of holding its worker thread.
_REQUEST_TIMEOUT = (5, 30)


class Phase(enum.Enum):
    """Where a run stands, from its Job and its pod."""

    CREATED = "created"
    #: Pending past the pending bound. Reading it suspends the Job, making it DEAD.
    OVERDUE = "overdue"
    #: The pod cannot pull its image. Reading it suspends the Job, making it
    #: IMAGE_MISSING.
    PULL_FAILED = "pull_failed"
    IMAGE_MISSING = "image_missing"
    RUNNING = "running"
    EXITED = "exited"
    DEAD = "dead"


#: The status ``inspect`` and ``list`` answer for each phase.
_STATUS = {
    Phase.CREATED: "created",
    Phase.OVERDUE: "dead",
    Phase.PULL_FAILED: "dead",
    Phase.IMAGE_MISSING: "dead",
    Phase.RUNNING: "running",
    Phase.EXITED: "exited",
    Phase.DEAD: "dead",
}


@dataclass(frozen=True)
class Observed:
    phase: Phase
    exit_code: int | None = None
    #: Why the launcher ended a run that never started, from the Job's annotation.
    ended: str | None = None


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _container_state(pod: Obj, key: str) -> Obj | None:
    for status in pod.get("status", {}).get("containerStatuses", []):
        if status.get("name") == CONTAINER:
            state: Obj | None = status.get("state", {}).get(key)
            return state
    return None


def _job_finished(job: Obj) -> bool:
    status = job.get("status", {})
    if status.get("failed") or status.get("succeeded"):
        return True
    uncounted = status.get("uncountedTerminatedPods", {})
    if uncounted.get("failed") or uncounted.get("succeeded"):
        return True
    return any(
        condition.get("type") in {"Failed", "Complete"} and condition.get("status") == "True"
        for condition in status.get("conditions", [])
    )


def _disrupted(pod: Obj) -> bool:
    """Ended by its kubelet, evicted under node pressure or stopped for a node shutdown."""
    status = pod.get("status", {})
    return status.get("reason") == "Evicted" or any(
        condition.get("type") == "DisruptionTarget" and condition.get("status") == "True"
        for condition in status.get("conditions", [])
    )


def classify(job: Obj, pod: Obj | None, now: datetime, pending_timeout_seconds: int) -> Observed:
    """The run's phase. A suspended Job only ever results from the launcher
    ending a run that had not started, so it counts as dead even while its
    pod is still being deleted."""
    ended = job["metadata"].get("annotations", {}).get(ENDED_ANNOTATION)
    if ended == ENDED_IMAGE_MISSING:
        return Observed(Phase.IMAGE_MISSING, ended=ended)
    if job["spec"].get("suspend"):
        return Observed(Phase.DEAD, ended=ended)
    if pod is not None:
        if pod.get("metadata", {}).get("deletionTimestamp"):
            # Evicted, drained or deleted with its node, so the run cannot finish.
            return Observed(Phase.DEAD)
        phase = pod.get("status", {}).get("phase")
        if phase in {"Succeeded", "Failed"}:
            terminated = _container_state(pod, "terminated")
            if terminated is None or _disrupted(pod):
                return Observed(Phase.DEAD)
            return Observed(Phase.EXITED, int(terminated["exitCode"]))
        if _job_finished(job):
            # The Job gave up on a pod its node no longer reports on.
            return Observed(Phase.DEAD)
        if phase == "Running":
            return Observed(Phase.RUNNING)
        if phase != "Pending":
            # Unknown: the node holding the pod stopped answering.
            return Observed(Phase.DEAD)
        waiting = _container_state(pod, "waiting")
        if waiting is not None and waiting.get("reason") in _PULL_FAILURES:
            return Observed(Phase.PULL_FAILED)
    elif _job_finished(job):
        return Observed(Phase.DEAD)
    age = (now - _timestamp(job["metadata"]["creationTimestamp"])).total_seconds()
    if age > pending_timeout_seconds:
        return Observed(Phase.OVERDUE)
    return Observed(Phase.CREATED)


def _uid(job: Obj) -> str:
    return str(job["metadata"]["uid"])


def _newest(pods: list[Obj]) -> Obj | None:
    return max(pods, key=lambda pod: _timestamp(pod["metadata"]["creationTimestamp"]), default=None)


def normalised_metrics(metrics: Obj, pod: Obj) -> Stats:
    """CPU in use as a share of one CPU, as Docker counts it, and the
    container's working set against its memory limit."""
    usage: Obj = {}
    for container in metrics.get("containers", []):
        if container.get("name") == CONTAINER:
            usage = container.get("usage", {})
    limit = pod["spec"]["containers"][0].get("resources", {}).get("limits", {}).get("memory")
    return {
        "cpu_percent": float(parse_quantity(usage.get("cpu", "0")) * 100),
        "memory_bytes": int(parse_quantity(usage.get("memory", "0"))),
        "memory_limit_bytes": int(parse_quantity(limit)) if limit else 0,
    }


_ABSENT = frozenset({404})


def _api_failure(exc: ApiException, absent: frozenset[int] = _ABSENT) -> ApiError:
    """The API error of a failed call, ``not_found`` for a status in ``absent``."""
    if exc.status in absent:
        return not_found()
    return runtime_error(RuntimeError(f"{exc.status} {exc.reason}: {exc.body}"))


@contextmanager
def _translated(absent: frozenset[int] = _ABSENT) -> Iterator[None]:
    """API server failures as API errors, a missing object as the uniform 404."""
    try:
        yield
    except ApiException as exc:
        raise _api_failure(exc, absent) from exc
    except urllib3.exceptions.HTTPError as exc:
        raise runtime_error(exc) from exc


def _body(
    call: Callable[..., Any],
    *args: object,
    absent: frozenset[int] = _ABSENT,
    **kwargs: object,
) -> bytes:
    """One API call's raw answer, a status in ``absent`` raising the uniform 404."""
    with _translated(absent):
        response = call(*args, _preload_content=False, _request_timeout=_REQUEST_TIMEOUT, **kwargs)
        data: bytes = response.data
    return data


def _raw(
    call: Callable[..., Any],
    *args: object,
    absent: frozenset[int] = _ABSENT,
    **kwargs: object,
) -> dict[str, Any]:
    """One API call's JSON answer."""
    decoded: dict[str, Any] = json.loads(_body(call, *args, absent=absent, **kwargs))
    return decoded


def _templated(fn: Callable[[], _T]) -> _T:
    try:
        return fn()
    except ValidationError as exc:
        raise bad_request(str(exc)) from exc


def _api_client() -> k8s.ApiClient:
    """In the cluster, the pod's ServiceAccount, and the kubeconfig outside it."""
    configuration = k8s.Configuration()
    try:
        k8s_config.load_incluster_config(client_configuration=configuration)
    except k8s_config.ConfigException:
        k8s_config.load_kube_config(client_configuration=configuration)
    configuration.connection_pool_maxsize = _POOL_SIZE
    configuration.keep_alive = True
    # urllib3 retries a read timeout of GET and DELETE three times by default.
    configuration.retries = False
    return k8s.ApiClient(configuration)


class KubernetesBackend:
    """Its methods block on the API server and run in worker threads, sharing
    one pooled API client."""

    downloads: Downloads | None = None

    def __init__(self, cfg: LauncherConfig, runtime: KubernetesRuntime) -> None:
        self.cfg = cfg
        self.runtime = runtime
        self.api = _api_client()
        self.batch = k8s.BatchV1Api(self.api)
        self.core = k8s.CoreV1Api(self.api)
        self._namespace = runtime.namespace
        self._marker = f"{MARKER_LABEL}={cfg.instance_id}"
        self._storage = StorageReserve(cfg, self._kill_all)

    def configuration_problem(self) -> str | None:
        if problem := jobs_root_problem(self.cfg, None):
            return problem
        try:
            allowed = self._may_create_runs()
        except ApiError as exc:
            return f"the launcher cannot reach the Kubernetes API: {exc.message}"
        if not allowed:
            return (
                f"the launcher may not create Jobs and Secrets in the namespace {self._namespace}"
            )
        return None

    def _may_create_runs(self) -> bool:
        """Whether the launcher may create Jobs and the Secrets holding their environment."""
        authorization = k8s.AuthorizationV1Api(self.api)
        for group, resource in (("batch", "jobs"), ("", "secrets")):
            review = k8s.V1SelfSubjectAccessReview.model_validate(
                {
                    "spec": {
                        "resourceAttributes": {
                            "namespace": self._namespace,
                            "verb": "create",
                            "group": group,
                            "resource": resource,
                        }
                    }
                }
            )
            answer = _raw(authorization.create_self_subject_access_review, review)
            if not answer.get("status", {}).get("allowed"):
                return False
        return True

    # Reading a run.

    def _job(self, name: str) -> dict[str, Any]:
        """The marked Job of this name, or the uniform 404."""
        job = _raw(self.batch.read_namespaced_job, name, self._namespace)
        if job["metadata"].get("labels", {}).get(MARKER_LABEL) != self.cfg.instance_id:
            raise not_found()
        return job

    @staticmethod
    def _pod_selector(job: Obj) -> str:
        return f"{_CONTROLLER_UID_LABEL}={job['metadata']['uid']}"

    def _pods(self, job: Obj) -> dict[str, Any]:
        return _raw(
            self.core.list_namespaced_pod,
            self._namespace,
            label_selector=self._pod_selector(job),
        )

    def _observe(self, name: str) -> tuple[Obj, Obj | None, Observed, str]:
        """The Job, its pod, its phase with the endings reading it causes
        applied, and the resource version to watch the pods from."""
        job = self._job(name)
        pods = self._pods(job)
        pod = _newest(pods["items"])
        if pod is None:
            # A pod removed after the first read is already counted on the Job.
            job = self._job(name)
        observed = classify(job, pod, datetime.now(UTC), self.runtime.pending_timeout_seconds)
        for phase, ended, outcome in (
            (Phase.OVERDUE, ENDED_PENDING_TIMEOUT, Phase.DEAD),
            (Phase.PULL_FAILED, ENDED_IMAGE_MISSING, Phase.IMAGE_MISSING),
        ):
            if observed.phase is phase:
                self._suspend(name, ended=ended)
                observed = Observed(outcome, ended=ended)
        return job, pod, observed, str(pods["metadata"]["resourceVersion"])

    def _suspend(self, name: str, *, ended: str | None = None) -> None:
        """Suspend the Job, which deletes a pod not yet ended and never makes
        another, recording why when the run never started."""
        body: dict[str, Any] = {"spec": {"suspend": True}}
        if ended is not None:
            body["metadata"] = {"annotations": {ENDED_ANNOTATION: ended}}
        _raw(self.batch.patch_namespaced_job, name, self._namespace, body)

    def _await_pod_event(self, job: Obj, resource_version: str, seconds: float) -> None:
        """Return at the first change to the Job's pods after ``resource_version``,
        or after ``seconds``."""
        stream = watch.Watch()
        try:
            for _event in stream.stream(
                self.core.list_namespaced_pod,
                self._namespace,
                label_selector=self._pod_selector(job),
                resource_version=resource_version,
                timeout_seconds=max(1, min(_WATCH_SLICE_SECONDS, int(seconds))),
                _request_timeout=(_REQUEST_TIMEOUT[0], _WATCH_SLICE_SECONDS + 5),
            ):
                return
        except ApiException as exc:
            # An expired resource version only means reading the pods again.
            if exc.status != 410:
                raise _api_failure(exc) from exc
        except urllib3.exceptions.ReadTimeoutError:
            # A silent stream is read again, as at the end of a slice.
            return
        except urllib3.exceptions.HTTPError as exc:
            raise runtime_error(exc) from exc
        finally:
            stream.stop()

    @staticmethod
    def _image_of(job: Obj) -> str:
        return str(job["spec"]["template"]["spec"]["containers"][0]["image"])

    def _settled(self, name: str, seconds: float) -> tuple[Obj, Obj | None, Observed]:
        """Wait up to ``seconds`` for the run to end. IMAGE_MISSING raises."""
        deadline = time.monotonic() + seconds
        while True:
            job, pod, observed, version = self._observe(name)
            if observed.phase is Phase.IMAGE_MISSING:
                raise image_missing(self._image_of(job))
            if observed.phase in {Phase.EXITED, Phase.DEAD}:
                return job, pod, observed
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return job, pod, observed
            self._await_pod_event(job, version, remaining)

    def _log(self, pod: Obj | None, observed: Observed) -> str:
        """The pod's log, empty while its container has not started and once
        a dead run's log cannot be read, as from a node that stopped answering."""
        if pod is None:
            return ""
        try:
            data = _body(
                self.core.read_namespaced_pod_log,
                pod["metadata"]["name"],
                self._namespace,
                container=CONTAINER,
                # A container still waiting to start answers 400.
                absent=frozenset({400, 404}),
            )
        except ApiError as exc:
            if exc.status == 404 or observed.phase is Phase.DEAD:
                return ""
            raise
        return data.decode("utf-8", "replace")

    # Ending a run.

    def _end_running(self, pod: Obj) -> None:
        """Lower the pod's deadline to the time it has run, which ends it with
        SIGTERM and keeps its log and exit code."""
        started = pod.get("status", {}).get("startTime") or pod["metadata"]["creationTimestamp"]
        elapsed = max(1, int((datetime.now(UTC) - _timestamp(started)).total_seconds()))
        current = pod["spec"].get("activeDeadlineSeconds")
        deadline = min(current, elapsed) if current else elapsed
        _raw(
            self.core.patch_namespaced_pod,
            pod["metadata"]["name"],
            self._namespace,
            {"spec": {"activeDeadlineSeconds": deadline}},
        )

    def _marked(self, labels: list[str]) -> tuple[list[Obj], dict[str, Obj]]:
        """The marked Jobs carrying every label, and the newest pod of each."""
        selector = ",".join([self._marker, *labels])
        jobs = _raw(self.batch.list_namespaced_job, self._namespace, label_selector=selector)
        pods = _raw(self.core.list_namespaced_pod, self._namespace, label_selector=self._marker)
        names = {job["metadata"]["uid"]: job["metadata"]["name"] for job in jobs["items"]}
        grouped: dict[str, list[Obj]] = {}
        for pod in pods["items"]:
            owner = names.get(pod["metadata"].get("labels", {}).get(_CONTROLLER_UID_LABEL))
            if owner:
                grouped.setdefault(owner, []).append(pod)
        newest = {owner: pod for owner, group in grouped.items() if (pod := _newest(group))}
        return jobs["items"], newest

    def _kill_all(self) -> list[str]:
        jobs, pods = self._marked([])
        now = datetime.now(UTC)
        ended: list[str] = []
        for job in jobs:
            name = str(job["metadata"]["name"])
            pod = pods.get(name)
            phase = classify(job, pod, now, self.runtime.pending_timeout_seconds).phase
            try:
                if phase is Phase.RUNNING and pod is not None:
                    self._end_running(pod)
                elif phase in {Phase.CREATED, Phase.OVERDUE, Phase.PULL_FAILED}:
                    self._suspend(name)
                else:
                    continue
            except ApiError:
                logger.exception("Cannot stop Job %s for the jobs filesystem reserve", name)
                continue
            # By uid, since agent Job names repeat for every run of a job.
            ended.append(_uid(job))
        return ended

    def _delete(self, name: str, propagation: str = "Foreground") -> None:
        _raw(
            self.batch.delete_namespaced_job,
            name,
            self._namespace,
            propagation_policy=propagation,
        )

    def _gone_within(self, name: str, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                _raw(self.batch.read_namespaced_job, name, self._namespace)
            except ApiError as exc:
                if exc.status == 404:
                    return True
                raise
            time.sleep(0.2)
        return False

    def _delete_until_gone(self, name: str) -> None:
        """Delete the Job and wait for it to go, so its name is free again. A
        Job whose pod has not ended by then is deleted again in the background,
        leaving the pod to the garbage collector, since a pod on a node that
        stopped answering would hold the Job and its name forever."""
        self._delete(name)
        if self._gone_within(name, AGENT_GRACE_SECONDS + _REMOVE_SETTLE_SECONDS):
            return
        try:
            self._delete(name, propagation="Background")
        except ApiError as exc:
            if exc.status != 404:
                raise
        if not self._gone_within(name, _REMOVE_SETTLE_SECONDS):
            raise runtime_error(RuntimeError(f"Job {name} was still being deleted"))

    def _create(self, body: dict[str, Any]) -> dict[str, Any]:
        job = k8s.V1Job.model_validate(body)
        return self._storage.start(
            lambda: _raw(self.batch.create_namespaced_job, self._namespace, job)
        )

    # The Backend operations.

    def create_agent(self, launch: AgentLaunch) -> Created:
        if reference_digest(self.cfg.agent_image) not in self.cfg.agent_image_digests:
            raise image_missing(self.cfg.agent_image)
        aliases = airgap_addresses(launch.egress_allow, ()) if launch.airgapped else {}
        # Random, since a deleted Job's Secret lingers until the collector reaches it.
        secret_name = f"openscientist-environment-{secrets.token_hex(8)}"
        body = _templated(
            lambda: agent_job(
                self.cfg,
                self.runtime,
                launch,
                host_aliases=aliases,
                environment_secret_name=secret_name,
            )
        )
        job = self._create(body)
        name = str(job["metadata"]["name"])
        # Created after the Job, which it names as its owner, so no Secret
        # outlives its run. A pod that starts first waits for it.
        secret = k8s.V1Secret.model_validate(environment_secret(secret_name, launch, job))
        try:
            _raw(self.core.create_namespaced_secret, self._namespace, secret)
        except ApiError:
            try:
                self._delete(name, propagation="Background")
            except ApiError as exc:
                logger.warning("Cannot delete agent Job %s: %s", name, exc.message)
            self._storage.forget(_uid(job))
            raise
        return {"id": name, "short_id": name, "name": name, "status": "created"}

    def run_exec(self, req: ExecRequest) -> ExecOutcome:
        if reference_digest(self.cfg.executor_image) not in self.cfg.executor_image_digests:
            raise image_missing(self.cfg.executor_image)
        job = self._create(_templated(lambda: executor_job(self.cfg, self.runtime, req)))
        name = str(job["metadata"]["name"])
        try:
            _settled_job, pod, observed = self._settled(name, req.timeout_seconds)
            self._storage.raise_if_stopped(_uid(job))
            if observed.ended == ENDED_PENDING_TIMEOUT:
                raise runtime_error(
                    RuntimeError(
                        "the executor was not running after JOBS_PENDING_TIMEOUT_SECONDS, "
                        f"{self.runtime.pending_timeout_seconds} seconds"
                    )
                )
            exit_code = observed.exit_code if observed.phase is Phase.EXITED else None
            return {"stdout": self._log(pod, observed), "exit_code": exit_code}
        finally:
            try:
                self._delete(name)
            except ApiError as exc:
                if exc.status != 404:
                    logger.warning("Cannot delete executor Job %s: %s", name, exc.message)
            self._storage.forget(_uid(job))

    def inspect(self, ref: str) -> State:
        job, _pod, observed, _version = self._observe(ref)
        self._storage.raise_if_stopped(_uid(job))
        if observed.phase is Phase.IMAGE_MISSING:
            raise image_missing(self._image_of(job))
        return {"status": _STATUS[observed.phase], "exit_code": observed.exit_code}

    def stop(self, ref: str, timeout_seconds: int) -> None:
        if timeout_seconds != AGENT_GRACE_SECONDS:
            raise bad_request(
                f"timeout_seconds must be {AGENT_GRACE_SECONDS} on Kubernetes, "
                "the pods' grace period"
            )
        _job, pod, observed, _version = self._observe(ref)
        if observed.phase is Phase.CREATED:
            self._suspend(ref)
        elif observed.phase is Phase.RUNNING and pod is not None:
            self._end_running(pod)
            self._settled(ref, AGENT_GRACE_SECONDS + _SETTLE_SECONDS)

    def remove(self, ref: str) -> None:
        uid = _uid(self._job(ref))
        self._delete_until_gone(ref)
        self._storage.forget(uid)

    def logs(self, ref: str) -> str:
        _job, pod, observed, _version = self._observe(ref)
        return self._log(pod, observed)

    def wait(self, ref: str, timeout_seconds: int) -> WaitOutcome:
        job, _pod, observed = self._settled(ref, timeout_seconds)
        if observed.phase not in {Phase.EXITED, Phase.DEAD}:
            return {"exit_code": None, "timeout": True}
        self._storage.raise_if_stopped(_uid(job))
        return {"exit_code": observed.exit_code, "timeout": False}

    def stats(self, ref: str) -> Stats:
        pod = _newest(self._pods(self._job(ref))["items"])
        if pod is None or pod.get("status", {}).get("phase") != "Running":
            raise not_found()
        metrics = _raw(
            k8s.CustomObjectsApi(self.api).get_namespaced_custom_object,
            "metrics.k8s.io",
            "v1beta1",
            self._namespace,
            "pods",
            pod["metadata"]["name"],
            # Without metrics-server the metrics API is missing or unavailable.
            absent=frozenset({404, 503}),
        )
        return normalised_metrics(metrics, pod)

    def list(self, labels: list[str]) -> list[Entry]:
        jobs, pods = self._marked(labels)
        now = datetime.now(UTC)
        entries: list[Entry] = []
        for job in jobs:
            metadata = job["metadata"]
            name = str(metadata["name"])
            observed = classify(job, pods.get(name), now, self.runtime.pending_timeout_seconds)
            listed = {
                key: str(value)
                for key, value in metadata.get("labels", {}).items()
                if key.startswith("openscientist.")
            }
            run_home = metadata.get("annotations", {}).get(RUN_HOME_ANNOTATION)
            if run_home is not None:
                listed[RUN_HOME_ANNOTATION] = str(run_home)
            entries.append(
                {
                    "id": name,
                    "name": name,
                    "status": _STATUS[observed.phase],
                    "created": str(metadata["creationTimestamp"]),
                    "labels": listed,
                }
            )
        return entries

    def health(self) -> Health:
        try:
            runtime = self._may_create_runs()
        except ApiError:
            runtime = False
        if not runtime:
            return {"runtime": False, "images": {"agent": False, "executor": False}}
        return {
            "runtime": True,
            "images": {
                "agent": reference_digest(self.cfg.agent_image) in self.cfg.agent_image_digests,
                "executor": (
                    reference_digest(self.cfg.executor_image) in self.cfg.executor_image_digests
                ),
            },
        }

    def enforce_storage_reserve(self) -> None:
        self._storage.enforce()

    def close(self) -> None:
        self.api.close()
