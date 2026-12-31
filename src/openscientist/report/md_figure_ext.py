"""Markdown extension for figure processing.

Provides two processors:
- ``FigureBlockProcessor``: converts ``{{figure:...}}`` tags to ``<figure>`` elements
- ``ImageSrcTreeProcessor``: resolves relative image paths in ``![alt](path)`` syntax

This replaces the regex-based ``process_figure_tags()`` approach, handling figure
tags at the correct stage of the markdown pipeline.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as etree  # noqa: N813
from pathlib import Path

from markdown import Markdown  # type: ignore[import-untyped]
from markdown.blockprocessors import BlockProcessor  # type: ignore[import-untyped]
from markdown.extensions import Extension  # type: ignore[import-untyped]
from markdown.treeprocessors import Treeprocessor  # type: ignore[import-untyped]

from openscientist.artifact_packager import artifact_file
from openscientist.report.processor import _parse_params, _resolve_image_src
from openscientist.webapp_components.components.badges import transform_pmid_references

logger = logging.getLogger(__name__)

_LINK_RE = re.compile(r"\[([^\[\]]*)\]\([^()]*\)")

_FIGURE_START_RE = re.compile(r"^(?! {4}|\t)\s*\{\{figure:")


class FigureBlockProcessor(BlockProcessor):
    """Convert ``{{figure:filename|caption=...|width=...}}`` blocks to <figure> elements."""

    RE = re.compile(
        r"^(?! {4}|\t)\s*\{\{figure:(?P<filename>[^|}\s]+)"
        r"(?P<params>(?:\|[^}]*)?)"
        r"\}\}\s*$",
        re.MULTILINE,
    )

    def __init__(
        self,
        parser: object,
        provenance_dir: Path,
        use_base64: bool,
        public_reader: bool = False,
    ) -> None:
        super().__init__(parser)
        self.provenance_dir = provenance_dir
        self.use_base64 = use_base64
        self.public_reader = public_reader

    def test(self, parent: etree.Element, block: str) -> bool:
        return bool(_FIGURE_START_RE.match(block))

    def run(self, parent: etree.Element, blocks: list[str]) -> bool:
        block = blocks[0]
        m = self.RE.match(block)
        if not m:
            return False

        # Consume the block
        blocks.pop(0)

        filename = m.group("filename")
        params = _parse_params(m.group("params"))
        caption = params.get("caption", "")
        width = params.get("width", "")

        # The agent writes the report, so a figure resolves only to one of the
        # job's own artifacts, never to a path it climbs or links its way to.
        image = artifact_file(
            self.provenance_dir.parent,
            f"provenance/{filename}",
            public_reader=self.public_reader,
        )
        if image is None:
            logger.warning("Figure not found: %s", filename)
            if caption:
                p = etree.SubElement(parent, "p")
                p.text = f"[Figure: {transform_pmid_references(caption)}]"
            return True

        src = _resolve_image_src(image, self.use_base64)

        figure = etree.SubElement(parent, "figure")
        if width:
            figure.set("style", f"max-width: {width}")

        img = etree.SubElement(figure, "img")
        img.set("src", src)
        img.set("alt", _LINK_RE.sub(r"\1", caption))

        if caption:
            figcaption = etree.SubElement(figure, "figcaption")
            figcaption.text = transform_pmid_references(caption)

        return True


class ImageSrcTreeProcessor(Treeprocessor):
    """Resolve relative image paths and wrap in <figure> elements."""

    def __init__(
        self,
        md: Markdown,
        provenance_dir: Path,
        use_base64: bool,
        public_reader: bool = False,
    ) -> None:
        super().__init__(md)
        self.provenance_dir = provenance_dir
        self.use_base64 = use_base64
        self.public_reader = public_reader

    def _badge_pmids(self, alt: str) -> str:
        """The inline markdown is already converted here, so the badges go
        through the stash that keeps raw HTML from being escaped."""
        return transform_pmid_references(alt, wrap=self.md.htmlStash.store)

    def run(self, root: etree.Element) -> etree.Element | None:
        for parent in root.iter():
            # Collect children to modify (can't modify during iteration)
            replacements: list[tuple[int, etree.Element, etree.Element]] = []
            for i, child in enumerate(parent):
                if child.tag != "img":
                    continue
                src = child.get("src", "")
                if not src or src.startswith(("http://", "https://", "data:", "file://")):
                    continue

                # Try the provenance dir, then the path relative to the job dir,
                # and only among the job's own artifacts.
                job_dir = self.provenance_dir.parent
                image = artifact_file(
                    job_dir,
                    f"provenance/{Path(src).name}",
                    public_reader=self.public_reader,
                ) or artifact_file(job_dir, src, public_reader=self.public_reader)
                if image is None:
                    placeholder = etree.Element("span")
                    placeholder.text = self._badge_pmids(child.get("alt", ""))
                    replacements.append((i, child, placeholder))
                    continue

                resolved = _resolve_image_src(image, self.use_base64)
                alt = child.get("alt", "")

                # Build <figure> wrapper
                figure = etree.Element("figure")
                img = etree.SubElement(figure, "img")
                img.set("src", resolved)
                img.set("alt", alt)
                if alt:
                    figcaption = etree.SubElement(figure, "figcaption")
                    figcaption.text = self._badge_pmids(alt)

                replacements.append((i, child, figure))

            # Apply replacements in reverse order to preserve indices
            for i, old, new in reversed(replacements):
                # Copy tail text to new element
                new.tail = old.tail
                parent.remove(old)
                parent.insert(i, new)

        return None


class FigureExtension(Extension):
    """Markdown extension for figure tag processing and image path resolution."""

    def __init__(self, **kwargs: object) -> None:
        self.config = {
            "provenance_dir": [".", "Directory containing figure images"],
            "use_base64": [False, "Embed images as base64 data URIs"],
            "public_reader": [
                False,
                "Embed only what a reader who has the job only because it is public receives",
            ],
        }
        super().__init__(**kwargs)

    def extendMarkdown(self, md: Markdown) -> None:  # noqa: N802
        provenance_dir = Path(str(self.getConfig("provenance_dir")))
        use_base64 = bool(self.getConfig("use_base64"))
        public_reader = bool(self.getConfig("public_reader"))

        md.parser.blockprocessors.register(
            FigureBlockProcessor(
                md.parser,
                provenance_dir,
                use_base64,
                public_reader=public_reader,
            ),
            "figure_block",
            105,
        )

        md.treeprocessors.register(
            ImageSrcTreeProcessor(
                md,
                provenance_dir,
                use_base64,
                public_reader=public_reader,
            ),
            "image_src_resolve",
            5,
        )
