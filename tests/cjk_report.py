"""A report in Chinese, Japanese and Korean, and the check that a PDF draws it."""

from __future__ import annotations

from pathlib import Path

import pymupdf  # type: ignore[import-untyped]

_LINES = (
    "细胞代谢研究",
    "中文：线粒体功能与能量代谢",
    "日本語：ひらがなとカタカナの検証",
    "한국어: 세포 대사 연구",
)
_LATIN = "Latin text stays in its own typeface."


def _is_cjk(char: str) -> bool:
    return ord(char) >= 0x2E80


def write_cjk_report(job_dir: Path) -> None:
    """Write the report as the job's ``final_report.md``."""
    (job_dir / "final_report.md").write_text(
        f"# {_LINES[0]}\n\n" + "".join(f"{line}\n\n" for line in _LINES[1:]) + f"{_LATIN}\n",
        encoding="utf-8",
    )


def assert_cjk_drawn(pdf: bytes) -> None:
    """Assert the PDF reads back as the report, draws every glyph, and keeps
    the Latin text out of the CJK fonts."""
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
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
