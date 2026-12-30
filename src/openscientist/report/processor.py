"""Figure tag post-processor.

Parses ``{{figure:filename|caption=...|width=...}}`` tags in markdown and
replaces them with HTML ``<figure>`` elements (or plain-text fallbacks).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from openscientist.job_files import JobFile

logger = logging.getLogger(__name__)

# Matches {{figure:filename.png|caption=...|width=...}}
_FIGURE_TAG_RE = re.compile(
    r"\{\{figure:(?P<filename>[^|}\s]+)"  # filename (required)
    r"(?P<params>(?:\|[^}]*)?)"  # optional |key=value params
    r"\}\}"
)

# A line that opens or closes a fenced code block (``` or ~~~).
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")


def isolate_figure_tags(markdown: str) -> str:
    """Put each inline ``{{figure:...}}`` tag on its own line so the block-level
    ``FigureBlockProcessor`` can convert it to an embedded ``<figure>``.

    The report model routinely appends figure tags to the end of bullet/text
    lines, but the HTML renderer only fires on a tag that is alone in its own
    block; without this step inline tags are left as raw text and no image
    embeds. Tags inside fenced code blocks and markdown table rows are left
    untouched (isolating them would corrupt the code/table).
    """
    return _replace_figure_tags(markdown, in_text=lambda tag: tag, in_table=lambda tag: tag)


def resolve_figure_tags(markdown: str, figure_html: Callable[[str], str]) -> str:
    """Put ``figure_html`` of each figure tag in its place, as a block of its
    own. A table cell holds no block, so there the caption replaces the tag."""
    return _replace_figure_tags(markdown, in_text=figure_html, in_table=_tag_caption)


def _tag_caption(tag: str) -> str:
    match = _FIGURE_TAG_RE.fullmatch(tag)
    assert match is not None
    return _parse_params(match["params"]).get("caption") or match["filename"]


def _replace_figure_tags(
    markdown: str, *, in_text: Callable[[str], str], in_table: Callable[[str], str]
) -> str:
    """Replace each figure tag outside fenced code, setting those outside table
    rows on their own line."""
    out: list[str] = []
    in_fence = False
    for line in markdown.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence or not _FIGURE_TAG_RE.search(line):
            out.append(line)
            continue
        # Figure params use '|', so test for a *residual* pipe after stripping
        # the tags: that signals a genuine table row, which stays on one line.
        if "|" in _FIGURE_TAG_RE.sub("", line):
            out.append(_FIGURE_TAG_RE.sub(lambda m: in_table(m.group(0)), line))
            continue
        out.append(_FIGURE_TAG_RE.sub(lambda m: "\n\n" + in_text(m.group(0)) + "\n\n", line))
    return "\n".join(out)


def _parse_params(raw: str) -> dict[str, str]:
    """Parse ``|key=value|key2=value2`` into a dict."""
    params: dict[str, str] = {}
    if not raw:
        return params
    for part in raw.lstrip("|").split("|"):
        if "=" in part:
            key, value = part.split("=", 1)
            params[key.strip()] = value.strip()
    return params


def _resolve_image_src(image: JobFile, use_base64: bool, job_dir: Path, files_url: str = "") -> str:
    """Return image src attribute: its URL under ``files_url`` when given, else
    a base64 data URI or a file:// URI.

    The figure bytes are read from the fd the file was opened on, so a link
    planted over the file afterwards cannot redirect the embed. Takes
    ownership of the handle and closes it."""
    if files_url:
        src = files_url + quote(image.path.relative_to(job_dir).as_posix())
    elif use_base64:
        import base64

        data = image.read_all()
        b64 = base64.b64encode(data).decode("ascii")
        src = f"data:image/png;base64,{b64}"
    else:
        src = image.path.as_uri()
    image.close()
    return src
