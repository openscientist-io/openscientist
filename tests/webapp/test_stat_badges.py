"""Stat badges rendered in a simulated browser."""

import pytest
from nicegui import ui
from nicegui.client import Client
from nicegui.testing import user_simulation

from openscientist.webapp_components.components.common import StatBadge, render_stat_badges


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
