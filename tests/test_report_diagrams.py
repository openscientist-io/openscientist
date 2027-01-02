"""Graphviz diagrams in the final report: a ```dot block becomes an inline SVG
in the HTML and the PDF, cleaned of anything that reaches outside the diagram."""

from __future__ import annotations

import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FrameType
from unittest.mock import patch

import fitz  # type: ignore[import-untyped]
import pytest

from openscientist.drawings import catalogue
from openscientist.drawings.build import write_archive
from openscientist.drawings.catalogue import Drawing
from openscientist.knowledge_state import KnowledgeState
from openscientist.orchestrator.iteration import build_report_prompt, build_report_retry_prompt
from openscientist.prompts.omp import OMP_FRAGMENTS
from openscientist.report import diagrams
from openscientist.report.pdf import render_report_pdf
from openscientist.report.renderer import render_report_html

_MODEL = """\
## Mechanistic model

```dot
digraph model {
  "Chronic energy deficit" -> "Marrow hypoplasia";
  "Chronic energy deficit" -> "Micronutrient depletion";
  "Marrow hypoplasia" -> "WBC 3.9, ALC 0.6";
}
```

The deficit explains both branches.
"""


@pytest.fixture(autouse=True)
def fresh_diagram_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diagrams, "_cache", OrderedDict())


def _render(tmp_path: Path, markdown: str, *, embed: bool = True) -> str:
    (tmp_path / "final_report.md").write_text(markdown, encoding="utf-8")
    return render_report_html(tmp_path / "final_report.md", tmp_path, embed_images=embed)


@pytest.mark.requires_graphviz
@pytest.mark.parametrize("embed", [True, False], ids=["browser", "pdf"])
def test_a_dot_block_becomes_an_inline_svg_diagram(tmp_path: Path, embed: bool) -> None:
    html = _render(tmp_path, _MODEL, embed=embed)
    assert '<figure class="diagram">' in html
    assert "<svg" in html
    assert "Marrow hypoplasia" in html
    assert "digraph model" not in html
    assert "The deficit explains both branches." in html


@pytest.mark.requires_graphviz
@pytest.mark.requires_weasyprint
def test_the_pdf_draws_the_diagram_labels(tmp_path: Path) -> None:
    from weasyprint import HTML  # type: ignore[import-untyped]

    pdf = tmp_path / "report.pdf"
    HTML(string=_render(tmp_path, _MODEL, embed=False)).write_pdf(pdf)
    with fitz.open(pdf) as doc:
        text = " ".join(page.get_text() for page in doc)
    assert "Marrow hypoplasia" in text
    assert "Micronutrient depletion" in text


def test_a_dot_block_inside_another_fence_stays_code(tmp_path: Path) -> None:
    markdown = "````markdown\n```dot\ndigraph { a -> b }\n```\n````\n"
    html = _render(tmp_path, markdown)
    assert "<svg" not in html
    assert "digraph { a -&gt; b }" in html


@pytest.mark.requires_graphviz
@pytest.mark.parametrize(
    ("source", "leak"),
    [
        ('digraph { a [image="/etc/hostname"] }', "/etc/hostname"),
        ('digraph { a [URL="javascript:alert(1)"] }', "javascript:"),
        ('digraph { a [href="https://tracker.test/x"] }', "tracker.test"),
        ('digraph { stylesheet="file:///etc/passwd"; a }', "/etc/passwd"),
    ],
)
def test_a_diagram_reaches_nothing_outside_itself(source: str, leak: str) -> None:
    svg = diagrams.render_dot(source)
    assert svg is not None
    assert leak not in svg
    assert "<image" not in svg
    assert "<a " not in svg


@pytest.mark.requires_graphviz
def test_an_invalid_diagram_shows_its_source(tmp_path: Path) -> None:
    html = _render(tmp_path, "```dot\ndigraph { a -> }\n```\n")
    assert "<svg" not in html
    assert "The diagram could not be drawn." in html
    assert "digraph { a -&gt; }" in html


def test_an_oversized_diagram_is_not_drawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*args: object, **kwargs: object) -> object:
        raise AssertionError("dot ran on an oversized diagram")

    monkeypatch.setattr(subprocess, "run", run)
    assert diagrams.render_dot("digraph { " + "a -> b; " * diagrams.MAX_DOT_CHARS + "}") is None


def test_the_report_prompt_asks_for_dot_and_never_ascii() -> None:
    prompt = build_report_prompt(
        "Does X bind Y?", KnowledgeState("job", "Does X bind Y?", 3), context_window_tokens=131072
    )
    assert "```dot" in prompt
    assert "use ASCII diagrams" not in prompt
    assert "never as ASCII art" in prompt


@pytest.mark.parametrize("build", [build_report_prompt, build_report_retry_prompt])
def test_the_report_prompt_names_the_drawing_tool_as_the_backend_does(
    build: Callable[..., str],
) -> None:
    prompt = build(
        "What does find_drawings do?",
        KnowledgeState("job", "What does find_drawings do?", 3),
        context_window_tokens=131072,
        tool_prefix=OMP_FRAGMENTS.mcp_tool_prefix,
    )
    assert f"`{OMP_FRAGMENTS.mcp_tool_prefix}find_drawings`" in prompt
    assert "`find_drawings`" not in prompt
    assert "What does find_drawings do?" in prompt


@pytest.mark.requires_graphviz
def test_a_diagram_that_cites_a_paper_is_drawn(tmp_path: Path) -> None:
    html = _render(
        tmp_path,
        '```dot\ndigraph { a -> b [label="PMID:28099414"] }\n```\n\nAs in PMID: 28602351.\n',
    )
    assert "The diagram could not be drawn" not in html
    assert ">PMID:28099414</text>" in html
    assert 'href="https://pubmed.ncbi.nlm.nih.gov/28602351/"' in html


@pytest.mark.requires_graphviz
@pytest.mark.parametrize("indent", ["  ", "   ", "    "])
def test_a_diagram_inside_a_list_is_drawn(tmp_path: Path, indent: str) -> None:
    block = "\n".join(indent + line for line in ("```dot", "digraph { a -> b }", "```"))
    html = _render(tmp_path, f"1. First step\n\n{block}\n\n2. Second step\n")
    assert '<figure class="diagram"><svg' in html
    assert "digraph" not in html
    assert "Second step" in html


@pytest.mark.requires_graphviz
@pytest.mark.parametrize("quote", ["> ", ">", "> > "])
def test_a_diagram_inside_a_block_quote_is_drawn(tmp_path: Path, quote: str) -> None:
    lines = ("Before", "", "```dot", "digraph {", "", "a -> b }", "```", "After")
    html = _render(tmp_path, "\n".join(quote + line for line in lines) + "\n\nOutside\n")
    quoted = html[html.index("<blockquote>") : html.rindex("</blockquote>")]
    assert '<figure class="diagram"><svg' in quoted
    assert "Before" in quoted
    assert "After" in quoted
    assert "digraph" not in html
    assert "<p>Outside</p>" in html


@pytest.mark.requires_graphviz
@pytest.mark.parametrize(
    ("item", "prefix"), [("> - Step\n>\n", ">     "), ("- Step\n\n", "    > ")]
)
def test_a_diagram_in_a_quote_and_a_list_is_drawn(tmp_path: Path, item: str, prefix: str) -> None:
    block = "\n".join(prefix + line for line in ("```dot", "digraph { a -> b }", "```"))
    html = _render(tmp_path, f"{item}{block}\n")
    assert '<figure class="diagram"><svg' in html[html.index("<li>") : html.index("</li>")]
    assert "<blockquote>" in html
    assert "digraph" not in html


@pytest.mark.requires_graphviz
def test_an_unclosed_block_in_a_quote_does_not_hide_the_next_diagram(tmp_path: Path) -> None:
    html = _render(tmp_path, "> ```dot\n> digraph { a }\n\n```dot\ndigraph { c -> d }\n```\n")
    assert html.count('<figure class="diagram"><svg') == 1
    assert "digraph { a }" in html


@pytest.mark.requires_graphviz
def test_a_line_of_inline_code_does_not_hide_the_next_diagram(tmp_path: Path) -> None:
    html = _render(tmp_path, "```x = 1``` sets it.\n\n```dot\ndigraph { a -> b }\n```\n")
    assert "<code>x = 1</code> sets it." in html
    assert '<figure class="diagram"><svg' in html


@pytest.mark.parametrize("indent", ["", "    "])
def test_an_indented_dot_block_inside_another_fence_stays_code(tmp_path: Path, indent: str) -> None:
    lines = ("```python", '"""', "    ```dot", "    digraph { a -> b }", "    ```", '"""', "```")
    html = _render(tmp_path, "- Code\n\n" + "\n".join(indent + line for line in lines))
    assert "<svg" not in html


@pytest.mark.requires_graphviz
def test_report_caps_graphviz_calls(tmp_path: Path) -> None:
    markdown = "\n".join(f"```dot\ndigraph {{ cap{i} -> b }}\n```" for i in range(12))
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        html = _render(tmp_path, markdown)
        assert _render(tmp_path, markdown) == html
    assert run.call_count == 8
    assert html.count('<figure class="diagram">') == 8
    assert "cap11 -&gt; b" in html


def test_report_shares_a_wall_clock_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diagrams, "REPORT_DIAGRAM_BUDGET_SECONDS", 2.0)
    now = 100.0
    monkeypatch.setattr(diagrams, "monotonic", lambda: now)

    def slow_dot(command: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal now
        timeout = float(str(kwargs["timeout"]))
        now += min(1.5, timeout)
        if timeout < 1.5:
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0, stdout="<svg/>")

    markdown = "\n".join(f"```dot\ndigraph {{ slow{i} -> b }}\n```" for i in range(4))
    with patch.object(subprocess, "run", side_effect=slow_dot) as run:
        html = _render(tmp_path, markdown)
        assert now == 102.0
        assert html.count("<svg") == 1
        assert run.call_count == 2
        second = _render(tmp_path, markdown)
        assert now == 104.0
        assert second.count("<svg") == 2
        assert [call.kwargs["timeout"] for call in run.call_args_list] == [2.0, 0.5, 2.0, 0.5]
        assert [call.kwargs["input"] for call in run.call_args_list] == [
            "digraph { slow0 -> b }",
            "digraph { slow1 -> b }",
            "digraph { slow1 -> b }",
            "digraph { slow2 -> b }",
        ]
    assert "slow3 -&gt; b" in html


@pytest.mark.requires_graphviz
@pytest.mark.parametrize("source", ["digraph { cached -> b }", "digraph { cached -> }"])
def test_unchanged_report_reuses_diagram_results(tmp_path: Path, source: str) -> None:
    markdown = f"```dot\n{source}\n```"
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        first = _render(tmp_path, markdown)
        second = _render(tmp_path, markdown)
    assert first == second
    assert run.call_count == 1


@pytest.mark.requires_graphviz
def test_changed_source_is_drawn(tmp_path: Path) -> None:
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        first = _render(tmp_path, "```dot\ndigraph { original -> b }\n```")
        second = _render(tmp_path, "```dot\ndigraph { revised -> b }\n```")
    assert run.call_count == 2
    assert "original" in first
    assert "revised" in second


@pytest.mark.requires_graphviz
def test_diagram_cache_evicts_old_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diagrams, "MAX_CACHED_DIAGRAMS", 2)
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        for node in ("first", "second", "first", "third", "second"):
            assert diagrams.render_dot(f"digraph {{ {node} -> b }}") is not None
    assert run.call_count == 4


def test_busy_renderer_falls_back_without_waiting(tmp_path: Path) -> None:
    with diagrams._render_lock:
        with patch.object(subprocess, "run") as run:
            html = _render(tmp_path, "```dot\ndigraph { busy -> b }\n```")
    run.assert_not_called()
    assert "busy -&gt; b" in html


@pytest.mark.requires_graphviz
def test_cached_diagram_renders_while_another_thread_holds_the_slot(tmp_path: Path) -> None:
    markdown = "```dot\ndigraph { available -> b }\n```"
    first = _render(tmp_path, markdown)
    with patch.object(subprocess, "run") as run:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with diagrams._render_lock:
                second = pool.submit(_render, tmp_path, markdown).result(timeout=2)
    run.assert_not_called()
    assert "<svg" in second
    assert second == first


@pytest.mark.requires_graphviz
def test_diagram_cached_before_lock_acquisition_is_reused() -> None:
    source = "digraph { concurrent -> b }"

    with ThreadPoolExecutor(max_workers=1) as pool:

        def render_before_acquisition(frame: FrameType, event: str, arg: object) -> None:
            if (
                frame.f_code is diagrams.render_dot.__code__
                and event == "c_call"
                and arg == diagrams._render_lock.acquire
            ):
                sys.setprofile(None)
                assert pool.submit(diagrams.render_dot, source).result(timeout=5) is not None
                assert (
                    pool.submit(diagrams.render_dot, "digraph { other -> b }").result(timeout=5)
                    is not None
                )

        with patch.object(subprocess, "run", wraps=subprocess.run) as run:
            previous_profile = sys.getprofile()
            sys.setprofile(render_before_acquisition)
            try:
                svg = diagrams.render_dot(source)
            finally:
                sys.setprofile(previous_profile)

    assert svg is not None
    assert "concurrent" in svg
    assert run.call_count == 2
    assert len(diagrams._cache) == 2
    assert next(reversed(diagrams._cache.values())) == svg
    assert not diagrams._render_lock.locked()


@pytest.mark.requires_graphviz
def test_missing_graphviz_can_be_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = "digraph { retry -> b }"
    with monkeypatch.context() as missing_graphviz:
        missing_graphviz.setenv("PATH", str(tmp_path))
        assert diagrams.render_dot(source) is None

    assert not diagrams._cache
    assert not diagrams._render_lock.locked()
    svg = diagrams.render_dot(source)
    assert svg is not None
    assert "retry" in svg


@pytest.mark.requires_graphviz
def test_expired_budget_does_not_cache_failure() -> None:
    source = "digraph { deferred -> b }"
    assert diagrams.render_dot(source, deadline=time.monotonic() - 1) is None
    assert diagrams.render_dot(source) is not None


def test_full_diagram_timeout_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diagrams, "DOT_TIMEOUT_SECONDS", 0.1)
    with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("dot", 0.1)) as run:
        assert diagrams.render_dot("digraph { expensive -> b }") is None
        assert diagrams.render_dot("digraph { expensive -> b }") is None
    run.assert_called_once()


_SPHERE = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20"><defs>'
    '<radialGradient id="g"><stop stop-color="#fff"/><stop offset="1" stop-color="#f00"/>'
    '</radialGradient></defs><circle cx="10" cy="10" r="10" fill="url(#g)"/></svg>'
)
_SVG = "{http://www.w3.org/2000/svg}"


@pytest.fixture
def drawings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    entries = [
        (
            Drawing(
                id=f"reactome:{name}",
                name=name,
                description="",
                topic="cell type",
                collection="Reactome",
                author="Dana <Designer>",
                license="cc-by-4.0",
                url=f"https://example.org/{name}",
            ),
            ET.fromstring(_SPHERE.replace("#g", f"#{name}-g").replace('"g"', f'"{name}-g"')),
        )
        for name in ("Astrocyte", "Neuron")
    ]
    archive = tmp_path / "drawings.zip"
    write_archive(entries, archive)
    monkeypatch.setattr(catalogue, "ARCHIVE", archive)
    catalogue.load_catalogue.cache_clear()
    yield
    catalogue.load_catalogue.cache_clear()


def _drawn(svg: str) -> ET.Element:
    return ET.fromstring(svg)


def _nodes(root: ET.Element) -> dict[str, ET.Element]:
    groups = (group for group in root.iter(f"{_SVG}g") if group.get("class") == "node")
    return {group.findtext(f"{_SVG}title") or "": group for group in groups}


def _box(node: ET.Element) -> tuple[float, float, float, float]:
    outline = next(e for e in node.iter() if "d" in e.attrib or "points" in e.attrib)
    numbers = [
        float(number)
        for number in re.findall(r"-?[\d.]+", outline.get("d") or outline.get("points") or "")
    ]
    return min(numbers[::2]), min(numbers[1::2]), max(numbers[::2]), max(numbers[1::2])


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
def test_a_drawing_sits_inside_its_node_left_of_the_label() -> None:
    svg = diagrams.render_dot(
        'digraph { a [label="Reactive\\nastrocyte", icon="reactome:Astrocyte"]; a -> b }'
    )
    assert svg is not None
    root = _drawn(svg)
    node = _nodes(root)["a"]
    left, top, right, bottom = _box(node)
    (drawing,) = (e for e in root.iter(f"{_SVG}svg") if "data-drawing" in e.attrib)
    x, y, width, height = (float(drawing.attrib[k]) for k in ("x", "y", "width", "height"))
    assert left < x
    assert top < y
    assert y + height < bottom
    labels = [float(text.attrib["x"]) for text in node.iter(f"{_SVG}text")]
    assert len(labels) == 2
    assert all(x + width < label < right for label in labels)


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
def test_one_drawing_serves_several_nodes() -> None:
    svg = diagrams.render_dot('digraph { node [icon="reactome:Neuron"]; a -> b }')
    assert svg is not None
    assert svg.count('data-drawing="reactome:Neuron"') == 2
    assert 'fill="url(#Neuron-g)"' in svg


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
def test_an_unknown_drawing_leaves_a_plain_node_and_a_log_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    svg = diagrams.render_dot('digraph { a [icon="reactome:Unicorn"]; a -> b }')
    assert svg == diagrams.render_dot("digraph { a; a -> b }")
    assert "reactome:Unicorn" in caplog.text


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
def test_a_refused_diagram_with_a_drawing_shows_its_source_and_no_credit(tmp_path: Path) -> None:
    page = _render(tmp_path, '```dot\ndigraph { a [icon="reactome:Neuron"]; a -> }\n```')
    assert "The diagram could not be drawn." in page
    assert "reactome:Neuron" in page
    assert "Drawing credits" not in page


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
@pytest.mark.parametrize(
    "attributes",
    ['shape=record, label="{one|two}"', "label=<<table><tr><td>two</td></tr></table>>"],
    ids=["record", "table"],
)
def test_a_label_with_its_own_layout_gets_no_drawing(attributes: str) -> None:
    svg = diagrams.render_dot(f'digraph {{ a [icon="reactome:Neuron", {attributes}] }}')
    assert svg is not None
    assert "data-drawing" not in svg
    assert "two" in svg


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
def test_drawings_open_no_file_for_the_agent(tmp_path: Path) -> None:
    secret = tmp_path / "secret.svg"
    secret.write_text(_SPHERE, encoding="utf-8")
    svg = diagrams.render_dot(
        f'digraph {{ a [icon="reactome:Neuron", image="{secret}"]; b [icon="{secret}"];'
        f' c [icon="reactome:../../secret.svg"] }}'
    )
    assert svg is not None
    assert svg.count("data-drawing") == 1
    assert "secret" not in svg


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
@pytest.mark.parametrize("name", ['say \\"hi\\"', "two\\nlines", "Aβ42 & tau <1>"])
def test_a_drawing_finds_a_node_with_an_unusual_name(name: str) -> None:
    svg = diagrams.render_dot(f'digraph {{ "{name}" [icon="reactome:Neuron"] }}')
    assert svg is not None
    assert "data-drawing" in svg


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
def test_a_control_character_beside_a_drawing_does_not_break_the_report(tmp_path: Path) -> None:
    html = _render(
        tmp_path,
        '```dot\ndigraph { a [label="one\x01two", icon="reactome:Neuron"] }\n```\n\nThe rest.\n',
    )
    assert "The diagram could not be drawn." in html
    assert "The rest." in html


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
def test_the_report_credits_each_drawing_it_shows_once(tmp_path: Path) -> None:
    html = _render(
        tmp_path,
        '```dot\ndigraph { a [icon="reactome:Neuron"]; b [icon="reactome:Neuron"] }\n```\n'
        "\ntext\n\n"
        '```dot\ndigraph { a [icon="reactome:Neuron"]; c [icon="reactome:Unicorn"] }\n```\n',
    )
    assert html.count("https://example.org/Neuron") == 1
    assert "Dana &lt;Designer&gt;" in html
    assert "https://creativecommons.org/licenses/by/4.0/" in html
    assert "https://example.org/Astrocyte" not in html


@pytest.mark.requires_graphviz
@pytest.mark.usefixtures("drawings")
def test_only_a_shown_drawing_is_credited(tmp_path: Path) -> None:
    html = _render(
        tmp_path,
        '```dot\ndigraph { a [label="<svg data-drawing=\\"reactome:Neuron\\">"] }\n```\n'
        '\n<svg data-drawing="reactome:Astrocyte"></svg>\n',
    )
    assert "https://example.org/" not in html
    assert "Drawing credits" not in html


@pytest.mark.requires_graphviz
@pytest.mark.requires_weasyprint
@pytest.mark.usefixtures("drawings")
def test_the_pdf_shows_and_credits_the_drawing(tmp_path: Path) -> None:
    markdown = '```dot\ndigraph { a [label="Cell", icon="reactome:Neuron"] }\n```\n'
    (tmp_path / "final_report.md").write_text(markdown, encoding="utf-8")
    with fitz.open(stream=render_report_pdf(tmp_path, public_reader=False)) as doc:
        text = " ".join(page.get_text() for page in doc)
        pixels = doc[0].get_pixmap(dpi=100)
    assert "Dana <Designer>" in text
    assert "CC BY 4.0" in text
    colours = zip(pixels.samples[::3], pixels.samples[1::3], pixels.samples[2::3], strict=True)
    assert sum(red > 200 and green < 80 and blue < 80 for red, green, blue in colours) > 50


@pytest.mark.requires_graphviz
@pytest.mark.requires_weasyprint
def test_a_tall_diagram_fits_on_one_pdf_page(tmp_path: Path) -> None:
    chain = " -> ".join(f"step{number}" for number in range(24))
    (tmp_path / "final_report.md").write_text(
        f"## Model\n\n```dot\ndigraph {{ {chain} }}\n```\n", encoding="utf-8"
    )
    with fitz.open(stream=render_report_pdf(tmp_path, public_reader=False)) as doc:
        text = doc[0].get_text()
    assert "Model" in text
    assert "step0" in text
    assert "step23" in text
