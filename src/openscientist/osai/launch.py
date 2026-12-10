"""Turning a goal into a plan job, and a plan's runs into jobs.

Everything here runs in the web process for the plan's owner. A report or a
hand-off file of another job is read through ``job_files``, because a job
directory is writable by that job's agent and the web must follow no link in it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select

from openscientist.admin_settings import current_admin_settings
from openscientist.artifact_packager import INPUTS_DIR
from openscientist.database.models import Job, JobDataFile
from openscientist.database.session import thread_safe_user_session
from openscientist.exceptions import BudgetExceededError, IterationLimitError
from openscientist.job.repository import get_job
from openscientist.job.types import JobInfo, JobKind, JobStatus
from openscientist.job_files import list_job_files, read_job_file_bytes
from openscientist.job_manager import JobManager
from openscientist.osai.catalog import build_catalog
from openscientist.osai.plan import (
    HANDOFF_DIR,
    MAX_HANDOFF_FILE_BYTES,
    MAX_HANDOFF_FILES,
    AnalysisPlan,
    Catalog,
    PlanSpec,
    RunBrief,
    RunInput,
    RunSpec,
    SiblingRun,
    excerpt,
    plan_problems,
    read_brief,
    resolve_plan,
)
from openscientist.osai.store import StoredPlan, jobs_under_plan, load_plan, save_edited_plan

logger = logging.getLogger(__name__)

REPORT_FILE = "final_report.md"
#: A report larger than this is not handed to another run.
MAX_REPORT_BYTES = 5 * 1024 * 1024
#: The most bytes of hand-off files one launch copies, over every run it builds on.
MAX_HANDOFF_BYTES = 100 * 1024 * 1024

_NOT_CREATED = (
    "The job could not be created. Try again, and tell an administrator if it keeps failing."
)

_HANDOFF_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class LaunchError(Exception):
    """Why a plan or a run was not started or saved, in words for the owner."""

    def __init__(self, message: str, problems: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.problems = list(problems)


@dataclass(frozen=True)
class RunJobs:
    """The jobs launched for one run of a plan, oldest first."""

    jobs: tuple[Job, ...] = ()

    @property
    def latest(self) -> Job | None:
        return self.jobs[-1] if self.jobs else None

    @property
    def active(self) -> Job | None:
        return next(
            (job for job in reversed(self.jobs) if job.status in JobManager.ACTIVE_STATUSES), None
        )

    @property
    def under_way(self) -> bool:
        return self.active is not None

    @property
    def completed(self) -> Job | None:
        """The run's most recent finished job, whose report later runs read.
        None while the run is being run again, so that they wait for the new one."""
        if self.under_way:
            return None
        return next((job for job in reversed(self.jobs) if job.status == JobStatus.COMPLETED), None)


@dataclass(frozen=True)
class PlanJobs:
    """The jobs under a plan job, as their reader may see them, by run key."""

    runs: dict[str, RunJobs]

    def of(self, run_key: str) -> RunJobs:
        return self.runs.get(run_key, RunJobs())


@dataclass
class LaunchBatch:
    started: list[JobInfo] = field(default_factory=list)
    #: Why a ready run was not started, by run key.
    refused: dict[str, str] = field(default_factory=dict)


def run_key_of(job: Job) -> str | None:
    """The key of the run a job was launched for."""
    brief = job.brief if job.kind == JobKind.DISCOVERY else None
    key = brief.get("run_key") if isinstance(brief, dict) else None
    return key if isinstance(key, str) else None


def group_jobs(children: Iterable[Job]) -> PlanJobs:
    """The jobs under a plan job, by the run each was launched for."""
    runs: dict[str, list[Job]] = {}
    for job in children:
        if (key := run_key_of(job)) is not None:
            runs.setdefault(key, []).append(job)
    return PlanJobs(runs={key: RunJobs(tuple(jobs)) for key, jobs in runs.items()})


async def plan_jobs(plan_job_id: UUID, user_id: UUID) -> PlanJobs:
    return group_jobs(await jobs_under_plan(plan_job_id, user_id))


def is_ready(run: RunSpec, plan: PlanSpec, jobs: PlanJobs) -> bool:
    """Whether the run was never launched and every run it builds on has finished."""
    if jobs.of(run.key).jobs:
        return False
    return all(jobs.of(key).completed is not None for key in run.depends_on)


#: How a run stands, in the order a summary lists them.
RUN_KINDS = ("finished", "under way", "ready", "waiting", "blocked", "failed")


@dataclass(frozen=True)
class RunState:
    """Where a run of the plan stands, for its card."""

    label: str
    can_launch: bool
    #: "Launch" for a run never launched, "Run again" for one that was.
    action: str
    #: One of ``RUN_KINDS``.
    kind: str = "ready"
    #: The job waiting for the owner's feedback, whose page takes it.
    feedback_job_id: UUID | None = None


@dataclass(frozen=True)
class PlanSummary:
    """How many runs of a plan stand each way."""

    finished: int = 0
    under_way: int = 0
    ready: int = 0
    waiting: int = 0
    blocked: int = 0
    failed: int = 0

    @property
    def text(self) -> str:
        counts = (
            self.finished,
            self.under_way,
            self.ready,
            self.waiting,
            self.blocked,
            self.failed,
        )
        return ", ".join(f"{n} {kind}" for n, kind in zip(counts, RUN_KINDS, strict=True) if n)


def _ended_badly(run_jobs: RunJobs) -> str | None:
    """How a run's latest job ended, when it failed or was cancelled."""
    latest = run_jobs.latest
    if latest is None:
        return None
    return {JobStatus.FAILED: "failed", JobStatus.CANCELLED: "was cancelled"}.get(
        JobStatus(latest.status)
    )


def _ended_without_report(run_jobs: RunJobs) -> str | None:
    """How a run's latest job ended, when it failed or was cancelled and no
    job of the run is under way or finished."""
    if run_jobs.active is not None or run_jobs.completed is not None:
        return None
    return _ended_badly(run_jobs)


def run_state(run: RunSpec, plan: PlanSpec, jobs: PlanJobs) -> RunState:
    run_jobs = jobs.of(run.key)
    action = "Run again" if run_jobs.jobs else "Launch"
    if (active := run_jobs.active) is not None:
        if active.status == JobStatus.AWAITING_FEEDBACK:
            return RunState(
                "Waiting for your feedback", False, action, "under way", feedback_job_id=active.id
            )
        return RunState(
            f"Under way ({JobStatus(active.status).value.replace('_', ' ')})",
            False,
            action,
            "under way",
        )
    blocked: list[str] = []
    waiting: list[str] = []
    for key in run.depends_on:
        needed = plan.run(key)
        if needed is None or jobs.of(key).completed is not None:
            continue
        if (ended := _ended_without_report(jobs.of(key))) is not None:
            blocked.append(f"{needed.title} {ended}")
        else:
            waiting.append(needed.title)
    if blocked:
        again = "it" if len(blocked) == 1 else "them"
        return RunState(
            f"Blocked: {' and '.join(blocked)}. Run {again} again.", False, action, "blocked"
        )
    if waiting:
        return RunState(f"Waits for {', '.join(waiting)}", False, action, "waiting")
    latest = run_jobs.latest
    if latest is None:
        return RunState("Ready to launch", True, action, "ready")
    if latest.status == JobStatus.COMPLETED:
        return RunState("Finished", True, action, "finished")
    return RunState(f"Last job {JobStatus(latest.status).value}", True, action, "failed")


def summarize_plan(plan: PlanSpec, jobs: PlanJobs) -> PlanSummary:
    kinds = Counter(run_state(run, plan, jobs).kind for run in plan.runs)
    return PlanSummary(**{kind.replace(" ", "_"): kinds[kind] for kind in RUN_KINDS})


@dataclass(frozen=True)
class PlanCommitment:
    """The runs of a plan never launched, and the iterations they ask for."""

    runs: int
    iterations: int

    @property
    def text(self) -> str:
        if not self.runs:
            return ""
        noun = "run" if self.runs == 1 else "runs"
        return f"{self.runs} {noun} to launch, {self.iterations} iterations in all"


def plan_commitment(plan: PlanSpec, jobs: PlanJobs) -> PlanCommitment:
    unlaunched = [run for run in plan.runs if not jobs.of(run.key).jobs]
    return PlanCommitment(len(unlaunched), sum(run.max_iterations for run in unlaunched))


def finished_runs(plan: PlanSpec, jobs: PlanJobs) -> dict[str, str]:
    """The runs a new run can build on, key to title: the plan's runs that
    have a finished job."""
    return {run.key: run.title for run in plan.runs if jobs.of(run.key).completed}


def draft_run(
    *,
    agent: str,
    title: str,
    research_question: str,
    plan: PlanSpec,
    catalog: Catalog,
    jobs: PlanJobs,
    depends_on: list[str] | None = None,
) -> RunSpec:
    """A new run for the owner to add to the plan, with the agent's defaults.

    Raises:
        LaunchError: The title or question does not fit a run.
    """
    try:
        run = RunSpec(
            key=free_run_key(title, plan, jobs),
            title=title,
            agent=agent,
            research_question=research_question,
            depends_on=depends_on or [],
            max_iterations=min(5, catalog.limits.max_iterations),
        )
    except ValidationError as error:
        raise LaunchError(
            "The run cannot be added as it is.",
            [
                f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
                for item in error.errors()
            ],
        ) from error
    with_run = plan.model_copy(update={"runs": [*plan.runs, run]})
    return resolve_plan(with_run, catalog).runs[-1]


def free_run_key(base: str, plan: PlanSpec, jobs: PlanJobs) -> str:
    """A run key no run of the plan or launched job has."""
    taken = {run.key for run in plan.runs} | jobs.runs.keys()
    stem = re.sub(r"[^a-z0-9]+", "-", base.lower())[:32].strip("-") or "run"
    key, number = stem, 1
    while key in taken:
        number += 1
        key = f"{stem}-{number}"
    return key


async def _owned_plan(plan_job_id: UUID, user_id: UUID) -> Job:
    job = await get_job(str(plan_job_id), user_id=user_id)
    if job is None or job.kind != JobKind.PLAN or job.owner_id != user_id:
        raise LaunchError("Only the owner of a research plan can change or launch it.")
    return job


async def _live_catalog(user_id: UUID, stored: Catalog) -> Catalog:
    """What the deployment offers now, with the uploads the plan was made
    for. A skill disabled or a cap lowered since the plan was made counts
    from the next save or launch."""
    async with thread_safe_user_session(user_id) as session:
        return await build_catalog(session, stored.data_files)


def _sound(plan: PlanSpec, catalog: Catalog) -> PlanSpec:
    resolved = resolve_plan(plan, catalog)
    problems = plan_problems(resolved, catalog)
    if problems:
        raise LaunchError("The plan has problems to fix first.", problems)
    return resolved


def _marked(plan: PlanSpec, proposed: PlanSpec | None) -> PlanSpec:
    """``plan`` with each reference marked retrieved only when OSAI's proposal
    has its PMID marked so, whatever the owner's save says."""
    retrieved = (
        {ref.pmid for ref in proposed.references if ref.pmid and ref.verified}
        if proposed is not None
        else set()
    )
    return plan.model_copy(
        update={
            "references": [
                ref.model_copy(update={"verified": bool(ref.pmid) and ref.pmid in retrieved})
                for ref in plan.references
            ]
        }
    )


def _registered(stored: StoredPlan, launched: dict[str, RunJobs]) -> dict[str, AnalysisPlan]:
    """The analysis plan each launched run was registered with: the one in
    the brief of its latest job, which is never rewritten, or else the one in
    the plan as it stands."""
    current = stored.current
    registered: dict[str, AnalysisPlan] = {}
    for key, jobs in launched.items():
        latest = jobs.latest
        brief = read_brief(RunBrief, latest.brief) if latest is not None else None
        if brief is not None:
            registered[key] = brief.analysis_plan
        elif current is not None and (spec := current.run(key)) is not None:
            registered[key] = spec.analysis_plan
    return registered


def _reanalysed(registered: dict[str, AnalysisPlan], plan: PlanSpec | None) -> list[str]:
    """The launched runs whose analysis plan ``plan`` changes. A launched run's
    job is told that its analysis plan was registered before any result, so
    the plan it was launched with stays."""
    if plan is None:
        return []
    return sorted(
        key
        for key, before in registered.items()
        if (after := plan.run(key)) is not None and before != after.analysis_plan
    )


async def save_plan(
    job_manager: JobManager,
    plan_job_id: UUID,
    user_id: UUID,
    plan: PlanSpec | None,
    *,
    version: datetime,
) -> datetime:
    """Store the owner's version of the plan, or with None go back to OSAI's
    proposal. Returns the plan's new version.

    It waits for a launch under way, which reads the plan and then creates
    jobs from it: a save in between could remove or change a run that the
    launch then starts as it was.

    Raises:
        LaunchError: The plan has problems, or it changed since ``version``.
    """
    lock = job_manager.plan_lock(str(plan_job_id))
    async with lock:
        job = await _owned_plan(plan_job_id, user_id)
        if job.status != JobStatus.COMPLETED:
            raise LaunchError("The plan can be edited once OSAI has finished it.")
        stored = await load_plan(plan_job_id, user_id)
        if stored is None:
            raise LaunchError("This job has no research plan.")
        if plan is not None:
            plan = _marked(
                _sound(plan, await _live_catalog(user_id, stored.catalog)), stored.proposed
            )
        # A run key names the jobs launched for it, so a launched run stays in the
        # plan: its report is what later runs build on.
        launched = (await plan_jobs(plan_job_id, user_id)).runs
        titles = {run.key: run.title for run in stored.current.runs} if stored.current else {}
        reanalysed = _reanalysed(_registered(stored, launched), plan or stored.proposed)
        if plan is None:
            proposed = stored.proposed
            if any(proposed is None or proposed.run(key) is None for key in launched):
                raise LaunchError(
                    "OSAI's proposal leaves out runs that were launched, so the plan cannot go back to it."
                )
            if reanalysed:
                raise LaunchError(
                    "OSAI's proposal changes the analysis plan of runs that were launched, so the "
                    "plan cannot go back to it."
                )
        elif dropped := sorted(key for key in launched if plan.run(key) is None):
            raise LaunchError(
                "The plan has problems to fix first.",
                [
                    f'The run "{titles.get(key, key)}" was launched, so it stays in the plan.'
                    for key in dropped
                ],
            )
        elif reanalysed:
            raise LaunchError(
                "The plan has problems to fix first.",
                [
                    f'The run "{titles.get(key, key)}" was launched, so its analysis plan stays '
                    "as it was registered."
                    for key in reanalysed
                ],
            )
        saved = await save_edited_plan(plan_job_id, user_id, plan, version=version)
        if saved is None:
            raise LaunchError("The plan changed since this page loaded it. Reload the page.")
        return saved


async def _data_files(job_id: UUID, user_id: UUID, jobs_dir: Path) -> list[Path]:
    """The uploads of a plan job. Its ``data/`` is read-only to every agent,
    and the names come from the database, so these paths are safe to copy."""
    async with thread_safe_user_session(user_id) as session:
        names = (
            (
                await session.execute(
                    select(JobDataFile.filename)
                    .where(JobDataFile.job_id == job_id)
                    .order_by(JobDataFile.created_at, JobDataFile.id)
                )
            )
            .scalars()
            .all()
        )
    return [jobs_dir / str(job_id) / "data" / Path(name).name for name in names]


def _hand_over(
    source: Job, run_key: str, jobs_dir: Path, file_budget: int
) -> tuple[RunInput, dict[str, bytes]]:
    """What a job that builds on ``source`` receives: its report, and the files
    it left in its hand-off directory, up to ``file_budget`` bytes of them.
    Blocking: it reads the files."""
    brief = read_brief(RunBrief, source.brief)
    title = brief.run_title if brief is not None else source.short_title or run_key
    source_dir = jobs_dir / str(source.id)
    report = read_job_file_bytes(source_dir, REPORT_FILE, max_size=MAX_REPORT_BYTES)
    if report is None:
        raise LaunchError(
            f'The report of the run "{title}" cannot be read, so nothing can build on it.'
        )
    report_name = f"{run_key}-report.md"
    files = {report_name: report}
    handed: list[str] = []
    for name in list_job_files(source_dir, HANDOFF_DIR) if file_budget > 0 else []:
        if len(handed) == MAX_HANDOFF_FILES:
            logger.warning("Job %s hands over more files than a run receives", source.id)
            break
        if not _HANDOFF_NAME.fullmatch(name):
            continue
        content = read_job_file_bytes(
            source_dir,
            f"{HANDOFF_DIR}/{name}",
            max_size=min(MAX_HANDOFF_FILE_BYTES, file_budget),
        )
        if content is None:
            continue
        file_budget -= len(content)
        copied = f"{run_key}--{name}"
        files[copied] = content
        handed.append(f"{INPUTS_DIR}/{copied}")
    return (
        RunInput(
            run_key=run_key,
            title=title[:100],
            research_question=source.research_question[:4000],
            job_id=str(source.id),
            file=f"{INPUTS_DIR}/{report_name}",
            handoff_files=handed,
            consensus_answer=excerpt(source.consensus_answer),
        ),
        files,
    )


def _finished_source(key: str, plan: PlanSpec, jobs: PlanJobs, user_id: UUID) -> Job:
    needed = plan.run(key)
    source = jobs.of(key).completed if needed is not None else None
    if needed is None or source is None or source.owner_id != user_id:
        title = needed.title if needed is not None else key
        raise LaunchError(f'The run "{title}" must finish before this one starts.')
    return source


async def _inputs(
    run: RunSpec, plan: PlanSpec, jobs: PlanJobs, user_id: UUID, jobs_dir: Path
) -> tuple[list[RunInput], dict[str, bytes]]:
    inputs: list[RunInput] = []
    files: dict[str, bytes] = {}
    budget = MAX_HANDOFF_BYTES
    for key in run.depends_on:
        source = _finished_source(key, plan, jobs, user_id)
        handed, copies = await asyncio.to_thread(_hand_over, source, key, jobs_dir, budget)
        if clash := sorted(files.keys() & copies.keys()):
            raise LaunchError(f'Two runs this run builds on hand over a file named "{clash[0]}".')
        budget -= sum(
            len(copies[path.removeprefix(f"{INPUTS_DIR}/")]) for path in handed.handoff_files
        )
        inputs.append(handed)
        files.update(copies)
    return inputs, files


def _brief(run: RunSpec, plan: PlanSpec, catalog: Catalog, inputs: list[RunInput]) -> RunBrief:
    attached = {server.key for server in catalog.mcp_servers if server.attached}
    names = {server.key: server.name for server in catalog.mcp_servers}
    agent = catalog.agent(run.agent)
    agent_names = {entry.key: entry.name for entry in catalog.agents}
    return RunBrief(
        plan_title=plan.title,
        plan_question=plan.research_question,
        run_key=run.key,
        run_title=run.title,
        agent=run.agent,
        agent_name=agent.name if agent is not None else "",
        instructions=agent.instructions if agent is not None else "",
        objective=run.objective,
        analysis_plan=run.analysis_plan,
        hypotheses=plan.hypotheses,
        success_criteria=plan.success_criteria,
        limitations=plan.limitations,
        skills=run.skills,
        tools=run.tools or [],
        recommended_mcp_servers=[
            names.get(key, key) for key in run.mcp_servers if key not in attached
        ],
        inputs=inputs,
        siblings=[
            SiblingRun(
                key=other.key,
                title=other.title,
                agent=other.agent,
                agent_name=agent_names.get(other.agent, ""),
            )
            for other in plan.runs
            if other.key != run.key
        ],
    )


async def _launch(
    job_manager: JobManager,
    plan_job_id: UUID,
    user_id: UUID,
    run: RunSpec,
    plan: PlanSpec,
    catalog: Catalog,
    jobs: PlanJobs,
) -> JobInfo:
    """A run's discovery job, with what it builds on in its ``inputs/``."""
    inputs, input_files = await _inputs(run, plan, jobs, user_id, job_manager.jobs_dir)
    brief = _brief(run, plan, catalog, inputs)
    data_files = (
        await _data_files(plan_job_id, user_id, job_manager.jobs_dir) if run.uses_data else []
    )
    try:
        return await job_manager.create_job(
            job_id=str(uuid.uuid4()),
            research_question=run.research_question,
            data_files=data_files,
            max_iterations=run.max_iterations,
            use_hypotheses=bool(run.use_hypotheses),
            investigation_mode=run.investigation_mode,
            owner_id=str(user_id),
            short_title=run.title,
            parent_job_id=str(plan_job_id),
            brief=brief.model_dump(mode="json"),
            input_files=input_files,
        )
    except (BudgetExceededError, IterationLimitError) as refused:
        raise LaunchError(str(refused)) from refused
    except ValueError as failed:
        logger.error("Could not create a job for plan %s: %s", plan_job_id, failed)
        raise LaunchError(_NOT_CREATED) from failed


async def _launchable(
    plan_job_id: UUID, user_id: UUID, expected_version: datetime | None
) -> tuple[PlanSpec, Catalog]:
    """The plan the owner saved, checked against what the deployment offers now.

    Runs are launched from the owner's saved version only. OSAI's proposal is
    written by the plan job's container, which can still write it after the
    job ended, so it becomes launchable by the owner saving it.
    """
    job = await _owned_plan(plan_job_id, user_id)
    if job.status != JobStatus.COMPLETED:
        raise LaunchError("Runs can be launched once OSAI has finished the plan.")
    stored = await load_plan(plan_job_id, user_id)
    if stored is None or stored.edited is None:
        raise LaunchError("Save the plan before launching its runs.")
    if expected_version is not None and stored.version != expected_version:
        raise LaunchError("The plan changed before launch. Reload the page and review the plan.")
    catalog = await _live_catalog(user_id, stored.catalog)
    return _sound(stored.edited, catalog), catalog


async def launch_run(
    job_manager: JobManager,
    plan_job_id: UUID,
    user_id: UUID,
    run_key: str,
    *,
    expected_version: datetime | None = None,
) -> JobInfo:
    """Start one run of the saved plan as a job of ``user_id``.

    A run that finished, failed or was cancelled may be launched again. A run
    with a job still under way may not.

    Raises:
        LaunchError: The run cannot start, with the reason.
    """
    lock = job_manager.plan_lock(str(plan_job_id))
    async with lock:
        plan, catalog = await _launchable(plan_job_id, user_id, expected_version)
        run = plan.run(run_key)
        if run is None:
            raise LaunchError(f'The saved plan has no run "{run_key}".')
        jobs = await plan_jobs(plan_job_id, user_id)
        if jobs.of(run_key).under_way:
            raise LaunchError(f'The run "{run.title}" is already under way.')
        return await _launch(job_manager, plan_job_id, user_id, run, plan, catalog, jobs)


async def launch_ready_runs(
    job_manager: JobManager,
    plan_job_id: UUID,
    user_id: UUID,
    *,
    expected_version: datetime | None = None,
) -> LaunchBatch:
    """Start every run of the saved plan that was never launched and whose
    dependencies have finished. A run launched before is left alone.

    Raises:
        LaunchError: No run can be started from this plan at all.
    """
    lock = job_manager.plan_lock(str(plan_job_id))
    async with lock:
        plan, catalog = await _launchable(plan_job_id, user_id, expected_version)
        jobs = await plan_jobs(plan_job_id, user_id)
        batch = LaunchBatch()
        for run in plan.runs:
            if not is_ready(run, plan, jobs):
                continue
            try:
                batch.started.append(
                    await _launch(job_manager, plan_job_id, user_id, run, plan, catalog, jobs)
                )
            except LaunchError as refused:
                batch.refused[run.key] = str(refused)
        return batch


async def start_planning(
    job_manager: JobManager, *, user_id: UUID, goal: str, data_files: list[Path]
) -> JobInfo:
    """Create and start a plan job, in which OSAI turns ``goal`` into a plan
    from what the deployment offers now. ``data_files`` are the uploads, which
    the caller has checked as it checks an upload.

    Raises:
        LaunchError: An administrator has switched OSAI off, or the plan job
            could not be created, with the reason.
    """
    if not (await current_admin_settings()).osai_enabled:
        raise LaunchError("An administrator has switched research planning off.")
    async with thread_safe_user_session(user_id) as session:
        catalog = await build_catalog(session, [path.name for path in data_files])
    try:
        return await job_manager.create_job(
            job_id=str(uuid.uuid4()),
            research_question=goal,
            data_files=data_files,
            # The planner works in one turn, and a job may always have one iteration.
            max_iterations=1,
            owner_id=str(user_id),
            kind=JobKind.PLAN,
            plan_catalog=catalog.model_dump(mode="json"),
        )
    except (BudgetExceededError, IterationLimitError) as refused:
        raise LaunchError(str(refused)) from refused
    except ValueError as failed:
        logger.error("Could not create a plan job: %s", failed)
        raise LaunchError(_NOT_CREATED) from failed


def parse_plan(value: object) -> PlanSpec:
    """A plan from the owner's form.

    Raises:
        LaunchError: A field does not fit, naming each one.
    """
    try:
        return PlanSpec.model_validate(value)
    except ValidationError as error:
        problems = []
        for item in error.errors():
            place = " > ".join(str(part) for part in item["loc"])
            problems.append(f"{place}: {item['msg']}")
        raise LaunchError("The plan has problems to fix first.", problems) from error
