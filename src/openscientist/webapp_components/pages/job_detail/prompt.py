"""The research question as the job page shows it.

The question reads as the scientist wrote it, justified and hyphenated. A long
question starts collapsed behind Show more. The attached files follow a page at
a time, images shown inline and other files as links.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote
from uuid import UUID

from nicegui import ui

from openscientist.sizes import format_size
from openscientist.webapp_components.components.common import (
    DEFAULT_LANGUAGE,
    FONTAWESOME_HEAD_HTML,
)
from openscientist.webapp_components.components.paged_table import PagedTable, PageLoader

#: Attached files a browser shows inline. TIFF and other scientific image
#: formats are listed as files, because no browser renders them.
_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".avif"}
)


def _is_inline_image(file_name: str) -> bool:
    """Whether an attached file is an image a browser shows inline."""
    return PurePosixPath(file_name).suffix.lower() in _IMAGE_EXTENSIONS


#: Above this many characters the question starts collapsed behind Show more.
_COLLAPSE_CHARS = 2500

_FILE_ICONS: dict[str, str] = {
    ".pdf": "fa-file-pdf",
    ".csv": "fa-file-csv",
    ".tsv": "fa-file-csv",
    ".xls": "fa-file-excel",
    ".xlsx": "fa-file-excel",
    ".doc": "fa-file-word",
    ".docx": "fa-file-word",
    ".ppt": "fa-file-powerpoint",
    ".pptx": "fa-file-powerpoint",
    ".zip": "fa-file-zipper",
    ".gz": "fa-file-zipper",
    ".tgz": "fa-file-zipper",
    ".tar": "fa-file-zipper",
    ".bz2": "fa-file-zipper",
    ".xz": "fa-file-zipper",
    ".7z": "fa-file-zipper",
    ".txt": "fa-file-lines",
    ".md": "fa-file-lines",
    ".rtf": "fa-file-lines",
    ".py": "fa-file-code",
    ".r": "fa-file-code",
    ".ipynb": "fa-file-code",
    ".json": "fa-file-code",
    ".xml": "fa-file-code",
    ".yaml": "fa-file-code",
    ".yml": "fa-file-code",
    ".sh": "fa-file-code",
    ".tif": "fa-file-image",
    ".tiff": "fa-file-image",
}

_PROMPT_CSS = """
<style>
.os-prompt-question { text-align: justify; text-wrap: pretty; -webkit-hyphens: auto;
  hyphens: auto; hyphenate-limit-chars: 6 3 3; }
.os-prompt-body { position: relative; }
.os-prompt-collapsed { max-height: 28rem; overflow: hidden; }
.os-prompt-collapsed::after { content: ""; position: absolute; left: 0; right: 0; bottom: 0;
  height: 4rem; pointer-events: none;
  background: linear-gradient(to bottom, rgba(255, 255, 255, 0), #fff); }
.os-attachment-image { max-height: 14rem; max-width: 100%; border-radius: .25rem;
  border: 1px solid #e5e7eb; }
.os-attachment { display: inline-flex; align-items: center; gap: .4rem; padding: .25rem .6rem;
  border: 1px solid #e5e7eb; border-radius: 9999px; color: #374151; text-decoration: none;
  font-size: .875rem; }
.os-attachment:hover { background: #f9fafb; }
.os-attachment i { color: #6b7280; }
</style>
"""


def attachment_url(job_id: str, file_path: str) -> str:
    """The job file route serving an attachment at its job-relative path."""
    return f"/web/jobs/{job_id}/files/{quote(file_path)}"


def _file_icon(name: str) -> str:
    return _FILE_ICONS.get(PurePosixPath(name).suffix.lower(), "fa-file")


def attachment_row(
    job_id: str, file_id: UUID, name: str, file_path: str, size: int
) -> dict[str, Any]:
    """The table row of an attached file, as the viewer may open it."""
    return {
        "id": str(file_id),
        "name": name,
        "url": attachment_url(job_id, file_path),
        "image": _is_inline_image(name),
        "icon": _file_icon(name),
        "title": f"{name} ({format_size(size)})",
    }


_ATTACHMENT_ITEM_SLOT = r"""
<div class="q-pa-xs">
  <a v-if="props.row.image" :href="props.row.url" target="_blank" rel="noopener noreferrer"
     :title="props.row.title">
    <img class="os-attachment-image" :src="props.row.url" :alt="props.row.name">
  </a>
  <a v-else class="os-attachment" :href="props.row.url" target="_blank"
     rel="noopener noreferrer" :title="props.row.title">
    <i :class="['fa-solid', props.row.icon]"></i>
    <span>{{ props.row.name }}</span>
  </a>
</div>
"""


def _show_as_grid(table: ui.table) -> None:
    table.props("grid hide-header flat")
    table.add_slot("item", _ATTACHMENT_ITEM_SLOT)


async def render_attachments(load: PageLoader) -> None:
    """The attached files ``load`` pages through in upload order, images shown
    inline and other files as links, nothing at all while there are none."""
    table = PagedTable(
        load,
        columns=[{"name": "name", "label": "Name", "field": "name", "align": "left"}],
        row_key="id",
        search_placeholder=None,
        empty=lambda: None,
        error_message="Failed to load the attached files",
        marker="attachments",
        setup=_show_as_grid,
    )
    await table.reload()


_DATASET_ITEM_SLOT = r"""
<div class="q-pa-xs">
  <a class="os-attachment" :href="'/dataset/' + props.row.slug" :title="props.row.title">
    <i class="fa-solid fa-database"></i>
    <span>{{ props.row.name }}, version {{ props.row.version }}</span>
  </a>
</div>
"""


def _show_datasets_as_grid(table: ui.table) -> None:
    table.props("grid hide-header flat")
    table.add_slot("item", _DATASET_ITEM_SLOT)


async def render_job_datasets(load: PageLoader) -> None:
    """The dataset versions ``load`` pages through by name, each linking to its
    dataset's page, nothing at all while there are none."""
    table = PagedTable(
        load,
        columns=[{"name": "name", "label": "Name", "field": "name", "align": "left"}],
        row_key="slug",
        search_placeholder=None,
        empty=lambda: None,
        error_message="Failed to load the job's datasets",
        marker="job-datasets",
        setup=_show_datasets_as_grid,
    )
    await table.reload()


_PRIOR_JOB_ITEM_SLOT = r"""
<div class="q-pa-xs">
  <a class="os-attachment" :href="'/job/' + props.row.id" :title="props.row.title">
    <i class="fa-solid fa-clock-rotate-left"></i>
    <span>{{ props.row.title }}</span>
  </a>
</div>
"""


def _show_prior_jobs_as_grid(table: ui.table) -> None:
    table.props("grid hide-header flat")
    table.add_slot("item", _PRIOR_JOB_ITEM_SLOT)


async def render_prior_jobs(load: PageLoader) -> None:
    """The earlier jobs ``load`` pages through, each linking to its page,
    nothing at all while there are none."""
    table = PagedTable(
        load,
        columns=[{"name": "title", "label": "Title", "field": "title", "align": "left"}],
        row_key="id",
        search_placeholder=None,
        empty=lambda: None,
        error_message="Failed to load the job's earlier jobs",
        marker="prior-jobs",
        setup=_show_prior_jobs_as_grid,
    )
    await table.reload()


def _toggle_collapsed(body: ui.element, button: ui.button) -> None:
    if "os-prompt-collapsed" in body.classes:
        body.classes(remove="os-prompt-collapsed")
        button.set_text("Show less")
    else:
        body.classes(add="os-prompt-collapsed")
        button.set_text("Show more")


def add_prompt_head_html() -> None:
    """The question card's styles and the Font Awesome icons of its attachments."""
    ui.add_head_html(_PROMPT_CSS + FONTAWESOME_HEAD_HTML)


def render_research_question(research_question: str) -> None:
    """The question as the scientist wrote it, with a Show more for a long question."""
    with ui.column().classes("w-full gap-1"):
        with ui.element("div").classes("os-prompt-body w-full") as body:
            ui.label(research_question).classes(
                "os-prompt-question text-base whitespace-pre-wrap"
            ).props(f"lang={DEFAULT_LANGUAGE}")
        if len(research_question) > _COLLAPSE_CHARS:
            body.classes(add="os-prompt-collapsed")
            more = ui.button("Show more").props("flat dense no-caps color=primary")
            more.on_click(lambda: _toggle_collapsed(body, more))
