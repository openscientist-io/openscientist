"""The Mermaid source of a plan's dependency graph."""

from __future__ import annotations

import re

from openscientist.webapp_components.pages.job_detail.plan_graph import build_plan_graph
from tests.osai.plans import plan, run

_NAMES = {"literature-scout": "Literature scout", "synthesizer": "Synthesizer"}


def test_runs_are_nodes_and_dependencies_are_edges() -> None:
    spec = plan(
        run("lit-a"),
        run("lit-b"),
        run("synthesis", agent="synthesizer", depends_on=["lit-a", "lit-b"]),
    )

    source = build_plan_graph(spec, _NAMES, {})

    assert source.startswith("flowchart LR")
    assert 'n0["The lit-a run<br/>Literature scout"]' in source
    assert 'n2["The synthesis run<br/>Synthesizer"]' in source
    assert "n0 --> n2" in source and "n1 --> n2" in source
    assert "n2 --> n0" not in source


def test_node_colour_follows_the_latest_job_status() -> None:
    spec = plan(run("lit-a"), run("lit-b"), run("lit-c"), run("lit-d"))
    statuses = {"lit-a": "completed", "lit-b": "failed", "lit-c": "running", "lit-d": None}

    source = build_plan_graph(spec, _NAMES, statuses)

    def fill(node: str) -> str:
        match = re.search(rf"style {node} fill:(#[0-9a-f]{{6}})", source)
        assert match is not None
        return match.group(1)

    assert len({fill("n0"), fill("n1"), fill("n2"), fill("n3")}) == 4
    assert fill("n0") == "#21ba45"
    assert fill("n3") == "#f5f5f5"


def test_an_unknown_status_is_grey() -> None:
    source = build_plan_graph(plan(run("lit-a")), _NAMES, {"lit-a": "mystery"})

    assert "style n0 fill:#9e9e9e" in source


def test_hostile_titles_reach_no_mermaid_syntax() -> None:
    hostile = 'x"]; click n0 call alert(1) %% <img src=x onerror=alert(1)> [a]{b}|c`d\\e#f&g'
    spec = plan(
        run("lit-a", title=hostile, agent="literature-scout"),
        run("lit-b", title='Line\nbreak\r\n"]\n    n9["evil', depends_on=["lit-a"]),
    )

    source = build_plan_graph(spec, {"literature-scout": hostile}, {})

    for line in source.splitlines():
        if "<br/>" not in line:
            continue
        label = line.split('["', 1)[1].rsplit('"]', 1)[0]
        assert not re.search(r'["\[\]<>{}|`\\#&%]', label.replace("<br/>", ""))
        assert line.count('"') == 2
    assert "\n    n9" not in source
    assert source.count("\n") == len(source.splitlines()) - 1
    assert "click" not in [line.split()[0] for line in source.splitlines() if line.strip()]


def test_a_long_title_is_cut_and_an_empty_one_falls_back_to_the_key() -> None:
    spec = plan(run("lit-a", title="a" * 100), run("lit-b", title="''\"\"[]"))

    source = build_plan_graph(spec, _NAMES, {})

    assert f'n0["{"a" * 49}…<br/>' in source
    assert 'n1["lit-b<br/>' in source
