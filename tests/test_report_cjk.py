"""A report written in Chinese, Japanese or Korean prints its own characters in the PDF."""

from __future__ import annotations

from pathlib import Path

import pymupdf  # type: ignore[import-untyped]
import pytest

from openscientist.report.pdf import render_public_report_pdf

_LINES = (
    "细胞代谢研究",
    "中文：线粒体功能与能量代谢",
    "日本語：ひらがなとカタカナの検証",
    "한국어: 세포 대사 연구",
)
_LATIN = "Latin text stays in its own typeface."


def _is_cjk(char: str) -> bool:
    return ord(char) >= 0x2E80


@pytest.mark.requires_weasyprint
def test_cjk_text_is_drawn_with_real_glyphs(tmp_path: Path) -> None:
    (tmp_path / "final_report.md").write_text(
        f"# {_LINES[0]}\n\n" + "".join(f"{line}\n\n" for line in _LINES[1:]) + f"{_LATIN}\n",
        encoding="utf-8",
    )
    with pymupdf.open(stream=render_public_report_pdf(tmp_path), filetype="pdf") as doc:
        page = doc[0]
        text = page.get_text()
        spans = page.get_texttrace()

    for line in (*_LINES, _LATIN):
        assert line in text

    missing = [chr(char[0]) for span in spans for char in span["chars"] if char[1] == 0]
    assert missing == []

    cjk_fonts = {span["font"] for span in spans if any(_is_cjk(chr(c[0])) for c in span["chars"])}
    latin_fonts = {
        span["font"]
        for span in spans
        if any(chr(c[0]).isascii() and chr(c[0]).isalpha() for c in span["chars"])
    }
    assert cjk_fonts
    assert latin_fonts.isdisjoint(cjk_fonts)
