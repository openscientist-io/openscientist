"""The bundled drawings: how the image build selects and cleans them, and how
the agent finds one by words."""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from math import hypot, sqrt
from pathlib import Path

import pymupdf  # type: ignore[import-untyped]
import pytest

from openscientist.drawings import build, catalogue
from openscientist.drawings.svg import (
    clean,
    flatten_rotated_gradients,
    fold_gradient_transforms,
    inline_shapes,
    state_mask_regions,
)
from openscientist_tools.drawings import find_drawings

_SVG = 'xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
_SPHERE = f"""<svg {_SVG} viewBox="0 0 20 20" fill="none">
<circle cx="10" cy="10" r="8" fill="url(#paint0)"/>
<defs><radialGradient id="paint0" cx="0" cy="0" r="1" gradientUnits="userSpaceOnUse"
 gradientTransform="translate(10 10) scale(8)"><stop stop-color="#fff"/>
<stop offset="1" stop-color="#f00"/></radialGradient></defs></svg>"""


def _reactome(root: Path, number: int, name: str, category: str, svg: str = _SPHERE) -> None:
    icons = root / "icons"
    icons.mkdir(parents=True, exist_ok=True)
    (icons / f"R-ICO-{number:06}.svg").write_text(svg, encoding="utf-8")
    (icons / f"R-ICO-{number:06}.xml").write_text(
        f"<metadata><categories><category>{category}</category></categories>"
        f'<person role="designer" url="https://example.org/d">Dana Designer</person>'
        f"<name>{name}</name><description>A drawing of {name}</description></metadata>",
        encoding="utf-8",
    )


def _bioicons(root: Path, relative: str, svg: str = _SPHERE) -> None:
    path = root / "static" / "icons" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(svg, encoding="utf-8")
    authors = root / "static" / "icons" / "authors.json"
    authors.write_text('{"Servier": "https://smart.servier.com/"}', encoding="utf-8")


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    reactome, bioicons = tmp_path / "reactome", tmp_path / "bioicons"
    _reactome(reactome, 1, "Amyloid Beta Plaque", "cell_element")
    _reactome(reactome, 2, "Astrocyte", "cell_type")
    _reactome(reactome, 3, "Activated T cell", "cell_type")
    _reactome(reactome, 4, "Transformation arrow", "arrow")
    _bioicons(bioicons, "cc-by-3.0/Intracellular_components/Servier/mitochondrium-1.svg")
    _bioicons(bioicons, "cc-by-sa-4.0/Cell_types/Someone/share_alike.svg")
    _bioicons(bioicons, "cc-0/Safety_symbols/Someone/hazard.svg")
    path = tmp_path / "drawings.zip"
    build.write_archive([*build.reactome(reactome), *build.bioicons(bioicons)], path)
    monkeypatch.setattr(catalogue, "ARCHIVE", path)
    catalogue.load_catalogue.cache_clear()
    yield path
    catalogue.load_catalogue.cache_clear()


def _cleaned(svg: str) -> str:
    root = ET.fromstring(svg)
    clean(root)
    return ET.tostring(root, encoding="unicode")


def test_what_a_link_or_a_switch_does_to_its_drawing_is_kept() -> None:
    cleaned = _cleaned(
        f'<svg {_SVG}><switch transform="translate(-4 -156)"><path d="M0 0h1"/></switch>'
        '<a href="#top" opacity=".5"><path d="M0 0h2"/></a></svg>'
    )
    assert 'transform="translate(-4 -156)"' in cleaned
    assert 'opacity=".5"' in cleaned
    assert "href" not in cleaned
    assert "switch" not in cleaned


@pytest.mark.parametrize(
    "outside",
    [
        "<script>alert(1)</script>",
        '<image href="https://tracker.test/x.png"/>',
        '<use xlink:href="https://tracker.test/x.svg#a"/>',
        '<a href="https://tracker.test/"><path d="M0 0h1"/></a>',
        '<path d="M0 0h1" onclick="alert(1)"/>',
        '<path d="M0 0h1" fill="url(https://tracker.test/#a)"/>',
        '<path d="M0 0h1" style="fill:url(https://tracker.test/#a)"/>',
        "<style>@import url(https://tracker.test/x.css);</style>",
        "<foreignObject><p>tracker.test</p></foreignObject>",
    ],
)
def test_cleaning_removes_scripts_and_everything_outside(outside: str) -> None:
    cleaned = _cleaned(f'<svg {_SVG}><rect width="1" height="1"/>{outside}</svg>')
    assert "tracker.test" not in cleaned
    assert "alert" not in cleaned
    assert "rect" in cleaned


def test_cleaning_keeps_inline_styles_as_attributes() -> None:
    cleaned = _cleaned(
        f'<svg {_SVG}><path d="M0 0h1" style="fill:url(\'#a\');stroke:#123456;behavior:x"/></svg>'
    )
    assert 'fill="url(#a)"' in cleaned
    assert 'stroke="#123456"' in cleaned
    assert "style" not in cleaned
    assert "behavior" not in cleaned


def test_cleaning_keeps_references_inside_the_drawing() -> None:
    cleaned = _cleaned(
        f'<svg {_SVG}><defs><path id="p" d="M0 0h1"/><clipPath id="c"><use xlink:href="#p"/>'
        f'</clipPath></defs><g clip-path="url(#c)"/></svg>'
    )
    assert 'href="#p"' in cleaned
    assert 'clip-path="url(#c)"' in cleaned


def test_a_scaled_radial_gradient_is_folded_into_its_coordinates() -> None:
    root = ET.fromstring(_SPHERE)
    fold_gradient_transforms(root)
    gradient = next(e for e in root.iter() if e.tag.endswith("radialGradient"))
    assert "gradientTransform" not in gradient.attrib
    assert [float(gradient.attrib[name]) for name in ("cx", "cy", "r")] == [10, 10, 8]


def test_a_skewed_linear_gradient_keeps_its_colour_at_every_point() -> None:
    root = ET.fromstring(
        f'<svg {_SVG}><linearGradient id="g" x1="0" y1="0" x2="1" y2="0" '
        f'gradientUnits="userSpaceOnUse" gradientTransform="matrix(4 0 3 5 7 9)"/></svg>'
    )
    fold_gradient_transforms(root)
    x1, y1, x2, y2 = (float(root[0].attrib[name]) for name in ("x1", "y1", "x2", "y2"))

    def offset(x: float, y: float) -> float:
        dx, dy = x2 - x1, y2 - y1
        return ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)

    for u, v in ((0, 0), (1, 0), (0.5, 2), (0.25, -3)):
        assert offset(4 * u + 3 * v + 7, 5 * v + 9) == pytest.approx(u, abs=1e-3)


_ROTATED = """<defs><radialGradient id="g" cx="0" cy="0" r="50" gradientUnits="userSpaceOnUse"
 gradientTransform="translate(55 55) rotate(45) scale(1 .5)"><stop offset="0" stop-color="#f00"/>
<stop offset="1" stop-color="#00f"/></radialGradient></defs>"""


@pytest.mark.requires_weasyprint
@pytest.mark.parametrize(
    "shape",
    [
        '<circle cx="55" cy="55" r="50" fill="url(#g)"/>',
        '<circle cx="55" cy="55" r="50" fill="url(#g)" stroke="url(#g)" stroke-width=".01"/>',
        '<g transform="translate(-30 9) scale(.5)"><circle cx="55" cy="55" r="50" fill="url(#g)"'
        ' transform="scale(2) translate(30 -9)"/></g>',
        '<use xlink:href="#s" fill="url(#g)"/><defs><circle id="s" cx="55" cy="55" r="50"/></defs>',
    ],
)
def test_a_rotated_gradient_has_its_colours_in_the_pdf(shape: str) -> None:
    from weasyprint import HTML  # type: ignore[import-untyped]

    root = ET.fromstring(f'<svg {_SVG} viewBox="0 0 110 110">{_ROTATED}{shape}</svg>')
    inline_shapes(root)
    flatten_rotated_gradients(root)
    root.set("width", "110pt")
    svg = ET.tostring(root, encoding="unicode").replace("ns0:", "").replace(":ns0", "")
    page = "<style>@page{size:110pt 110pt;margin:0}body{margin:0}</style>"
    pixels = pymupdf.open(stream=HTML(string=page + svg).write_pdf())[0].get_pixmap()
    for along, across in ((0, 0), (0.5, 0), (-0.7, 0), (0, 0.5), (0, -0.7), (0.4, 0.4)):
        x = 55 + (50 * along - 25 * across) * sqrt(0.5)
        y = 55 + (50 * along + 25 * across) * sqrt(0.5)
        blue = 255 * min(hypot(along, across), 1)
        assert pixels.pixel(round(x), round(y)) == pytest.approx((255 - blue, 0, blue), abs=12)
    assert pixels.pixel(2, 2) == (255, 255, 255)


@pytest.mark.requires_weasyprint
def test_an_outline_within_a_mask_is_in_the_pdf() -> None:
    from weasyprint import HTML

    square = 'd="M20 20h70v70h-70z"'
    root = ET.fromstring(
        f'<svg {_SVG} width="110pt" viewBox="0 0 110 110" fill="none"><mask id="m" fill="white">'
        f'<path {square}/></mask><path {square} stroke="#f00" stroke-width="20" mask="url(#m)"/></svg>'
    )
    state_mask_regions(root)
    svg = ET.tostring(root, encoding="unicode").replace("ns0:", "").replace(":ns0", "")
    page = "<style>@page{size:110pt 110pt;margin:0}body{margin:0}</style>"
    pixels = pymupdf.open(stream=HTML(string=page + svg).write_pdf())[0].get_pixmap()
    assert pixels.pixel(25, 55) == (255, 0, 0)
    assert pixels.pixel(15, 55) == pixels.pixel(55, 55) == (255, 255, 255)


def test_a_reused_shape_is_drawn_where_and_as_each_use_says() -> None:
    root = ET.fromstring(
        f'<svg {_SVG}><use xlink:href="#s" x="3" transform="scale(2)" fill="#f00"/>'
        '<use xlink:href="#s" fill="#f00"/><use xlink:href="#many"/>'
        '<path id="s" d="M0 0h9" fill="#00f" transform="rotate(9)"/>'
        '<g id="many"><path d="M0 0h1"/></g></svg>'
    )
    inline_shapes(root)
    moved, still, group = root[0], root[1], root[2]
    assert moved.attrib["transform"].split() == ["scale(2)", "translate(3", "0)", "rotate(9)"]
    assert moved.attrib["d"] == still.attrib["d"] == "M0 0h9"
    assert moved.attrib["fill"] == "#00f"
    assert "id" not in moved.attrib
    assert group.tag.endswith("use")


def test_an_outline_with_a_rotated_gradient_gets_one_of_its_colours() -> None:
    root = ET.fromstring(
        f'<svg {_SVG} viewBox="0 0 110 110">{_ROTATED}<g stroke="url(#g)"><path d="M0 0h9"/></g></svg>'
    )
    flatten_rotated_gradients(root)
    assert root[1].attrib["stroke"] in ("#f00", "#00f")


def test_the_archive_leaves_out_share_alike_arrows_and_symbols(archive: Path) -> None:
    assert set(catalogue.load_catalogue()) == {
        "reactome:Amyloid Beta Plaque",
        "reactome:Astrocyte",
        "reactome:Activated T cell",
        "bioicons:mitochondrium-1",
    }


@pytest.mark.parametrize(
    "content",
    [
        "<text>AKT1</text>",
        '<image href="data:image/png;base64,AAAA"/>',
        '<g filter="url(#blur)"/>',
        '<path d="M0 0h1" style="mix-blend-mode:multiply"/>',
    ],
)
def test_a_drawing_the_report_cannot_show_faithfully_is_left_out(
    tmp_path: Path, content: str
) -> None:
    _reactome(tmp_path, 1, "Neuron", "cell_type", f'<svg {_SVG} viewBox="0 0 9 9">{content}</svg>')
    assert list(build.reactome(tmp_path)) == []


def test_two_drawings_never_share_an_id(archive: Path) -> None:
    ids = [
        {e.attrib["id"] for e in catalogue.load_svg(drawing).iter() if "id" in e.attrib}
        for drawing in catalogue.load_catalogue().values()
    ]
    assert all(ids)
    assert len(set().union(*ids)) == sum(map(len, ids))


def test_each_drawing_carries_what_its_credit_needs(archive: Path) -> None:
    drawing = catalogue.load_catalogue()["reactome:Astrocyte"]
    assert (drawing.name, drawing.author) == ("Astrocyte", "Dana Designer")
    assert (drawing.collection, drawing.license) == ("Reactome", "cc-by-4.0")
    assert drawing.url.endswith("/icons/R-ICO-000002.svg")
    servier = catalogue.load_catalogue()["bioicons:mitochondrium-1"]
    assert (servier.author, servier.license) == ("Servier", "cc-by-3.0")
    assert servier.url.endswith("/Servier/mitochondrium-1.svg")


@pytest.mark.parametrize(
    ("words", "found"),
    [
        ("amyloid plaque", "reactome:Amyloid Beta Plaque"),
        ("senile plaques", "reactome:Amyloid Beta Plaque"),
        ("Aβ plaque", "reactome:Amyloid Beta Plaque"),
        ("reactive astrocytes", "reactome:Astrocyte"),
        ("mitochondria", "bioicons:mitochondrium-1"),
        ("mitochondrial dysfunction", "bioicons:mitochondrium-1"),
    ],
)
def test_search_understands_the_words_a_scientist_writes(
    archive: Path, words: str, found: str
) -> None:
    assert [drawing.id for drawing in catalogue.search(words)] == [found]


@pytest.mark.parametrize("words", ["microglia", "activated microglia", "tau", "", "of the"])
def test_search_offers_nothing_when_nothing_fits(archive: Path, words: str) -> None:
    assert catalogue.search(words) == []


def test_without_an_archive_there_are_no_drawings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalogue, "ARCHIVE", tmp_path / "missing.zip")
    catalogue.load_catalogue.cache_clear()
    assert catalogue.load_catalogue() == {}
    assert catalogue.search("astrocyte") == []
    catalogue.load_catalogue.cache_clear()


def _repository(path: Path) -> str:
    def git(*args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.org")
        command = ("git", "-C", str(path), *identity, *args)
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    _reactome(path, 1, "Astrocyte", "cell_type")
    git("init", "-q")
    git("config", "uploadpack.allowAnySHA1InWant", "true")
    git("config", "uploadpack.allowFilter", "true")
    git("add", ".")
    git("commit", "-qm", "icons")
    return git("rev-parse", "HEAD")


def test_the_build_fetches_the_pinned_commit_and_checks_its_files(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    commit = _repository(upstream)
    checksum = build.checksum(upstream, ("icons",))
    source = build.Source(upstream.as_uri(), commit, ("icons",), checksum)
    build.fetch(source, tmp_path / "fetched")
    assert [d.id for d, _ in build.reactome(tmp_path / "fetched")] == ["reactome:Astrocyte"]

    tampered = build.Source(upstream.as_uri(), commit, ("icons",), "0" * 64)
    with pytest.raises(ValueError, match="checksum"):
        build.fetch(tampered, tmp_path / "tampered")


@pytest.mark.usefixtures("archive")
def test_the_tool_gives_what_a_node_needs_to_name_a_drawing() -> None:
    reply = find_drawings("senile plaques")
    assert 'icon="reactome:Amyloid Beta Plaque"' in reply
    assert "A drawing of Amyloid Beta Plaque" in reply
    assert "Astrocyte" not in reply


@pytest.mark.usefixtures("archive")
def test_the_tool_answers_a_search_without_a_match_with_a_plain_node() -> None:
    reply = find_drawings("microglia")
    assert "icon=" not in reply
    assert "without an icon" in reply


@pytest.mark.usefixtures("archive")
def test_the_tool_says_so_when_only_a_description_has_the_words() -> None:
    assert "None is named" in find_drawings("drawing of T cell")
    assert "None is named" not in find_drawings("T cell")
