"""A field row's buttons line up with its outlined dense field boxes.

The fragments copy the markup NiceGUI renders for ``ui.input`` with
``validation`` and ``ui.button``, laid out against Quasar's own stylesheet.
Quasar places the validation message with a transform, which WeasyPrint
ignores, so the message itself is checked in the browser.
"""

from __future__ import annotations

import pytest

from openscientist.webapp_components.components.common import FIELD_ROW_STYLES
from tests.webapp.css_layout import box_by_id, layout


def _field(control_id: str, label: str, *, with_bottom: bool) -> str:
    """An outlined dense input, reserving the validation space when ``with_bottom``."""
    classes = (
        "q-field row no-wrap items-start q-field--outlined q-input q-field--labeled q-field--dense"
    )
    if with_bottom:
        classes += " q-field--with-bottom"
    bottom = (
        '<div class="q-field__bottom row items-start q-field__bottom--animated">'
        '<div class="q-field__messages col"></div></div>'
        if with_bottom
        else ""
    )
    return (
        f'<label class="{classes} flex-grow">'
        '<div class="q-field__inner relative-position col self-stretch">'
        f'<div id="{control_id}" class="q-field__control relative-position row no-wrap">'
        '<div class="q-field__control-container col relative-position row no-wrap">'
        f'<div class="q-field__label no-pointer-events absolute ellipsis">{label}</div>'
        '<input class="q-field__native" type="text" value="">'
        "</div></div>"
        f"{bottom}"
        "</div></label>"
    )


_BUTTON = (
    '<button id="button" class="q-btn q-btn-item non-selectable no-outline q-btn--standard '
    'q-btn--rectangle bg-primary text-white q-btn--actionable" type="button">'
    '<span class="q-btn__content text-center col items-center justify-center row">'
    '<span class="block">Create</span></span></button>'
)


def _row(*children: str) -> str:
    return f'<div class="nicegui-row row os-field-row">{"".join(children)}</div>'


def _top_and_height(boxes: list[object], element_id: str) -> tuple[float, float]:
    box = box_by_id(boxes, element_id)
    return float(box.border_box_y()), float(box.border_height())


@pytest.mark.requires_weasyprint
def test_a_button_spans_the_box_of_a_field_reserving_validation_space() -> None:
    boxes = layout(
        _row(_field("name", "Key Name", with_bottom=True), _BUTTON),
        FIELD_ROW_STYLES,
        quasar=True,
        page_width=1280,
    )
    assert _top_and_height(boxes, "button") == pytest.approx(_top_and_height(boxes, "name"), abs=1)


@pytest.mark.requires_weasyprint
def test_fields_with_and_without_validation_space_share_one_top() -> None:
    boxes = layout(
        _row(
            _field("label", "Reviewer Label", with_bottom=True),
            _field("expiry", "Expiry (days)", with_bottom=False),
            _BUTTON,
        ),
        FIELD_ROW_STYLES,
        quasar=True,
        page_width=1280,
    )
    label = _top_and_height(boxes, "label")
    assert _top_and_height(boxes, "expiry") == pytest.approx(label, abs=1)
    assert _top_and_height(boxes, "button") == pytest.approx(label, abs=1)
