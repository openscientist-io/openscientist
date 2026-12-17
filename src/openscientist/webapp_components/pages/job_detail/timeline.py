"""Research Log tab: stats badges, timeline content and polling."""

from collections.abc import Callable
from typing import Any

from nicegui import ui
from nicegui.functions.refreshable import refreshable

from openscientist.admin_settings import costs_visible, hide_cost_amounts
from openscientist.agent.factory import agent_class_for_provider_id
from openscientist.auth import is_current_user_admin
from openscientist.budget import format_spend
from openscientist.job.types import FINISH_EARLY_STATUSES, JobInfo, JobStatus
from openscientist.run_environment import run_environment_text
from openscientist.webapp_components.components.common import (
    STATUS_COLORS,
    StatBadge,
    count_noun,
    render_iteration_progress,
    render_stat_badges,
    render_thinking_status,
)
from openscientist.webapp_components.components.job_table import render_job_action_buttons
from openscientist.webapp_components.pages.job_detail.analysis_log import ACTION_STYLES
from openscientist.webapp_components.pages.job_detail.common import (
    _derive_progress_from_ks,
    _JobDetailContext,
    _load_knowledge_state,
    _page_snapshot,
    _PageSnapshot,
    _render_access_lost,
)
from openscientist.webapp_components.pages.job_detail.feedback import _refresh_feedback_panel
from openscientist.webapp_components.pages.job_detail.iterations import ITERATION_STYLES, _Timeline
from openscientist.webapp_components.pages.job_detail.prompt import render_research_question
from openscientist.webapp_components.pages.job_detail.queue import render_queue_panel
from openscientist.webapp_components.utils import (
    is_client_connected,
    session_checked_timer,
)

#: The stats card's rendered values, its badges and the live status line.
_StatsModel = tuple[tuple[StatBadge, ...], str | None]

_ProgressModel = tuple[int, int, JobStatus]


def _provider_display_name(provider_id: str) -> str:
    """The provider's own display name, or a titled id for an unknown provider."""
    from openscientist.providers import provider_class

    try:
        return provider_class(provider_id).display_name
    except ValueError:
        return provider_id.title()


def _format_model_name(llm_model: str | None) -> str | None:
    """Map a raw model id to a human-readable name, or None when unset.

    Codex runs use the account/config default and store no model id, so the
    page shows a provider badge instead of a model badge in that case.
    """
    if not llm_model:
        return None

    model_lower = llm_model.lower()
    if "opus-4" in model_lower:
        return "Claude Opus 4"
    if "sonnet-4-5" in model_lower or "sonnet-4.5" in model_lower:
        return "Claude Sonnet 4.5"
    if "sonnet-4" in model_lower:
        return "Claude Sonnet 4"
    if "haiku-4" in model_lower:
        return "Claude Haiku 4"

    return llm_model


def _stats_badges(
    latest_job: JobInfo,
    lit_count: int,
    hyp_count: int = 0,
    spend: float | None = None,
    show_costs: bool = True,
) -> list[StatBadge]:
    status_color = STATUS_COLORS.get(latest_job.status, "gray")
    status = latest_job.status.value.replace("_", " ")
    badges = [StatBadge("Status", status, status_color, status)]
    queue_reason = getattr(latest_job, "queue_reason", None)
    if not show_costs:
        queue_reason = hide_cost_amounts(queue_reason)
    if latest_job.status == JobStatus.QUEUED and queue_reason:
        badges.append(StatBadge("Waiting on", queue_reason, "orange"))
    stop_note = getattr(latest_job, "stop_note", None)
    if not show_costs:
        stop_note = hide_cost_amounts(stop_note)
    if latest_job.status == JobStatus.COMPLETED and stop_note:
        badges.append(StatBadge("Stopped early", stop_note, "orange"))
    if latest_job.status in FINISH_EARLY_STATUSES and latest_job.stop_request:
        badges.append(StatBadge("Stopping", "the report is written next", "orange"))
    if getattr(latest_job, "is_public", False):
        badges.append(StatBadge("Public", "anyone signed in", "teal"))
    findings = latest_job.findings_count
    badges.append(
        StatBadge("Findings", findings, "green", count_noun(findings, "finding", "findings"))
    )
    badges.append(
        StatBadge("Papers", lit_count, "purple", count_noun(lit_count, "paper", "papers"))
    )
    if hyp_count:
        hypotheses = count_noun(hyp_count, "hypothesis", "hypotheses")
        badges.append(StatBadge("Hypotheses", hyp_count, "orange", hypotheses))
    provider_id = getattr(latest_job, "llm_provider", None)
    if provider_id:
        harness = agent_class_for_provider_id(provider_id).display_name
        badges.append(StatBadge("Harness", harness, "indigo", harness))
        provider = _provider_display_name(provider_id)
        badges.append(StatBadge("Provider", provider, "teal", provider))
    # Show the model as its own badge when known. This is independent of the
    # provider badge: the provider is where the model is hosted, the model is
    # which one ran. Codex on an account default records no model id, so the
    # model badge is simply omitted in that case.
    model_name = _format_model_name(getattr(latest_job, "llm_model", None))
    if model_name:
        badges.append(StatBadge("Model", model_name, "cyan", model_name))
    if show_costs and spend is not None:
        spent = format_spend(spend)
        badges.append(StatBadge("Spend", spent, "green", spent))
    return badges


def _progress_model(job: JobInfo) -> _ProgressModel:
    return job.iterations_completed, job.max_iterations, job.status


def _status_line_for(latest_job: JobInfo, latest_ks: dict[str, Any] | None) -> str | None:
    """The live status line under the badges, or None when nothing is live.

    The report phase names itself, because a regenerating job carries no
    fresh agent status.
    """
    if latest_job.status == JobStatus.GENERATING_REPORT:
        return "Generating report..."
    if latest_job.status == JobStatus.RUNNING and latest_ks:
        return latest_ks.get("agent_status")
    return None


def _render_job_stats_content(context: _JobDetailContext) -> None:
    if not is_client_connected():
        return

    latest_job = context.job_info
    latest_ks = context.ks_data
    lit_count = len(latest_ks.get("literature", [])) if latest_ks else 0
    hyp_count = len(latest_ks.get("hypotheses", [])) if latest_ks else 0
    badges_row = render_stat_badges(
        _stats_badges(
            latest_job,
            lit_count,
            hyp_count,
            context.spend if context.direct_access else None,
            context.show_costs,
        )
    )
    run_environment = run_environment_text(latest_job.version_info)
    if run_environment:
        with badges_row:
            with ui.icon("info").props("size=sm").classes("text-gray-400 align-middle"):
                ui.tooltip(run_environment).classes("os-env-tooltip")
    if context.owner_name:
        ui.label(f"Owner: {context.owner_name}").classes("text-xs text-gray-500 mt-1")

    status_line = _status_line_for(latest_job, latest_ks)
    if status_line:
        with ui.element("div").classes("mt-2"):
            render_thinking_status(status_line)


_ENDED = (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)


def _open_dialog(dialog: ui.dialog) -> None:
    dialog.open()


def _render_research_question_card(context: _JobDetailContext) -> None:
    with ui.card().classes("w-full mb-4"):
        with ui.row().classes("w-full items-center justify-between gap-2"):
            ui.label("Research Question").classes("text-subtitle2 font-bold")
            on_share = (
                context.share_dialog.open
                if context.is_owner and context.share_dialog is not None
                else None
            )
            on_delete = (
                context.delete_dialog.open
                if context.is_owner and context.delete_dialog is not None
                else None
            )
            render_job_action_buttons(
                on_share=on_share,
                on_delete=on_delete,
                on_notifications=lambda: _open_dialog(context.notifications_dialog),
                delete_tooltip="Delete job"
                if context.job_info.status in _ENDED
                else "End or delete job",
            )
        render_research_question(context.job_info.research_question, context.attachments)

        @ui.refreshable
        def render_progress() -> None:
            render_iteration_progress(*_progress_model(context.job_info))

        render_progress()
        context.state["refresh_progress"] = render_progress.refresh
        consensus = context.ks_data.get("consensus_answer") if context.ks_data else None
        if consensus and context.job_info.status == JobStatus.COMPLETED:
            with ui.element("div").classes(
                "mt-3 p-3 bg-emerald-50 border-l-4 border-emerald-500 rounded"
            ):
                ui.label("Consensus Answer").classes(
                    "text-xs font-bold text-emerald-700 uppercase tracking-wide"
                )
                ui.label(consensus).classes("text-emerald-900 mt-1")


def _stats_model(
    latest_job: JobInfo,
    latest_ks: dict[str, Any] | None,
    spend: float | None,
    show_costs: bool = True,
) -> _StatsModel:
    """The stats card's rendered values, compared across ticks so the card
    refreshes when a badge or the status line would actually change."""
    lit_count = len(latest_ks.get("literature", [])) if latest_ks else 0
    hyp_count = len(latest_ks.get("hypotheses", [])) if latest_ks else 0
    return tuple(
        _stats_badges(latest_job, lit_count, hyp_count, spend, show_costs)
    ), _status_line_for(latest_job, latest_ks)


def _reload_required_statuses() -> list[JobStatus]:
    return [
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.AWAITING_FEEDBACK,
    ]


def _polling_statuses() -> list[JobStatus]:
    return [
        JobStatus.PENDING,
        JobStatus.RUNNING,
        JobStatus.QUEUED,
        JobStatus.AWAITING_FEEDBACK,
        JobStatus.GENERATING_REPORT,
    ]


def _stop_status_poll(stats_timer_holder: dict[str, ui.timer | None]) -> None:
    """Deactivate the status poll's timer if it is running."""
    timer = stats_timer_holder.get("timer")
    if timer:
        timer.deactivate()


def _handle_access_lost_during_poll(
    context: _JobDetailContext, stats_timer_holder: dict[str, ui.timer | None]
) -> None:
    """Stop the poll and replace the page with the access-lost notice."""
    _stop_status_poll(stats_timer_holder)
    if not is_client_connected():
        return
    ui.context.client.content.clear()
    _render_access_lost()


async def _refresh_cost_visibility(
    context: _JobDetailContext, render_job_stats: refreshable[[], None]
) -> None:
    show_costs = await costs_visible(is_current_user_admin())
    if show_costs != context.show_costs:
        context.show_costs = show_costs
        context.state["stats_model"] = _stats_model(
            context.job_info,
            context.ks_data,
            context.spend if context.direct_access else None,
            show_costs,
        )
        render_job_stats.refresh()
        if refresh_notices := context.state.get("refresh_notices"):
            refresh_notices()


async def _check_and_refresh(
    context: _JobDetailContext,
    render_job_stats: refreshable[[], None],
    timeline: _Timeline,
    stats_timer_holder: dict[str, ui.timer | None],
) -> None:
    probe = await _page_snapshot(context.job_id, context.user_id, context.job_dir)
    if probe is None:
        _handle_access_lost_during_poll(context, stats_timer_holder)
        return
    db_job, snapshot = probe
    await _refresh_cost_visibility(context, render_job_stats)

    old_snapshot: _PageSnapshot | None = context.state["snapshot"]
    if snapshot == old_snapshot:
        return

    if snapshot.job.status in _reload_required_statuses():
        context.state["status"] = snapshot.job.status
        _stop_status_poll(stats_timer_holder)
        ui.navigate.to(f"/job/{context.job_id}")
        return

    if snapshot.job.status != context.state["status"]:
        context.state["status"] = snapshot.job.status

    latest_ks, action_counts, _ = await _load_knowledge_state(context.job_id, context.user_id)
    if latest_ks is None:
        return

    iters, findings = _derive_progress_from_ks(
        latest_ks, snapshot.job.status, snapshot.job.current_iteration
    )
    latest_job = JobInfo.from_db_model(db_job, iters, findings)

    # Update context before calling .refresh() so refreshables read fresh data
    context.ks_data = latest_ks
    context.action_counts = action_counts
    context.job_info = latest_job
    context.spend = snapshot.job.spend

    stats_model = _stats_model(
        latest_job,
        latest_ks,
        context.spend if context.direct_access else None,
        context.show_costs,
    )
    if stats_model != context.state["stats_model"]:
        context.state["stats_model"] = stats_model
        render_job_stats.refresh()
    progress_model = _progress_model(latest_job)
    if progress_model != context.state["progress_model"]:
        context.state["progress_model"] = progress_model
        context.state["refresh_progress"]()

    await timeline.update(old_snapshot, snapshot)
    context.state["snapshot"] = snapshot


async def _render_timeline_tab(context: _JobDetailContext) -> Callable[[], None]:
    ui.add_head_html(ITERATION_STYLES)
    ui.add_head_html(ACTION_STYLES)

    @ui.refreshable
    def render_job_stats() -> None:
        _render_job_stats_content(context)

    async def refresh_cost_visibility() -> None:
        await _refresh_cost_visibility(context, render_job_stats)

    render_job_stats()
    start_queue_polling = await render_queue_panel(context)
    _render_research_question_card(context)
    ui.label("Investigation Timeline").classes("text-h6 font-bold mb-2")
    timeline = _Timeline(context)
    timeline.build_initial()

    feedback_container = ui.column().classes("w-full")
    await _refresh_feedback_panel(
        feedback_container=feedback_container,
        job_manager=context.job_manager,
        job_id=context.job_id,
        user_id=context.user_id,
        can_edit=context.can_edit,
        job_dir=context.job_dir,
        ks_data=context.ks_data,
    )

    stats_timer_holder: dict[str, ui.timer | None] = {"timer": None}

    async def check_and_refresh() -> None:
        await _check_and_refresh(context, render_job_stats, timeline, stats_timer_holder)

    def start_polling() -> None:
        if context.job_info.status in _polling_statuses():
            callback = check_and_refresh
        else:
            callback = refresh_cost_visibility
        stats_timer_holder["timer"] = session_checked_timer(2.0, callback, context.user_id)
        start_queue_polling()

    return start_polling
