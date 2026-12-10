"""Standalone `submit_research_plan` tool, by which OSAI hands in its plan.

It is registered only when `STATE.plan_mode` is true (bound from the
`OPENSCIENTIST_PLAN_MODE` env var), so a discovery job never sees it. The
function body is defined unconditionally so tests can call it in-process.
"""

from __future__ import annotations

import logging
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from openscientist.database.models.job import Job as JobModel
from openscientist.database.session import async_session_local
from openscientist.knowledge_state import KnowledgeState
from openscientist.osai.plan import PlanSpec, plan_problems, resolve_plan
from openscientist.osai.store import load_plan_in_container, record_proposed_plan
from openscientist_tools.server import mcp
from openscientist_tools.state import STATE

logger = logging.getLogger(__name__)

_REFUSED = "❌ The plan was not accepted. Fix these problems and submit the whole plan again:"


def _field_problems(error: ValidationError) -> list[str]:
    """Each schema error as the place in the plan and what is wrong with it."""
    problems = []
    for item in error.errors():
        place = ""
        for part in item["loc"]:
            place += f"[{part}]" if isinstance(part, int) else f".{part}" if place else str(part)
        problems.append(f"{place}: {item['msg']}")
    return problems


class AnalysisPlanInput(BaseModel):
    """What a run that analyses the uploaded data commits to before it sees a result."""

    model_config = ConfigDict(extra="ignore")

    primary_outcome: str | None = Field(default=None, description="The outcome the run measures")
    comparison: str | None = Field(
        default=None, description="The groups compared or the contrast estimated"
    )
    planned_test: str | None = Field(default=None, description="The statistical test planned")
    controls: str | None = Field(
        default=None, description="The confounders and covariates the analysis handles"
    )
    minimum_effect_or_power: str | None = Field(
        default=None, description="The smallest effect that matters, or the power aimed for"
    )


class RunInput(BaseModel):
    """A run as the planner writes it. Nothing is required here: PlanSpec checks
    the run and names what is wrong, and a field left out stays unset."""

    model_config = ConfigDict(extra="ignore")

    key: str | None = Field(
        default=None, description="Short unique name: lowercase letters, digits and hyphens"
    )
    title: str | None = Field(default=None, description="Short title of the run")
    agent: str | None = Field(default=None, description="Key of an agent of the catalog")
    research_question: str | None = Field(
        default=None, description="The question this run answers, complete on its own"
    )
    objective: str | None = Field(default=None, description="What the run hands over when it ends")
    rationale: str | None = Field(default=None, description="Why the plan needs this run")
    skills: list[str] | None = Field(default=None, description="Skill keys of the catalog")
    tools: list[str] | None = Field(
        default=None, description="Tool keys of the catalog (the agent's tools if left out)"
    )
    mcp_servers: list[str] | None = Field(
        default=None, description="MCP server keys of the catalog"
    )
    max_iterations: int | None = Field(
        default=None, description="Number of iterations the run may take"
    )
    use_hypotheses: bool | None = Field(
        default=None, description="True to track hypotheses formally"
    )
    investigation_mode: Literal["autonomous", "coinvestigate"] | None = Field(
        default=None, description='"autonomous" or "coinvestigate"'
    )
    uses_data: bool | None = Field(
        default=None, description="True to give the run the uploaded files"
    )
    depends_on: list[str] | None = Field(
        default=None, description="Keys of the runs whose reports this run reads"
    )
    analysis_plan: AnalysisPlanInput | None = Field(
        default=None, description="For a run that analyses the uploaded data, its analysis plan"
    )


class ReferenceInput(BaseModel):
    """A paper the plan rests on. Whether it was retrieved is not the planner's to say."""

    model_config = ConfigDict(extra="ignore")

    pmid: str | None = Field(default=None, description="PubMed ID of the paper")
    title: str | None = Field(default=None, description="Title of the paper")
    note: str | None = Field(default=None, description="What the plan takes from the paper")


def _given(model: BaseModel) -> dict[str, object]:
    return model.model_dump(exclude_unset=True, exclude_none=True)


async def submit_research_plan(
    title: str,
    research_question: str,
    summary: str,
    runs: list[RunInput],
    background: str = "",
    references: list[ReferenceInput] | None = None,
    hypotheses: list[str] | None = None,
    success_criteria: list[str] | None = None,
    limitations: list[str] | None = None,
    open_questions: list[str] | None = None,
) -> str:
    """Submit the research plan. The scientist sees the plan only through this tool.

    Args:
        title: Short title of the plan (3-100 characters)
        research_question: The goal restated as one question a study can answer
        summary: The approach, how the runs together answer the question
        runs: The runs of the plan, in the order they should start
        background: What your search found, with PMIDs
        references: The papers the plan rests on, each with pmid, title and note
        hypotheses: The working hypotheses of the plan
        success_criteria: What a good answer to the research question contains
        limitations: What the plan cannot settle
        open_questions: What the scientist should decide before launching

    Returns:
        Confirmation, or the problems to fix before submitting again
    """
    try:
        job_id = UUID(STATE.job_id)
    except ValueError:
        return f"❌ Invalid job id: {STATE.job_id}"
    stored = await load_plan_in_container(job_id)
    if stored is None:
        return "❌ This job has no research plan to fill."
    ks = await KnowledgeState.load_from_database(STATE.job_id)
    try:
        plan = PlanSpec.model_validate(
            {
                "title": title,
                "research_question": research_question,
                "summary": summary,
                "runs": [_given(item) for item in runs],
                "background": background,
                "references": [_given(item) for item in references or []],
                "hypotheses": hypotheses or [],
                "success_criteria": success_criteria or [],
                "limitations": limitations or [],
                "open_questions": open_questions or [],
            }
        )
    except ValidationError as error:
        problems = _field_problems(error)
    else:
        plan = resolve_plan(plan, stored.catalog)
        retrieved = {str(paper.get("pmid", "")) for paper in ks.data["literature"]}
        plan = plan.model_copy(
            update={
                "references": [
                    reference.model_copy(update={"verified": reference.pmid in retrieved})
                    for reference in plan.references
                ]
            }
        )
        problems = plan_problems(plan, stored.catalog)
    if problems:
        return "\n".join([_REFUSED, *(f"- {problem}" for problem in problems)])

    if not await record_proposed_plan(job_id, plan):
        return "❌ The plan could not be stored. This job has no research plan to fill."
    try:
        async with async_session_local() as session:
            job = await session.get(JobModel, job_id)
            if job is not None:
                job.short_title = plan.title
                await session.commit()
    except Exception as e:
        logger.warning("Failed to set the plan job's title: %s", e)

    # The Research Log of a public job is open to every reader and the plan is
    # not, so the log entry says only that a plan was submitted.
    ks.log_analysis(
        action="submit_research_plan",
        runs=len(plan.runs),
        description=f"Research plan submitted with {len(plan.runs)} runs",
    )
    ks.set_agent_status("Research plan submitted")
    await ks.save_to_database(STATE.job_id)
    answer = f"✅ Research plan submitted: {plan.title} ({len(plan.runs)} runs). "
    unverified = [ref.pmid for ref in plan.references if ref.pmid and not ref.verified]
    if unverified:
        answer += (
            "These PMIDs were not retrieved by OSAI, so the scientist sees them marked "
            f"as not retrieved: {', '.join(unverified)}. Search PubMed for them, or drop them "
            "and submit the plan again. "
        )
    return answer + "The scientist reviews it now. Your work is done, so end your turn."


if STATE.plan_mode:
    mcp.tool()(submit_research_plan)
