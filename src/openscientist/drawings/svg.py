"""Cleaning of SVG that comes from outside, before a report includes it."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from math import cos, radians, sin, sqrt

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

_KEPT_TAGS = frozenset(
    {
        "svg",
        "g",
        "title",
        "path",
        "polygon",
        "polyline",
        "ellipse",
        "circle",
        "rect",
        "line",
        "text",
        "tspan",
        "defs",
        "linearGradient",
        "radialGradient",
        "stop",
        "clipPath",
        "mask",
        "use",
    }
)
_GROUP_TAGS = frozenset({"a", "switch"})
_SHAPE_TAGS = frozenset({"circle", "ellipse", "path", "polygon", "polyline", "rect"})
_GEOMETRY = frozenset({"cx", "cy", "d", "height", "points", "r", "rx", "ry", "width", "x", "y"})
_STYLE_PROPERTIES = frozenset(
    {
        "clip-path",
        "clip-rule",
        "display",
        "fill",
        "fill-opacity",
        "fill-rule",
        "mask",
        "opacity",
        "stop-color",
        "stop-opacity",
        "stroke",
        "stroke-dasharray",
        "stroke-dashoffset",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-miterlimit",
        "stroke-opacity",
        "stroke-width",
        "visibility",
    }
)
_LOCAL_REFERENCE = re.compile(r"^url\(\s*['\"]?#([\w.-]+)['\"]?\s*\)$")
_TRANSFORM = re.compile(r"(\w+)\s*\(([^)]*)\)")

Matrix = tuple[float, float, float, float, float, float]


def local_name(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def style_declarations(style: str) -> dict[str, str]:
    pairs = (part.split(":", 1) for part in style.split(";") if ":" in part)
    return {name.strip(): value.strip() for name, value in pairs}


def clean(element: ET.Element) -> None:
    """Keep the drawing elements and attributes, in place. A link or a switch
    becomes a plain group, and anything else goes with its content."""
    children: list[ET.Element] = []
    for child in list(element):
        # A comment or processing instruction has a function for a tag.
        tag = local_name(child.tag) if isinstance(child.tag, str) else ""
        if tag in _GROUP_TAGS:
            child.tag = f"{{{SVG_NS}}}g"
            for name in [name for name in child.attrib if local_name(name) == "href"]:
                del child.attrib[name]
            tag = "g"
        if tag in _KEPT_TAGS:
            clean(child)
            children.append(child)
    for child in list(element):
        element.remove(child)
    element.extend(children)
    for name, value in style_declarations(element.attrib.pop("style", "")).items():
        if name in _STYLE_PROPERTIES:
            element.set(name, value)
    for name, value in list(element.attrib.items()):
        attribute = local_name(name)
        if attribute == "href":
            if not value.startswith("#"):
                del element.attrib[name]
        elif attribute == "style" or attribute.startswith("on"):
            del element.attrib[name]
        elif "url(" in value:
            if reference := _LOCAL_REFERENCE.match(value.strip()):
                element.set(name, f"url(#{reference[1]})")
            else:
                del element.attrib[name]


def _multiply(first: Matrix, second: Matrix) -> Matrix:
    a, b, c, d, e, f = first
    p, q, r, s, t, u = second
    return (
        a * p + c * q,
        b * p + d * q,
        a * r + c * s,
        b * r + d * s,
        a * t + c * u + e,
        b * t + d * u + f,
    )


def _parse_transform(text: str) -> Matrix | None:
    matrix: Matrix = (1, 0, 0, 1, 0, 0)
    for function, arguments in _TRANSFORM.findall(text):
        numbers = [float(number) for number in re.split(r"[\s,]+", arguments.strip())]
        match function, numbers:
            case "translate", [x, *rest]:
                step: Matrix = (1, 0, 0, 1, x, rest[0] if rest else 0)
            case "scale", [x, *rest]:
                step = (x, 0, 0, rest[0] if rest else x, 0, 0)
            case "rotate", [angle]:
                turn = radians(angle)
                step = (cos(turn), sin(turn), -sin(turn), cos(turn), 0, 0)
            case "matrix", [a, b, c, d, e, f]:
                step = (a, b, c, d, e, f)
            case _:
                return None
        matrix = _multiply(matrix, step)
    return matrix


def _numbers(element: ET.Element, names: tuple[str, ...]) -> list[float] | None:
    try:
        return [float(element.attrib[name]) for name in names]
    except (KeyError, ValueError):
        return None


def _set_numbers(element: ET.Element, **values: float) -> None:
    for name, value in values.items():
        element.set(name, f"{value:.5g}")


def _fold_linear(gradient: ET.Element, matrix: Matrix) -> None:
    ends = _numbers(gradient, ("x1", "y1", "x2", "y2"))
    if ends is None:
        return
    a, b, c, d, e, f = matrix
    x1, y1, x2, y2 = ends
    dx, dy = x2 - x1, y2 - y1
    determinant, length = a * d - b * c, dx * dx + dy * dy
    if not determinant or not length:
        return
    # Lines of one colour stay lines under any affine transform, so the new
    # end point is the one whose perpendiculars are those transformed lines.
    nx = (d * dx - b * dy) / (determinant * length)
    ny = (a * dy - c * dx) / (determinant * length)
    norm = nx * nx + ny * ny
    x, y = a * x1 + c * y1 + e, b * x1 + d * y1 + f
    _set_numbers(gradient, x1=x, y1=y, x2=x + nx / norm, y2=y + ny / norm)
    del gradient.attrib["gradientTransform"]


def _fold_radial(gradient: ET.Element, matrix: Matrix) -> None:
    circle = _numbers(gradient, ("cx", "cy", "r"))
    if circle is None:
        return
    a, b, c, d, e, f = matrix
    scale = sqrt(abs(a * d - b * c))
    if not scale:
        return
    focus = [name for name in ("fx", "fy") if name in gradient.attrib]
    if focus and _numbers(gradient, ("fx", "fy")) is None:
        return
    same_shape = abs(a * c + b * d) < 1e-3 * scale**2 and (
        abs((a * a + b * b) / (c * c + d * d) - 1) < 2e-3
    )
    for x_name, y_name in (("cx", "cy"), ("fx", "fy"))[: 2 if focus else 1]:
        x, y = float(gradient.attrib[x_name]), float(gradient.attrib[y_name])
        if same_shape:
            x, y = a * x + c * y + e, b * x + d * y + f
        else:
            x, y = x * scale, y * scale
        _set_numbers(gradient, **{x_name: x, y_name: y})
    _set_numbers(gradient, r=circle[2] * scale)
    if same_shape:
        del gradient.attrib["gradientTransform"]
    else:
        numbers = (a / scale, b / scale, c / scale, d / scale, e, f)
        gradient.set("gradientTransform", _matrix_text(numbers))


def fold_gradient_transforms(root: ET.Element) -> None:
    """Move each gradient's scale from its transform into its coordinates.

    WeasyPrint draws a gradient as a PDF tile in the gradient's own space.
    Poppler, and so Evince and Okular, leaves out a tile about one unit wide,
    which is what a unit circle scaled up by its transform becomes.
    """
    for gradient in root.iter():
        text = gradient.get("gradientTransform")
        if text is None or gradient.get("gradientUnits") != "userSpaceOnUse":
            continue
        matrix = _parse_transform(text)
        if matrix is None:
            continue
        if local_name(gradient.tag) == "linearGradient":
            _fold_linear(gradient, matrix)
        else:
            _fold_radial(gradient, matrix)


def state_mask_regions(root: ET.Element) -> None:
    """Give each mask without a region the whole drawing. WeasyPrint 70 draws
    nothing through a mask that leaves its region to the default."""
    left, top, width, height = re.split(r"[\s,]+", root.attrib["viewBox"].strip())
    region = {"x": left, "y": top, "width": width, "height": height}
    for element in root.iter():
        if local_name(element.tag) == "mask" and not (
            {*region, "maskUnits"} & element.attrib.keys()
        ):
            element.attrib.update(region, maskUnits="userSpaceOnUse")


def inline_shapes(root: ET.Element) -> None:
    """Replace each use of a single shape by the shape, so that its fill can be
    rewritten for that use alone."""
    shapes = {
        element.attrib["id"]: (element.tag, dict(element.attrib))
        for element in root.iter()
        if "id" in element.attrib and local_name(element.tag) in _SHAPE_TAGS
    }
    for element in root.iter():
        if local_name(element.tag) != "use":
            continue
        names = [name for name in element.attrib if local_name(name) == "href"]
        target = shapes.get(element.attrib[names[0]][1:]) if names else None
        if target is None:
            continue
        element.tag, attributes = target
        shape = {name: value for name, value in attributes.items() if name != "id"}
        steps = [element.attrib.pop("transform", ""), shape.pop("transform", "")]
        x, y = element.attrib.pop("x", "0"), element.attrib.pop("y", "0")
        if float(x) or float(y):
            steps.insert(1, f"translate({x} {y})")
        for name in (*names, "width", "height"):
            element.attrib.pop(name, None)
        element.attrib.update(shape)
        if transform := " ".join(filter(None, steps)):
            element.set("transform", transform)


def _matrix_text(matrix: Matrix) -> str:
    return f"matrix({' '.join(f'{number:.6g}' for number in matrix)})"


def _inverse(matrix: Matrix) -> Matrix:
    a, b, c, d, e, f = matrix
    determinant = a * d - b * c
    return (
        d / determinant,
        -b / determinant,
        -c / determinant,
        a / determinant,
        (c * f - d * e) / determinant,
        (b * e - a * f) / determinant,
    )


def _covering(box: tuple[float, float, float, float], matrix: Matrix) -> dict[str, str]:
    """The attributes of a rectangle that covers the box once transformed."""
    a, b, c, d, e, f = _inverse(matrix)
    left, top, width, height = box
    corners = [(x, y) for x in (left, left + width) for y in (top, top + height)]
    xs = [a * x + c * y + e for x, y in corners]
    ys = [b * x + d * y + f for x, y in corners]
    numbers = {"x": min(xs), "y": min(ys), "width": max(xs) - min(xs), "height": max(ys) - min(ys)}
    return {name: f"{number:.6g}" for name, number in numbers.items()}


def flatten_rotated_gradients(root: ET.Element) -> None:
    """Fill the shapes that have a rotated gradient with a turned rectangle of
    the same gradient, cut to the shape.

    WeasyPrint 70 sizes the tile of a rotated gradient from two corners of the
    shape. The gradient then repeats, and at 45 degrees the tile is so thin that
    PDF viewers hang. An outline cannot be cut out of a rectangle, so it gets the
    gradient's middle colour.
    """
    rotated: dict[str, Matrix] = {}
    colours: dict[str, str] = {}
    for gradient in list(root.iter()):
        matrix = _parse_transform(gradient.get("gradientTransform", ""))
        if matrix is None or max(abs(matrix[1]), abs(matrix[2])) < 1e-6:
            continue
        name = gradient.get("id", "")
        stops = [child for child in gradient if local_name(child.tag) == "stop"]
        if stops:
            colours[name] = stops[len(stops) // 2].get("stop-color", "#000")
        if gradient.get("gradientUnits") == "userSpaceOnUse" and (
            matrix[0] * matrix[3] - matrix[1] * matrix[2]
        ):
            rotated[name] = matrix
            del gradient.attrib["gradientTransform"]
    if not colours and not rotated:
        return
    left, top, width, height = map(float, re.split(r"[\s,]+", root.attrib["viewBox"].strip()))
    box = (left, top, width, height)

    def painted(element: ET.Element, paint: str) -> str | None:
        reference = _LOCAL_REFERENCE.match(element.get(paint, ""))
        name = reference[1] if reference else None
        return name if name in colours or name in rotated else None

    def visit(parent: ET.Element, outer: Matrix, fill_rule: str) -> None:
        for position, element in enumerate(list(parent)):
            own = _parse_transform(element.get("transform", ""))
            matrix = _multiply(outer, own) if own else outer
            rule = element.get("fill-rule", fill_rule)
            if name := painted(element, "stroke"):
                element.set("stroke", colours.get(name, "#000"))
            name = painted(element, "fill")
            tag = local_name(element.tag)
            if tag == "clipPath":
                continue
            if name is None or name not in rotated or tag not in _SHAPE_TAGS:
                if name:
                    element.set("fill", colours.get(name, "#000"))
                visit(element, matrix, rule)
                continue
            group = ET.Element(f"{{{SVG_NS}}}g")
            for attribute in ("id", "transform", "opacity", "mask", "clip-path"):
                if attribute in element.attrib:
                    group.set(attribute, element.attrib.pop(attribute))
            clip_name = f"cut{len(cuts)}"
            cuts.append(clip_name)
            clip = ET.SubElement(group, f"{{{SVG_NS}}}clipPath", {"id": clip_name})
            shape = ET.SubElement(clip, element.tag, {"clip-rule": rule})
            shape.attrib.update(
                (key, value) for key, value in element.attrib.items() if key in _GEOMETRY
            )
            cut = ET.SubElement(
                group, f"{{{SVG_NS}}}g", {"clip-path": f"url(#{clip_name})", "stroke": "none"}
            )
            rectangle = ET.SubElement(
                cut,
                f"{{{SVG_NS}}}rect",
                {
                    **_covering(box, _multiply(matrix, rotated[name])),
                    "transform": _matrix_text(rotated[name]),
                    "fill": element.attrib["fill"],
                },
            )
            if "fill-opacity" in element.attrib:
                rectangle.set("fill-opacity", element.attrib["fill-opacity"])
            element.set("fill", "none")
            group.append(element)
            parent[position] = group

    cuts: list[str] = []
    visit(root, (1, 0, 0, 1, 0, 0), "nonzero")


def prefix_ids(root: ET.Element, prefix: str) -> None:
    """Make the ids unique to one drawing and drop those nothing refers to."""
    used = set()
    for element in root.iter():
        for name, value in element.attrib.items():
            if local_name(name) == "href":
                used.add(value[1:])
                element.set(name, f"#{prefix}{value[1:]}")
            elif reference := _LOCAL_REFERENCE.match(value):
                used.add(reference[1])
                element.set(name, f"url(#{prefix}{reference[1]})")
    for element in root.iter():
        name = element.attrib.pop("id", "")
        if name in used:
            element.set("id", f"{prefix}{name}")
