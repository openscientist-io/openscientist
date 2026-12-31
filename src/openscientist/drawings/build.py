"""Make the drawings archive, run once while the web and agent images are built.

``python -m openscientist.drawings.build`` fetches the two collections at their
pinned commits and writes the archive ``catalogue`` reads. It needs git and the
standard library only, so the image build can run it before the application is
copied in.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from openscientist.drawings.catalogue import ARCHIVE, INDEX_NAME, Drawing
from openscientist.drawings.svg import (
    SVG_NS,
    XLINK_NS,
    clean,
    flatten_rotated_gradients,
    fold_gradient_transforms,
    inline_shapes,
    local_name,
    prefix_ids,
    state_mask_regions,
    style_declarations,
)

MAX_DRAWING_CHARS = 150_000


@dataclass(frozen=True)
class Source:
    repository: str
    commit: str
    directories: tuple[str, ...]
    sha256: str


REACTOME = Source(
    "https://github.com/reactome/reactome_illustrations",
    "1515550198fb4001936dc3e69d50cb796d2af46b",
    ("icons",),
    "f4890a413aba23dcdd77d49c1f463c5b40896657072e0c14eafed629d0b68269",
)
BIOICONS = Source(
    "https://github.com/duerrsimon/bioicons",
    "30f1dd71314bf99d22668318769e5f91834660ee",
    ("static/icons/cc-0", "static/icons/cc-by-3.0", "static/icons/cc-by-4.0"),
    "b9e7169d4ce1091cf3300e738ac101b9d032772bb22bf2e37b60bf76a419ea86",
)

_REACTOME_CATEGORIES = frozenset(
    {"cell_element", "cell_type", "human_tissue", "receptor", "transporter"}
)
# The synapse is filed as a background, and most proteins are a badge with the
# gene symbol. These show a shape.
_REACTOME_NUMBERS = frozenset(
    f"R-ICO-0{number}"
    for number in (
        12378, 12425, 12430, 12465, 12648, 12706, 12721, 12815, 12825, 12897, 12968, 13076,
        13084, 13101, 13106, 13107, 13160, 13235, 13237, 13247, 13249, 13289, 13442, 13450,
        13520, 13679, 13682, 13685, 13957, 14063, 14076, 14273, 14274, 14320, 14509, 14524, 14753,
    )
)  # fmt: skip
_BIOICONS_CATEGORIES = frozenset(
    {
        "Animals",
        "Blood_Immunology",
        "Cell_culture",
        "Cell_lines",
        "Cell_membrane",
        "Cell_types",
        "Epigenetics",
        "Extracellular_matrix",
        "Genetics",
        "Human_physiology",
        "Imaging",
        "Intracellular_components",
        "Lab_apparatus",
        "Microbiology",
        "Neuroscience",
        "Nucleic_acids",
        "Oncology",
        "Parasites",
        "People-Other",
        "Procedures",
        "Receptors_channels",
        "Tissues",
        "Viruses",
    }
)
# WeasyPrint draws none of these, or the text would compete with the node's label.
_UNFAITHFUL_TAGS = frozenset({"filter", "image", "marker", "pattern", "symbol", "text"})
_UNFAITHFUL_STYLES = re.compile(r"filter\s*[:=]|mix-blend-mode\s*:\s*(?!normal)")
_CLASS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_CLASS_SELECTOR = re.compile(r"\.([\w-]+)")

Entry = tuple[Drawing, ET.Element]


def _excluded() -> re.Pattern[str]:
    lines = Path(__file__).with_name("excluded.txt").read_text(encoding="utf-8").splitlines()
    patterns = [line for line in lines if line and not line.startswith("#")]
    return re.compile("|".join(map(fnmatch.translate, patterns)))


def checksum(root: Path, directories: Iterable[str]) -> str:
    digest = hashlib.sha256()
    files = (path for name in directories for path in (root / name).rglob("*") if path.is_file())
    for path in sorted(files):
        content = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"{content}  {path.relative_to(root).as_posix()}\n".encode())
    return digest.hexdigest()


def fetch(source: Source, into: Path) -> None:
    """Check out the source's directories at its commit, and refuse other content."""

    def git(*arguments: str) -> None:
        subprocess.run(("git", "-C", str(into), *arguments), check=True)

    into.mkdir(parents=True)
    git("init", "--quiet")
    git("remote", "add", "origin", source.repository)
    git("sparse-checkout", "set", *source.directories)
    git("fetch", "--quiet", "--depth=1", "--filter=blob:none", "origin", source.commit)
    git("checkout", "--quiet", "--detach", source.commit)
    found = checksum(into, source.directories)
    if found != source.sha256:
        raise ValueError(f"{source.repository} has checksum {found}, expected {source.sha256}")


def _inline_class_styles(root: ET.Element) -> None:
    rules: dict[str, dict[str, str]] = {}
    for sheet in root.iter(f"{{{SVG_NS}}}style"):
        for selectors, body in _CLASS_RULE.findall(sheet.text or ""):
            for selector in selectors.split(","):
                if match := _CLASS_SELECTOR.fullmatch(selector.strip()):
                    rules.setdefault(match[1], {}).update(style_declarations(body))
    for element in root.iter():
        declarations: dict[str, str] = {}
        for name in element.attrib.pop("class", "").split():
            declarations |= rules.get(name, {})
        if declarations:
            declarations |= style_declarations(element.get("style", ""))
            element.set("style", ";".join(f"{k}:{v}" for k, v in declarations.items()))


def _view_box(root: ET.Element) -> str | None:
    if box := root.get("viewBox"):
        return " ".join(re.split(r"[\s,]+", box.strip()))
    sizes = [re.fullmatch(r"([\d.]+)(?:px)?", root.get(name, "")) for name in ("width", "height")]
    return f"0 0 {sizes[0][1]} {sizes[1][1]}" if sizes[0] and sizes[1] else None


def _prepare(path: Path, prefix: str) -> ET.Element | None:
    """The drawing as the report includes it, or None when the report would
    not show it as its author drew it."""
    source = path.read_text(encoding="utf-8", errors="replace")
    if _UNFAITHFUL_STYLES.search(source):
        return None
    try:
        root = ET.fromstring(source)
    except ET.ParseError:
        return None
    tags = {local_name(element.tag) for element in root.iter() if isinstance(element.tag, str)}
    box = _view_box(root)
    if tags & _UNFAITHFUL_TAGS or box is None:
        return None
    _inline_class_styles(root)
    clean(root)
    root.set("viewBox", box)
    state_mask_regions(root)
    inline_shapes(root)
    fold_gradient_transforms(root)
    flatten_rotated_gradients(root)
    prefix_ids(root, prefix)
    for element in root.iter():
        for name in [
            name for name in element.attrib if name.startswith("{") and "href" not in name
        ]:
            del element.attrib[name]
        element.text = element.tail = None
    for name in ("x", "y", "width", "height", "version", "preserveAspectRatio"):
        root.attrib.pop(name, None)
    return root if len(ET.tostring(root)) <= MAX_DRAWING_CHARS else None


def reactome(root: Path) -> Iterator[Entry]:
    excluded = _excluded()
    for path in sorted((root / "icons").glob("*.xml")):
        metadata = ET.parse(path).getroot()
        name = " ".join((metadata.findtext("name") or "").split())
        categories = {category.text or "" for category in metadata.iter("category")}
        identifier = f"reactome:{name}"
        wanted = path.stem in _REACTOME_NUMBERS or (
            categories & _REACTOME_CATEGORIES and "protein" not in categories - {"receptor"}
        )
        if not wanted or excluded.match(identifier):
            continue
        svg = _prepare(path.with_suffix(".svg"), f"{path.stem}-")
        if svg is None:
            continue
        people = {person.get("role"): person for person in metadata.iter("person")}
        author = people.get("designer")
        yield (
            Drawing(
                id=identifier,
                name=name,
                description=" ".join((metadata.findtext("description") or "").split()),
                topic=" ".join(sorted(categories)).replace("_", " "),
                collection="Reactome",
                author=(author.text or "").strip() if author is not None else "Reactome",
                license="cc-by-4.0",
                url=f"{REACTOME.repository}/blob/{REACTOME.commit}/icons/{path.stem}.svg",
            ),
            svg,
        )


def bioicons(root: Path) -> Iterator[Entry]:
    excluded = _excluded()
    icons = root / "static" / "icons"
    for number, path in enumerate(sorted(icons.rglob("*.svg"))):
        parts = path.relative_to(icons).parts
        if len(parts) != 4:
            continue
        license_name, category, author, _ = parts
        identifier = f"bioicons:{path.stem}"
        if (
            f"static/icons/{license_name}" not in BIOICONS.directories
            or category not in _BIOICONS_CATEGORIES
            or excluded.match(identifier)
        ):
            continue
        svg = _prepare(path, f"bioicon-{number}-")
        if svg is None:
            continue
        yield (
            Drawing(
                id=identifier,
                name=re.sub(r"[_-]+", " ", path.stem).strip(),
                description="",
                topic=re.sub(r"[_-]+", " ", category).lower(),
                collection="Bioicons",
                author=re.sub(r"[_-]+", " ", author),
                license=license_name,
                url=f"{BIOICONS.repository}/blob/{BIOICONS.commit}/{path.relative_to(root).as_posix()}",
            ),
            svg,
        )


def write_archive(entries: Iterable[Entry], path: Path) -> int:
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    index: dict[str, dict[str, str]] = {}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for drawing, svg in entries:
            if drawing.id in index:
                raise ValueError(f"Two drawings are called {drawing.id}")
            index[drawing.id] = asdict(drawing)
            archive.writestr(drawing.id, ET.tostring(svg, encoding="unicode"))
        archive.writestr(INDEX_NAME, json.dumps(index, ensure_ascii=False))
    return len(index)


def main() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        fetched = Path(scratch)
        fetch(REACTOME, fetched / "reactome")
        fetch(BIOICONS, fetched / "bioicons")
        entries = [*reactome(fetched / "reactome"), *bioicons(fetched / "bioicons")]
        count = write_archive(entries, ARCHIVE)
    print(f"{count} drawings, {ARCHIVE.stat().st_size / 1e6:.1f} MB", file=sys.stderr)


if __name__ == "__main__":
    main()
