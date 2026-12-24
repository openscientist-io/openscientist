"""Research Log tab: stats badges, timeline content and polling."""

from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from nicegui import ui
from nicegui.functions.refreshable import refreshable

from openscientist.admin_settings import costs_visible, hide_cost_amounts
from openscientist.agent.factory import agent_class_for_provider_id
from openscientist.auth import is_current_user_admin
from openscientist.budget import format_spend
from openscientist.job.repository import get_job, get_share_permission
from openscientist.job.types import FINISH_EARLY_STATUSES, JobInfo, JobStatus
from openscientist.run_environment import run_environment_text
from openscientist.webapp_components.components.common import (
    STATUS_COLORS,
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
from openscientist.webapp_components.pages.job_detail.feedback import _render_feedback_panel
from openscientist.webapp_components.pages.job_detail.iterations import ITERATION_STYLES, _Timeline
from openscientist.webapp_components.pages.job_detail.progress import job_progress
from openscientist.webapp_components.pages.job_detail.prompt import render_research_question
from openscientist.webapp_components.pages.job_detail.queue import queue_card, render_queue_card
from openscientist.webapp_components.utils import (
    is_client_connected,
    session_checked_timer,
)
from openscientist.webapp_components.utils.permissions import revalidate_admin_session

#: The stats card's rendered values, its badges and the live status line.
_StatsModel = tuple[tuple[tuple[str, str | int, str], ...], str | None, str | None]
_QUEUE_POLL_SECONDS = 5.0
_STATUS_POLL_SECONDS = 2.0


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
) -> list[tuple[str, str | int, str]]:
    status_color = STATUS_COLORS.get(latest_job.status, "gray")
    badges: list[tuple[str, str | int, str]] = [
        ("Status", latest_job.status.value.replace("_", " "), status_color)
    ]
    queue_reason = getattr(latest_job, "queue_reason", None)
    if not show_costs:
        queue_reason = hide_cost_amounts(queue_reason)
    if latest_job.status == JobStatus.QUEUED and queue_reason:
        badges.append(("Waiting on", queue_reason, "orange"))
    stop_note = getattr(latest_job, "stop_note", None)
    if not show_costs:
        stop_note = hide_cost_amounts(stop_note)
    if latest_job.status == JobStatus.COMPLETED and stop_note:
        badges.append(("Stopped early", stop_note, "orange"))
    if latest_job.status in FINISH_EARLY_STATUSES and latest_job.stop_request:
        badges.append(("Stopping", "the report is written next", "orange"))
    if getattr(latest_job, "is_public", False):
        badges.append(("Public", "anyone signed in", "teal"))
    if latest_job.status not in [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED]:
        badges.append(
            (
                "Progress",
                f"{latest_job.iterations_completed}/{latest_job.max_iterations}",
                "blue",
            )
        )
    badges.extend(
        [("Findings", latest_job.findings_count, "green"), ("Papers", lit_count, "purple")]
    )
    if hyp_count:
        badges.append(("Hypotheses", hyp_count, "orange"))
    provider_id = getattr(latest_job, "llm_provider", None)
    if provider_id:
        agent_cls = agent_class_for_provider_id(provider_id)
        badges.append(("Agent", agent_cls.display_name, "indigo"))
        badges.append(("Provider", _provider_display_name(provider_id), "teal"))
    # Show the model as its own badge when known. This is independent of the
    # provider badge: the provider is where the model is hosted, the model is
    # which one ran. Codex on an account default records no model id, so the
    # model badge is simply omitted in that case.
    model_name = _format_model_name(getattr(latest_job, "llm_model", None))
    if model_name:
        badges.append(("Model", model_name, "cyan"))
    if show_costs and spend is not None:
        badges.append(("Spend", format_spend(spend), "green"))
    return badges


def _status_line_for(latest_job: JobInfo, latest_ks: dict[str, Any] | None) -> str | None:
    """The live status line under the badges, or None when nothing is live.

    The report phase names itself, because a regenerating job carries no
    fresh agent status.
    """
    if latest_job.status == JobStatus.GENERATING_REPORT:
        return "Generating report..."
    if latest_job.status == JobStatus.RUNNING and not latest_job.stop_request and latest_ks:
        return latest_ks.get("agent_status")
    return None


def _update_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%d %b %Y, %H:%M:%S UTC")


def _render_progress(context: _JobDetailContext, queue_message: str | None) -> None:
    job = context.job_info
    snapshot: _PageSnapshot = context.state["snapshot"]
    progress = job_progress(
        job,
        context.ks_data,
        current_iteration=snapshot.job.current_iteration,
        can_edit=context.can_edit,
        show_costs=context.show_costs,
        queue_message=queue_message,
    )
    with ui.card().classes("w-full gap-3").props('aria-label="Job progress"'):
        with ui.row().classes("w-full items-center gap-2"):
            ui.badge(
                job.status.value.replace("_", " "), color=STATUS_COLORS.get(job.status, "gray")
            ).props("outline").classes("px-2 py-1 capitalize")
            if context.show_costs:
                ui.label(f"Spent {format_spend(context.spend)}").classes("text-xs text-gray-600")
            ui.space()
            ui.label(f"Last updated {_update_time(snapshot.last_update)}").classes(
                "text-xs text-gray-600"
            )
        with (
            ui.element("div")
            .classes(
                "w-full grid grid-cols-1 sm:grid-cols-[8rem_1fr] gap-x-3 gap-y-2 items-baseline"
            )
            .props('aria-live="polite"')
        ):
            for label, value, icon in (
                ("So far", progress.so_far, "history"),
                ("Doing now", progress.doing_now, "adjust"),
                ("Coming next", progress.coming_next, "arrow_forward"),
            ):
                with ui.row().classes("items-center gap-2 text-cyan-800 text-sm font-medium"):
                    ui.icon(icon).classes("text-base")
                    ui.label(label)
                ui.label(value).classes("min-w-0 break-words text-gray-900")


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
            context.spend,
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
            if latest_job.status is JobStatus.RUNNING and latest_ks:
                stamp = latest_ks.get("agent_status_updated_at")
                when = _update_time(datetime.fromisoformat(stamp)) if stamp else "time unknown"
                ui.label(f"Last agent message · {when}").classes("text-xs text-gray-600")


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
    return (
        tuple(_stats_badges(latest_job, lit_count, hyp_count, spend, show_costs)),
        _status_line_for(latest_job, latest_ks),
        latest_ks.get("agent_status_updated_at") if latest_ks else None,
    )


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
    show_costs = context.direct_access and await costs_visible(is_current_user_admin())
    if show_costs != context.show_costs:
        context.show_costs = show_costs
        context.state["stats_model"] = _stats_model(
            context.job_info,
            context.ks_data,
            context.spend,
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
) -> bool:
    """Refresh the job snapshot and report whether the page can keep polling."""
    permissions_changed = is_current_user_admin() and not await revalidate_admin_session()
    if not context.is_owner:
        share = await get_share_permission(context.job_id, UUID(context.user_id))
        permissions_changed |= (share == "edit", share is not None) != (
            context.can_edit,
            context.direct_access,
        )
    if permissions_changed:
        _stop_status_poll(stats_timer_holder)
        ui.context.client.content.clear()
        ui.navigate.to(f"/job/{context.job_id}")
        return False

    if context.job_info.status in _ENDED and not context.ks_load_error:
        job = await get_job(context.job_id, user_id=UUID(context.user_id))
        if job is None:
            _handle_access_lost_during_poll(context, stats_timer_holder)
            return False
        elif job.status != context.job_info.status:
            _stop_status_poll(stats_timer_holder)
            ui.navigate.to(f"/job/{context.job_id}")
            return False
        else:
            await _refresh_cost_visibility(context, render_job_stats)
        return True

    probe = await _page_snapshot(context.job_id, context.user_id, context.job_dir)
    if probe is None:
        _handle_access_lost_during_poll(context, stats_timer_holder)
        return False
    db_job, snapshot = probe
    await _refresh_cost_visibility(context, render_job_stats)

    old_snapshot: _PageSnapshot = context.state["snapshot"]
    if snapshot == old_snapshot and not context.ks_load_error:
        return True

    status = snapshot.job.status
    previous = context.job_info.status
    # Rebuild the feedback form on entry and remove it when another client resumes.
    if (
        (status in _ENDED and status != previous)
        or (status != previous and JobStatus.AWAITING_FEEDBACK in (previous, status))
        or (
            status == JobStatus.AWAITING_FEEDBACK
            and (
                snapshot.job.current_iteration != old_snapshot.job.current_iteration
                or snapshot.job.stop_request != old_snapshot.job.stop_request
            )
        )
    ):
        _stop_status_poll(stats_timer_holder)
        ui.navigate.to(f"/job/{context.job_id}")
        return False

    latest_ks, action_counts, error = await _load_knowledge_state(context.job_id, context.user_id)
    if context.ks_load_error and not error:
        _stop_status_poll(stats_timer_holder)
        ui.navigate.to(f"/job/{context.job_id}")
        return False
    if error and not context.ks_load_error:
        context.ks_load_error = error
        context.state["refresh_notices"]()
    if latest_ks is None:
        latest_ks = context.ks_data
    else:
        context.action_counts = action_counts

    iters, findings = _derive_progress_from_ks(
        latest_ks, snapshot.job.status, snapshot.job.current_iteration
    )
    latest_job = JobInfo.from_db_model(db_job, iters, findings)

    # Update context before calling .refresh() so refreshables read fresh data
    context.ks_data = latest_ks
    context.job_info = latest_job
    context.state["status"] = status
    context.spend = snapshot.job.spend

    stats_model = _stats_model(
        latest_job,
        latest_ks,
        context.spend,
        context.show_costs,
    )
    if stats_model != context.state["stats_model"]:
        context.state["stats_model"] = stats_model
        render_job_stats.refresh()

    if not error:
        await timeline.update(old_snapshot, snapshot)
    context.state["snapshot"] = snapshot
    return True


async def _render_timeline_tab(
    context: _JobDetailContext, progress_pane: ui.element | None = None
) -> Callable[[], None]:
    ui.add_head_html(ITERATION_STYLES)
    ui.add_head_html(ACTION_STYLES)
    card = await queue_card(context)

    @ui.refreshable
    def render_job_stats() -> None:
        _render_job_stats_content(context)

    @ui.refreshable
    def render_progress() -> None:
        _render_progress(context, card.hold if card is not None else None)

    @ui.refreshable
    def render_queue() -> None:
        if card is not None:
            render_queue_card(card, context)

    with progress_pane if progress_pane is not None else nullcontext():
        _render_research_question_card(context)
        if progress_pane is not None:
            render_progress()
        render_queue()
        _render_feedback_panel(
            latest_job=context.job_info,
            job_id=context.job_id,
            user_id=context.user_id,
            can_edit=context.can_edit,
            job_dir=context.job_dir,
        )

    render_job_stats()
    ui.label("Investigation Timeline").classes("text-h6 font-bold mb-2")
    timeline = _Timeline(context)
    timeline.build_initial()

    stats_timer_holder: dict[str, ui.timer | None] = {"timer": None}

    def poll_interval() -> float:
        return (
            _QUEUE_POLL_SECONDS
            if context.job_info.status is JobStatus.QUEUED
            else _STATUS_POLL_SECONDS
        )

    async def check_and_refresh() -> None:
        nonlocal card
        before = context.state["snapshot"], context.state["stats_model"], context.show_costs
        if not await _check_and_refresh(context, render_job_stats, timeline, stats_timer_holder):
            return

        updated_card = await queue_card(context)
        if not is_client_connected():
            return
        timer = stats_timer_holder["timer"]
        if timer is not None:
            timer.interval = poll_interval()
        previous_card = card
        card = updated_card
        if card != previous_card:
            await render_queue.refresh()
        if progress_pane is not None and (
            before != (context.state["snapshot"], context.state["stats_model"], context.show_costs)
            or (card.hold if card is not None else None)
            != (previous_card.hold if previous_card is not None else None)
        ):
            await render_progress.refresh()

    def start_polling() -> None:
        stats_timer_holder["timer"] = session_checked_timer(
            poll_interval(), check_and_refresh, context.user_id
        )

    return start_polling
