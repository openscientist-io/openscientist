"""Skill detail page."""

import logging
from uuid import UUID

from nicegui import ui
from sqlalchemy import select

from openscientist.auth import get_current_user_id, require_auth
from openscientist.database.models import Skill
from openscientist.database.rls import set_current_user
from openscientist.database.session import get_session_ctx
from openscientist.webapp_components.components.agent_markdown import demote_headings
from openscientist.webapp_components.components.common import (
    format_relative_time,
    get_category_color,
    render_error_state,
    render_not_found_state,
    render_page_title,
)
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.pages.skills_list import skill_source_labels

logger = logging.getLogger(__name__)


@ui.page("/skill/{category}/{slug}")
@require_auth
async def skill_detail_page(category: str, slug: str) -> None:
    """Skill detail page."""
    render_navigator(active_page="skills")

    content_container = ui.column().classes("w-full")

    async def load_skill() -> None:
        """Load skill from database."""
        try:
            user_id = get_current_user_id()
            async with get_session_ctx() as session:
                # Set RLS context
                await set_current_user(session, UUID(user_id))

                # Query skill by category and slug
                stmt = select(Skill).where(
                    Skill.category == category,
                    Skill.slug == slug,
                    Skill.is_enabled.is_(True),
                )
                skill = await session.scalar(stmt)

                content_container.clear()

                if skill is None:
                    # 404 - skill not found
                    with content_container:
                        render_not_found_state(
                            title="Skill not found",
                            message=f"The skill '{category}/{slug}' does not exist or has been disabled.",
                            back_label="Back to Skills",
                            back_url="/skills",
                        )
                    return

                sources = await skill_source_labels([skill.source_id])
                source = None if skill.source_id is None else sources.get(skill.source_id)

                # Set page title
                ui.page_title(f"{skill.name} - OpenScientist")

                cat_color = get_category_color(skill.category)

                with content_container:
                    # Breadcrumb navigation
                    with ui.row().classes("items-center gap-2 mb-4 text-sm"):
                        ui.link("Skills", "/skills").classes("text-cyan-600 hover:underline")
                        ui.label("/").classes("text-gray-400")
                        ui.badge(skill.category, color=cat_color).props("outline")
                        ui.label("/").classes("text-gray-400")
                        ui.label(skill.name).classes("text-gray-600")

                    # Metadata card
                    with (
                        ui.card().classes("w-full mb-4"),
                        ui.row().classes("items-start justify-between flex-wrap"),
                    ):
                        with ui.column().classes("w-full sm:w-auto sm:flex-1 min-w-0"):
                            # Skill name with category badge
                            with ui.row().classes("items-center gap-3 mb-2"):
                                render_page_title(skill.name, visible=True)
                                ui.badge(skill.category, color=cat_color)

                            # Description
                            if skill.description:
                                ui.label(skill.description).classes("text-gray-600 mb-3")

                            # Tags
                            if skill.tags:
                                with ui.row().classes("gap-2 flex-wrap"):
                                    for tag in skill.tags:
                                        ui.badge(tag, color="grey-8").props("outline dense")

                        # Metadata sidebar
                        with ui.column().classes("gap-2 sm:ml-4"):
                            # Version
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("tag", size="sm").classes("text-gray-400")
                                ui.label(f"Version {skill.version}").classes(
                                    "text-sm text-gray-600"
                                )

                            # Source info
                            if source:
                                with ui.row().classes("items-center gap-2"):
                                    icon = "public" if source.source_type == "github" else "folder"
                                    ui.icon(icon, size="sm").classes("text-gray-400")
                                    with ui.column():
                                        ui.label(source.name).classes("text-sm font-medium")
                                        ui.label(source.source_type).classes(
                                            "text-xs text-gray-500"
                                        )

                                # Last synced
                                with ui.row().classes("items-center gap-2"):
                                    ui.icon("sync", size="sm").classes("text-gray-400")
                                    ui.label(format_relative_time(source.last_synced_at)).classes(
                                        "text-sm text-gray-600"
                                    )
                            else:
                                with ui.row().classes("items-center gap-2"):
                                    ui.icon("inventory_2", size="sm").classes("text-gray-400")
                                    ui.label("Built-in").classes("text-sm text-gray-600")

                    # Skill content
                    with ui.card().classes("w-full"):
                        ui.label("Content").classes("text-subtitle2 font-bold mb-2 text-gray-500")
                        ui.separator().classes("mb-4")
                        # The prop keeps the browser sanitizing, which a callable turns off.
                        ui.markdown(skill.content, sanitize=demote_headings).props(
                            "sanitize"
                        ).classes("skill-content")

                    # Back button
                    with ui.row().classes("w-full justify-start mt-4"):
                        ui.button(
                            "Back to Skills",
                            on_click=lambda: ui.navigate.to("/skills"),
                            icon="arrow_back",
                        ).props("flat color=primary")

        except Exception as e:
            logger.error("Failed to load skill %s/%s: %s", category, slug, e, exc_info=True)
            content_container.clear()
            with content_container:
                render_error_state(
                    title="Failed to load skill",
                    message="An unexpected error occurred. Please try again.",
                    back_label="Back to Skills",
                    back_url="/skills",
                )

    # NiceGUI sends an async page once it returns, so loading here puts the
    # skill, or its not-found or error state, into the first HTML.
    await load_skill()
