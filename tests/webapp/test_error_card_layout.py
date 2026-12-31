"""The resolution steps of the failed job card keep each bullet beside its text."""

from __future__ import annotations

from collections.abc import Iterator
from html import escape
from pathlib import Path

import pytest
from nicegui import ui
from nicegui.client import Client
from nicegui.page import page

from openscientist.job.types import JobInfo, JobStatus
from openscientist.webapp_components.components.banners import render_error_card
from openscientist.webapp_components.error_handler import get_user_friendly_error
from tests.webapp.css_layout import box_by_id, layout

#: The width the steps get inside the card on a 390px phone.
_PHONE_STEPS_WIDTH = 282


@pytest.fixture
def step_rows() -> Iterator[list[ui.row]]:
    """The step rows of the card an unexpected error renders."""
    job = JobInfo(
        job_id="j1",
        research_question="Q?",
        status=JobStatus.FAILED,
        created_at="2026-02-05T09:00:00",
    )
    client = Client(page(""))
    with client:
        render_error_card(get_user_friendly_error("KeyError: 'column'"), job, Path("/nonexistent"))
        rows = [
            e
            for e in client.elements.values()
            if isinstance(e, ui.row)
            and [getattr(c, "text", None) for c in e.default_slot.children][:1] == ["•"]
        ]
    yield rows
    client.delete()


@pytest.mark.requires_weasyprint
def test_a_step_that_wraps_on_a_phone_stays_beside_its_bullet(step_rows: list[ui.row]) -> None:
    fragment = ""
    for index, row in enumerate(step_rows):
        bullet, text = row.default_slot.children
        assert isinstance(bullet, ui.label) and isinstance(text, ui.label)
        fragment += (
            f'<div class="{" ".join(row.classes)}">'
            f'<div id="bullet-{index}" class="{" ".join(bullet.classes)}">{bullet.text}</div>'
            f'<div id="text-{index}" class="{" ".join(text.classes)}">{escape(text.text)}</div>'
            "</div>"
        )
    boxes = layout(fragment, quasar=True, page_width=_PHONE_STEPS_WIDTH)

    wrapped = []
    for index in range(len(step_rows)):
        bullet_box = box_by_id(boxes, f"bullet-{index}")
        text_box = box_by_id(boxes, f"text-{index}")
        assert float(text_box.position_y) == pytest.approx(float(bullet_box.position_y), abs=1)
        assert float(text_box.position_x) > float(bullet_box.position_x)
        wrapped.append(float(text_box.height) > float(bullet_box.height) * 1.5)
    assert any(wrapped), "one step is long enough to wrap"
