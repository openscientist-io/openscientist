"""How the report's content fits what shows it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openscientist.report.renderer import render_report_html
from tests.webapp.css_layout import _boxes

_WIDE_TABLE = "\n".join(
    "|" + "|".join([cell] * 12) + "|" for cell in ("Interpretation", "---", "strengthening")
)


def _layout(job_dir: Path, media_type: str, markdown: str) -> tuple[Any, list[Any]]:
    """The first page of the report, and its boxes."""
    import weasyprint  # type: ignore[import-untyped]

    report = job_dir / "final_report.md"
    report.write_text(markdown, encoding="utf-8")
    html = render_report_html(report, job_dir, embed_images=True)
    page = weasyprint.HTML(string=html, media_type=media_type).render().pages[0]._page_box
    return page, list(_boxes(page))


def _box(boxes: list[Any], tag: str) -> Any:
    return next(box for box in boxes if getattr(box, "element_tag", None) == tag)


def _text_inset(job_dir: Path, media_type: str) -> float:
    """How far the report's article starts inside the page's content area."""
    page, boxes = _layout(job_dir, media_type, "# Title\n\nSome text.\n")
    return float(_box(boxes, "article").content_box_x() - page.content_box_x())


@pytest.mark.requires_weasyprint
def test_report_text_keeps_off_the_frame_edge_on_screen(tmp_path: Path) -> None:
    assert _text_inset(tmp_path, "screen") == 16


@pytest.mark.requires_weasyprint
def test_the_pdf_adds_nothing_to_its_page_margins(tmp_path: Path) -> None:
    assert _text_inset(tmp_path, "print") == 0


@pytest.mark.requires_weasyprint
@pytest.mark.parametrize("prefix", ["", "> "], ids=["top level", "in a quote"])
def test_a_wide_table_scrolls_by_itself_on_screen(tmp_path: Path, prefix: str) -> None:
    markdown = "\n".join(prefix + line for line in _WIDE_TABLE.splitlines())
    _, boxes = _layout(tmp_path, "screen", markdown)
    article = _box(boxes, "article")
    scroller = _box(boxes, "div")
    assert _box(boxes, "table").width > article.width
    assert scroller.width <= article.width
    assert scroller.style["overflow"] == "auto"


@pytest.mark.requires_weasyprint
def test_the_pdf_clips_no_table(tmp_path: Path) -> None:
    _, boxes = _layout(tmp_path, "print", _WIDE_TABLE)
    assert all(box.style["overflow"] == "visible" for box in boxes if box.element_tag == "div")


@pytest.mark.requires_weasyprint
def test_a_long_word_breaks_on_screen(tmp_path: Path) -> None:
    _, boxes = _layout(tmp_path, "screen", "https://example.org/" + "a" * 300)
    article = _box(boxes, "article")
    lines = [box for box in boxes if type(box).__name__ == "TextBox" and "aaa" in box.text]
    assert lines
    assert all(line.width <= article.width for line in lines)
