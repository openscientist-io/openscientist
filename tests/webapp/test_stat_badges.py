"""Stat badges and the iteration progress bar rendered in a simulated browser."""

import pytest
from nicegui import ui
from nicegui.client import Client
from nicegui.testing import user_simulation

from openscientist.job.types import JobStatus
from openscientist.webapp_components.components.common import (
    StatBadge,
    render_iteration_progress,
    render_stat_badges,
)


def _badges(client: Client) -> dict[str, tuple[str, str | None]]:
    """Each badge's alt text mapped to its visible text and its tooltip."""
    with client:
        found: dict[str, tuple[str, str | None]] = {}
        for badge in client.elements.values():
            if isinstance(badge, ui.badge):
                descendants = list(badge.descendants())
                visible = " ".join(e.text for e in descendants if isinstance(e, ui.label))
                tooltip = next((e.text for e in descendants if isinstance(e, ui.tooltip)), None)
                found[badge.props["aria-label"]] = (visible, tooltip)
        return found


def _progress(client: Client) -> tuple[dict[str, object], list[str]]:
    """The progress bar's accessible props and each segment's state, done,
    current or pending."""
    with client:
        bar = next(e for e in client.elements.values() if e.props.get("role") == "progressbar")
        accessible = {
            key: bar.props[key]
            for key in ("aria-label", "aria-valuemin", "aria-valuemax", "aria-valuenow")
        }
        states = []
        for segment in bar.default_slot.children:
            if isinstance(segment, ui.tooltip):
                continue
            if "animate-pulse" in segment.classes:
                states.append("current")
            elif "bg-gray-200" in segment.classes:
                states.append("pending")
            else:
                states.append(next(c for c in segment.classes if c.startswith("bg-")))
        tooltip = next((e.text for e in bar.descendants() if isinstance(e, ui.tooltip)), None)
        accessible["tooltip"] = tooltip
        return accessible, states


@pytest.mark.asyncio
async def test_a_stat_badge_shows_its_text_and_names_its_value_in_the_alt_text() -> None:
    def page() -> None:
        render_stat_badges(
            [
                StatBadge("Model", "Claude Opus 4", "cyan", text="Claude Opus 4"),
                StatBadge("Findings", 3, "green", text="3 findings"),
                ("Total Jobs", 7, ""),
            ]
        )

    async with user_simulation(root=page) as browser:
        client = await browser.open("/")
        assert _badges(client) == {
            "Model: Claude Opus 4": ("Claude Opus 4", "Model: Claude Opus 4"),
            "Findings: 3": ("3 findings", "Findings: 3"),
            "Total Jobs: 7": ("Total Jobs: 7", None),
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("done", "total", "status", "label", "now", "states"),
    [
        (
            2,
            5,
            JobStatus.RUNNING,
            "Progress: 2 of 5 iterations",
            2,
            ["bg-teal-500", "bg-teal-500", "current", "pending", "pending"],
        ),
        (
            2,
            4,
            JobStatus.AWAITING_FEEDBACK,
            "Progress: 2 of 4 iterations",
            2,
            ["bg-orange-500", "bg-orange-500", "pending", "pending"],
        ),
        (
            3,
            5,
            JobStatus.COMPLETED,
            "Progress: 3 of 5 iterations",
            3,
            ["bg-green-500"] * 3 + ["pending"] * 2,
        ),
        (
            1,
            3,
            JobStatus.CANCELLED,
            "Progress: 1 of 3 iterations",
            1,
            ["bg-gray-500", "pending", "pending"],
        ),
        (
            6,
            4,
            JobStatus.RUNNING,
            "Progress: 4 of 4 iterations",
            4,
            ["bg-teal-500"] * 4,
        ),
    ],
    ids=["running", "awaiting-feedback", "ended-early", "cancelled", "past-the-limit"],
)
async def test_the_progress_bar_colours_each_iteration_by_its_state(
    done: int, total: int, status: JobStatus, label: str, now: int, states: list[str]
) -> None:
    def page() -> None:
        render_iteration_progress(done, total, status)

    async with user_simulation(root=page) as browser:
        client = await browser.open("/")
        assert _progress(client) == (
            {
                "aria-label": label,
                "aria-valuemin": 0,
                "aria-valuemax": total,
                "aria-valuenow": now,
                "tooltip": label,
            },
            states,
        )
