"""Tests for figure-tag isolation and HTML rendering.

Regression coverage for the inline-figure bug: the report model appends
``{{figure:...}}`` tags to the end of bullet/text lines, but the block-level
``FigureBlockProcessor`` only converts tags alone on their own line, so figures
never embedded. ``isolate_figure_tags`` puts them on their own line first.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from openscientist import artifact_packager
from openscientist.job_files import JobFile
from openscientist.report import md_figure_ext
from openscientist.report.processor import isolate_figure_tags
from openscientist.report.renderer import render_report_html

# A minimal valid 1x1 PNG so the renderer can read/base64 it.
_PNG_1x1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d49444154789c6200010000050001"
    "0d0a2db40000000049454e44ae426082"
)


# --- isolate_figure_tags (pure string in/out) ---------------------------------


def test_inline_tag_on_bullet_is_split_onto_its_own_line() -> None:
    src = "* **Palmitic acid** - p = 0.008.{{figure:fa.png|caption=Boxplot}}"
    out = isolate_figure_tags(src)
    lines = [ln for ln in out.split("\n") if ln.strip()]
    # The tag now stands alone (no leading text on its line).
    assert "{{figure:fa.png|caption=Boxplot}}" in lines
    assert any(ln.strip().startswith("* **Palmitic acid**") for ln in lines)


def test_multiple_tags_on_one_line_each_isolated() -> None:
    src = "text {{figure:a.png|caption=A}} more {{figure:b.png|caption=B}} end"
    out = isolate_figure_tags(src)
    standalone = [ln.strip() for ln in out.split("\n") if ln.strip()]
    assert "{{figure:a.png|caption=A}}" in standalone
    assert "{{figure:b.png|caption=B}}" in standalone


def test_tag_inside_fenced_code_block_is_left_raw() -> None:
    src = "```\nshow {{figure:x.png|caption=C}} here\n```"
    out = isolate_figure_tags(src)
    # The fenced content is unchanged (the tag was not split out).
    assert "show {{figure:x.png|caption=C}} here" in out


def test_genuine_table_row_is_left_intact() -> None:
    src = "| Metabolite | p |\n| FA 16:0 | 0.008 |"
    assert isolate_figure_tags(src) == src


def test_parameterized_tag_is_not_mistaken_for_a_table_row() -> None:
    # The tag's own '|' separator must not cause the line to be skipped.
    src = "Finding here.{{figure:fa.png|caption=Boxplot|width=80%}}"
    out = isolate_figure_tags(src)
    assert any(
        ln.strip() == "{{figure:fa.png|caption=Boxplot|width=80%}}" for ln in out.split("\n")
    )


# --- end-to-end rendering -----------------------------------------------------


def _job_dir(tmp_path: Path, *figures: str) -> Path:
    prov = tmp_path / "provenance"
    prov.mkdir()
    for name in figures:
        (prov / name).write_bytes(_PNG_1x1)
    return tmp_path


def _render(tmp_path: Path, markdown: str, *, embed: bool = False) -> str:
    md_path = tmp_path / "final_report.md"
    md_path.write_text(markdown, encoding="utf-8")
    return render_report_html(md_path, tmp_path, embed_images=embed)


def test_inline_figure_embeds_in_html(tmp_path: Path) -> None:
    job_dir = _job_dir(tmp_path, "fa.png")
    md = "## Findings\n\n* **Palmitic acid** - p = 0.008.{{figure:fa.png|caption=Boxplot of FA}}\n"
    html = _render(job_dir, md)
    assert "<img" in html
    assert "<figcaption" in html
    assert "Boxplot of FA" in html
    assert "{{figure" not in html  # the raw tag must be gone


def test_inline_figure_embeds_base64_when_requested(tmp_path: Path) -> None:
    job_dir = _job_dir(tmp_path, "fa.png")
    md = "Text.{{figure:fa.png|caption=Cap}}"
    html = _render(job_dir, md, embed=True)
    assert html.count("data:image") == 1


def test_standalone_tag_not_double_rendered(tmp_path: Path) -> None:
    job_dir = _job_dir(tmp_path, "fa.png")
    md = "## Section\n\n{{figure:fa.png|caption=Standalone}}\n\nMore text.\n"
    html = _render(job_dir, md)
    assert html.count("<img") == 1


def test_two_inline_tags_produce_two_images(tmp_path: Path) -> None:
    job_dir = _job_dir(tmp_path, "a.png", "b.png")
    md = "* A.{{figure:a.png|caption=A}}\n* B.{{figure:b.png|caption=B}}\n"
    html = _render(job_dir, md)
    assert html.count("<img") == 2


def test_missing_figure_falls_back_to_caption_text(tmp_path: Path) -> None:
    job_dir = _job_dir(tmp_path)  # no figure files
    md = "Finding.{{figure:nope.png|caption=Missing figure}}"
    html = _render(job_dir, md)
    assert "[Figure: Missing figure]" in html
    assert "<img" not in html
    assert "{{figure" not in html


@pytest.mark.parametrize(
    "source",
    ["{{figure:fa.png|caption=Grown figure}}", "![Grown figure](provenance/fa.png)"],
    ids=["tag", "image"],
)
def test_a_figure_that_grows_past_the_cap_while_rendered_is_dropped_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """The agent may keep appending to a figure while the report is
    rendered: that figure becomes its caption, the report still renders, and
    the figure's file is closed."""
    job_dir = _job_dir(tmp_path, "fa.png", "ok.png")
    monkeypatch.setattr(artifact_packager, "MAX_ARTIFACT_FILE_SIZE_BYTES", 1024)
    opened: list[JobFile] = []

    def open_then_grow(job_dir: Path, relative: str, public_reader: bool = False) -> JobFile | None:
        image = artifact_packager.artifact_file(job_dir, relative, public_reader)
        if image is not None:
            opened.append(image)
            if image.path.name == "fa.png":
                with image.path.open("ab") as appended:
                    appended.write(b"x" * 4096)
        return image

    monkeypatch.setattr(md_figure_ext, "artifact_file", open_then_grow)
    html = _render(job_dir, f"{source}\n\n{{{{figure:ok.png|caption=Kept}}}}\n", embed=True)
    assert "Grown figure" in html
    assert html.count("data:image") == 1
    assert opened and all(image._closed for image in opened)


# --- figures come only from the job's own artifacts ---------------------------

_SECRET = b"OPENSCIENTIST_SECRET_KEY=not-for-reports"


@pytest.mark.parametrize("embed", [True, False], ids=["browser", "pdf"])
@pytest.mark.parametrize(
    "source",
    [
        "{{figure:../../outside/secret.png|caption=Leak}}",
        "{{figure:../.omp-home/agent.db|caption=Leak}}",
        "{{figure:linked.png|caption=Leak}}",
        "![Leak](../outside/secret.png)",
        "![Leak](.omp-home/agent.db)",
        "![Leak](provenance/linked.png)",
    ],
)
def test_a_figure_outside_the_jobs_artifacts_embeds_nothing(
    tmp_path: Path, source: str, embed: bool
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(_SECRET)
    (tmp_path / "job").mkdir()
    job_dir = _job_dir(tmp_path / "job")
    (job_dir / ".omp-home").mkdir()
    (job_dir / ".omp-home" / "agent.db").write_bytes(_SECRET)
    (job_dir / "provenance" / "linked.png").symlink_to(outside / "secret.png")
    html = _render(job_dir, f"Finding.\n\n{source}\n", embed=embed)
    assert base64.b64encode(_SECRET).decode() not in html
    assert "file://" not in html


def test_a_figure_among_the_jobs_artifacts_still_embeds(tmp_path: Path) -> None:
    job_dir = _job_dir(tmp_path, "fa.png")
    html = _render(job_dir, "{{figure:fa.png|caption=A}}\n\n![B](provenance/fa.png)\n", embed=True)
    assert html.count(f"data:image/png;base64,{base64.b64encode(_PNG_1x1).decode()}") == 2


def test_the_footer_names_the_run_environment(tmp_path: Path) -> None:
    md_path = tmp_path / "final_report.md"
    md_path.write_text("# Report", encoding="utf-8")
    html = render_report_html(
        md_path, tmp_path, run_environment="Run environment: OpenScientist abc123def456"
    )
    footer = html[html.index("<footer") :]
    assert "Run environment: OpenScientist abc123def456" in footer


def test_the_run_environment_is_escaped(tmp_path: Path) -> None:
    """The agent's database login can write the recorded environment."""
    md_path = tmp_path / "final_report.md"
    md_path.write_text("# Report", encoding="utf-8")
    html = render_report_html(md_path, tmp_path, run_environment="<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_the_report_adds_no_em_dash_of_its_own(tmp_path: Path) -> None:
    """The writing rules forbid the em dash, so the template's own text uses none."""
    html = _render(tmp_path, "# Report\n\nPlain text.\n")
    assert "\u2014" not in html
    assert "&mdash;" not in html
