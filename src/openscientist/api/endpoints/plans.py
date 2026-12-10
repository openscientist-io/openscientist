"""Research plan endpoints: start OSAI on a goal, then read, edit and launch its plan."""

import logging
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, StringConstraints, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile as StarletteUploadFile

from openscientist.admin_settings import current_admin_settings, hide_cost_amounts
from openscientist.api.endpoints.jobs import (
    CURRENT_USER_DEP,
    SESSION_DEP,
    JobResponse,
    _extract_upload_files,
    _get_job_manager,
    _job_to_response,
    _persist_uploaded_files,
    _viewer_costs_visible,
    _with_body_error_loc,
    get_job_by_id,
)
from openscientist.database.models import Job, User
from openscientist.file_loader import FileTooBigError
from openscientist.job.types import JobInfo, JobKind, JobStatus
from openscientist.osai.launch import (
    LaunchError,
    PlanJobs,
    launch_ready_runs,
    launch_run,
    parse_plan,
    plan_jobs,
    run_state,
    save_plan,
    start_planning,
)
from openscientist.osai.plan import Catalog, PlanSpec, RunSpec
from openscientist.osai.store import load_plan
from openscientist.share_service import viewer_has_direct_access
from openscientist.upload_limits import MAX_UPLOAD_FILES_PER_REQUEST

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/plans", tags=["Plans"])

_NOT_FOUND = "Research plan not found or access denied"


class PlanCreate(BaseModel):
    """Request body for starting OSAI on a goal."""

    goal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=10)] = Field(
        ...,
        description="What the research should find out, in at least 10 characters",
        examples=["How do gut microbes change anxiety-like behaviour in adult mice?"],
    )


class PlanUpdate(BaseModel):
    """Request body for saving the owner's version of a plan."""

    version: datetime = Field(
        ...,
        description=(
            "The plan's version as GET returned it. The save is refused with 409 "
            "when the plan changed since."
        ),
    )
    plan: dict[str, Any] | None = Field(
        ...,
        description=(
            "The plan, in the shape of the `edited` field GET returns, or null to go "
            "back to OSAI's proposal"
        ),
    )


class CatalogAgentSummary(BaseModel):
    key: str = Field(..., description="The key a run names its agent by")
    name: str = Field(..., description="Display name")
    summary: str = Field(..., description="What the agent does")


class PlanCatalogSummary(BaseModel):
    """What a run of the plan may choose from."""

    agents: list[CatalogAgentSummary] = Field(..., description="Agents a run may have")
    skills: list[str] = Field(..., description="Keys of the skills a run may use")
    tools: list[str] = Field(..., description="Keys of the optional tools a run may use")
    mcp_servers: list[str] = Field(..., description="Keys of the MCP servers a run may name")
    data_files: list[str] = Field(..., description="Names of the files uploaded with the goal")
    max_iterations: int = Field(..., description="Most iterations one run may have")
    max_runs: int = Field(..., description="Most runs one plan may hold")


class PlanRunJob(BaseModel):
    id: str = Field(..., description="Job ID")
    status: str = Field(..., description="Job status")


class PlanRunResponse(BaseModel):
    """Where one run of the plan stands."""

    key: str = Field(..., description="Run key")
    title: str = Field(..., description="Run title")
    state: str = Field(..., description="Where the run stands, as the plan's page shows it")
    can_launch: bool = Field(
        ...,
        description=(
            "Whether the viewer may launch the run now: they own the plan, the plan job has "
            "completed, the plan is saved and the state of the run's jobs allows it"
        ),
    )
    jobs: list[PlanRunJob] = Field(
        ..., description="The jobs launched for the run that the viewer can read, oldest first"
    )


class PlanResponse(BaseModel):
    """A plan job's research plan."""

    job_id: str = Field(..., description="The plan job's ID")
    status: str = Field(..., description="The plan job's status")
    version: datetime = Field(..., description="The version a save names")
    catalog: PlanCatalogSummary
    proposed: PlanSpec | None = Field(None, description="The plan OSAI submitted, if it has")
    edited: PlanSpec | None = Field(
        None, description="The owner's saved version, from which runs are launched"
    )
    unreadable: bool = Field(
        False, description="Whether a stored version no longer fits the plan and is left out"
    )
    runs: list[PlanRunResponse] = Field(
        ..., description="The runs of the edited plan, or of the proposal before a save"
    )


class LaunchReadyResponse(BaseModel):
    started: list[JobResponse] = Field(..., description="The jobs started, one per run")
    refused: dict[str, str] = Field(..., description="Why a ready run was not started, by run key")


def _catalog_summary(catalog: Catalog) -> PlanCatalogSummary:
    return PlanCatalogSummary(
        agents=[
            CatalogAgentSummary(key=agent.key, name=agent.name, summary=agent.summary)
            for agent in catalog.agents
        ],
        skills=[skill.key for skill in catalog.skills],
        tools=[tool.key for tool in catalog.tools],
        mcp_servers=[server.key for server in catalog.mcp_servers],
        data_files=catalog.data_files,
        max_iterations=catalog.limits.max_iterations,
        max_runs=catalog.limits.max_runs,
    )


async def _plan_job(job_id: str, user: User, session: AsyncSession, *, owner: bool) -> Job:
    """The plan job, 404 unless the user owns it or has it shared, as the plan's
    page shows it, and 403 for a share when ``owner`` is asked for."""
    job = await get_job_by_id(job_id, user, session)
    if (
        job is None
        or job.kind != JobKind.PLAN
        or not await viewer_has_direct_access(session, job, user.id)
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    if owner and job.owner_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the owner of a research plan can change or launch it.",
        )
    return job


async def _require_start_permission(session: AsyncSession, user: User) -> None:
    # Same approval rule the jobs INSERT policy enforces, as POST /jobs checks it.
    if not await session.scalar(text("SELECT user_can_start_jobs(:id)"), {"id": user.id}):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Your account is pending administrator approval. You cannot start new jobs yet."
            ),
        )


async def _shown(message: str, session: AsyncSession, user: User) -> str:
    if await _viewer_costs_visible(session, user):
        return message
    return hide_cost_amounts(message) or message


async def _refusal(error: LaunchError, session: AsyncSession, user: User) -> HTTPException:
    """422 for a plan with problems to fix, 409 for a plan or run whose state refuses it."""
    message = await _shown(str(error), session, user)
    if error.problems:
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"message": message, "problems": error.problems},
        )
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)


async def _job_response(job: JobInfo, user: User, session: AsyncSession) -> JobResponse:
    """The created job as this request's session reads it under RLS."""
    created = await get_job_by_id(job.job_id, user, session)
    if created is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Job created but could not be loaded",
        )
    return _job_to_response(created, await _viewer_costs_visible(session, user))


def _run_response(
    run: RunSpec, plan: PlanSpec, jobs: PlanJobs, *, may_launch: bool
) -> PlanRunResponse:
    state = run_state(run, plan, jobs)
    return PlanRunResponse(
        key=run.key,
        title=run.title,
        state=state.label,
        can_launch=may_launch and state.can_launch,
        jobs=[PlanRunJob(id=str(job.id), status=job.status) for job in jobs.of(run.key).jobs],
    )


async def _plan_response(job: Job, user: User, session: AsyncSession) -> PlanResponse:
    stored = await load_plan(job.id, user.id)
    if stored is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    jobs = await plan_jobs(job.id, user.id)
    plan = stored.current
    # What a launch asks of the plan before it looks at the run.
    may_launch = (
        job.owner_id == user.id and job.status == JobStatus.COMPLETED and stored.edited is not None
    )
    runs = (
        []
        if plan is None
        else [_run_response(run, plan, jobs, may_launch=may_launch) for run in plan.runs]
    )
    return PlanResponse(
        job_id=str(job.id),
        status=job.status,
        version=stored.version,
        catalog=_catalog_summary(stored.catalog),
        proposed=stored.proposed,
        edited=stored.edited,
        unreadable=stored.unreadable,
        runs=runs,
    )


async def _parse_plan_request[Body: BaseModel](
    request: Request, body: type[Body], field: str
) -> tuple[Body, list[StarletteUploadFile]]:
    """The ``field`` and the uploads from a JSON or multipart form-data body."""
    content_type = request.headers.get("content-type", "").lower()
    uploads: list[StarletteUploadFile] = []
    payload: object
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form(max_files=MAX_UPLOAD_FILES_PER_REQUEST + 1)
        value = form.get(field)
        payload = {field: value} if isinstance(value, str) else {}
        uploads = _extract_upload_files(form)
    else:
        try:
            payload = await request.json()
        except ValueError as exc:
            raise RequestValidationError(
                [
                    {
                        "type": "value_error.jsondecode",
                        "loc": ("body",),
                        "msg": "Invalid JSON payload",
                        "input": None,
                    }
                ]
            ) from exc
    try:
        return body.model_validate(payload), uploads
    except ValidationError as exc:
        raise RequestValidationError(_with_body_error_loc(exc.errors())) from exc


async def _staged_planning(user: User, goal: str, uploads: list[StarletteUploadFile]) -> JobInfo:
    """Start a plan job, with ``uploads`` written to a temporary directory under
    the admin's size limit and checked like any upload.

    Raises:
        HTTPException: Too many files, a file over the limit, or a file refused.
        LaunchError: OSAI was not started.
    """
    if len(uploads) > MAX_UPLOAD_FILES_PER_REQUEST:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Too many files. Maximum number of files is {MAX_UPLOAD_FILES_PER_REQUEST}.",
        )
    try:
        with tempfile.TemporaryDirectory(prefix="openscientist_api_upload_") as upload_tmp:
            admin = await current_admin_settings()
            data_files = await _persist_uploaded_files(
                uploads, Path(upload_tmp), admin.max_file_size_mb * 1024 * 1024
            )
            return await start_planning(
                _get_job_manager(),
                user_id=user.id,
                goal=goal,
                data_files=data_files,
            )
    except FileTooBigError as e:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e


@router.post("", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def create_plan(
    request: Request,
    user: User = CURRENT_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> JobResponse:
    """Start OSAI on a goal, from a JSON or multipart body with optional ``data_files``.

    The answer is the plan job. Its plan is readable at GET /plans/{job_id}
    once OSAI has submitted it, which the job's status ``completed`` marks.
    """
    await _require_start_permission(session, user)
    plan_data, uploads = await _parse_plan_request(request, PlanCreate, "goal")
    try:
        job = await _staged_planning(user, plan_data.goal, uploads)
    except LaunchError as e:
        logger.info("Rejected plan creation for user %s: %s", user.email, e)
        raise await _refusal(e, session, user) from e
    logger.info("Created plan job %s for user %s", job.job_id, user.email)
    return await _job_response(job, user, session)


@router.get("/{job_id}", response_model=PlanResponse)
async def get_plan(
    job_id: str,
    user: User = CURRENT_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> PlanResponse:
    """Get a plan job's research plan and where each of its runs stands.

    Readable by the plan's owner and the users it is shared with. A job that
    is public only gives its readers the job, not its plan.
    """
    job = await _plan_job(job_id, user, session, owner=False)
    return await _plan_response(job, user, session)


@router.put("/{job_id}", response_model=PlanResponse)
async def update_plan(
    job_id: str,
    update: PlanUpdate,
    user: User = CURRENT_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> PlanResponse:
    """Save the owner's version of a finished plan (owner only).

    Answers 409 when the plan changed since ``version``, and 422 with the
    ``problems`` to fix when the plan does not fit the catalog.
    """
    job = await _plan_job(job_id, user, session, owner=True)
    try:
        plan = parse_plan(update.plan) if update.plan is not None else None
        await save_plan(_get_job_manager(), job.id, user.id, plan, version=update.version)
    except LaunchError as e:
        raise await _refusal(e, session, user) from e
    return await _plan_response(job, user, session)


@router.post(
    "/{job_id}/runs/{run_key}/launch",
    response_model=JobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def launch_plan_run(
    job_id: str,
    run_key: str,
    user: User = CURRENT_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> JobResponse:
    """Start one run of the saved plan as a job (owner only).

    A run that finished, failed or was cancelled may be launched again. A run
    with a job under way, or one waiting for the runs it builds on, answers 409.
    """
    await _require_start_permission(session, user)
    job = await _plan_job(job_id, user, session, owner=True)
    try:
        launched = await launch_run(_get_job_manager(), job.id, user.id, run_key)
    except LaunchError as e:
        raise await _refusal(e, session, user) from e
    logger.info("Launched run %s of plan %s for user %s", run_key, job.id, user.email)
    return await _job_response(launched, user, session)


@router.post("/{job_id}/launch-ready", response_model=LaunchReadyResponse)
async def launch_ready_plan_runs(
    job_id: str,
    user: User = CURRENT_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> LaunchReadyResponse:
    """Start every run of the saved plan that was never launched and whose
    dependencies have finished (owner only)."""
    await _require_start_permission(session, user)
    job = await _plan_job(job_id, user, session, owner=True)
    try:
        batch = await launch_ready_runs(_get_job_manager(), job.id, user.id)
    except LaunchError as e:
        raise await _refusal(e, session, user) from e
    return LaunchReadyResponse(
        started=[await _job_response(started, user, session) for started in batch.started],
        refused={key: await _shown(reason, session, user) for key, reason in batch.refused.items()},
    )
