"""Figure tag post-processor.

Parses ``{{figure:filename|caption=...|width=...}}`` tags in markdown and
replaces them with HTML ``<figure>`` elements (or plain-text fallbacks).
"""

from __future__ import annotations

import logging
import re

from openscientist.job_files import JobFile, JobFileError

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
        # the tags: that signals a genuine table row, which we leave intact.
        if "|" in _FIGURE_TAG_RE.sub("", line):
            out.append(line)
            continue
        out.append(_FIGURE_TAG_RE.sub(lambda m: "\n\n" + m.group(0) + "\n\n", line))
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


def _resolve_image_src(image: JobFile, use_base64: bool) -> str | None:
    """Return image src attribute — either a base64 data URI or a file:// URI,
    or None when the figure grew past its size cap while it was read.

    The figure bytes are read from the fd the file was opened on, so a link
    planted over the file afterwards cannot redirect the embed. Takes
    ownership of the handle and closes it."""
    with image:
        if not use_base64:
            return image.path.as_uri()
        import base64

        try:
            data = image.read_all()
        except JobFileError:
            logger.warning("Figure grew past its size cap while read: %s", image.path)
            return None
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:image/png;base64,{b64}"


def strip_figure_tags(markdown: str) -> str:
    """Replace ``{{figure:...}}`` tags with plain-text captions.

    Used for the fpdf2 fallback renderer which has no image support.

    Args:
        markdown: Raw markdown with figure tags.

    Returns:
        Markdown with tags replaced by ``[Figure: caption]`` text.
    """

    def _replace_tag(match: re.Match[str]) -> str:
        params = _parse_params(match.group("params"))
        caption = params.get("caption", match.group("filename"))
        return f"\n\n[Figure: {caption}]\n\n"

    return _FIGURE_TAG_RE.sub(_replace_tag, markdown)
