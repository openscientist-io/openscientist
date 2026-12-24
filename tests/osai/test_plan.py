"""A research plan is checked against the catalog it was made from."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from openscientist.osai.agents import AGENT_PROFILES
from openscientist.osai.plan import (
    MAX_INSTRUCTIONS_CHARS,
    MAX_RUNS,
    PlanSpec,
    Reference,
    RunInput,
    excerpt,
    plan_problems,
    resolve_plan,
)
from tests.osai.plans import catalog, plan, run


def test_a_sound_plan_has_no_problems() -> None:
    sound = plan(
        run("lit-a"),
        run("lit-b"),
        run("synthesis", agent="synthesizer", depends_on=["lit-a", "lit-b"]),
    )
    assert plan_problems(resolve_plan(sound, catalog()), catalog()) == []


def test_unset_choices_come_from_the_agent() -> None:
    resolved = resolve_plan(
        plan(run("curate", agent="data-curator"), run("stats", agent="statistician")),
        catalog(data_files=("behaviour.csv",)),
    )
    curate, stats = resolved.runs
    assert curate.tools == ["execute_code", "read_document"]
    assert curate.uses_data is True
    assert curate.use_hypotheses is False
    assert stats.use_hypotheses is True


def test_an_explicit_choice_is_kept() -> None:
    resolved = resolve_plan(
        plan(run("lit-a", tools=["search_pubmed"], use_hypotheses=True)), catalog()
    )
    assert resolved.runs[0].tools == ["search_pubmed"]
    assert resolved.runs[0].use_hypotheses is True


def test_a_workflow_skill_is_not_a_run_choice() -> None:
    """Every run follows the workflow skills, so a plan that lists one keeps
    only the skills the run chose."""
    resolved = resolve_plan(
        plan(run("lit-a", skills=["workflow--discovery-loop", "statistics--mixed-models"])),
        catalog(),
    )
    assert resolved.runs[0].skills == ["statistics--mixed-models"]


def test_unknown_keys_are_named_with_the_closest_ones() -> None:
    bad = plan(
        run(
            "lit-a",
            skills=["statistics--mixed-model"],
            tools=["search_pubmd"],
            mcp_servers=["allen-brian"],
        )
    )
    problems = plan_problems(bad, catalog())
    assert any(
        "unknown skill statistics--mixed-model" in p and "statistics--mixed-models" in p
        for p in problems
    )
    assert any("unknown tool search_pubmd" in p and "search_pubmed" in p for p in problems)
    assert any("unknown MCP server allen-brian" in p and "allen-brain" in p for p in problems)


def test_an_unknown_agent_lists_the_agents() -> None:
    problems = plan_problems(plan(run("x", agent="wizard")), catalog())
    assert len(problems) == 1
    assert 'no agent "wizard"' in problems[0]
    assert "literature-scout" in problems[0]


def test_the_iteration_cap_is_enforced() -> None:
    problems = plan_problems(plan(run("lit-a", max_iterations=6)), catalog(max_iterations=5))
    assert problems == ['Run "lit-a": asks for 6 iterations and a run may have at most 5.']


def test_repeated_keys_and_cycles_are_refused() -> None:
    assert "these repeat: lit-a" in plan_problems(plan(run("lit-a"), run("lit-a")), catalog())[0]
    circle = plan(run("a", depends_on=["b"]), run("b", depends_on=["a"]))
    assert any("in a circle" in p for p in plan_problems(circle, catalog()))
    assert any(
        "depends on itself" in p for p in plan_problems(plan(run("a", depends_on=["a"])), catalog())
    )


@pytest.mark.parametrize("key", ["lit-", "-lit", "lit--a", "Lit-a", "lit_a"])
def test_a_run_key_is_words_joined_by_single_hyphens(key: str) -> None:
    """A run's files in inputs/ are "<key>-report.md" and "<key>--<file>", so
    a key ending in a hyphen or holding two would name another run's file."""
    with pytest.raises(ValidationError):
        plan(run(key))
    assert plan(run("lit-a2")).runs[0].key == "lit-a2"


def test_a_dependency_must_be_a_run_of_the_plan() -> None:
    dangling = plan(run("synthesis", agent="synthesizer", depends_on=["missing"]))
    assert plan_problems(dangling, catalog()) == [
        'Run "synthesis": depends on missing, which is not a run of this plan.'
    ]


def test_data_rules() -> None:
    no_data = plan_problems(plan(run("curate", agent="data-curator")), catalog())
    assert any("no file was uploaded" in p for p in no_data)
    forced_off = plan_problems(
        plan(run("curate", agent="data-curator", uses_data=False)),
        catalog(data_files=("a.csv",)),
    )
    assert any("so the run must use it" in p for p in forced_off)
    asked = plan_problems(plan(run("lit-a", uses_data=True)), catalog())
    assert any("uses the uploaded data" in p for p in asked)


def test_a_reader_of_reports_needs_a_dependency() -> None:
    problems = plan_problems(plan(run("critique", agent="critic")), catalog())
    assert any("must depend on at least one" in p for p in problems)


@pytest.mark.parametrize(
    ("key", "needs_data", "needs_inputs"),
    [
        ("methods-designer", False, False),
        ("reproducibility-auditor", False, True),
        ("meta-analyst", False, False),
        ("report-writer", False, True),
        ("omics-analyst", True, False),
    ],
)
def test_each_role_needs_what_its_work_needs(
    key: str, needs_data: bool, needs_inputs: bool
) -> None:
    agent = catalog().agent(key)
    assert agent is not None
    assert (agent.needs_data, agent.needs_inputs) == (needs_data, needs_inputs)
    problems = plan_problems(plan(run("lit"), run("role", agent=key)), catalog())
    assert any("works on uploaded data" in p for p in problems) == needs_data
    assert any("must depend on at least one" in p for p in problems) == needs_inputs


def test_every_role_fits_a_stored_brief() -> None:
    for profile in AGENT_PROFILES.values():
        assert 0 < len(profile.instructions) <= MAX_INSTRUCTIONS_CHARS, profile.key


def test_a_plan_holds_at_most_the_run_limit() -> None:
    full = [run(f"lit-{i}") for i in range(MAX_RUNS)]
    assert plan_problems(plan(*full), catalog()) == []
    with pytest.raises(ValidationError):
        plan(*full, run("lit-more"))


def test_a_plan_too_large_to_store_is_a_problem() -> None:
    # Each field is within its length in characters, and four bytes a character.
    wide = "\U0001f9a0"
    runs = [
        run(f"lit-{i}", research_question=wide * 4000, objective=wide * 6000)
        for i in range(MAX_RUNS)
    ]
    assert plan_problems(plan(*runs), catalog()) == [
        "The plan takes 317 KiB and may take at most 256 KiB. Shorten its longest texts."
    ]


@pytest.mark.parametrize(
    ("given", "stored"),
    [("12345678", "12345678"), ("PMID: 31234567", "31234567"), (31234567, "31234567"), ("", "")],
)
def test_a_reference_keeps_only_the_pmid_digits(given: object, stored: str) -> None:
    assert Reference(pmid=given, title="A paper").pmid == stored  # type: ignore[arg-type]


def test_an_input_file_stays_in_inputs() -> None:
    fields: dict[str, Any] = {
        "run_key": "lit-a",
        "title": "t",
        "research_question": "q",
        "job_id": "j",
    }
    RunInput(file="inputs/lit-a-report.md", **fields)
    for outside in ("../etc/passwd", "inputs/../data/x.csv", "/etc/hostname", "inputs/a/b.md"):
        with pytest.raises(ValidationError):
            RunInput(file=outside, **fields)


def test_an_excerpt_is_one_bounded_line() -> None:
    assert excerpt("a\n  b") == "a b"
    long = excerpt("word " * 1000, limit=20)
    assert len(long) == 20
    assert long.endswith("…")


def test_fields_a_model_adds_are_dropped() -> None:
    parsed = PlanSpec.model_validate({**plan().model_dump(mode="json"), "confidence": "high"})
    assert "confidence" not in parsed.model_dump()


_ANALYSIS = {
    "primary_outcome": "Time in the open arm",
    "comparison": "Germ-free against colonised mice",
    "planned_test": "Two-sided Welch t-test",
    "controls": "Sex and litter as covariates",
    "minimum_effect_or_power": "80% power for d = 0.8",
}


def test_a_run_carries_a_structured_analysis_plan() -> None:
    parsed = plan(run("analysis", agent="data-analyst", analysis_plan=_ANALYSIS))
    assert parsed.runs[0].analysis_plan.model_dump() == _ANALYSIS
    assert not parsed.runs[0].analysis_plan.is_empty


@pytest.mark.parametrize("stored", [{}, {"analysis_plan": None}, {"analysis_plan": {}}])
def test_a_run_without_an_analysis_plan_reads_with_an_empty_one(stored: dict[str, Any]) -> None:
    parsed = plan(run("lit-a", **stored))
    assert parsed.runs[0].analysis_plan.is_empty


def test_each_analysis_plan_field_is_bounded() -> None:
    with pytest.raises(ValidationError):
        plan(run("analysis", analysis_plan={"planned_test": "t" * 601}))


def test_a_data_run_without_an_analysis_plan_is_still_sound() -> None:
    """The prompt asks for an analysis plan; a curation run has nothing to register."""
    data = catalog(data_files=("a.csv",))
    sound = plan(run("curate", agent="data-curator"))
    assert plan_problems(resolve_plan(sound, data), data) == []
