"""The container runtime behind the API, and the values its operations return."""

from __future__ import annotations

from typing import Protocol, TypedDict

from openscientist_launcher.config import KubernetesRuntime, LauncherConfig
from openscientist_launcher.downloads import Downloads
from openscientist_launcher.validation import AgentLaunch, ExecRequest

LONG_CALL_THREADS = 64


class Health(TypedDict):
    runtime: bool
    images: dict[str, bool]


class Created(TypedDict):
    id: str
    short_id: str
    name: str
    status: str


class State(TypedDict):
    """``status`` is one of ``created``, ``running``, ``exited`` and ``dead``."""

    status: str
    exit_code: int | None


class WaitOutcome(TypedDict):
    exit_code: int | None
    timeout: bool


class ExecOutcome(TypedDict):
    stdout: str
    exit_code: int | None


class Stats(TypedDict):
    cpu_percent: float
    memory_bytes: int
    memory_limit_bytes: int


class Entry(TypedDict):
    id: str
    name: str
    status: str
    created: str
    labels: dict[str, str]


class Backend(Protocol):
    """Every operation acts only on containers carrying the launcher's marker.

    Any other ref raises the uniform ``not_found``, and runtime failures raise
    the other ``errors`` constructors. ``downloads`` is None where the backend
    cannot download catalog entries.
    """

    downloads: Downloads | None

    def configuration_problem(self) -> str | None:
        """Why the launcher must not start against this runtime, or None."""

    def health(self) -> Health: ...

    def create_agent(self, launch: AgentLaunch) -> Created: ...

    def run_exec(self, req: ExecRequest) -> ExecOutcome:
        """Run one executor to its end or its timeout, then remove it."""

    def inspect(self, ref: str) -> State: ...

    def stop(self, ref: str, timeout_seconds: int) -> None: ...

    def remove(self, ref: str) -> None: ...

    def logs(self, ref: str) -> str: ...

    def wait(self, ref: str, timeout_seconds: int) -> WaitOutcome: ...

    def stats(self, ref: str) -> Stats: ...

    def list(self, labels: list[str]) -> list[Entry]:
        """Marked containers carrying every label, AND-combined."""

    def enforce_storage_reserve(self) -> None: ...

    def close(self) -> None: ...


def make_backend(cfg: LauncherConfig) -> Backend:
    """The backend ``LAUNCHER_BACKEND`` names."""
    if isinstance(cfg.runtime, KubernetesRuntime):
        from openscientist_launcher.kubernetes_backend import KubernetesBackend

        return KubernetesBackend(cfg, cfg.runtime)
    from openscientist_launcher.docker_backend import DockerBackend

    return DockerBackend(cfg, cfg.runtime)
