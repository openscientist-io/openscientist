"""Shared UI helpers, colours and state elements for the web app."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from nicegui import ui
from nicegui.events import ValueChangeEventArguments

from openscientist.job.types import JobStatus

logger = logging.getLogger(__name__)


OPENSCIENTIST_GITHUB_URL = "https://github.com/openscientist-io/openscientist"
OPENSCIENTIST_DOCS_URL = "https://docs.openscientist.io"
OPENSCIENTIST_RELEASE_URL = "https://github.com/openscientist-io/openscientist/releases/latest"
OPENSCIENTIST_PAPER_URL: str | None = "https://www.nature.com/articles/s41591-026-04808-6"


def get_project_resource_links() -> list[tuple[str, str]]:
    """Return the verified project links we expose in the UI."""
    links: list[tuple[str, str]] = [
        ("GitHub", OPENSCIENTIST_GITHUB_URL),
        ("Docs", OPENSCIENTIST_DOCS_URL),
    ]
    if OPENSCIENTIST_PAPER_URL:
        links.append(("Paper", OPENSCIENTIST_PAPER_URL))
    links.append(("Latest Release", OPENSCIENTIST_RELEASE_URL))
    return links


def set_page_width(*, narrow: bool = False) -> None:
    """Centre the page's content, 768px wide when ``narrow`` and 1280px otherwise.

    NiceGUI's page content holds everything below the header, and its 16px of
    padding on each side comes on top of the width. Tab panels reach into that
    padding with their own, so what they hold lines up with the rest of the
    page and a badge on a button at the edge is not cut off.
    """
    ui.context.client.content.classes(
        f"mx-auto {'max-w-[calc(48rem+2rem)]' if narrow else 'max-w-[calc(80rem+2rem)]'} "
        "[&_.q-tab-panels]:-mx-4 [&_.q-tab-panels]:w-[calc(100%+2rem)]"
    )


def render_page_title(title: str, *, visible: bool = False) -> ui.label:
    """The page's one main heading, which only screen readers get unless ``visible``."""
    label = ui.label(title).classes("text-2xl font-bold tracking-normal" if visible else "sr-only")
    label.tag = "h1"
    return label


def render_project_resource_links() -> None:
    """Render a compact row of project resource links."""
    with ui.column().classes("w-full items-center gap-2"):
        ui.label("Resources").classes("text-xs font-semibold uppercase tracking-wide text-cyan-600")
        with ui.row().classes("w-full justify-center gap-2 flex-wrap"):
            for label, target in get_project_resource_links():
                ui.link(label, target=target, new_tab=target.startswith("http")).classes(
                    "no-underline rounded-full border border-cyan-200 bg-cyan-50 px-3 py-1 "
                    "text-sm font-medium text-cyan-700 hover:bg-cyan-100"
                )


def format_relative_time(dt: datetime | None) -> str:
    """Format datetime as relative time (e.g., '2 hours ago')."""
    if dt is None:
        return "-"

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)

    now = datetime.now(UTC)
    delta = now - dt

    seconds = delta.total_seconds()

    if seconds < 0:
        return "just now"
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        minutes = int(seconds / 60)
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    if seconds < 86400:
        hours = int(seconds / 3600)
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    if seconds < 604800:
        days = int(seconds / 86400)
        return f"{days} day{'s' if days != 1 else ''} ago"
    if seconds < 2592000:
        weeks = int(seconds / 604800)
        return f"{weeks} week{'s' if weeks != 1 else ''} ago"
    months = int(seconds / 2592000)
    return f"{months} month{'s' if months != 1 else ''} ago"


#: The vendored Font Awesome stylesheets, served same-origin under ``/fa``, for
#: a page that shows ``fa-solid`` icons.
FONTAWESOME_HEAD_HTML = (
    '<link rel="stylesheet" href="/fa/css/fontawesome.min.css">\n'
    '<link rel="stylesheet" href="/fa/css/solid.min.css">'
)


STATUS_COLORS = {
    JobStatus.PENDING: "grey-8",
    JobStatus.QUEUED: "blue",
    JobStatus.RUNNING: "teal",
    JobStatus.GENERATING_REPORT: "teal",
    JobStatus.COMPLETED: "green",
    JobStatus.FAILED: "red",
    JobStatus.CANCELLED: "grey-8",
    JobStatus.AWAITING_FEEDBACK: "orange",
}


CATEGORY_COLORS: dict[str, str] = {
    "analysis": "blue",
    "methodology": "purple",
    "statistics": "green",
    "biology": "teal",
    "chemistry": "orange",
    "bioinformatics": "cyan",
    "machine-learning": "indigo",
    "data-science": "deep-purple",
    "genomics": "pink",
    "metabolomics": "amber",
    "proteomics": "lime",
}


def get_category_color(category: str) -> str:
    """Quasar/Tailwind color for a skill category, case-insensitive."""
    return CATEGORY_COLORS.get(category.lower(), "grey-8")


def render_stat_badges(
    stats: list[tuple[str, str | int, str]],
    icon_map: dict[str, str] | None = None,
) -> ui.row:
    """Render a compact row of stat badges that wraps on narrow screens.

    Returns the row so a caller can append a small sibling, like the
    run-environment info icon.
    """
    default_icons = {
        "Total": "list",
        "Total Jobs": "list",
        "Running": "play_circle",
        "Completed": "check_circle",
        "Failed": "error",
        "Status": "info",
        "Progress": "trending_up",
        "Findings": "lightbulb",
        "Papers": "article",
        "Papers Reviewed": "article",
        "Skills": "school",
        "Model": "psychology",
        "Agent": "smart_toy",
        "Provider": "cloud",
        "Spend": "payments",
        "Total Cost": "payments",
        "Stopping": "stop_circle",
        "Stopped early": "stop_circle",
    }
    icons = {**default_icons, **(icon_map or {})}

    with ui.row().classes("w-full gap-1 flex-wrap items-center mb-1") as badges_row:
        for label, value, color in stats:
            badge_color = color if color else "grey-8"
            icon = icons.get(label, "tag")
            with (
                ui.badge(color=badge_color).props("outline").classes("px-2 py-0.5 text-xs"),
                ui.row().classes("items-center gap-1"),
            ):
                ui.icon(icon, size="xs")
                ui.label(f"{label}: {value}").classes("font-medium")
    return badges_row


def counted(count: int, thing: str) -> str:
    """``count`` of ``thing``, whose plural adds an s, in words."""
    return f"{count} {thing}" if count == 1 else f"{count} {thing}s"


def render_empty_state(message: str) -> None:
    """Render a styled empty state message."""
    ui.label(message).classes("text-gray-500 text-center p-8")


def render_table_search(
    placeholder: str,
    on_search: Callable[[str], Awaitable[None]] | None = None,
    value: str = "",
) -> ui.input:
    """The search box placed directly above a table, hidden until the caller
    shows it once the table has rows to search.

    A table that fetches its rows from the database passes ``on_search``, which
    hears the text once typing pauses. A table holding every row already filters
    them in the browser with ``table.bind_filter_from(search, "value")``. The box
    lives outside whatever the table is rebuilt in, so a rebuild keeps the text.
    """
    search = ui.input(placeholder=placeholder, value=value)
    search.props("clearable outlined dense debounce=300")
    search.classes("w-full max-w-md")
    search.set_visibility(False)
    with search.add_slot("prepend"):
        ui.icon("search")
    if on_search is not None:
        run_search = on_search
        search.on_value_change(lambda event: run_search(event.value or ""))
    return search


def render_search_actions() -> ui.row:
    """The row of ``render_search_action`` buttons a ``PagedTable`` takes as
    ``beside_search``, at the right end of the search box's row."""
    return ui.row().classes("flex-1 items-center justify-end gap-2")


def _named_action(
    marker: str,
    icon: str,
    color: str,
    name: str,
    on_click: Callable[[], Awaitable[None] | None],
) -> tuple[ui.button, ui.tooltip]:
    # The tooltip hangs on the wrapper, since a disabled button hears no pointer.
    with ui.element("span"):
        tooltip = ui.tooltip(name)
        button = (
            ui.button(icon=icon, on_click=on_click, color=color)
            .mark(marker)
            .props(f'dense aria-label="{name}"')
            .classes("h-10 w-10")
        )
    return button, tooltip


def render_search_action(
    marker: str,
    icon: str,
    color: str,
    tooltip: str,
    on_click: Callable[[], Awaitable[None] | None],
) -> ui.button:
    """An icon button as tall as the search box beside it, with ``tooltip``
    naming the action, shown even while disabled."""
    return _named_action(marker, icon, color, tooltip, on_click)[0]


class CountedAction:
    """A ``render_search_action`` button with the number of rows it acts on in a badge."""

    def __init__(
        self,
        marker: str,
        icon: str,
        color: str,
        tooltip: str,
        on_click: Callable[[], Awaitable[None] | None],
    ) -> None:
        self._color = color
        self.button, self._tooltip = _named_action(marker, icon, color, tooltip, on_click)
        with self.button:
            self.badge = ui.badge(color="grey-9").props("floating").mark(f"{marker}-count")

    def rename(self, name: str) -> None:
        """Change the tooltip, which is also the name a screen reader says."""
        self._tooltip.set_text(name)
        self.button.props["aria-label"] = name

    def show(self, count: int, *, always_enabled: bool = False) -> None:
        """Show ``count`` in the badge, enabled when above zero or always."""
        enabled = always_enabled or count > 0
        self.badge.set_text(str(count))
        self.badge.set_visibility(count > 0)
        self.button.set_enabled(enabled)
        self.button.props(f"color={self._color if enabled else 'grey'}")


def render_field_row() -> ui.row:
    """The row holding outlined dense fields and the buttons acting on them.

    Its children line up with the top of the field boxes and its buttons take
    their 40px height, so the space a field keeps for its validation message
    never pushes a button down.
    """
    return ui.row().classes("os-field-row w-full gap-4")


def render_permission_badge_slot() -> str:
    """Quasar slot template rendering the permission level as a colored badge."""
    return r"""
        <q-td :props="props">
            <q-badge :color="props.row.permission === 'edit' ? 'orange' : 'blue'">
                {{ props.row.permission }}
            </q-badge>
        </q-td>
    """


def render_not_found_state(
    title: str,
    message: str,
    back_label: str = "Go Back",
    back_url: str | None = None,
    icon: str = "search_off",
) -> None:
    """Render a styled 404/not found state with an optional back button."""
    with ui.column().classes("w-full items-center py-16"):
        ui.icon(icon, size="xl").classes("text-gray-300 mb-4")
        render_page_title(title, visible=True).classes("text-gray-600 mb-2")
        ui.label(message).classes("text-gray-500 mb-4")
        if back_url:
            ui.button(
                back_label,
                on_click=lambda: ui.navigate.to(back_url),
                icon="arrow_back",
            ).props("color=primary")


def render_error_state(
    title: str,
    message: str,
    back_label: str = "Go Back",
    back_url: str | None = None,
    icon: str = "error",
) -> None:
    """Render a styled error state with an optional back button."""
    with ui.column().classes("w-full items-center py-16"):
        ui.icon(icon, size="xl").classes("text-red-300 mb-4")
        render_page_title(title, visible=True).classes("text-red-600 mb-2")
        ui.label(message).classes("text-gray-500 mb-4")
        if back_url:
            ui.button(
                back_label,
                on_click=lambda: ui.navigate.to(back_url),
                icon="arrow_back",
            ).props("color=primary")


def render_dialog_actions(
    on_confirm: Callable[[], None | Awaitable[None]],
    on_cancel: Callable[[], None | Awaitable[None]],
    confirm_label: str = "Confirm",
    cancel_label: str = "Cancel",
    confirm_props: str = "color=primary",
    typed: str = "",
) -> ui.button:
    """Render standard dialog action buttons (Cancel/Confirm), returning Confirm.

    Given ``typed``, a field above them asks for that text, and Confirm works
    only while it holds it, ignoring case and the spaces around it.
    """
    if typed:
        field = ui.input(f"Type {typed} to confirm").props("outlined dense").classes("w-full")
    with ui.row().classes("w-full justify-end gap-2 mt-4"):
        ui.button(cancel_label, on_click=on_cancel).props("flat")
        if not typed:
            return ui.button(confirm_label, on_click=on_confirm).props(confirm_props)

        def matches(text: str) -> bool:
            return text.strip().casefold() == typed.casefold()

        confirm = ui.button(
            confirm_label, on_click=lambda: on_confirm() if matches(field.value) else None
        ).props(confirm_props)
        confirm.bind_enabled_from(field, "value", backward=matches)
        return confirm


def name_icon_button(button: ui.button, name: str) -> None:
    """Give an icon-only button its tooltip, which is also the name a screen
    reader says for it."""
    button.props["aria-label"] = name
    with button:
        ui.tooltip(name)


def icon_button_template(attributes: str, name: str) -> str:
    """An icon-only button for a Quasar slot template. ``name`` is the Vue
    expression of both its tooltip and the name a screen reader says for it, so
    a fixed name is quoted, as in ``"'Delete'"``."""
    return f"""
    <q-btn {attributes} :aria-label="{name}">
        <q-tooltip>{{{{ {name} }}}}</q-tooltip>
    </q-btn>
"""


def render_code(content: str, language: str = "python") -> ui.code:
    """A code block whose copy button has a name for screen readers."""
    code = ui.code(content, language=language)
    code.copy_button.props["aria-label"] = "Copy to clipboard"
    return code


def empty_on_open(dialog: ui.dialog, field: ui.input) -> None:
    """Empty ``field`` and clear its error every time ``dialog`` opens.

    Emptying it as the dialog closes would not last, since the browser then
    puts the typed text back into the field it removes from the page.
    """

    def on_change(event: ValueChangeEventArguments[bool]) -> None:
        if event.value:
            field.value = ""
            field.error = None

    dialog.on_value_change(on_change)


def render_user_name_slot() -> str:
    """Quasar slot template for a user's name, with the email under it on a
    phone, where the table hides its Email column."""
    return r"""
        <q-td :props="props">
            {{ props.row.name }}
            <div class="md:hidden text-xs text-grey-7">{{ props.row.email }}</div>
        </q-td>
    """


def make_action_button_slot(
    label: str,
    event_name: str,
    icon: str | None = None,
    color: str = "primary",
) -> str:
    """Quasar slot template for an icon-only action button whose tooltip is
    ``label``, emitting ``event_name`` with the row."""
    icon_attr = f'icon="{icon}"' if icon else ""
    button = icon_button_template(
        f'flat dense size="sm" color="{color}" {icon_attr} '
        f"@click=\"$parent.$emit('{event_name}', props.row)\"",
        f"'{label}'",
    )
    return f"""
<q-td :props="props">{button}</q-td>
"""


FIELD_ROW_STYLES = """
<style>
.os-field-row > .q-btn {
    box-sizing: border-box;
    height: 40px;
}
</style>
"""


FLAT_SURFACE_STYLES = """
<style>
@layer components {
    .q-card:not(.q-dialog__inner > *),
    .q-table__card,
    .q-uploader {
        border: 1px solid rgba(0, 0, 0, 0.12);
        border-radius: 4px;
        box-shadow: none;
    }
    .q-btn::before,
    .q-btn-group {
        box-shadow: none;
    }
    .q-btn--rectangle:not(.q-btn-group > *),
    .q-btn-group {
        border-radius: 4px;
    }
}
</style>
"""


def _inject_density_styles() -> None:
    """Register the shared CSS for flat surfaces, compact cards, field rows and the env tooltip.

    Call exactly once at app bootstrap (same reason as ``register_badge_head_html``).
    """
    ui.add_head_html(
        """
        <style>
        .os-density-card .q-card__section {
            padding: 8px 12px;
        }
        .os-env-tooltip {
            max-width: 420px;
            white-space: normal;
        }
        .os-compact-upload .q-uploader__header-content {
            padding: 4px 8px;
        }
        .os-compact-upload {
            min-height: 0;
        }
        .os-compact-upload .q-uploader__list {
            min-height: 0;
        }
        .os-compact-upload .q-uploader__list:empty {
            display: none;
        }
        /* Colour, not opacity, so the tooltip child keeps its own text colour. */
        .q-tab.os-tab-disabled,
        .q-tab.os-tab-disabled .q-tab__label,
        .q-tab.os-tab-disabled .q-icon {
            color: rgba(0, 0, 0, 0.35);
        }
        </style>
        """,
        shared=True,
    )
    ui.add_head_html(FIELD_ROW_STYLES, shared=True)
    ui.add_head_html(FLAT_SURFACE_STYLES, shared=True)


def place_toasts_below_header() -> None:
    """Show every ``ui.notify`` toast at the top right, below the page header.

    ``ui.notify`` sends its own default position with each toast, so a default
    in Quasar's ``notify`` config never applies. ``render_navigator`` reports
    the header height, and pages without a header leave it unset.

    Call exactly once at app bootstrap (same reason as ``register_badge_head_html``).
    """
    ui.notify.__kwdefaults__ = {**(ui.notify.__kwdefaults__ or {}), "position": "top-right"}
    ui.add_head_html(
        """
        <style>
        .q-notifications__list--top {
            top: max(env(safe-area-inset-top), var(--os-header-height, 0px));
        }
        </style>
        """,
        shared=True,
    )


def _inject_thinking_status_styles() -> None:
    """Register thinking-status CSS into the app-wide page head.

    Call exactly once at app bootstrap (same reason as ``register_badge_head_html``).
    """
    ui.add_head_html(
        """
        <style>
        .thinking-label {
            color: #0891b2;
            font-size: 12px;
            font-weight: 500;
            animation: openscientist-pulse-text 1.5s ease-in-out infinite;
        }
        @keyframes openscientist-pulse-text {
            0%, 100% { opacity: 0.6; }
            50% { opacity: 1; }
        }
        </style>
        """,
        shared=True,
    )


_ASSETS_DIR = Path(__file__).parent.parent.parent / "assets"

# Rendered inline (via ui.html) so SMIL animations work. <img> tags disable them.
OPENSCIENTIST_THINKING_SVG = (_ASSETS_DIR / "thinking.svg").read_text(encoding="utf-8")


_CONTAINER_STATUS_COLORS = {
    "running": "green",
    "exited": "grey",
    "created": "blue",
    "restarting": "orange",
    "dead": "red",
    "removing": "red",
    "paused": "grey",
}


def container_status_color(status: str) -> str:
    """The Quasar colour of the badge showing a Docker container status."""
    return _CONTAINER_STATUS_COLORS.get(status, "grey")


def format_uptime(seconds: float) -> str:
    """Format seconds as a human-readable uptime string (e.g., '2h 15m')."""
    if seconds < 0:
        return "0s"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    secs = seconds % 60
    if minutes < 60:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours = minutes // 60
    mins = minutes % 60
    return f"{hours}h {mins}m" if mins else f"{hours}h"


def render_thinking_status(status_text: str = "Thinking...") -> ui.element:
    """Render an animated OpenScientist thinking/status indicator."""
    with ui.row().classes(
        "items-center gap-3 py-3 px-4 bg-cyan-50 rounded-lg border border-cyan-200"
    ) as container:
        ui.html(OPENSCIENTIST_THINKING_SVG, sanitize=False).classes("w-6 h-6").style(
            "width:24px;height:24px;min-width:24px;min-height:24px;flex-shrink:0;"
        )
        ui.label(status_text).classes("text-cyan-700 italic thinking-label")

    return container
