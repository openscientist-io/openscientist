"""Generic agent base parameterised over the provider family it can drive.

The provider parameter is enforced by mypy at check-time, so an agent
cannot be constructed with a mismatched provider.
"""

from __future__ import annotations

import abc
import asyncio
import enum
import inspect
import json
import logging
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from openscientist.agent.mcp_specs import McpServerSpec
from openscientist.agent.skills import RUN_SKILL_CATEGORIES, RUN_SKILLS_FILE, render_skill_md
from openscientist.database.models import Skill
from openscientist.models import ModelProfile
from openscientist.providers.base import Provider
from openscientist.transcript import TranscriptEntry

if TYPE_CHECKING:
    from openscientist.prompts.common import BackendFragments
    from openscientist.settings import Settings

__all__ = [
    "AbstractAgent",
    "AgentBackend",
    "AgentConfig",
    "IterationResult",
    "TokenUsage",
    "TranscriptEntry",
]

logger = logging.getLogger(__name__)


class AgentBackend(enum.Enum):
    """The coding-agent runtime (harness) that drives a job.

    The string values are stable and persisted, so they must not change.
    """

    CLAUDE_CODE = "claude_code"
    CODEX = "codex"
    OMP = "omp"


@dataclass
class TokenUsage:
    """The token buckets of one model call, as the wire reported them.

    The fields are non-overlapping, so the cost function can rate each field
    without double-counting. Hierarchical wire counts, where one field folds
    a sub-count into another (e.g. OpenAI's ``cached_input_tokens`` inside
    ``input_tokens``), must be subtracted before populating this.
    """

    input_tokens: int = 0
    """Fresh, uncached input tokens."""

    output_tokens: int = 0
    """Visible (non-reasoning) output tokens."""

    cache_write_tokens: int = 0
    """Tokens written to a short-lived (five-minute) prompt cache, plus any write
    the provider does not attribute to a tier. Anthropic only."""

    cache_write_1h_tokens: int = 0
    """Tokens written to a one-hour prompt cache, which Anthropic bills at twice
    the input rate against 1.25x for five minutes. Split out because the rates
    differ, and disjoint from ``cache_write_tokens`` rather than a subset of it."""

    cache_read_tokens: int = 0
    """Tokens served from a provider-side prompt cache."""

    reasoning_tokens: int = 0
    """Internal reasoning tokens (o-series; Anthropic extended thinking)."""


class TurnOutcome(enum.Enum):
    """Outcome of one agent turn, for the orchestrator to interpret.

    ``TIMED_OUT`` is a wall-clock cut (work before it is already persisted via
    tools), so the loop may advance rather than fail. Cancellation propagates
    as an exception, never a turn result.
    """

    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


@dataclass(frozen=True)
class IterationResult:
    """Result of a single agent iteration."""

    outcome: TurnOutcome
    output: str
    tool_calls: int
    transcript: list[TranscriptEntry]
    error: str = ""

    @property
    def success(self) -> bool:
        """True only for a normally completed turn."""
        return self.outcome is TurnOutcome.COMPLETED


@dataclass(frozen=True)
class AgentConfig:
    """Backend-agnostic agent configuration."""

    job_dir: Path
    data_file: Path | None = None
    system_prompt: str | None = None
    chat: bool = False
    use_hypotheses: bool = False
    data_files: tuple[Path, ...] = ()
    mcp_servers: tuple[McpServerSpec, ...] = ()
    # Per-run model override, honored by the Claude path and ignored by codex,
    # which sources its model from the provider.
    model_override: str | None = None
    # Per-invocation env for the tools subprocess, threaded here instead of
    # global os.environ so concurrent chats cannot leak one job's exec token.
    tool_server_env: Mapping[str, str] = field(default_factory=dict)


def _resolve_bin(env_name: str, binary: str) -> str:
    """The harness binary. The env override wins, then ``PATH``, then the
    literal name so a missing binary still names itself in the failure."""
    override = os.environ.get(env_name)
    if override:
        return override
    return shutil.which(binary) or binary


class AbstractAgent[P: Provider](abc.ABC):
    """Agent runtime parameterised over the provider family it accepts.

    Backend-divergent behavior lives in the abstract members below, and
    ``backend`` is enforced in ``__init_subclass__``.
    """

    #: The backend identity this agent implements. Concrete subclasses MUST set
    #: it, and ``__init_subclass__`` enforces it because abc cannot.
    backend: ClassVar[AgentBackend]

    #: The tool this backend uses to create or overwrite a file. Named verbatim
    #: in report prompts so the model knows which tool to call. Enforced like
    #: ``backend``.
    file_write_tool: ClassVar[str]

    #: Human-facing harness label for the UI. Enforced like ``backend``.
    display_name: ClassVar[str]

    #: Job-relative directory this backend materialises skills into. None
    #: disables skill materialisation.
    skills_subdir: ClassVar[str | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Only concrete subclasses must declare these. An intermediate abstract
        # subclass may legitimately leave them unset.
        if inspect.isabstract(cls):
            return
        if not isinstance(getattr(cls, "backend", None), AgentBackend):
            raise TypeError(
                f"{cls.__name__} must set `backend: ClassVar[AgentBackend]` "
                "to an AgentBackend member."
            )
        if not getattr(cls, "file_write_tool", None) or not isinstance(cls.file_write_tool, str):
            raise TypeError(
                f"{cls.__name__} must set `file_write_tool: ClassVar[str]` "
                "to the backend's file-writing tool name."
            )
        if not getattr(cls, "display_name", None) or not isinstance(cls.display_name, str):
            raise TypeError(
                f"{cls.__name__} must set `display_name: ClassVar[str]` "
                "to the backend's human-facing label."
            )

    def __init__(self, config: AgentConfig, provider: P) -> None:
        self._config = config
        self._provider = provider
        self._model_profile: ModelProfile | None = None

    async def warm_model_profile(self) -> None:
        """Resolve and cache this run's model profile once, in a thread (the
        provider's resolution may do blocking I/O, e.g. the Ollama probe)."""
        self._model_profile = await asyncio.to_thread(self._provider.model_profile)

    @property
    def model_profile(self) -> ModelProfile:
        """This run's model profile, resolved once and cached. Resolves
        synchronously as a fallback if accessed before ``warm_model_profile``."""
        if self._model_profile is None:
            self._model_profile = self._provider.model_profile()
        return self._model_profile

    @property
    def config(self) -> AgentConfig:
        return self._config

    @property
    def provider(self) -> P:
        return self._provider

    @abc.abstractmethod
    async def run_iteration(
        self, prompt: str, *, reset_session: bool = False
    ) -> IterationResult: ...

    @abc.abstractmethod
    async def shutdown(self) -> None: ...

    def timed_out_result(self) -> IterationResult:
        """A turn cut at the wall-clock bound. The fields stay empty because the
        work before the cut is already persisted via tools."""
        return IterationResult(
            outcome=TurnOutcome.TIMED_OUT, output="", tool_calls=0, transcript=[], error=""
        )

    def failed_result(self, error: Exception | str) -> IterationResult:
        """A failed turn. ``error`` may be the exception or a prebuilt message."""
        return IterationResult(
            outcome=TurnOutcome.FAILED, output="", tool_calls=0, transcript=[], error=str(error)
        )

    # ----- prompt vocabulary (single substitution path) -----

    @classmethod
    @abc.abstractmethod
    def prompt_fragments(cls) -> BackendFragments:
        """Backend-divergent prompt fragments. Every prompt this backend produces
        flows through them, so its prompts cannot diverge."""

    @classmethod
    def system_prompt(cls) -> str:
        """The concise system prompt for this backend."""
        from openscientist.prompts.common import build_system_prompt

        return build_system_prompt(cls.prompt_fragments())

    @classmethod
    def job_doc(cls, *, use_hypotheses: bool = False, phenix_available: bool = False) -> str:
        """The full per-job instruction doc for this backend."""
        from openscientist.prompts.common import build_job_doc

        return build_job_doc(
            use_hypotheses=use_hypotheses,
            phenix_available=phenix_available,
            frags=cls.prompt_fragments(),
        )

    @classmethod
    def chat_doc(cls) -> str:
        """The in-page-chat guidance for this backend (fragments substituted)."""
        from openscientist.prompts.common import render_chat_context

        return render_chat_context(cls.prompt_fragments())

    @classmethod
    def discovery_system_prompt(
        cls, *, use_hypotheses: bool = False, phenix_available: bool = False
    ) -> str:
        """The system prompt this backend uses for a discovery run. The default is the
        full ``job_doc``, which the harness delivers via its job file (``AGENTS.md``
        for codex). Claude overrides it with the concise ``system_prompt``, because
        its rich doc is written into ``.claude/`` separately."""
        return cls.job_doc(use_hypotheses=use_hypotheses, phenix_available=phenix_available)

    # ----- per-job side effects (run where the agent instance lives) -----

    async def prepare_job_workspace(self, *, use_hypotheses: bool = False) -> None:
        """Materialise the per-job workspace (enabled skills in this backend's
        layout). Backends needing a job doc or MCP config override and call
        ``super()``."""
        if self.skills_subdir is None:
            return
        from openscientist.database.session import async_session_local
        from openscientist.prompts import get_enabled_skills

        skills_root = self._config.job_dir / self.skills_subdir
        self._write_run_skills(skills_root)
        try:
            async with async_session_local() as session:
                skills = await get_enabled_skills(session)
        except Exception as e:
            logger.warning("Failed to load enabled skills: %s", e)
            return
        if not skills:
            logger.info("No enabled skills to write")
            return
        try:
            for skill in skills:
                self._write_skill(skills_root, skill)
            logger.info("Wrote %d skill files to %s", len(skills), skills_root)
        except Exception as e:
            logger.warning("Failed to write skills to %s: %s", skills_root, e)

    def _write_run_skills(self, skills_root: Path) -> None:
        """Replace the dataset and earlier-job skills in ``skills_root`` with
        the ones the web wrote for this run, which mounts exactly those."""
        if skills_root.is_dir():
            for category in RUN_SKILL_CATEGORIES:
                for stale in skills_root.glob(f"{category}--*"):
                    if stale.is_dir():
                        shutil.rmtree(stale)
                    else:
                        stale.unlink()
        path = self._config.job_dir / RUN_SKILLS_FILE
        if not path.is_file():
            return
        entries = json.loads(path.read_text(encoding="utf-8"))
        for entry in entries:
            self._write_skill(
                skills_root,
                Skill(
                    category=entry["category"],
                    slug=entry["slug"],
                    name=entry["name"],
                    description=entry["description"],
                    content=entry["content"],
                ),
            )
        logger.info("Wrote %d dataset and earlier-job skills to %s", len(entries), skills_root)

    def _write_skill(self, skills_root: Path, skill: Skill) -> None:
        """Write one skill as ``<skills_root>/<name>/SKILL.md``, the Agent Skills layout
        every backend discovers."""
        from openscientist.prompts.common import apply_mcp_tool_prefix

        skill_dir = skills_root / f"{skill.category}--{skill.slug}"
        if skill_dir.is_dir():
            shutil.rmtree(skill_dir)
        skill_dir.mkdir(parents=True)
        fragments = self.prompt_fragments()
        # Skill bodies name MCP tools bare like the rest of the prompts, so a
        # backend that namespaces them needs the same rewrite. No-op for backends
        # with an empty prefix, which is Claude and codex.
        body = apply_mcp_tool_prefix(render_skill_md(skill), fragments)
        (skill_dir / "SKILL.md").write_text(body, encoding="utf-8")
        # A skill built outside the database, such as a dataset's, has no files.
        for relative, text in (skill.files or {}).items():
            path = skill_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.suffix == ".md":
                text = apply_mcp_tool_prefix(text, fragments)
            path.write_text(text, encoding="utf-8")

    def _job_dir(self) -> Path:
        """The absolute job dir. A relative one such as ``jobs/<id>`` would be
        resolved against the harness's own working dir and doubled."""
        return self._config.job_dir.resolve()

    def _run_home(self) -> Path:
        """The home of this container run, from the launcher's env when the
        launcher mounted a home outside the job directory, else the home
        inside the job directory."""
        # Imported at call time, since the job_container package reaches this
        # module through its own imports and a top-level one would cycle.
        from openscientist.job_container.run_home import RUN_HOME_ENV

        override = os.environ.get(RUN_HOME_ENV)
        if override:
            return Path(override)
        return self._job_dir() / str(self.RUN_HOME)

    def _subprocess_env(
        self, job_dir: Path, container_env: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """The full environment for a child process. Passing an env dict replaces the
        inherited environment, so this must carry the whole parent env, then the
        provider's container env when given, then the per-job overlay, which wins."""
        env = dict(os.environ)
        if container_env:
            env.update(container_env)
        env.update(self._job_env_overlay(job_dir))
        return env

    def _job_env_overlay(self, job_dir: Path) -> dict[str, str]:
        """Per-job ``OPENSCIENTIST_*`` env for the tools subprocess. Each backend
        passes its own ``job_dir`` so it controls path resolution."""
        config = self._config
        env: dict[str, str] = {
            "OPENSCIENTIST_JOB_ID": job_dir.name,
            "OPENSCIENTIST_JOB_DIR": str(job_dir),
            "OPENSCIENTIST_USE_HYPOTHESES": "1" if config.use_hypotheses else "0",
        }
        if config.data_file is not None:
            env["OPENSCIENTIST_DATA_FILE"] = str(config.data_file)
        if config.data_files:
            env["OPENSCIENTIST_DATA_FILES"] = os.pathsep.join(str(p) for p in config.data_files)
        env.update(config.tool_server_env)
        return env

    def apply_runtime_environment(self) -> None:
        """Process env this backend needs before running. Default no-op (Claude
        sets auth/routing flags)."""
        return None

    @classmethod
    def chat_system_prompt(cls, base_system_prompt: str) -> str:
        """The in-page chat system prompt, including the chat guidance."""
        return f"{base_system_prompt}\n\n{cls.chat_doc()}"

    @classmethod
    def chat_model_override(cls) -> str | None:
        """Per-run model override for in-page chat. Default: no override."""
        return None

    #: The name of the harness home inside the job directory, or None. A
    #: launcher run mounts a home of its own outside the job directory.
    RUN_HOME: ClassVar[str | None] = None

    @classmethod
    def provision_run_home(cls, settings: Settings, home: Path) -> None:
        """Put what the harness needs at start, such as the operator's login, into
        ``home``, the home of one container run. Runs in the web process before the
        container launches, hence a classmethod. Default no-op."""
        return None
