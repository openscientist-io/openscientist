"""Navigation header and mobile drawer for the web app."""

from nicegui import app, ui

from openscientist.webapp_components.components.common import (
    OPENSCIENTIST_DOCS_URL,
    set_page_width,
)
from openscientist.webapp_components.utils.job_draft import CLEAR_DRAFT


def _build_navigation_items(
    active_page: str | None,
    show_new_job: bool,
    can_start_jobs: bool,
    show_admin: bool,
) -> list[tuple[str, str, str, bool]]:
    """Build ordered navigation entries for both desktop and mobile UIs."""
    nav_items: list[tuple[str, str, str, bool]] = []
    if show_new_job and can_start_jobs:
        nav_items.append(("New", "add", "/new", active_page == "new"))
    nav_items.extend(
        [
            ("Skills", "school", "/skills", active_page == "skills"),
            ("Datasets", "dataset", "/datasets", active_page == "datasets"),
            ("API keys", "vpn_key", "/api-keys", active_page == "api-keys"),
            ("Settings", "settings", "/settings", active_page == "settings"),
            ("Docs", "description", OPENSCIENTIST_DOCS_URL, active_page == "docs"),
        ]
    )
    if show_admin:
        nav_items.append(("Admin", "admin_panel_settings", "/admin", active_page == "admin"))
    return nav_items


def _render_navigation_link(
    label: str, icon: str, route: str, is_active: bool, style: str
) -> ui.button:
    """Render an entry as a link, an external (http/https) one opening a new tab."""
    link = ui.button(label, icon=icon).props(f'{style} href="{route}"')
    if route.startswith("http"):
        link.props("target=_blank")
    if is_active:
        link.props("aria-current=page")
    return link


def sign_out() -> None:
    """Sign out with a same-origin POST, then land on the login page."""
    ui.run_javascript(
        "fetch('/auth/logout', {method: 'POST', headers: {'Content-Type': 'application/json'}, "
        f"body: '{{}}'}}).then(() => {{ {CLEAR_DRAFT} window.location.assign('/login'); }});"
    )


def _render_mobile_drawer(
    drawer: ui.right_drawer,
    nav_items: list[tuple[str, str, str, bool]],
    active_style: str,
) -> None:
    """Render right-side mobile drawer navigation."""
    drawer.classes("bg-primary")
    with (
        ui.element("nav").props('aria-label="Main"').classes("w-full"),
        ui.column().classes("w-full gap-2 p-4"),
    ):
        ui.label("Navigation").classes("text-white text-h6 font-bold mb-2")
        for label, icon, route, is_active in nav_items:
            style = active_style if is_active else "flat color=white"
            _render_navigation_link(label, icon, route, is_active, f"{style} align=left").on_click(
                drawer.hide
            ).classes("w-full justify-start")

        ui.separator().classes("bg-white/30 my-2")
        ui.button(
            "Logout",
            on_click=sign_out,
            icon="logout",
        ).props("flat color=white align=left").classes("w-full justify-start")


_C_BRAIN_CREDIT = (
    '<span class="text-white text-[10px] font-bold tracking-wider leading-4 whitespace-nowrap">'
    '<span class="font-normal opacity-85">by</span> '
    '<span class="bg-white text-black rounded-[3px] px-1">'
    'C-BR<span class="text-[#aa0010]">AI</span>N</span></span>'
)


def _render_navigation_brand() -> None:
    """Render OpenScientist brand/link in header left section."""
    with (
        ui.link(target="/jobs").classes("no-underline"),
        ui.row().classes("items-center gap-2 cursor-pointer"),
    ):
        with ui.element("div").classes(
            "w-10 h-10 rounded-full bg-white flex items-center justify-center"
        ):
            ui.image("/assets/logo.svg").classes("w-8 h-8 min-w-8 min-h-8")
        with ui.column().classes("gap-0 items-start"):
            ui.label("OpenScientist").classes("text-white text-h5 font-bold leading-tight")
            ui.html(_C_BRAIN_CREDIT)


def _render_desktop_navigation(
    nav_items: list[tuple[str, str, str, bool]],
    active_style: str,
    inactive_style: str,
) -> None:
    """Render desktop navigation button row."""
    with (
        ui.element("nav").props('aria-label="Main"').classes("max-xl:hidden xl:flex"),
        ui.row().classes("gap-5"),
    ):
        for label, icon, route, is_active in nav_items:
            style = active_style if is_active else inactive_style
            _render_navigation_link(label, icon, route, is_active, style).classes("px-2")
        ui.button(
            "Logout",
            on_click=sign_out,
            icon="logout",
        ).props(inactive_style).classes("px-2")


def render_navigator(
    active_page: str | None = None,
    show_new_job: bool = True,
    *,
    narrow: bool = False,
) -> None:
    """Render the standard navigation header for all authenticated pages and
    give the page its width, the one for forms when ``narrow``."""
    set_page_width(narrow=narrow)
    show_admin = app.storage.user.get("is_admin", False)
    can_start_jobs = app.storage.user.get("can_start_jobs", False)
    active_style = "color=white text-color=primary"
    inactive_style = "flat color=white"
    nav_items = _build_navigation_items(active_page, show_new_job, can_start_jobs, show_admin)

    with ui.right_drawer(value=False).props("overlay behavior=mobile bordered") as drawer:
        _render_mobile_drawer(drawer, nav_items, active_style)

    with ui.header().classes("items-center justify-between"):
        _render_navigation_brand()
        ui.button(icon="menu", on_click=lambda: drawer.set_value(True)).props(
            'flat color=white aria-label="Open navigation menu"'
        ).classes("xl:hidden")
        _render_desktop_navigation(nav_items, active_style, inactive_style)
        # Toasts are placed below the header, whatever its height.
        ui.element("q-resize-observer").on(
            "resize",
            js_handler="""({ height }) => document.documentElement.style.setProperty(
                "--os-header-height", `${height}px`
            )""",
        )
