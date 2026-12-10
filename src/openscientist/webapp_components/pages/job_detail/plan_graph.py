"""Mermaid source of a plan's dependency graph."""

from __future__ import annotations

import re
from collections.abc import Mapping

from nicegui import ui

from openscientist.job.types import JobStatus
from openscientist.osai.launch import PlanJobs
from openscientist.osai.plan import PlanSpec
from openscientist.webapp_components.components.common import STATUS_COLORS

#: Fill, stroke and text colours of each Quasar colour name STATUS_COLORS uses.
_PALETTE = {
    "gray": ("#9e9e9e", "#616161", "#ffffff"),
    "blue": ("#1976d2", "#0d47a1", "#ffffff"),
    "teal": ("#009688", "#00695c", "#ffffff"),
    "green": ("#21ba45", "#1b8c36", "#ffffff"),
    "red": ("#c10015", "#8a000f", "#ffffff"),
    "orange": ("#f2c037", "#b8860b", "#000000"),
}
#: A run that was never launched.
_NOT_LAUNCHED = ("#f5f5f5", "#bdbdbd", "#424242")
_MAX_LABEL = 50
# Titles are user and model text, so a label keeps only letters, digits, spaces
# and a little punctuation. Quotes, brackets, angle brackets, ``#``, ``%``, ``|``,
# ``&``, backticks and backslashes are what Mermaid or its HTML labels act on.
_UNSAFE = re.compile(r"[^\w .,:;/+\-?!]")


def _label(text: str) -> str:
    cleaned = " ".join(_UNSAFE.sub(" ", text).split())
    return cleaned if len(cleaned) <= _MAX_LABEL else cleaned[: _MAX_LABEL - 1].rstrip() + "…"


def _colors(status: str | None) -> tuple[str, str, str]:
    if status is None:
        return _NOT_LAUNCHED
    try:
        name = STATUS_COLORS.get(JobStatus(status), "gray")
    except ValueError:
        name = "gray"
    return _PALETTE.get(name, _PALETTE["gray"])


def run_statuses(plan: PlanSpec, jobs: PlanJobs) -> dict[str, str | None]:
    """The status of each run's latest job, None for a run never launched."""
    return {
        run.key: latest.status if (latest := jobs.of(run.key).latest) is not None else None
        for run in plan.runs
    }


def build_plan_graph(
    plan: PlanSpec,
    agent_names: Mapping[str, str],
    statuses: Mapping[str, str | None],
) -> str:
    """Runs as nodes and ``depends_on`` as edges, from the run a run builds on
    to the run. Node ids are numbers, so no user text reaches the syntax."""
    ids: dict[str, str] = {}
    lines = ["flowchart LR"]
    styles: list[str] = []
    for run in plan.runs:
        ids[run.key] = node = f"n{len(ids)}"
        title = _label(run.title) or run.key
        agent = _label(agent_names.get(run.agent, run.agent))
        lines.append(f'    {node}["{title}<br/>{agent}"]')
        fill, stroke, text = _colors(statuses.get(run.key))
        styles.append(f"    style {node} fill:{fill},stroke:{stroke},color:{text}")
    for run in plan.runs:
        lines.extend(
            f"    {ids[needed]} --> {ids[run.key]}" for needed in run.depends_on if needed in ids
        )
    return "\n".join([*lines, *styles])


def render_plan_graph(
    plan: PlanSpec,
    agent_names: Mapping[str, str],
    jobs: PlanJobs,
) -> None:
    if not plan.runs:
        return
    source = build_plan_graph(plan, agent_names, run_statuses(plan, jobs))
    ui.mermaid(source).classes("w-full").props('data-testid="plan-graph"')
