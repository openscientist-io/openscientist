"""A research plan, the catalog it was chosen from, and the brief a job carries.

``PlanSpec`` is what OSAI submits and what the owner edits. ``Catalog`` is what
the plan may choose from, recorded when the plan job is created. ``RunBrief`` is
the ``jobs.brief`` of a run launched from a plan.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from openscientist.agent.base import WORKFLOW_CATEGORY
from openscientist.osai.agents import AGENT_PROFILES

logger = logging.getLogger(__name__)

#: A plan holds at most this many runs, so that one plan cannot fill the queue.
MAX_RUNS = 8
#: What ``ck_research_plans_proposed_size`` and ``ck_research_plans_edited_size``
#: allow a stored plan, in bytes of its JSON text.
MAX_PLAN_BYTES = 256 * 1024
#: A run reads the reports of at most this many runs.
MAX_DEPENDENCIES = 8
#: Where a run leaves the files it hands to the runs that build on it, in its
#: job directory. Only regular files directly inside are handed over.
HANDOFF_DIR = "outputs"
MAX_HANDOFF_FILES = 10
MAX_HANDOFF_FILE_BYTES = 20 * 1024 * 1024
#: How much of a finished run's answer is quoted to the runs that build on it. The whole answer is in the run's report.
ANSWER_EXCERPT_CHARS = 1500
#: The longest instructions a role may have, so that a brief that carries them
#: stays far below the size ``ck_jobs_brief_size`` allows.
MAX_INSTRUCTIONS_CHARS = 6000

_Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
_Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=6000)]
#: Words joined by single hyphens, so that "<key>-report.md" and
#: "<key>--<file>" in inputs/ never name the same file for two runs.
_Key = Annotated[str, StringConstraints(max_length=40, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]
_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
_Instructions = Annotated[str, StringConstraints(max_length=MAX_INSTRUCTIONS_CHARS)]


class _Model(BaseModel):
    # A model may add fields of its own, which are dropped and not refused.
    model_config = ConfigDict(extra="ignore")


def _pmid_digits(value: object) -> str:
    """A PMID as its digits, whether it came as 12345, "PMID: 12345" or a link."""
    found = re.search(r"\d{1,10}", str(value)) if value is not None else None
    return found.group() if found else ""


class Reference(_Model):
    pmid: Annotated[str, BeforeValidator(_pmid_digits)] = ""
    title: _Line
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=600)] = ""
    #: Set when the plan is submitted: the job retrieved this paper itself.
    verified: bool = False


_Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=600)]


def _empty_if_none(value: object) -> object:
    return {} if value is None else value


#: Labels of the analysis plan's fields, in the order they are shown.
ANALYSIS_PLAN_LABELS = {
    "primary_outcome": "Primary outcome",
    "comparison": "Comparison",
    "planned_test": "Planned test",
    "controls": "Controls",
    "minimum_effect_or_power": "Minimum effect or power",
}


class AnalysisPlan(_Model):
    """What a data run commits to before it sees a result."""

    primary_outcome: _Note = ""
    #: The groups compared or the contrast estimated.
    comparison: _Note = ""
    planned_test: _Note = ""
    #: The confounders and covariates the analysis handles.
    controls: _Note = ""
    minimum_effect_or_power: _Note = ""

    @property
    def is_empty(self) -> bool:
        return not self.lines()

    def lines(self) -> list[str]:
        """Each field that is filled in, as "Label: value"."""
        values = self.model_dump()
        return [
            f"{label}: {values[name]}"
            for name, label in ANALYSIS_PLAN_LABELS.items()
            if values[name]
        ]


_AnalysisPlanField = Annotated[AnalysisPlan, BeforeValidator(_empty_if_none)]


class RunSpec(_Model):
    """One run of the plan: a discovery job with a role."""

    key: _Key
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=100)]
    agent: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    research_question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=4000)
    ]
    #: What the run must hand over when it ends.
    objective: _Text = ""
    #: Why the plan holds this run.
    rationale: _Text = ""
    skills: list[_Name] = Field(default_factory=list, max_length=12)
    #: None takes the tools of the run's agent.
    tools: list[_Name] | None = Field(default=None, max_length=20)
    mcp_servers: list[_Name] = Field(default_factory=list, max_length=12)
    max_iterations: int = Field(default=5, ge=1)
    #: None takes what the run's agent works with.
    use_hypotheses: bool | None = None
    investigation_mode: Literal["autonomous", "coinvestigate"] = "autonomous"
    #: None gives the uploaded files to an agent that needs them.
    uses_data: bool | None = None
    #: Keys of the runs whose reports this run reads, so it starts after them.
    depends_on: list[_Name] = Field(default_factory=list, max_length=MAX_DEPENDENCIES)
    analysis_plan: _AnalysisPlanField = Field(default_factory=AnalysisPlan)


class PlanSpec(_Model):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=100)]
    #: The goal restated as a question a study can answer.
    research_question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=4000)
    ]
    #: The approach: how the runs together answer the question.
    summary: _Text
    #: What the search found, with PMIDs.
    background: _Text = ""
    references: list[Reference] = Field(default_factory=list, max_length=40)
    hypotheses: list[_Line] = Field(default_factory=list, max_length=12)
    success_criteria: list[_Line] = Field(default_factory=list, max_length=12)
    limitations: list[_Line] = Field(default_factory=list, max_length=12)
    #: What OSAI could not decide and the owner should settle before launching.
    open_questions: list[_Line] = Field(default_factory=list, max_length=12)
    #: ``plan_problems`` holds the runs to the catalog's limit.
    runs: list[RunSpec] = Field(min_length=1, max_length=MAX_RUNS)

    def run(self, key: str) -> RunSpec | None:
        return next((run for run in self.runs if run.key == key), None)


def excerpt(text: str | None, limit: int = ANSWER_EXCERPT_CHARS) -> str:
    """``text`` on one line, cut to ``limit`` characters."""
    line = " ".join((text or "").split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


_InputFile = Annotated[str, StringConstraints(pattern=r"^inputs/[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")]


class RunInput(_Model):
    """A finished run whose report this run reads."""

    run_key: _Key
    title: Annotated[str, StringConstraints(max_length=100)]
    research_question: Annotated[str, StringConstraints(max_length=4000)]
    job_id: str
    #: Where the report is copied to, relative to the job directory.
    file: _InputFile
    #: Files the run handed over besides its report, copied beside it.
    handoff_files: list[_InputFile] = Field(default_factory=list, max_length=MAX_HANDOFF_FILES)
    #: The start of the run's answer, as that run's agent wrote it.
    consensus_answer: Annotated[str, StringConstraints(max_length=ANSWER_EXCERPT_CHARS)] = ""


class CatalogAgent(_Model):
    key: str
    name: str
    summary: str
    #: How the role works, written to the agent that takes it. A catalog stored
    #: before it recorded them takes the built-in role's.
    instructions: _Instructions = ""
    tools: list[str]
    needs_data: bool = False
    needs_inputs: bool = False
    use_hypotheses: bool = False

    @model_validator(mode="after")
    def _built_in_instructions(self) -> Self:
        if not self.instructions and (profile := AGENT_PROFILES.get(self.key)) is not None:
            self.instructions = profile.instructions
        return self


class CatalogSkill(_Model):
    #: ``<category>--<slug>``, the name of the skill's file in a job.
    key: str
    name: str
    category: str
    description: str = ""


class CatalogTool(_Model):
    key: str
    summary: str


class CatalogMcpServer(_Model):
    key: str
    name: str
    summary: str = ""
    tools: list[str] = Field(default_factory=list)
    #: Whether a run can call the server. A server that is only registered is a
    #: recommendation the owner follows up outside the run.
    attached: bool = False


class Limits(_Model):
    max_iterations: int
    max_runs: int = MAX_RUNS


class Catalog(_Model):
    """What a plan may choose from."""

    agents: list[CatalogAgent]
    skills: list[CatalogSkill]
    tools: list[CatalogTool]
    mcp_servers: list[CatalogMcpServer]
    #: Names of the files uploaded with the goal.
    data_files: list[str]
    limits: Limits

    def agent(self, key: str) -> CatalogAgent | None:
        return next((agent for agent in self.agents if agent.key == key), None)


def resolve_plan(plan: PlanSpec, catalog: Catalog) -> PlanSpec:
    """The plan with every run's unset choices taken from its agent, so the
    form shows what the run would get. Every run follows the workflow skills,
    so a run lists only the skills it chose."""
    tool_keys = {tool.key for tool in catalog.tools}
    workflow = {skill.key for skill in catalog.skills if skill.category == WORKFLOW_CATEGORY}
    runs = []
    for run in plan.runs:
        skills = [key for key in run.skills if key not in workflow]
        agent = catalog.agent(run.agent)
        if agent is None:
            runs.append(run.model_copy(update={"skills": skills}))
            continue
        tools = run.tools if run.tools is not None else [t for t in agent.tools if t in tool_keys]
        runs.append(
            run.model_copy(
                update={
                    "skills": skills,
                    "tools": tools,
                    "use_hypotheses": (
                        agent.use_hypotheses if run.use_hypotheses is None else run.use_hypotheses
                    ),
                    "uses_data": (
                        agent.needs_data and bool(catalog.data_files)
                        if run.uses_data is None
                        else run.uses_data
                    ),
                }
            )
        )
    return plan.model_copy(update={"runs": runs})


def agent_names(catalog: Catalog) -> dict[str, str]:
    """The name of each agent a run may name, by key."""
    return {agent.key: agent.name for agent in catalog.agents}


def _dependency_cycle(runs: list[RunSpec]) -> str | None:
    """A run on a dependency cycle, or None when the runs can be ordered."""
    waiting = {run.key: set(run.depends_on) for run in runs}
    while waiting:
        ready = [key for key, needs in waiting.items() if not needs & waiting.keys()]
        if not ready:
            return sorted(waiting)[0]
        for key in ready:
            del waiting[key]
    return None


def _unknown(label: str, chosen: list[str], known: set[str]) -> str | None:
    """What to say about the keys of ``chosen`` the catalog does not hold."""
    unknown = sorted(key for key in chosen if key not in known)
    if not unknown:
        return None
    hints = []
    for key in unknown:
        close = difflib.get_close_matches(key, known, n=3, cutoff=0.6)
        if close:
            hints.append(f'for "{key}" the catalog has {", ".join(close)}')
    hint = f" ({'; '.join(hints)})" if hints else ""
    return f"unknown {label} {', '.join(unknown)}{hint}. Use only the {label} keys of the catalog."


def _run_problems(run: RunSpec, catalog: Catalog, keys: set[str]) -> list[str]:
    where = f'Run "{run.key}"'
    problems: list[str] = []
    agent = catalog.agent(run.agent)
    if agent is None:
        known = ", ".join(a.key for a in catalog.agents)
        problems.append(f'{where}: there is no agent "{run.agent}". Choose one of: {known}.')
    for label, chosen, known_keys in (
        ("skill", run.skills, {skill.key for skill in catalog.skills}),
        ("tool", run.tools or [], {tool.key for tool in catalog.tools}),
        ("MCP server", run.mcp_servers, {server.key for server in catalog.mcp_servers}),
    ):
        if (said := _unknown(label, chosen, known_keys)) is not None:
            problems.append(f"{where}: {said}")
    if run.max_iterations > catalog.limits.max_iterations:
        problems.append(
            f"{where}: asks for {run.max_iterations} iterations and a run may have at most "
            f"{catalog.limits.max_iterations}."
        )
    if run.key in run.depends_on:
        problems.append(f"{where}: depends on itself.")
    missing = [key for key in run.depends_on if key not in keys]
    if missing:
        problems.append(
            f"{where}: depends on {', '.join(sorted(missing))}, which is not a run of this plan."
        )
    if agent is not None and agent.needs_data and not catalog.data_files:
        problems.append(
            f'{where}: the agent "{agent.key}" works on uploaded data, and no file was '
            "uploaded. Choose an agent that works without data."
        )
    elif run.uses_data and not catalog.data_files:
        problems.append(f"{where}: uses the uploaded data, and no file was uploaded.")
    elif agent is not None and agent.needs_data and run.uses_data is False:
        problems.append(
            f'{where}: the agent "{agent.key}" works on uploaded data, so the run must use it.'
        )
    if agent is not None and agent.needs_inputs and not run.depends_on:
        problems.append(
            f'{where}: the agent "{agent.key}" reads the reports of earlier runs, so the '
            "run must depend on at least one."
        )
    return problems


def plan_bytes(plan: PlanSpec) -> int:
    """The bytes the plan takes as the size constraints count them: the stored
    jsonb as text, which has a space after each colon and comma, as
    ``json.dumps`` writes it, and each character outside ASCII as it is."""
    return len(json.dumps(plan.model_dump(mode="json"), ensure_ascii=False).encode())


def _holds_nul(value: object) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_holds_nul(key) or _holds_nul(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_holds_nul(item) for item in value)
    return False


def storage_problems(plan: PlanSpec) -> list[str]:
    """What stops the plan from being stored at all, whatever the catalog."""
    problems = []
    if (size := plan_bytes(plan)) > MAX_PLAN_BYTES:
        problems.append(
            f"The plan takes {-(-size // 1024)} KiB and may take at most "
            f"{MAX_PLAN_BYTES // 1024} KiB. Shorten its longest texts."
        )
    if _holds_nul(plan.model_dump(mode="json")):
        problems.append("The plan holds a NUL character, which cannot be stored. Remove it.")
    return problems


def plan_problems(plan: PlanSpec, catalog: Catalog) -> list[str]:
    """What stops the plan from running against ``catalog``, in words the
    planner and the owner can act on. Empty when the plan is sound."""
    problems: list[str] = []
    keys = [run.key for run in plan.runs]
    duplicates = sorted({key for key in keys if keys.count(key) > 1})
    if duplicates:
        problems.append(f"Run keys must differ, and these repeat: {', '.join(duplicates)}.")
    if len(plan.runs) > catalog.limits.max_runs:
        problems.append(
            f"The plan has {len(plan.runs)} runs and may have at most {catalog.limits.max_runs}."
        )
    problems.extend(storage_problems(plan))
    for run in plan.runs:
        problems.extend(_run_problems(run, catalog, set(keys)))
    if not duplicates and (cycle := _dependency_cycle(plan.runs)) is not None:
        problems.append(
            f'The runs depend on each other in a circle that includes "{cycle}", so none of '
            "them could start."
        )
    return problems


def _built_in_name(key: str) -> str:
    """The name of a built-in role, or the key of one this version does not know."""
    profile = AGENT_PROFILES.get(key)
    return profile.name if profile is not None else key


class SiblingRun(_Model):
    key: str
    title: str
    agent: str
    agent_name: str = ""

    @model_validator(mode="after")
    def _name_of_built_in(self) -> Self:
        self.agent_name = self.agent_name or _built_in_name(self.agent)
        return self


class RunBrief(_Model):
    """``jobs.brief`` of a run launched from a plan: its role in the plan."""

    plan_title: str
    plan_question: str
    run_key: str
    run_title: str
    agent: str
    #: The role's name and instructions as the catalog had them at launch, so
    #: that the run keeps its role across releases. A brief stored before they
    #: were recorded takes the built-in role's.
    agent_name: str = ""
    instructions: _Instructions = ""
    objective: str = ""
    analysis_plan: _AnalysisPlanField = Field(default_factory=AnalysisPlan)
    #: The plan's own lists, with the bounds of a ``PlanSpec``, so that three
    #: lists of at most 12 lines of 300 characters stay far below the size
    #: ``ck_jobs_brief_size`` allows.
    hypotheses: list[_Line] = Field(default_factory=list, max_length=12)
    success_criteria: list[_Line] = Field(default_factory=list, max_length=12)
    limitations: list[_Line] = Field(default_factory=list, max_length=12)
    skills: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    #: Names of the servers the plan recommends that a run cannot call.
    recommended_mcp_servers: list[str] = Field(default_factory=list)
    inputs: list[RunInput] = Field(default_factory=list)
    siblings: list[SiblingRun] = Field(default_factory=list)

    @model_validator(mode="after")
    def _built_in_role(self) -> Self:
        profile = AGENT_PROFILES.get(self.agent)
        self.agent_name = self.agent_name or _built_in_name(self.agent)
        if not self.instructions and profile is not None:
            self.instructions = profile.instructions
        return self


def read_brief[M: BaseModel](model: type[M], stored: object) -> M | None:
    """A job's stored brief, or None when it has none or it no longer reads,
    so that the job still runs, as a plain one."""
    if not stored:
        return None
    try:
        return model.model_validate(stored)
    except ValidationError as error:
        logger.warning("Ignoring an unreadable %s: %d errors", model.__name__, error.error_count())
        return None
