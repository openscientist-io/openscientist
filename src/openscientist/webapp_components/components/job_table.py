"""Job table slot templates and action buttons for the web app."""

from collections.abc import Awaitable, Callable

from nicegui import ui

from openscientist.webapp_components.components.badges import (
    JOB_ID_BADGE_CLASSES,
    JOB_ID_BADGE_ICON,
)
from openscientist.webapp_components.components.common import name_icon_button


def render_job_id_slot(field_name: str = "job_id") -> str:
    """Quasar slot template for a job ID column, each badge a link to its job.

    The badge leaves out ``data-job-id``, whose click handler would take over
    Ctrl+click and open the job in the same tab.
    """
    return f"""
        <q-td :props="props">
            <a
                class="os-table-link {JOB_ID_BADGE_CLASSES}"
                :href="'/job/' + props.row.{field_name}"
                :title="'View job ' + props.row.{field_name}"
            >
                {JOB_ID_BADGE_ICON}
                {{{{ props.row.{field_name}.slice(-8) }}}}
            </a>
        </q-td>
    """


def render_status_cell_slot() -> str:
    """Quasar slot template for a status column with failed-job error tooltip
    and a queued job's rough wait, whose tooltip explains the wait."""
    return r"""
        <q-td :props="props">
            <div class="row items-center justify-center gap-1 flex-wrap">
                <!-- Failed status: Red badge with white text and error tooltip -->
                <q-badge
                    v-if="props.row.status === 'failed'"
                    color="red"
                    text-color="white"
                    class="px-1.5 py-0.5 font-bold cursor-pointer"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="error" size="12px" class="mr-0.5" />{{ props.row.status }}</span>
                    <q-tooltip
                        v-if="props.row.error"
                        class="bg-red-800 text-white text-sm"
                        max-width="400px"
                        anchor="top middle"
                        self="bottom middle"
                    >
                        <div class="font-bold mb-1">Error:</div>
                        <div>{{ props.row.error.substring(0, 150) }}{{ props.row.error.length > 150 ? '...' : '' }}</div>
                        <div class="text-xs mt-2 italic">Click "View" for details</div>
                    </q-tooltip>
                </q-badge>

                <!-- Completed status: Green badge -->
                <q-badge
                    v-else-if="props.row.status === 'completed'"
                    color="green"
                    class="px-1.5 py-0.5"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="check_circle" size="12px" class="mr-0.5" />{{ props.row.status }}</span>
                </q-badge>

                <!-- Running status: Teal badge -->
                <q-badge
                    v-else-if="props.row.status === 'running'"
                    color="teal"
                    class="px-1.5 py-0.5"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="play_circle" size="12px" class="mr-0.5" />{{ props.row.status }}</span>
                </q-badge>

                <!-- Queued status: Blue badge -->
                <q-badge
                    v-else-if="props.row.status === 'queued'"
                    color="blue"
                    class="px-1.5 py-0.5"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="hourglass_top" size="12px" class="mr-0.5" />{{ props.row.status }}</span>
                </q-badge>

                <!-- Awaiting feedback: Orange badge -->
                <q-badge
                    v-else-if="props.row.status === 'awaiting_feedback'"
                    color="orange"
                    class="px-1.5 py-0.5"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="pause_circle" size="12px" class="mr-0.5" />{{ props.row.status }}</span>
                </q-badge>

                <!-- Generating report status: Teal badge -->
                <q-badge
                    v-else-if="props.row.status === 'generating_report'"
                    color="teal"
                    class="px-1.5 py-0.5"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="edit_note" size="12px" class="mr-0.5" />generating report</span>
                </q-badge>

                <!-- Cancelled status: Gray badge -->
                <q-badge
                    v-else-if="props.row.status === 'cancelled'"
                    color="grey"
                    class="px-1.5 py-0.5"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="cancel" size="12px" class="mr-0.5" />{{ props.row.status }}</span>
                </q-badge>

                <!-- Default: Gray badge -->
                <q-badge
                    v-else
                    color="grey"
                    class="px-1.5 py-0.5"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="pending" size="12px" class="mr-0.5" />{{ props.row.status }}</span>
                </q-badge>

                <!-- Public: teal badge when the owner has opened the job up -->
                <q-badge
                    v-if="props.row.is_public"
                    color="teal"
                    class="px-1.5 py-0.5"
                >
                    <span class="row no-wrap items-center whitespace-nowrap"><q-icon name="public" size="12px" class="mr-0.5" />public</span>
                </q-badge>

                <span
                    v-if="props.row.queue_note"
                    class="os-queue-note row items-center gap-1 text-xs text-grey-8 cursor-pointer whitespace-nowrap"
                >
                    <q-icon :name="props.row.queue_wait ? 'schedule' : 'info_outline'" size="14px" />
                    {{ props.row.queue_wait }}
                    <q-tooltip max-width="360px" anchor="top middle" self="bottom middle">
                        <div v-for="line in props.row.queue_note" :key="line">{{ line }}</div>
                    </q-tooltip>
                </span>
            </div>
        </q-td>
    """


def render_cost_slot() -> str:
    """Quasar slot template for the Cost column, one badge per row."""
    return r"""
        <q-td :props="props">
            <q-badge color="green" text-color="white" class="px-1.5 py-0.5">
                {{ props.row.cost }}
            </q-badge>
        </q-td>
    """


def render_question_slot() -> str:
    """Quasar slot template for the Research question column.

    The cell wraps the full question and clamps it to three lines, because
    Quasar's table cells keep ``white-space: nowrap`` and a long question
    would otherwise push the table past the screen. The tooltip carries the
    question as far as the row holds it, and the question links to the job as
    the Job ID badge does, which the table hides on narrow screens.
    """
    return r"""
        <q-td :props="props">
            <a
                class="os-table-link line-clamp-3 whitespace-normal wrap-anywhere text-inherit no-underline"
                :href="'/job/' + props.row.job_id"
            >
                {{ props.row.question }}
                <q-tooltip
                    anchor="top left"
                    self="bottom left"
                    max-width="420px"
                >{{ props.row.question }}</q-tooltip>
            </a>
        </q-td>
    """


def render_job_title_slot(title_field: str, *, job_id_field: str = "job_id") -> str:
    """Quasar slot template for a job's title linking to the job, for a table
    that hides the Job ID badge on narrow screens."""
    return f"""
        <q-td :props="props">
            <a
                class="os-table-link text-inherit no-underline"
                :href="'/job/' + props.row.{job_id_field}"
            >{{{{ props.row.{title_field} }}}}</a>
        </q-td>
    """


def render_job_action_buttons(
    on_share: Callable[[], None | Awaitable[None]] | None = None,
    on_delete: Callable[[], None | Awaitable[None]] | None = None,
    on_notifications: Callable[[], None | Awaitable[None]] | None = None,
    delete_tooltip: str = "Delete job",
) -> None:
    """Render job action buttons (share, delete, notifications) in table-action style.

    Each button is hidden when its callback is None.
    """
    with ui.row().classes("gap-1 items-center"):
        if on_notifications:
            name_icon_button(
                ui.button(icon="notifications", on_click=on_notifications).props(
                    "round flat dense size=sm color=primary"
                ),
                "Configure push notifications",
            )

        if on_share:
            name_icon_button(
                ui.button(icon="share", on_click=on_share).props(
                    "round flat dense size=sm color=primary"
                ),
                "Share job",
            )

        if on_delete:
            name_icon_button(
                ui.button(icon="delete", on_click=on_delete).props(
                    "round flat dense size=sm color=negative"
                ),
                delete_tooltip,
            )
