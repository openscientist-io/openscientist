"""The owner's form for a research plan: edit, save, launch, add, combine."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from typing import Any
from uuid import UUID

from nicegui import ui

from openscientist.admin_settings import costs_visible, hide_cost_amounts
from openscientist.agent.base import WORKFLOW_CATEGORY
from openscientist.auth import is_current_user_admin
from openscientist.job.types import JobStatus
from openscientist.osai.launch import (
    LaunchError,
    PlanJobs,
    draft_run,
    finished_runs,
    launch_ready_runs,
    launch_run,
    parse_plan,
    plan_commitment,
    plan_jobs,
    run_state,
    save_plan,
    summarize_plan,
)
from openscientist.osai.plan import (
    ANALYSIS_PLAN_LABELS,
    MAX_DEPENDENCIES,
    Catalog,
    PlanSpec,
    RunSpec,
    agent_names,
)
from openscientist.osai.store import StoredPlan
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    STATUS_COLORS,
    render_dialog_actions,
)
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.pages.job_detail.plan_graph import render_plan_graph
from openscientist.webapp_components.utils.client_guard import session_checked_timer
from openscientist.webapp_components.utils.permissions import (
    current_job_access,
    revalidate_session,
)

logger = logging.getLogger(__name__)

#: The plan's list fields, edited one item per line.
_LIST_FIELDS = {
    "hypotheses": "Working hypotheses",
    "success_criteria": "Success criteria",
    "limitations": "Limitations",
    "open_questions": "Open questions to settle before launching",
}
_RUN_STATUS_POLL_SECONDS = 5.0


def _job_states(jobs: PlanJobs) -> tuple[tuple[str, str], ...]:
    """What the run cards show of the jobs, compared across ticks."""
    return tuple(
        sorted(
            (str(job.id), str(job.status))
            for run_jobs in jobs.runs.values()
            for job in run_jobs.jobs
        )
    )


def _render_job_link(text: str, job_id: UUID, status: str) -> None:
    with ui.row().classes("items-center gap-1"):
        ui.link(text, f"/job/{job_id}").classes("text-sm")
        known = JobStatus(status)
        ui.badge(known.value.replace("_", " "), color=STATUS_COLORS.get(known, "gray"))


class PlanEditor:
    """The working copy of the plan in the owner's page, and its actions.

    Fields are bound to ``working``, a JSON copy of the plan, so unsaved
    edits survive a redraw of the run list.
    """

    def __init__(
        self,
        context: _JobDetailContext,
        stored: StoredPlan,
        plan: PlanSpec,
        jobs: PlanJobs,
    ) -> None:
        self.context = context
        self.plan_job_id = UUID(context.job_id)
        self.user_id = UUID(context.user_id)
        self.catalog: Catalog = stored.catalog
        self.proposed = stored.proposed
        self.version = stored.version
        self.working: dict[str, Any] = plan.model_dump(mode="json")
        self.list_text = {name: "\n".join(self.working.get(name) or []) for name in _LIST_FIELDS}
        self.jobs = jobs
        self.status_slots: dict[str, ui.element] = {}
        self.problems: tuple[str, list[str]] | None = None
        self.busy = False
        #: Where an action's notices and redraws go, as the run card whose
        #: button started it may be redrawn away while it runs.
        self.anchor: ui.element | None = None

    # ----- form state -----

    def _form_plan(self) -> PlanSpec:
        value = dict(self.working)
        for name in _LIST_FIELDS:
            value[name] = [
                line.strip() for line in self.list_text[name].splitlines() if line.strip()
            ]
        return parse_plan(value)

    def _current_plan(self) -> PlanSpec | None:
        try:
            return self._form_plan()
        except LaunchError:
            return None

    def _checked_plan(self) -> PlanSpec | None:
        """The form's plan, or None with its problems shown."""
        try:
            return self._form_plan()
        except LaunchError as error:
            self._show_problems(error)
            ui.notify(str(error), type="warning")
            return None

    def _show_problems(self, error: LaunchError | None) -> None:
        self.problems = (str(error), error.problems) if error is not None else None
        self.render_problems.refresh()

    @ui.refreshable_method
    def render_problems(self) -> None:
        if self.problems is None:
            return
        message, details = self.problems
        render_alert_banner(
            title=message,
            message=f"{len(details)} to fix" if details else message,
            severity="warning",
            details=details,
            expansion_title="What to fix",
        )

    async def _owner_still(self) -> bool:
        access = await current_job_access(self.context.job_id, self.context.user_id)
        if access is None or not access.is_owner:
            ui.notify("Only the owner of this plan can change or launch it.", type="warning")
            return False
        return True

    async def _may_start_jobs(self) -> bool:
        user_info = await revalidate_session()
        if user_info is None:
            ui.notify("Authentication required. Please log in again.", type="negative")
            ui.navigate.to("/login")
            return False
        if not user_info["can_start_jobs"]:
            ui.notify("Your account is pending administrator approval.", type="warning")
            return False
        return True

    async def _refused(self, message: str) -> str:
        if not await costs_visible(is_current_user_admin()):
            return hide_cost_amounts(message) or message
        return message

    async def save(self, *, quiet: bool = False) -> datetime | None:
        """Store the form as the owner's plan. Launching first saves, so that a
        run starts from what the owner saw."""
        if not await self._owner_still():
            return None
        try:
            plan = self._form_plan()
            saved_version = await save_plan(
                self.context.job_manager, self.plan_job_id, self.user_id, plan, version=self.version
            )
        except LaunchError as error:
            self._show_problems(error)
            ui.notify(str(error), type="warning")
            return None
        self.version = saved_version
        self._show_problems(None)
        await self.render_runs.refresh()
        if not quiet:
            ui.notify("Plan saved", type="positive")
        return saved_version

    async def reset(self) -> None:
        if self.proposed is None or not await self._owner_still():
            return
        try:
            self.version = await save_plan(
                self.context.job_manager, self.plan_job_id, self.user_id, None, version=self.version
            )
        except LaunchError as error:
            ui.notify(str(error), type="warning")
            return
        ui.navigate.to(f"/job/{self.context.job_id}")

    async def _guarded(self, action: Callable[[], Any]) -> None:
        if self.busy:
            return
        self.busy = True
        try:
            with self.anchor or nullcontext():
                await action()
        finally:
            self.busy = False

    async def launch(self, run_key: str) -> None:
        async def go() -> None:
            if not await self._may_start_jobs():
                return
            version = await self.save(quiet=True)
            if version is None:
                return
            try:
                job = await launch_run(
                    self.context.job_manager,
                    self.plan_job_id,
                    self.user_id,
                    run_key,
                    expected_version=version,
                )
            except LaunchError as error:
                ui.notify(await self._refused(str(error)), type="warning")
                return
            ui.notify(f"Launched {job.short_title or run_key}", type="positive")
            await self.reload_jobs()

        await self._guarded(go)

    async def launch_ready(self) -> None:
        async def go() -> None:
            if not await self._may_start_jobs():
                return
            version = await self.save(quiet=True)
            if version is None:
                return
            try:
                batch = await launch_ready_runs(
                    self.context.job_manager,
                    self.plan_job_id,
                    self.user_id,
                    expected_version=version,
                )
            except LaunchError as error:
                ui.notify(await self._refused(str(error)), type="warning")
                return
            if batch.started:
                count = len(batch.started)
                ui.notify(f"Launched {count} run{'' if count == 1 else 's'}", type="positive")
            for key, reason in batch.refused.items():
                ui.notify(f"{key}: {await self._refused(reason)}", type="warning")
            if not batch.started and not batch.refused:
                ui.notify("No run is ready: each one was launched or waits for another.")
            await self.reload_jobs()

        await self._guarded(go)

    def _add(self, run: RunSpec, *, launching: bool = False) -> None:
        self.working["runs"] = [*self.working["runs"], run.model_dump(mode="json")]
        self.render_runs.refresh()
        if not launching:
            ui.notify(f'Added the run "{run.title}". Save the plan to keep it.')

    def remove(self, key: str) -> None:
        self.working["runs"] = [run for run in self.working["runs"] if run["key"] != key]
        for run in self.working["runs"]:
            run["depends_on"] = [needed for needed in run.get("depends_on") or [] if needed != key]
        self.render_runs.refresh()

    def _new_run(
        self,
        agent: str,
        title: str,
        question: str,
        depends_on: list[str],
        *,
        launching: bool = False,
    ) -> RunSpec | None:
        plan = self._current_plan()
        if plan is None:
            ui.notify("Fix the plan's fields before adding a run.", type="warning")
            return None
        try:
            run = draft_run(
                agent=agent,
                title=title.strip(),
                research_question=question.strip(),
                plan=plan,
                catalog=self.catalog,
                jobs=self.jobs,
                depends_on=depends_on,
            )
        except LaunchError as error:
            self._show_problems(error)
            ui.notify(str(error), type="warning")
            return None
        self._add(run, launching=launching)
        return run

    def _set_agent(self, run: dict[str, Any], agent_key: str) -> None:
        """A new agent brings its own tools, and its own defaults for data and hypotheses."""
        agent = self.catalog.agent(agent_key)
        if agent is None or run["agent"] == agent_key:
            return
        run["agent"] = agent_key
        run["tools"] = list(agent.tools)
        run["use_hypotheses"] = agent.use_hypotheses
        run["uses_data"] = agent.needs_data and bool(self.catalog.data_files)
        self.render_runs.refresh()

    async def reload_jobs(self) -> None:
        jobs = await plan_jobs(self.plan_job_id, self.user_id)
        launched = jobs.runs.keys() != self.jobs.runs.keys()
        changed = _job_states(jobs) != _job_states(self.jobs)
        self.jobs = jobs
        if launched:
            # A launched run can no longer be removed, so its card is redrawn.
            await self.render_runs.refresh()
        elif changed:
            self.refresh_statuses()

    def refresh_statuses(self) -> None:
        plan = self._current_plan()
        for key, slot in self.status_slots.items():
            slot.clear()
            run = plan.run(key) if plan is not None else None
            with slot:
                self._render_status(key, run, plan)
        self.render_summary.refresh()
        self.render_graph.refresh()

    # ----- rendering -----

    def _render_status(self, key: str, run: RunSpec | None, plan: PlanSpec | None) -> None:
        run_jobs = self.jobs.of(key)
        with ui.row().classes("w-full items-center gap-3 flex-wrap"):
            if run is not None and plan is not None:
                state = run_state(run, plan, self.jobs)
                if state.feedback_job_id is not None:
                    ui.label(state.label).classes("text-sm font-bold text-orange-800")
                    ui.button("Give feedback", icon="forum").props(
                        f"dense unelevated color=orange href=/job/{state.feedback_job_id}"
                    )
                else:
                    ui.label(state.label).classes("text-sm text-gray-700")
                    ui.button(state.action, on_click=lambda k=key: self.launch(k)).props(
                        "dense unelevated color=primary"
                    ).set_enabled(state.can_launch)
            else:
                ui.label("Fix the plan's fields to launch this run.").classes(
                    "text-sm text-orange-700"
                )
            for number, job in enumerate(run_jobs.jobs, start=1):
                _render_job_link(f"Job {number}", job.id, job.status)

    @ui.refreshable_method
    def render_summary(self) -> None:
        plan = self._current_plan()
        if plan is None or not plan.runs:
            return
        ui.label(summarize_plan(plan, self.jobs).text).classes("text-sm text-gray-700").props(
            'data-testid="plan-summary"'
        )
        # The commitment sits beside the launch actions, and changes with the runs.
        self.render_commitment.refresh()

    @ui.refreshable_method
    def render_commitment(self) -> None:
        plan = self._current_plan()
        if plan is not None and (text := plan_commitment(plan, self.jobs).text):
            ui.label(text).classes("text-sm text-gray-700").props('data-testid="plan-commitment"')

    @ui.refreshable_method
    def render_graph(self) -> None:
        plan = self._current_plan()
        if plan is None:
            return
        render_plan_graph(plan, agent_names(self.catalog), self.jobs)

    @ui.refreshable_method
    def render_runs(self) -> None:
        self.status_slots = {}
        plan = self._current_plan()
        self.render_graph()
        self.render_summary()
        runs: list[dict[str, Any]] = self.working["runs"]
        for run in runs:
            self._render_run(run, runs, plan)

    def _render_run(
        self, run: dict[str, Any], runs: list[dict[str, Any]], plan: PlanSpec | None
    ) -> None:
        key = run["key"]
        others = {other["key"]: other["title"] for other in runs if other["key"] != key}
        launched = bool(self.jobs.of(key).jobs)
        with ui.card().classes("w-full gap-2").props(f'data-run-key="{key}"'):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label(f"Run {key}").classes("text-xs text-gray-500 font-mono")
                remove = ui.button(icon="delete", on_click=lambda k=key: self.remove(k)).props(
                    "flat dense round color=negative"
                )
                remove.set_enabled(not launched)
                with remove:
                    ui.tooltip(
                        "A launched run stays in the plan."
                        if launched
                        else "Remove this run from the plan"
                    )
            ui.input("Title").bind_value(run, "title").classes("w-full").props("outlined dense")
            self._render_job_fields(run, others, launched=launched)
            ui.separator()
            slot = ui.column().classes("w-full")
            self.status_slots[key] = slot
            with slot:
                self._render_status(key, plan.run(key) if plan is not None else None, plan)

    def _render_job_fields(
        self, run: dict[str, Any], others: dict[str, str], *, launched: bool
    ) -> None:
        catalog = self.catalog
        agents = {agent.key: agent.name for agent in catalog.agents}
        # OSAI's proposal may name an agent the catalog lacks; saving names the problem.
        agents.setdefault(run["agent"], f"{run['agent']} (not offered here)")
        ui.select(
            agents,
            label="Agent",
            value=run["agent"],
            on_change=lambda e, r=run: self._set_agent(r, e.value),
        ).classes("w-full").props("outlined dense")
        ui.textarea("Research question").bind_value(run, "research_question").classes(
            "w-full"
        ).props("outlined dense autogrow")
        ui.textarea("What the run hands over").bind_value(run, "objective").classes("w-full").props(
            "outlined dense autogrow"
        )
        with ui.expansion("Analysis plan", icon="fact_check").classes("w-full"):
            if launched:
                ui.label(
                    "This run was launched, so its analysis plan stays as it was registered."
                ).classes("text-sm text-gray-600")
            for name, label in ANALYSIS_PLAN_LABELS.items():
                ui.input(label).bind_value(run["analysis_plan"], name).classes("w-full").props(
                    "outlined dense"
                ).set_enabled(not launched)
        if run.get("rationale"):
            ui.label(f"Why: {run['rationale']}").classes("text-sm text-gray-600")
        with ui.row().classes("w-full gap-4 flex-wrap"):
            ui.select(
                {
                    skill.key: skill.name
                    for skill in catalog.skills
                    if skill.category != WORKFLOW_CATEGORY
                },
                label="Skills",
                multiple=True,
            ).bind_value(run, "skills").classes("min-w-64 flex-1").props("outlined dense use-chips")
            ui.select(
                [tool.key for tool in catalog.tools], label="Tools", multiple=True
            ).bind_value(run, "tools").classes("min-w-64 flex-1").props("outlined dense use-chips")
        with ui.row().classes("w-full gap-4 flex-wrap items-center"):
            ui.select(
                {server.key: server.name for server in catalog.mcp_servers},
                label="MCP servers",
                multiple=True,
            ).bind_value(run, "mcp_servers").classes("min-w-64 flex-1").props(
                "outlined dense use-chips"
            )
            ui.select(
                others,
                label="Builds on",
                multiple=True,
                on_change=lambda _: self.render_graph.refresh(),
            ).bind_value(run, "depends_on").classes("min-w-64 flex-1").props(
                "outlined dense use-chips"
            )
        with ui.row().classes("w-full gap-6 items-center flex-wrap"):
            ui.number(
                "Iterations", min=1, max=catalog.limits.max_iterations, step=1, precision=0
            ).bind_value(run, "max_iterations", forward=lambda v: int(v or 1)).classes(
                "w-28"
            ).props("outlined dense")
            ui.switch("Hypotheses").bind_value(run, "use_hypotheses")
            ui.switch("Uploaded data").bind_value(run, "uses_data").set_enabled(
                bool(catalog.data_files)
            )
            ui.toggle({"autonomous": "Autonomous", "coinvestigate": "Coinvestigate"}).bind_value(
                run, "investigation_mode"
            ).props("dense no-caps")

    def render_header(self) -> None:
        w = self.working
        ui.input("Plan title").bind_value(w, "title").classes("w-full").props("outlined dense")
        ui.textarea("Research question").bind_value(w, "research_question").classes("w-full").props(
            "outlined autogrow"
        )
        ui.textarea("Approach").bind_value(w, "summary").classes("w-full").props(
            "outlined autogrow"
        )
        ui.textarea("Background").bind_value(w, "background").classes("w-full").props(
            "outlined autogrow"
        )
        for name, label in _LIST_FIELDS.items():
            ui.textarea(f"{label} (one per line)").bind_value(self.list_text, name).classes(
                "w-full"
            ).props("outlined autogrow")

    def render_actions(self) -> None:
        with ui.row().classes("w-full gap-2 flex-wrap") as self.anchor:
            ui.button("Save plan", icon="save", on_click=lambda: self._guarded(self.save)).props(
                "color=primary"
            )
            ui.button("Launch all ready runs", icon="play_arrow", on_click=self.launch_ready).props(
                "color=primary outline"
            )
            ui.button("Add run", icon="add", on_click=self._open_add_dialog).props("outline")
            ui.button(
                "Combine finished runs", icon="merge", on_click=self._open_combine_dialog
            ).props("outline")
            if self.proposed is not None:
                ui.button(
                    "Reset to OSAI's proposal",
                    icon="restart_alt",
                    on_click=self._confirm_reset,
                ).props("flat color=grey")
            with ui.row().classes("items-center gap-4"):
                self.render_commitment()

    def _confirm_reset(self) -> None:
        with ui.dialog() as dialog, ui.card():
            ui.label("Drop your edits and go back to the plan OSAI proposed?")

            async def confirm() -> None:
                dialog.close()
                await self.reset()

            render_dialog_actions(
                on_confirm=confirm,
                on_cancel=dialog.close,
                confirm_label="Reset",
                confirm_props="color=negative",
            )
        dialog.open()

    def _open_add_dialog(self) -> None:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl gap-3"):
            ui.label("Add a run").classes("text-h6")
            choices = {a.key: f"{a.name}: {a.summary}" for a in self.catalog.agents}
            agent = (
                ui.select(
                    choices,
                    label="Agent",
                    value=self.catalog.agents[0].key if self.catalog.agents else None,
                )
                .classes("w-full")
                .props("outlined")
            )
            title = ui.input("Title").classes("w-full").props("outlined")
            question = ui.textarea("Research question").classes("w-full").props("outlined autogrow")

            def add() -> None:
                if self._new_run(str(agent.value), title.value, question.value, []) is not None:
                    dialog.close()

            render_dialog_actions(on_confirm=add, on_cancel=dialog.close, confirm_label="Add")
        dialog.open()

    def _open_combine_dialog(self) -> None:
        plan = self._current_plan()
        finished = finished_runs(plan, self.jobs) if plan is not None else {}
        if len(finished) < 2:
            ui.notify("At least two runs must have finished to combine them.")
            return
        agents = {a.key: a.name for a in self.catalog.agents if a.needs_inputs}
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl gap-3"):
            ui.label("Combine finished runs").classes("text-h6")
            ui.label(
                "A new run reads the reports of the runs you choose and answers one question "
                f"from them. It can build on up to {MAX_DEPENDENCIES} runs."
            ).classes("text-sm text-gray-600")
            chosen = (
                ui.select(
                    finished,
                    label="Runs to combine",
                    multiple=True,
                    value=list(finished)[:MAX_DEPENDENCIES],
                )
                .classes("w-full")
                .props("outlined use-chips")
            )
            agent = (
                ui.select(agents, label="Agent", value=next(iter(agents), None))
                .classes("w-full")
                .props("outlined")
            )
            title = (
                ui.input("Title", value="Synthesis of the finished runs")
                .classes("w-full")
                .props("outlined")
            )
            question = (
                ui.textarea("Research question", value=self.working.get("research_question", ""))
                .classes("w-full")
                .props("outlined autogrow")
            )

            def combine(*, launching: bool = False) -> RunSpec | None:
                picked = list(chosen.value or [])
                if not 2 <= len(picked) <= MAX_DEPENDENCIES:
                    ui.notify(
                        f"Choose from two to {MAX_DEPENDENCIES} runs to combine.", type="warning"
                    )
                    return None
                run = self._new_run(
                    str(agent.value), title.value, question.value, picked, launching=launching
                )
                if run is not None:
                    dialog.close()
                return run

            def add() -> None:
                combine()

            async def combine_and_launch() -> None:
                if (run := combine(launching=True)) is not None:
                    await self.launch(run.key)

            render_dialog_actions(
                on_confirm=combine_and_launch,
                on_cancel=dialog.close,
                confirm_label="Add and launch",
                secondary=("Add the run", add),
            )
        dialog.open()

    async def _poll(self) -> None:
        await self.reload_jobs()

    def start_polling(self) -> ui.timer:
        return session_checked_timer(_RUN_STATUS_POLL_SECONDS, self._poll, self.context.user_id)
