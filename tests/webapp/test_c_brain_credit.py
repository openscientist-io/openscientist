"""The navigator credits C-BRAIN under the OpenScientist title, its name on a white chip with a red AI."""

from html.parser import HTMLParser

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from openscientist.webapp_components.components.navigation import render_navigator


class _Styled(HTMLParser):
    """Each text run of an HTML fragment with the classes around it, outermost first."""

    def __init__(self) -> None:
        super().__init__()
        self.classes: list[list[str]] = []
        self.runs: list[tuple[str, tuple[list[str], ...]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.classes.append((dict(attrs).get("class") or "").split())

    def handle_endtag(self, tag: str) -> None:
        self.classes.pop()

    def handle_data(self, data: str) -> None:
        self.runs.append((data, tuple(self.classes)))


@pytest.mark.asyncio
async def test_the_navigator_credits_c_brain_on_a_white_chip_with_its_red_ai() -> None:
    async with user_simulation(root=render_navigator) as browser:
        await browser.open("/")
        await browser.should_see("OpenScientist")
        fragments = [element.content for element in browser.find(ui.html).elements]
    credits = [fragment for fragment in fragments if "C-BR" in fragment]
    assert len(credits) == 1
    parsed = _Styled()
    parsed.feed(credits[0])
    assert "".join(text for text, _ in parsed.runs) == "by C-BRAIN"
    (ai_classes,) = [classes for text, classes in parsed.runs if text == "AI"]
    assert "text-[#aa0010]" in ai_classes[-1]
    assert all("text-[#aa0010]" not in classes[-1] for text, classes in parsed.runs if text != "AI")
    chip = ai_classes[-2]
    assert "bg-white" in chip
    assert "text-black" in chip
    (by_classes,) = [classes for text, classes in parsed.runs if text == "by"]
    assert "text-white" in by_classes[0]
    assert all("bg-white" not in classes for classes in by_classes)
