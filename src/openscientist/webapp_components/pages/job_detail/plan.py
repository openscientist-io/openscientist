"""Research plan tab of a plan job, and the role card of a run launched from one."""

from __future__ import annotations

import logging
from collections.abc import Callable
from uuid import UUID

from nicegui import ui

from openscientist.job.types import JobStatus
from openscientist.osai.launch import PlanJobs, plan_jobs
from openscientist.osai.plan import PlanSpec, RunBrief, agent_names
from openscientist.osai.store import load_plan
from openscientist.webapp_components.components.agent_markdown import render_agent_markdown
from openscientist.webapp_components.components.badges import (
    render_pmid_badge,
    transform_pmid_references,
)
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.pages.job_detail.plan_editor import PlanEditor
from openscientist.webapp_components.pages.job_detail.plan_graph import render_plan_graph

logger = logging.getLogger(__name__)

_WAITING_NOTICE = {
    JobStatus.PENDING: "OSAI is about to start.",
    JobStatus.QUEUED: "OSAI waits for a free slot to start.",
    JobStatus.RUNNING: (
        "OSAI is searching and planning. Its steps appear in the Research Log, and the "
        "plan appears here when it is done."
    ),
}


def _no_op() -> None:
    return None


def _render_list(label: str, items: list[str]) -> None:
    if not items:
        return
    ui.label(label).classes("text-subtitle2 font-bold mt-2")
    with ui.column().classes("gap-1 pl-2"):
        for item in items:
            ui.label(f"• {item}").classes("text-sm text-gray-700")


def _render_references(plan: PlanSpec) -> None:
    if not plan.references:
        return
    ui.label("References").classes("text-subtitle2 font-bold mt-2")
    with ui.column().classes("gap-1 pl-2"):
        for reference in plan.references:
            with ui.row().classes("items-center gap-2 flex-nowrap"):
                if reference.pmid:
                    render_pmid_badge(reference.pmid)
                note = f": {reference.note}" if reference.note else ""
                ui.label(f"{reference.title}{note}").classes("text-sm text-gray-700")
                if not reference.verified:
                    ui.label("not retrieved by OSAI").classes("text-xs text-orange-700")


def _render_plan_text(plan: PlanSpec) -> None:
    """The parts of the plan OSAI wrote as prose, read-only."""
    ui.label(plan.title).classes("text-h6")
    ui.label(plan.research_question).classes("text-body1 font-medium")
    render_agent_markdown(transform_pmid_references(plan.summary)).classes("w-full text-sm")
    if plan.background:
        ui.label("Background").classes("text-subtitle2 font-bold mt-2")
        render_agent_markdown(transform_pmid_references(plan.background)).classes("w-full text-sm")


def _render_read_only(plan: PlanSpec, agent_names: dict[str, str], jobs: PlanJobs) -> None:
    with ui.card().classes("w-full gap-2"):
        _render_plan_text(plan)
        _render_list("Working hypotheses", plan.hypotheses)
        _render_list("Success criteria", plan.success_criteria)
        _render_list("Limitations", plan.limitations)
        _render_list("Open questions", plan.open_questions)
        _render_references(plan)
    ui.label("Runs").classes("text-h6 mt-4")
    render_plan_graph(plan, agent_names, jobs)
    for run in plan.runs:
        with ui.card().classes("w-full gap-1").props(f'data-run-key="{run.key}"'):
            ui.label(run.title).classes("text-subtitle1 font-bold")
            ui.label(agent_names.get(run.agent, run.agent)).classes("text-sm text-primary")
            ui.label(run.research_question).classes("text-sm")
            if run.objective:
                ui.label(f"Hands over: {run.objective}").classes("text-sm text-gray-600")
            for line in run.analysis_plan.lines():
                ui.label(line).classes("text-sm text-gray-600")
            if run.depends_on:
                ui.label(f"Builds on: {', '.join(run.depends_on)}").classes("text-sm text-gray-600")


async def render_plan_tab(context: _JobDetailContext) -> Callable[[], None]:
    """The Research plan tab. Returns what starts its polling, which runs only
    for the owner of a finished plan, whose run cards follow their jobs."""
    status = context.job_info.status
    if status in _WAITING_NOTICE:
        render_alert_banner(
            title="OSAI is working on the plan", message=_WAITING_NOTICE[status], severity="info"
        )
        return _no_op
    stored = await load_plan(UUID(context.job_id), UUID(context.user_id))
    if stored is None:
        render_alert_banner(
            title="The plan is not shown here",
            message=(
                "A research plan is visible to its owner and to the people it is shared "
                "with. Its steps are in the Research Log."
            ),
            severity="info",
        )
        return _no_op
    if stored.unreadable:
        render_alert_banner(
            title="Part of this plan cannot be read",
            message=(
                "A stored version of the plan no longer fits the plan form, so it is left out."
            ),
            severity="warning",
        )
    plan = stored.current
    if plan is None:
        if status is not JobStatus.COMPLETED:
            ui.label("OSAI ended without submitting a plan.").classes("text-gray-600")
        return _no_op
    jobs = await plan_jobs(UUID(context.job_id), UUID(context.user_id))
    if not context.is_owner or status is not JobStatus.COMPLETED:
        _render_read_only(plan, agent_names(stored.catalog), jobs)
        return _no_op

    editor = PlanEditor(context, stored, plan, jobs)
    if stored.edited is None:
        render_alert_banner(
            title="OSAI's proposal",
            message=(
                "Review the plan, change what you want, then launch its runs. Launching "
                "saves the plan first."
            ),
            severity="info",
        )
    editor.render_problems()
    with ui.card().classes("w-full gap-2"):
        editor.render_header()
        _render_references(plan)
    editor.render_actions()
    ui.label("Runs").classes("text-h6 mt-2")
    editor.render_runs()

    def start_polling() -> None:
        editor.start_polling()

    return start_polling


def render_run_role(context: _JobDetailContext) -> None:
    """Where a run launched from a plan stands in it, for a viewer with direct
    access. The link to the plan shows only when the viewer can open it."""
    brief: RunBrief | None = context.run_brief
    if brief is None or not context.direct_access:
        return
    with ui.card().classes("w-full mb-4 bg-indigo-50 border border-indigo-200 gap-1"):
        with ui.row().classes("items-center gap-2"):
            ui.icon("account_tree", color="indigo")
            if context.plan_job_id is not None:
                ui.link(
                    f"Research plan: {brief.plan_title}", f"/job/{context.plan_job_id}"
                ).classes("text-subtitle2 font-bold")
            else:
                ui.label(f"Research plan: {brief.plan_title}").classes("text-subtitle2 font-bold")
        ui.label(f'Role: {brief.agent_name} for the run "{brief.run_title}"').classes("text-sm")
        if brief.objective:
            ui.label(f"Hands over: {brief.objective}").classes("text-sm text-gray-700")
        if brief.inputs:
            ui.label("Builds on: " + ", ".join(f'"{item.title}"' for item in brief.inputs)).classes(
                "text-sm text-gray-700"
            )
        if brief.skills:
            # A skill key is "<category>--<slug>", and the slug names the skill.
            slugs = (key.partition("--")[2] or key for key in brief.skills)
            ui.label("Skills: " + ", ".join(slugs)).classes("text-sm text-gray-700")
