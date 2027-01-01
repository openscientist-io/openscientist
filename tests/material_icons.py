"""The Material icon names the font NiceGUI serves can draw."""

import re
from functools import cache
from pathlib import Path

import nicegui
from fontTools.ttLib import TTFont  # type: ignore[import-untyped]

_STATIC = Path(nicegui.__file__).parent / "static"


@cache
def material_icon_names() -> frozenset[str]:
    """Each icon is a ligature of its name, and a name without one is shown as
    plain text."""
    css = (_STATIC / "fonts.css").read_text(encoding="utf-8")
    source = re.search(r'font-family: "Material Icons";[^}]*url\(([^)]+)\)', css)
    assert source is not None
    font = TTFont(_STATIC / source[1])
    letters = {glyph: chr(code) for code, glyph in font.getBestCmap().items()}
    names: set[str] = set()
    for lookup in font["GSUB"].table.LookupList.Lookup:
        for subtable in lookup.SubTable:
            for first, ligatures in getattr(subtable, "ligatures", {}).items():
                for ligature in ligatures:
                    names.add("".join(letters[glyph] for glyph in (first, *ligature.Component)))
    return frozenset(names)
