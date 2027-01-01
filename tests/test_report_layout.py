"""The space between the report's text and the edge of what shows it."""

from __future__ import annotations

from pathlib import Path

import pytest

from openscientist.report.renderer import render_report_html
from tests.webapp.css_layout import _boxes


def _text_inset(job_dir: Path, media_type: str) -> float:
    """How far the report's article starts inside the page's content area."""
    import weasyprint  # type: ignore[import-untyped]

    report = job_dir / "final_report.md"
    report.write_text("# Title\n\nSome text.\n", encoding="utf-8")
    html = render_report_html(report, job_dir, embed_images=True)
    page = weasyprint.HTML(string=html, media_type=media_type).render().pages[0]._page_box
    article = next(box for box in _boxes(page) if getattr(box, "element_tag", None) == "article")
    return float(article.content_box_x() - page.content_box_x())


@pytest.mark.requires_weasyprint
def test_report_text_keeps_off_the_frame_edge_on_screen(tmp_path: Path) -> None:
    assert _text_inset(tmp_path, "screen") == 16


@pytest.mark.requires_weasyprint
def test_the_pdf_adds_nothing_to_its_page_margins(tmp_path: Path) -> None:
    assert _text_inset(tmp_path, "print") == 0
