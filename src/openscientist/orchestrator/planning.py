"""The run of a plan job: OSAI searches, then submits a research plan."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from uuid import UUID

from openscientist.agent.base import AbstractAgent, AgentConfig, TurnOutcome
from openscientist.agent.factory import agent_class_for_provider_id, get_agent
from openscientist.artifact_packager import TRANSCRIPT_SUFFIX
from openscientist.job.agent_error import describe_exception
from openscientist.orchestrator.discovery import (
    _before_iteration,
    _finalize_executor,
    _FinishEarlyError,
    _reached_limit,
    _resolve_primary_data_file,
    _save_transcript,
)
from openscientist.orchestrator.iteration import update_job_status
from openscientist.orchestrator.provenance import _sync_version_metadata
from openscientist.osai.store import load_plan_in_container
from openscientist.prompts.osai import (
    build_osai_system_prompt,
    build_planning_prompt,
    build_planning_retry_prompt,
)
from openscientist.providers.base import Provider
from openscientist.transcript import TranscriptEntry
from openscientist.version import get_version_string

logger = logging.getLogger(__name__)

_MAX_PLAN_ATTEMPTS = 3
PLAN_TRANSCRIPT_FILE = f"plan{TRANSCRIPT_SUFFIX}"

#: The share of the model's context the list of skills may take, as characters
#: for each token of context, and the most it takes with any model.
_SKILL_CHARS_PER_CONTEXT_TOKEN = 0.4
_MAX_SKILL_CHARS = 24_000
_MIN_SKILL_CHARS = 2_000

_NO_PLAN = "OSAI did not submit a research plan."


def _build_planner(job_dir: Path, runtime: dict[str, Any]) -> AbstractAgent[Provider]:
    from openscientist.settings import get_settings

    agent_cls = agent_class_for_provider_id(get_settings().provider.provider_id)
    return get_agent(
        AgentConfig(
            job_dir=job_dir,
            data_file=_resolve_primary_data_file(runtime["data_files"]),
            data_files=tuple(Path(p) for p in runtime["data_files"]),
            system_prompt=build_osai_system_prompt(
                tool_prefix=agent_cls.prompt_fragments().mcp_tool_prefix
            ),
            tool_server_env={"OPENSCIENTIST_PLAN_MODE": "1"},
            planner=True,
        )
    )


async def _submitted(job_id: str) -> bool:
    stored = await load_plan_in_container(UUID(job_id))
    return stored is not None and stored.proposed is not None


async def _plan_turns(
    executor: AbstractAgent[Provider], job_id: str, prompt: str
) -> tuple[bool, str, list[TranscriptEntry]]:
    """Ask for the plan, and again while a turn ends without one. Returns
    whether it was submitted, why not, and the transcript of every turn."""
    tool_prefix = executor.prompt_fragments().mcp_tool_prefix
    transcript: list[TranscriptEntry] = []
    reason = _NO_PLAN
    for attempt in range(1, _MAX_PLAN_ATTEMPTS + 1):
        result = await executor.run_iteration(
            prompt
            if attempt == 1
            else build_planning_retry_prompt(prompt, tool_prefix=tool_prefix),
            reset_session=attempt == 1,
        )
        transcript.extend(result.transcript)
        if await _submitted(job_id):
            if attempt > 1:
                logger.info("Research plan submitted on attempt %d", attempt)
            return True, "", transcript
        if result.outcome is TurnOutcome.FAILED:
            # A refused model call fails the turn the same way every time.
            limit = await _reached_limit(job_id)
            return False, limit or f"{_NO_PLAN} {result.error}".strip(), transcript
        if result.outcome is TurnOutcome.TIMED_OUT:
            reason = f"{_NO_PLAN} Its last turn ran out of time."
        if attempt < _MAX_PLAN_ATTEMPTS:
            logger.warning(
                "No research plan after attempt %d/%d; re-asking", attempt, _MAX_PLAN_ATTEMPTS
            )
    return False, reason, transcript


def _result(job_id: str, status: str, error: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"job_id": job_id, "status": status, "iterations": 1, "findings": 0}
    if error:
        result["error"] = error
    return result


async def _fail(job_dir: Path, error: str) -> dict[str, Any]:
    try:
        await update_job_status(job_dir, "failed", error_message=error, allowed_from=("running",))
    except Exception as status_error:
        logger.warning(
            "Failed to persist failure status for job %s: %s", job_dir.name, status_error
        )
    return _result(job_dir.name, "failed", error)


async def run_planning_async(job_dir: Path, runtime: dict[str, Any]) -> dict[str, Any]:
    """Run OSAI for the plan job in ``job_dir``.

    The job completes once its ``research_plans`` row holds a plan the tool
    accepted, and fails when the planner ends its turns without one.
    """
    job_id = runtime["job_id"]
    logger.info("Starting research planning for job %s", job_id)
    stored = await load_plan_in_container(UUID(job_id))
    if stored is None:
        return await _fail(job_dir, "This plan job has no plan record, so it has nothing to fill.")

    executor = _build_planner(job_dir, runtime)
    try:
        executor.apply_runtime_environment()
        if not await update_job_status(job_dir, "running", allowed_from=("running",)):
            return _result(job_id, "cancelled")
        await executor.prepare_job_workspace()
        await executor.warm_model_profile()
        skill_chars = int(
            executor.model_profile.context_window_tokens * _SKILL_CHARS_PER_CONTEXT_TOKEN
        )
        skill_budget = max(_MIN_SKILL_CHARS, min(_MAX_SKILL_CHARS, skill_chars))
        tool_prefix = executor.prompt_fragments().mcp_tool_prefix
        prompt = build_planning_prompt(
            runtime["research_question"],
            stored.catalog,
            tool_prefix=tool_prefix,
            skill_budget_chars=skill_budget,
        )
        await _before_iteration(job_id, iteration=1, max_iterations=1)
        submitted, reason, transcript = await _plan_turns(executor, job_id, prompt)
        await _sync_version_metadata(job_id)
        provenance_dir = job_dir / "provenance"
        provenance_dir.mkdir(parents=True, exist_ok=True)
        _save_transcript(provenance_dir / PLAN_TRANSCRIPT_FILE, transcript)
        if not submitted:
            return await _fail(job_dir, reason)
        if not await update_job_status(job_dir, "completed", allowed_from=("running",)):
            return _result(job_id, "cancelled")
        return _result(job_id, "completed")
    except _FinishEarlyError as stopped:
        return await _fail(job_dir, stopped.note)
    except Exception as e:
        logger.error("Research planning failed [%s]: %s", get_version_string(), e, exc_info=True)
        return await _fail(job_dir, describe_exception(e))
    finally:
        await _finalize_executor(executor)
