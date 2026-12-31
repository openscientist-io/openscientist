"""Viewing copies of the images a job was given and of the figures it draws.

The agent looks at an image by reading it into its conversation. A copy no
larger than the model sees keeps that read small whatever the upload weighs,
while the original in ``data/`` stays untouched for code that analyses it.
"""

from __future__ import annotations

import logging
import warnings
from pathlib import Path

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

#: The job directory's folder of viewing copies, named after the originals.
PREVIEW_DIR = "previews"
#: The image formats the agent's Read tool shows.
VIEWABLE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
#: The longest edge the Messages API keeps. It scales larger images down to
#: this itself, so the model sees nothing a copy at this size leaves out.
MAX_EDGE_PX = 1568
MAX_INPUT_PIXELS = 20_000_000
#: The job directory's folder of viewing copies of the figures in ``provenance/``.
FIGURE_VIEW_DIR = ".figure_views"
#: The longest edge of a figure's viewing copy, about what a report page shows.
#: A job looks at many figures, and one this size costs about 1,000 tokens.
FIGURE_VIEW_EDGE_PX = 1024
_JPEG_QUALITY = 85


def preview_name(original: str) -> str:
    """The viewing copy's file name, unique per original even when two
    originals share a stem."""
    return f"{original}.jpg"


def _write_copy(original: Path, target: Path, *, max_edge: int) -> bool:
    """Write a JPEG copy of ``original``, at most ``max_edge`` on its longest
    edge. Returns whether Pillow could open an image of a bounded size."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(original)
        with image:
            if image.width * image.height > MAX_INPUT_PIXELS:
                raise ValueError("Image exceeds the preview pixel limit")
            image.seek(0)
            copy = ImageOps.exif_transpose(image)
            copy.thumbnail((max_edge, max_edge))
            if copy.mode in ("RGBA", "LA", "P"):
                rgba = copy.convert("RGBA")
                copy = Image.new("RGB", rgba.size, "white")
                copy.paste(rgba, mask=rgba.getchannel("A"))
            copy = copy.convert("RGB")
    except (
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as error:
        logger.warning("No viewing copy for %s: %s", original.name, type(error).__name__)
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    copy.save(target, "JPEG", quality=_JPEG_QUALITY, optimize=True)
    return True


def write_previews(data_paths: list[Path], job_dir: Path) -> list[Path]:
    """A JPEG viewing copy of each viewable image, at most ``MAX_EDGE_PX`` on
    its longest edge, in ``job_dir/previews``. An image Pillow cannot open
    gets none, and its original stays the only copy."""
    previews: list[Path] = []
    for original in data_paths:
        if original.suffix.lower() not in VIEWABLE_SUFFIXES:
            continue
        target = job_dir / PREVIEW_DIR / preview_name(original.name)
        if _write_copy(original, target, max_edge=MAX_EDGE_PX):
            previews.append(target)
    return previews


def figure_view_path(figure_name: str, job_dir: Path) -> Path:
    """Where the viewing copy of the figure ``provenance/<figure_name>`` goes."""
    return job_dir / FIGURE_VIEW_DIR / preview_name(figure_name)


def write_figure_view(figure: Path, job_dir: Path) -> Path | None:
    """The viewing copy of a figure the job drew, or None when it has none."""
    target = figure_view_path(figure.name, job_dir)
    written = _write_copy(figure, target, max_edge=FIGURE_VIEW_EDGE_PX)
    return target if written else None
