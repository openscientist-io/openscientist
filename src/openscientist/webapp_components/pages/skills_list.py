"""Skills list page."""

import logging
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from nicegui import ui
from nicegui.events import ValueChangeEventArguments
from sqlalchemy import ColumnElement, Select, func, select

from openscientist.auth import get_current_user_id, require_auth
from openscientist.database.models import Skill, SkillSource
from openscientist.database.paging import count_rows
from openscientist.database.rls import set_current_user
from openscientist.database.session import get_admin_session, get_session_ctx
from openscientist.webapp_components.components.badges import render_skill_name_slot
from openscientist.webapp_components.components.common import (
    format_relative_time,
    get_category_color,
    render_page_title,
)
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    shown_from,
)

logger = logging.getLogger(__name__)

_SKILL_COLUMNS: list[dict[str, str]] = [
    {
        "name": "name",
        "label": "Name",
        "field": "name",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {
        "name": "category",
        "label": "Category",
        "field": "category",
        "align": "center",
        **shown_from("tablet"),
    },
    {
        "name": "source",
        "label": "Source",
        "field": "source",
        "align": "left",
        **shown_from("tablet", wraps=True),
    },
    {
        "name": "last_synced",
        "label": "Last synced",
        "field": "last_synced",
        "align": "left",
        **shown_from("laptop"),
    },
]

_CATEGORY_SLOT = r"""
<q-td :props="props">
    <q-badge :color="props.row.category_color" outline>
        {{ props.row.category }}
    </q-badge>
</q-td>
"""

_ListedSkill = tuple[UUID, str, str, str, str | None, UUID | None]


class SkillSourceLabel(NamedTuple):
    """What the skill pages show of the source a skill was synced from."""

    name: str
    source_type: str
    last_synced_at: datetime | None


async def skill_source_labels(
    source_ids: Collection[UUID | None],
) -> dict[UUID, SkillSourceLabel]:
    """The name, type and last sync of each of ``source_ids``, read as the
    admin login because the sources' RLS admits only admins."""
    wanted = {source_id for source_id in source_ids if source_id is not None}
    if not wanted:
        return {}
    async with get_admin_session() as session:
        result = await session.execute(
            select(
                SkillSource.id,
                SkillSource.name,
                SkillSource.source_type,
                SkillSource.last_synced_at,
            ).where(SkillSource.id.in_(wanted))
        )
        return {
            source_id: SkillSourceLabel(name, source_type, synced)
            for source_id, name, source_type, synced in result.tuples()
        }


def _skill_rows(
    listed: Sequence[_ListedSkill], sources: Mapping[UUID, SkillSourceLabel]
) -> list[dict[str, object]]:
    """Serialize query rows for skills table."""
    rows: list[dict[str, object]] = []
    for skill_id, name, slug, category, description, source_id in listed:
        label = None if source_id is None else sources.get(source_id)
        if label is None:
            source = "Built-in"
            last_synced = "-"
        else:
            source = f"{label.name} ({label.source_type})"
            last_synced = format_relative_time(label.last_synced_at)
        rows.append(
            {
                "id": str(skill_id),
                "name": name,
                "slug": slug,
                "category": category,
                "category_color": get_category_color(category),
                "description": description or "",
                "source": source,
                "last_synced": last_synced,
            }
        )
    return rows


def _matching_skills(search: str, category: str | None) -> Select[tuple[UUID]]:
    """The enabled skills in ``category``, or in any category when None, whose
    text matches ``search``, every one of them for the empty string."""
    conditions: list[ColumnElement[bool]] = [Skill.is_enabled.is_(True)]
    if category:
        conditions.append(Skill.category == category)
    if search:
        conditions.append(Skill.search_vector.op("@@")(func.plainto_tsquery("english", search)))
    return select(Skill.id).where(*conditions)


async def _skills_page(
    user_id: UUID, search: str, category: str | None, offset: int, limit: int
) -> TablePage:
    """One page of the matching skills, the best match first for a search, by
    category and name otherwise, without reading their content."""
    matching = _matching_skills(search, category)
    if search:
        order: tuple[ColumnElement[object], ...] = (
            func.ts_rank(Skill.search_vector, func.plainto_tsquery("english", search)).desc(),
        )
    else:
        order = ()
    listed = (
        select(
            Skill.id,
            Skill.name,
            Skill.slug,
            Skill.category,
            Skill.description,
            Skill.source_id,
        )
        .where(Skill.id.in_(matching))
        .order_by(*order, Skill.category, Skill.name, Skill.id)
        .offset(offset)
        .limit(limit)
    )
    async with get_session_ctx() as session:
        await set_current_user(session, user_id)
        total = await count_rows(session, matching)
        page = (await session.execute(listed)).tuples().all()
    sources = await skill_source_labels([row[5] for row in page])
    return TablePage(_skill_rows(page, sources), total)


async def _load_categories(user_id: UUID) -> list[str]:
    """Load distinct enabled skill categories for filter dropdown."""
    async with get_session_ctx() as session:
        await set_current_user(session, user_id)
        result = await session.scalars(
            select(Skill.category)
            .where(Skill.is_enabled.is_(True))
            .distinct()
            .order_by(Skill.category)
        )
        return list(result)


def _setup_skills_table(table: ui.table) -> None:
    table.add_slot("body-cell-name", render_skill_name_slot())
    table.add_slot("body-cell-category", _CATEGORY_SLOT)


@ui.page("/skills")
@require_auth
async def skills_page() -> None:
    """Skills list page."""
    ui.page_title("Skills - OpenScientist")
    render_navigator(active_page="skills")
    render_page_title("Skills", visible=True)
    current_user_id = get_current_user_id()
    assert current_user_id is not None
    user_id = UUID(current_user_id)
    chosen: list[str | None] = [None]

    async def load_page(search: str, offset: int, limit: int) -> TablePage:
        return await _skills_page(user_id, search, chosen[0], offset, limit)

    with ui.column().classes("w-full"):
        category_select = ui.select(options=[], label="Category", value=None).classes("min-w-48")
        category_select.props("clearable outlined dense")
        skills = PagedTable(
            load_page,
            columns=_SKILL_COLUMNS,
            row_key="id",
            search_placeholder="Search skills by name, description or content",
            empty="No skills available yet.",
            error_message="Couldn't load the skills. Try again in a moment.",
            setup=_setup_skills_table,
            beside_search=category_select,
        )

    async def on_category_change(event: ValueChangeEventArguments) -> None:
        chosen[0] = event.value
        await skills.show_first_page()

    category_select.on_value_change(on_category_change)

    # NiceGUI sends an async page once it returns, so loading here puts the
    # first page of skills and the categories into the first HTML.
    try:
        category_select.set_options(await _load_categories(user_id))
    except Exception as exc:
        logger.error("Failed to load categories: %s", exc, exc_info=True)
    await skills.show_first_page()
