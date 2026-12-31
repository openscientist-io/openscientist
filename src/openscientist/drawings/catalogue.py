"""The bundled drawings, found by words and read by identifier."""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import Path

logger = logging.getLogger(__name__)

ARCHIVE = Path(__file__).with_name("drawings.zip")
INDEX_NAME = "index.json"

LICENSES = {
    "cc-0": ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
    "cc-by-3.0": ("CC BY 3.0", "https://creativecommons.org/licenses/by/3.0/"),
    "cc-by-4.0": ("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/"),
}

# Each word or phrase of a line stands for the line's first one, in the
# drawings' names and in the words searched.
_SYNONYMS = (
    (
        "amyloid",
        "abeta",
        "aβ",
        "aβ42",
        "aβ40",
        "beta amyloid",
        "amyloid beta",
        "senile",
        "neuritic",
    ),
    ("amyloid precursor", "app"),
    ("beta secretase", "bace1", "β secretase"),
    ("ampars", "ampa receptor"),
    ("nmdars", "nmda receptor"),
    ("nlrp3 complex", "nlrp3 inflammasome", "inflammasome"),
    ("bacterium", "bacteria", "bacterial"),
    ("blood vessel", "vasculature", "vascular", "vessel"),
    ("capillary", "microvessel", "microvasculature"),
    ("brain", "cerebral", "cerebrum"),
    ("dna", "double helix"),
    ("endothelial", "endothelium"),
    ("epithelial", "epithelium"),
    ("endoplasmic reticulum", "er"),
    ("erythrocyte", "red blood cell", "redbloodcell"),
    ("heart", "cardiac"),
    ("kidney", "renal"),
    ("liver", "hepatic"),
    ("lung", "pulmonary"),
    ("mitochondrion", "mitochondria", "mitochondrial", "mitochondrium"),
    ("mouse", "mice", "murine"),
    ("neuron", "neurone", "neuronal", "nerve cell"),
    ("nucleus", "nuclei", "nuclear"),
    ("oligodendrocyte", "oligodendroglia"),
    ("astrocyte", "astroglia", "astrocytic"),
    ("synapse", "synaptic"),
    ("t cell", "t lymphocyte", "tcell"),
    ("b cell", "b lymphocyte", "bcell"),
    ("platelet", "thrombocyte"),
    ("virus", "viral", "virion"),
)
_CANONICAL = {word: words[0] for words in _SYNONYMS for word in words[1:]}
_SYNONYM = re.compile(
    r"\b(?:%s)\b" % "|".join(map(re.escape, sorted(_CANONICAL, key=len, reverse=True)))
)
# Words that say what happens to a thing. No drawing shows them, so a search
# for "reactive astrocyte" is a search for the astrocyte.
_STATES = frozenset(
    """a an and the of in on to by with from activated active activation aged aging altered
    chronic damage damaged death decreased defect degenerating degeneration deposition
    dysfunction elevated failure human impaired increased increase injured injury leaky loss
    lost reactive reduced release stress stressed swollen""".split()
)


@dataclass(frozen=True)
class Drawing:
    id: str
    name: str
    description: str
    topic: str
    collection: str
    author: str
    license: str
    url: str

    @cached_property
    def name_words(self) -> frozenset[str]:
        return _words(self.name)

    @cached_property
    def words(self) -> frozenset[str]:
        return self.name_words | _words(self.description) | _words(self.topic)


def _words(text: str) -> frozenset[str]:
    text = re.sub(r"[\W_]+", " ", text.lower())
    text = re.sub(r"\bil (\d+) receptor\b", r"il\1r", text)
    text = _SYNONYM.sub(lambda match: _CANONICAL[match[0]], text)
    singular = re.sub(r"\b(\w{3,}[^s\W])s\b", r"\1", text)
    singular = _SYNONYM.sub(lambda match: _CANONICAL[match[0]], singular)
    return frozenset(singular.split())


@cache
def load_catalogue() -> dict[str, Drawing]:
    """Every bundled drawing by its identifier. Empty where the archive was
    never built, as in a checkout, and every node is then a plain one."""
    try:
        with zipfile.ZipFile(ARCHIVE) as archive:
            index = json.loads(archive.read(INDEX_NAME))
    except FileNotFoundError:
        logger.warning("No drawings are installed at %s", ARCHIVE)
        return {}
    return {identifier: Drawing(**fields) for identifier, fields in index.items()}


def is_named(drawing: Drawing, query: str) -> bool:
    return _words(query) - _STATES <= drawing.name_words


def load_svg(drawing: Drawing) -> ET.Element:
    with zipfile.ZipFile(ARCHIVE) as archive:
        return ET.fromstring(archive.read(drawing.id))


def search(query: str, limit: int = 8) -> list[Drawing]:
    """The drawings whose name, description or topic has every word of the
    query, the closest name first. None when no drawing shows all of it."""
    wanted = _words(query) - _STATES
    if not wanted:
        return []
    found = [drawing for drawing in load_catalogue().values() if wanted <= drawing.words]
    found.sort(
        key=lambda drawing: (
            len(wanted - drawing.name_words),
            len(drawing.name_words - wanted),
            len(drawing.name),
            drawing.id,
        )
    )
    return found[:limit]
