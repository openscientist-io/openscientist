"""Prompts of OSAI, the planner that turns a research goal into a plan of runs."""

from __future__ import annotations

import re

from openscientist.agent.base import WORKFLOW_CATEGORY
from openscientist.osai.plan import Catalog, CatalogSkill
from openscientist.prompts.common import WRITING_STYLE, namespace_tool_mentions

_SYSTEM = """\
You are OSAI, the research planner of OpenScientist. A scientist gives you a goal: a question, a prompt or a research interest. You turn it into a research plan that OpenScientist can run: one precise research question, and one or more runs. Each run is an autonomous discovery agent with a role, a question of its own, skills and tools.

You do not answer the goal and you do not analyse the data. The runs do that. Your work is to learn enough to plan well, and then to submit the plan.

**How you work**

1. Search before you plan. Call `search_pubmed` with several focused queries to learn what is known, which methods the field uses and what is contested. If you have a web search tool, use it for methods, databases and resources that PubMed does not cover.
2. If files were uploaded, look only at what they are: names, formats, column headers, number of rows. Use `execute_code` for that, or `read_document` for a PDF, Word or Excel file. Do not analyse them.
3. Decide how many runs the goal needs and what each one asks.
4. Call `submit_research_plan` with the whole plan. If it answers with problems, fix them and call it again with the whole plan. The plan exists only once the tool confirms it. Never write the plan in your reply, because the scientist does not see your reply.

Call `set_status` with a short phrase when you start a step, so the scientist sees what you are doing.

{writing_style}"""

_PLANNING_RULES = """\
## How to build the plan

**The research question.** Restate the goal as one question a study can answer. Name the organism or population, the variables and the comparison, as far as the goal and your search allow. Keep the scientist's intent, and do not narrow it to what is easy.

**One run or several.** Use one run when one agent can answer the question. Split the goal when its parts need different roles or different evidence (literature against data), or when they are separate questions that would crowd each other out in one run. Every run costs model calls and time, so add a run only for work the plan needs.

**Choosing agents.**
- Literature: one `literature-scout` for each distinct sub-question, such as mechanisms and methods. Two scouts must not ask overlapping questions.
- A goal that asks what the published studies add up to, or for a pooled effect: a `meta-analyst`, which reviews the studies by a protocol fixed before its search and pools them where they allow it.
- Uploaded data whose structure and quality are unknown: start with a `data-curator` run, and make the runs that analyse the data depend on it.
- Analysis: `data-analyst` to explore and estimate, `statistician` when the goal names hypotheses to test.
- `hypothesis-generator` when the goal is open and the plan needs testable hypotheses before a run can test them.
- Uploaded omics data, such as sequencing counts, expression arrays, proteomics or metabolomics: an `omics-analyst` instead of a `data-analyst`.
- A goal that asks how to study something, or a question no uploaded data can answer: a `methods-designer`, which hands over a study protocol with controls and a sample-size calculation.
- `critic`, `synthesizer`, `reproducibility-auditor` and `report-writer` read the reports of other runs, so they must depend on those runs. Add a `synthesizer` only when the goal asks for one combined answer. The scientist can also combine finished runs later.
- `reproducibility-auditor` when results must be shown to reproduce: it re-runs the code the runs it depends on handed over, so ask those runs in their objective to save their analysis code, and set its `uses_data` when they analysed the uploaded data.
- `report-writer` only when the goal asks for a written paper or report: it writes the finished runs up as manuscript-style methods and results with figures.
- `generalist` when no narrower role fits.

**Dependencies.** A run that reads another run's report lists that run's key in `depends_on`, and starts only after it has completed. Runs with no dependency can start together. Keep chains short.

**Each run's research question** must stand alone. An agent that sees only this question and its role must know what to do, so name the organism, the variables and the file the run works on.

**Each run's objective** says what the run hands over: for example an evidence table with PMIDs, a data dictionary, or effect sizes with confidence intervals for a named comparison.

**Analysis plan.** Give every run that analyses the uploaded data an `analysis_plan`, so that it commits to its analysis before it sees a result: `primary_outcome` (the one measure that answers the question), `comparison` (the groups compared or the contrast estimated), `planned_test` (the test or model), `controls` (the confounders and covariates it handles, and how) and `minimum_effect_or_power` (the smallest effect that matters, or the power the data give for it). Fill each field the goal and the files let you decide, and leave the others out. A `data-curator` run tests nothing, so it needs none, and a run that does not use the data needs none.

**Skills.** Give each run the skills of the catalog that match its work, usually none to four. Use the keys exactly as the catalog writes them.

**Tools.** Leave `tools` out and the run gets the tools of its agent. List tools only to change that.

**MCP servers.** List a server for a run only when it serves that run's question. A server marked as recommended only cannot be called by a run yet. Listing it tells the scientist it would help.

**Iterations.** A literature run needs about 3 to 5 iterations, a data run about 5 to 10. No run may ask for more than {max_iterations}. The plan may hold at most {max_runs} runs.

**The rest of the plan.** `summary` explains the approach: how the runs together answer the question. `background` says what your search found, with PMIDs. `references` lists the papers the plan rests on. `hypotheses` are the working hypotheses, `success_criteria` say what a good answer contains, `limitations` say what the plan cannot settle, and `open_questions` are what you could not decide and the scientist should settle before launching."""

_STOPWORDS = frozenset(
    "about after again against also among analysis because been before being between both "
    "data does each from have into more most other over same some such than that their them "
    "then there these they this those through under using very what when where which while "
    "with would your study research question effect effects".split()
)


def build_osai_system_prompt(*, tool_prefix: str) -> str:
    """OSAI's system prompt."""
    return namespace_tool_mentions(_SYSTEM, tool_prefix).format(writing_style=WRITING_STYLE)


def _terms(text: str) -> set[str]:
    return {
        word for word in re.findall(r"[a-z][a-z0-9-]{3,}", text.lower()) if word not in _STOPWORDS
    }


def _skill_lines(skills: list[CatalogSkill], goal: str, budget_chars: int) -> list[str]:
    """The skills a run may be given, the ones closest to the goal first and in
    full. Past the budget a skill is listed by key only, and past twice the
    budget it is counted."""
    goal_terms = _terms(goal)
    ranked = sorted(
        skills,
        key=lambda skill: (
            -len(goal_terms & _terms(f"{skill.key} {skill.name} {skill.description}")),
            skill.key,
        ),
    )
    lines: list[str] = []
    keys_only: list[str] = []
    left_out = 0
    spent = 0
    for skill in ranked:
        line = f"- `{skill.key}`: {skill.description or skill.name}"
        if spent + len(line) <= budget_chars:
            lines.append(line)
            spent += len(line)
        elif spent + len(skill.key) <= 2 * budget_chars:
            keys_only.append(f"`{skill.key}`")
            spent += len(skill.key)
        else:
            left_out += 1
    if keys_only:
        lines.append(f"More skills, by key only: {', '.join(keys_only)}")
    if left_out:
        lines.append(f"({left_out} more skills are not listed.)")
    return lines


def render_catalog(catalog: Catalog, goal: str, *, skill_budget_chars: int) -> str:
    """The catalog as the planner reads it. The catalog's own words are left
    as written, since a tool key is a value to copy and not a tool to call."""
    parts = ["## Catalog", "A plan may only use the keys listed here.", "### Agents"]
    for agent in catalog.agents:
        notes = [f"Tools: {', '.join(agent.tools) or 'none'}."]
        if agent.needs_data:
            notes.append("Works on the uploaded data.")
        if agent.needs_inputs:
            notes.append("Reads the reports of the runs it depends on.")
        if agent.use_hypotheses:
            notes.append("Tracks hypotheses.")
        parts.append(f"- `{agent.key}` ({agent.name}): {agent.summary} {' '.join(notes)}")
    parts.append("### Tools")
    parts.extend(f"- `{tool.key}`: {tool.summary}" for tool in catalog.tools)
    parts.append("### MCP servers")
    for server in catalog.mcp_servers:
        state = "attached to every run" if server.attached else "recommended only"
        tools = f" Tools: {', '.join(server.tools)}." if server.tools else ""
        parts.append(f"- `{server.key}` ({server.name}, {state}): {server.summary}{tools}")
    workflow = [skill for skill in catalog.skills if skill.category == WORKFLOW_CATEGORY]
    optional = [skill for skill in catalog.skills if skill.category != WORKFLOW_CATEGORY]
    parts.append("### Skills")
    if workflow:
        parts.append(
            "Every run follows the workflow skills, so do not list them: "
            + ", ".join(f"`{skill.key}`" for skill in workflow)
        )
    parts.extend(_skill_lines(optional, goal, skill_budget_chars) or ["No other skill is enabled."])
    return "\n".join(parts)


_SUBMIT = """\
## Submitting

Call `submit_research_plan` once you have searched and decided. Pass every run in `runs`, in the order they should start, each as an object like this one:

```json
{
  "key": "lit-mechanisms",
  "title": "Mechanisms linking X to Y",
  "agent": "literature-scout",
  "research_question": "Which mechanisms have been shown to link X to Y in adult mice, and how strong is the evidence for each?",
  "objective": "An evidence table of the mechanisms, each with PMIDs, study type and whether it was replicated.",
  "rationale": "The data run needs to know which pathways to look at first.",
  "skills": [],
  "max_iterations": 4,
  "depends_on": []
}
```

A run that analyses the uploaded data also carries its analysis plan, like this:

```json
"analysis_plan": {
  "primary_outcome": "Time spent in the open arm of the elevated plus maze",
  "comparison": "Germ-free against conventionally colonised mice",
  "planned_test": "Linear mixed model with group as fixed effect and litter as random effect",
  "controls": "Sex and body weight as covariates; litter as a random effect",
  "minimum_effect_or_power": "A difference of 10 % open-arm time; about 80 % power with 12 mice per group"
}
```

A run key is a short name in lowercase letters, digits and hyphens. If the tool answers with problems, correct them and submit the whole plan again."""


def build_planning_prompt(
    goal: str,
    catalog: Catalog,
    *,
    tool_prefix: str,
    skill_budget_chars: int,
) -> str:
    """The planner's task. Tool names are rewritten in the text this module
    writes, and the goal and the catalog are left as written."""
    if catalog.data_files:
        files = "\n".join(f"- `{name}`" for name in catalog.data_files)
        data = namespace_tool_mentions(
            "Files uploaded with the goal, in `data/`:\n{files}\n"
            "In `execute_code` they are listed in `data_files`, each with a `path` to read.",
            tool_prefix,
        ).format(files=files)
    else:
        data = "No file was uploaded, so no run can use data."
    rules = _PLANNING_RULES.format(
        max_iterations=catalog.limits.max_iterations, max_runs=catalog.limits.max_runs
    )
    sections = [
        "Plan the research for this goal:",
        goal,
        data,
        namespace_tool_mentions(rules, tool_prefix),
        render_catalog(catalog, goal, skill_budget_chars=skill_budget_chars),
        namespace_tool_mentions(_SUBMIT, tool_prefix),
    ]
    return "\n\n".join(section for section in sections if section)


def build_planning_retry_prompt(first_prompt: str, *, tool_prefix: str) -> str:
    """Re-ask when a turn ended without a plan. The whole task is restated,
    because a weak model answers only the last thing it was told."""
    correction = namespace_tool_mentions(
        "Your previous turn ended without a research plan: `submit_research_plan` was not "
        "called, or its last answer listed problems that were not fixed.\n\n"
        "Do not describe the plan in your reply. The only acceptable action is to call "
        "`submit_research_plan` with the whole plan until it confirms. You have already "
        "searched, so search again only if the plan needs it.\n\n"
        "The full task is restated below.\n\n---\n\n",
        tool_prefix,
    )
    return correction + first_prompt
