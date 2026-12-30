"""Jobs and skills open from their tables through real links, which the
keyboard reaches and a browser can open in a new tab."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from html.parser import HTMLParser

import pytest
from nicegui import ui

from openscientist import web_app
from openscientist.auth import get_current_user_id, require_auth
from openscientist.webapp_components.pages.admin import (
    render_containers_panel,
    render_orphaned_jobs_panel,
)
from openscientist.webapp_components.pages.jobs_list import jobs_page
from openscientist.webapp_components.pages.skills_list import skills_page
from tests.webapp.conftest import ServedPage


class _Links(HTMLParser):
    """The attributes of every ``a`` element in a cell template."""

    def __init__(self, template: str) -> None:
        super().__init__()
        self.found: list[dict[str, str | None]] = []
        self.feed(template)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.found.append(dict(attrs))


@require_auth
async def _containers_panel() -> None:
    user_id = get_current_user_id()
    assert user_id is not None
    await render_containers_panel(user_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "column", "address"),
    [
        (jobs_page, "job_id", "'/job/' + props.row.job_id"),
        (jobs_page, "question", "'/job/' + props.row.job_id"),
        (render_orphaned_jobs_panel, "id", "'/job/' + props.row.full_id"),
        (_containers_panel, "job_id", "'/job/' + props.row.job_id"),
        (
            skills_page,
            "name",
            "'/skill/' + encodeURIComponent(props.row.category)"
            " + '/' + encodeURIComponent(props.row.slug)",
        ),
    ],
)
async def test_the_cell_is_a_link_to_the_page_it_names(
    admin_token: str,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    page: Callable[[], Awaitable[None]],
    column: str,
    address: str,
) -> None:
    monkeypatch.setattr(web_app._state, "job_manager", object())
    client, _ = await served_page(admin_token, page, lambda client: None)
    slot_name = f"body-cell-{column}"
    templates = [
        element.slots[slot_name].template
        for element in client.elements.values()
        if isinstance(element, ui.table) and slot_name in element.slots
    ]
    assert templates
    for template in templates:
        assert template is not None
        [link] = _Links(template).found
        assert link[":href"] == address
        # The app-wide badge script takes over clicks on elements carrying a
        # job id, which would turn Ctrl+click into a same-tab visit.
        assert ":data-job-id" not in link
