"""Graphviz diagrams in the final report.

A fenced ```dot block in the report's markdown becomes an inline SVG drawn by
Graphviz, which the browser and WeasyPrint both render. The DOT source is
agent-written, so Graphviz runs with its image file access closed, under a
timeout and a size cap, and the SVG keeps only drawing elements, without
links, images or stylesheets that could reach outside the diagram.

A node may name a bundled drawing in its ``icon`` attribute. Graphviz only
leaves room for it, and the drawing goes into the finished SVG.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic

from markdown import Markdown  # type: ignore[import-untyped]
from markdown.extensions import Extension  # type: ignore[import-untyped]
from markdown.preprocessors import Preprocessor  # type: ignore[import-untyped]

from openscientist.drawings.catalogue import LICENSES, Drawing, load_catalogue, load_svg
from openscientist.drawings.svg import SVG_NS, XLINK_NS, clean

logger = logging.getLogger(__name__)

MAX_DOT_CHARS = 20_000
MAX_SVG_CHARS = 2_000_000
DOT_TIMEOUT_SECONDS = 10
MAX_REPORT_DIAGRAMS = 8
REPORT_DIAGRAM_BUDGET_SECONDS = 2.0
MAX_CACHED_DIAGRAMS = 16

_cache: OrderedDict[bytes, str | None] = OrderedDict()
_cache_lock = Lock()
_render_lock = Lock()

MAX_DIAGRAM_HEIGHT_POINTS = 540.0

# The most a drawing takes inside its node, and the space around it, in points.
_DRAWING_WIDTH = 76.0
_DRAWING_HEIGHT = 50.0
_DRAWING_MARGIN = 7.0

#: Defaults in the report's palette, which a diagram's own attributes override.
_DEFAULT_STYLE = (
    "-Gfontname=Helvetica",
    "-Gnodesep=0.3",
    "-Granksep=0.45",
    "-Nfontname=Helvetica",
    "-Nfontsize=12",
    "-Nshape=box",
    "-Nstyle=rounded,filled",
    "-Nfillcolor=#f4f6f9",
    "-Ncolor=#34495e",
    "-Nfontcolor=#2c3e50",
    "-Nmargin=0.15,0.08",
    "-Efontname=Helvetica",
    "-Efontsize=10",
    "-Ecolor=#5d6d7e",
)

# An opening fence, in a block quote or not, and the info string that marks a
# Graphviz block. Backticks later in the line make it inline code.
_FENCE_OPEN = re.compile(
    r"^(?P<quote>(?: *>)*)(?P<indent> *)(?P<fence>`{3,}+(?!.*`)|~{3,})\s*(?P<info>[\w+-]*)"
)
_NAMES_DRAWING = re.compile(r"\bicon\b")
# Graphviz escapes the agent's text, so only an inserted drawing matches.
_SHOWN_DRAWING = re.compile(r'<svg data-drawing="([^"]+)"')


def render_dot(source: str, *, deadline: float | None = None) -> str | None:
    """The diagram as a cleaned SVG fragment, or None when it cannot be drawn."""
    if len(source) > MAX_DOT_CHARS:
        logger.warning("Diagram of %d characters is over the %d cap", len(source), MAX_DOT_CHARS)
        return None
    key = hashlib.sha256(source.encode("utf-8")).digest()
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    # Uncached diagrams fall back to source instead of queuing behind Graphviz.
    if not _render_lock.acquire(blocking=False):
        return None
    try:
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        remaining = (
            DOT_TIMEOUT_SECONDS
            if deadline is None
            else min(DOT_TIMEOUT_SECONDS, deadline - monotonic())
        )
        if remaining <= 0:
            return None
        try:
            svg = _render_dot(source, remaining)
        except subprocess.TimeoutExpired as exc:
            logger.warning("Graphviz did not draw a diagram: %s", exc)
            if remaining < DOT_TIMEOUT_SECONDS:
                return None
            svg = None
        except OSError as exc:
            logger.warning("Graphviz did not draw a diagram: %s", exc)
            return None
        with _cache_lock:
            _cache[key] = svg
            if len(_cache) > MAX_CACHED_DIAGRAMS:
                _cache.popitem(last=False)
        return svg
    finally:
        _render_lock.release()


def _dot(source: str, timeout: float, *formats: str) -> list[str] | None:
    """Graphviz's output in each format, or None when it refuses the source."""
    # SERVER_NAME makes Graphviz refuse to load any file, so an image attribute
    # cannot pull a local file in. Graphviz 14 exits when GV_FILE_PATH is set.
    env = {"PATH": os.environ.get("PATH", ""), "SERVER_NAME": "openscientist"}
    first, *others = formats
    options = [option for name in others for option in (f"-T{name}", f"-oout.{name}")]
    with tempfile.TemporaryDirectory() as scratch:
        result = subprocess.run(
            ("dot", *options, f"-T{first}", *_DEFAULT_STYLE),
            input=source,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=scratch,
        )
        if result.returncode != 0 or not result.stdout or len(result.stdout) > MAX_SVG_CHARS:
            logger.warning("Graphviz refused a diagram: %s", result.stderr.strip()[:300])
            return None
        files = [Path(scratch, f"out.{name}") for name in others]
        return [result.stdout, *(file.read_text(encoding="utf-8") for file in files)]


def _nodes(geometry: str) -> list[dict[str, str]]:
    """The nodes of Graphviz's ``json0`` output, without its clusters."""
    # Graphviz copies control characters from the source unescaped.
    return [node for node in json.loads(geometry, strict=False).get("objects", []) if "pos" in node]


@dataclass(frozen=True)
class _PlacedDrawing:
    drawing: Drawing
    svg: ET.Element
    width: float
    height: float


def _place(identifier: str) -> _PlacedDrawing | None:
    drawing = load_catalogue().get(identifier)
    if drawing is None:
        logger.warning("A diagram names a drawing that does not exist: %.200s", identifier)
        return None
    svg = load_svg(drawing)
    _, _, width, height = map(float, svg.attrib["viewBox"].split())
    scale = min(_DRAWING_WIDTH / width, _DRAWING_HEIGHT / height)
    return _PlacedDrawing(drawing, svg, width * scale, height * scale)


def _make_room(source: str, timeout: float) -> tuple[str, dict[str, _PlacedDrawing]] | None:
    """The source with every node that names a drawing widened by it, and the
    drawing of each of those nodes."""
    laid_out = _dot(source, timeout, "dot", "json0")
    if laid_out is None:
        return None
    canonical, geometry = laid_out
    placed: dict[str, _PlacedDrawing] = {}
    widened = []
    for node in _nodes(geometry):
        # The parts of a record and the borders of a table would stay behind
        # when the label moves aside.
        if (
            not node.get("icon")
            or node.get("shape") in ("record", "Mrecord")
            or "<table" in node.get("label", "").lower()
        ):
            continue
        drawing = _place(node["icon"])
        if drawing is None:
            continue
        name = node["name"]
        placed[name] = drawing
        width = float(node["width"]) + (drawing.width + _DRAWING_MARGIN) / 72
        height = max(float(node["height"]), (drawing.height + 2 * _DRAWING_MARGIN) / 72)
        fill = "" if node.get("fillcolor") else ", fillcolor=white"
        quoted = name.replace('"', '\\"')
        widened.append(
            f'"{quoted}" [shape=box, fixedsize=false, width={width:.3f}, height={height:.3f}{fill}]'
        )
    body = canonical.rstrip().removesuffix("}")
    return "\n".join((body, *widened, "}")), placed


def _insert_drawings(root: ET.Element, geometry: str, placed: dict[str, _PlacedDrawing]) -> None:
    groups = {
        group.findtext(f"{{{SVG_NS}}}title"): group
        for group in root.iter(f"{{{SVG_NS}}}g")
        if group.get("class") == "node"
    }
    for node in _nodes(geometry):
        drawing = placed.get(node["name"])
        group = groups.get(node["name"])
        if drawing is None or group is None:
            continue
        x, y = map(float, node["pos"].split(","))
        for text in group.iter(f"{{{SVG_NS}}}text"):
            moved = float(text.get("x", x)) + (drawing.width + _DRAWING_MARGIN) / 2
            text.set("x", f"{moved:.2f}")
        inner = ET.SubElement(
            group,
            f"{{{SVG_NS}}}svg",
            {
                "data-drawing": drawing.drawing.id,
                "aria-hidden": "true",
                "x": f"{x - float(node['width']) * 36 + _DRAWING_MARGIN:.2f}",
                # Graphviz counts up from the bottom, SVG down from the top.
                "y": f"{-y - drawing.height / 2:.2f}",
                "width": f"{drawing.width:.2f}",
                "height": f"{drawing.height:.2f}",
                **drawing.svg.attrib,
            },
        )
        inner.extend(drawing.svg)


def _limit_height(root: ET.Element) -> None:
    """Shrink a diagram that a page of the PDF could not hold."""
    width, height = (root.get(name, "").removesuffix("pt") for name in ("width", "height"))
    if width and height and float(height) > MAX_DIAGRAM_HEIGHT_POINTS:
        scale = MAX_DIAGRAM_HEIGHT_POINTS / float(height)
        root.set("width", f"{float(width) * scale:.0f}pt")
        root.set("height", f"{MAX_DIAGRAM_HEIGHT_POINTS:.0f}pt")


def _render_dot(source: str, timeout: float) -> str | None:
    placed: dict[str, _PlacedDrawing] = {}
    if _NAMES_DRAWING.search(source):
        end = monotonic() + timeout
        roomy = _make_room(source, timeout)
        if roomy is None:
            return None
        if roomy[1]:
            source, placed = roomy
        timeout = max(end - monotonic(), 0.001)
    drawn = _dot(source, timeout, "svg", *(("json0",) if placed else ()))
    if drawn is None:
        return None
    try:
        root = ET.fromstring(drawn[0])
    except ET.ParseError as exc:
        logger.warning("Graphviz wrote an unreadable SVG: %s", exc)
        return None
    clean(root)
    if placed:
        _insert_drawings(root, drawn[1], placed)
    _limit_height(root)
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    return ET.tostring(root, encoding="unicode")


def _diagram_html(source: str, *, deadline: float, allowed: bool) -> str:
    svg = render_dot(source, deadline=deadline) if allowed else None
    if svg is not None:
        return f'<figure class="diagram">{svg}</figure>'
    return (
        '<figure class="diagram diagram-failed"><p>The diagram could not be drawn.</p>'
        f"<pre><code>{html.escape(source.strip())}</code></pre></figure>"
    )


class _DiagramPreprocessor(Preprocessor):  # type: ignore[misc]
    """Swap each ```dot block for its drawn diagram, before the fenced code
    extension sees it. A dot block inside another fence is code."""

    def __init__(self, md: Markdown, drawings: dict[str, Drawing]) -> None:
        super().__init__(md)
        self._drawings = drawings

    def run(self, lines: list[str]) -> list[str]:
        out: list[str] = []
        index = 0
        deadline = monotonic() + REPORT_DIAGRAM_BUDGET_SECONDS
        diagram_count = 0
        while index < len(lines):
            match = _FENCE_OPEN.match(lines[index])
            if match is None:
                out.append(lines[index])
                index += 1
                continue
            fence = match["fence"]
            # A fence indented further belongs to the block's own text.
            deepest = len(match["indent"]) + 3
            close = re.compile(rf"^ {{0,{deepest}}}{re.escape(fence[0])}{{{len(fence)},}}\s*$")
            quote = match["quote"]
            marker = re.compile(rf"(?: *>){{{quote.count('>')}}}")
            source: list[str] = []
            closed = False
            end = index + 1
            # A block ends with its quote, closed or not.
            while not closed and end < len(lines) and (quoted := marker.match(lines[end])):
                source.append(lines[end][quoted.end() :])
                closed = close.match(source[-1]) is not None
                end += 1
            if match["info"].lower() in ("dot", "graphviz") and closed:
                rendered = _diagram_html(
                    "\n".join(source[:-1]),
                    deadline=deadline,
                    allowed=diagram_count < MAX_REPORT_DIAGRAMS,
                )
                diagram_count += 1
                for name in _SHOWN_DRAWING.findall(rendered):
                    drawing = load_catalogue()[html.unescape(name)]
                    self._drawings[drawing.id] = drawing
                placeholder = self.md.htmlStash.store(rendered)
                # The prefix keeps the diagram in the quote or list item of the block.
                out.extend([quote, quote + match["indent"] + placeholder, quote])
            else:
                out.extend(lines[index:end])
            index = end
        return out


class DiagramExtension(Extension):  # type: ignore[misc]
    def __init__(self) -> None:
        super().__init__()
        self._drawings: dict[str, Drawing] = {}

    def extendMarkdown(self, md: Markdown) -> None:  # noqa: N802
        # Ahead of fenced_code (25), which would turn the block into code.
        md.preprocessors.register(_DiagramPreprocessor(md, self._drawings), "graphviz_diagram", 30)

    def credits_html(self) -> str:
        """The credit each licence asks for, for the drawings of the converted
        report, or nothing when it shows none."""
        if not self._drawings:
            return ""
        lines = []
        for drawing in sorted(self._drawings.values(), key=lambda drawing: drawing.name.lower()):
            license_name, license_url = LICENSES[drawing.license]
            lines.append(
                f"<li>{html.escape(drawing.name)} by {html.escape(drawing.author)}, "
                f'<a href="{html.escape(drawing.url)}">{html.escape(drawing.collection)}</a>, '
                f'<a href="{license_url}">{license_name}</a></li>'
            )
        return (
            '<section class="drawing-credits"><h2>Drawing credits</h2>'
            "<p>The drawings were resized and their files simplified.</p>"
            f"<ul>{''.join(lines)}</ul></section>"
        )
