"""A discovery or report run's agent holds the skills of exactly the datasets
and earlier jobs it mounts."""

from __future__ import annotations

import json
from pathlib import Path

from openscientist.agent.base import AgentConfig
from openscientist.agent.claude_code_agent import ClaudeCodeAgent
from openscientist.agent.omp_agent import OmpAgent
from openscientist.agent.skills import RUN_SKILLS_FILE
from tests.helpers import StubClaudeProvider


def test_the_dataset_skills_are_replaced_by_the_run_ones(tmp_path: Path) -> None:
    agent = ClaudeCodeAgent(AgentConfig(job_dir=tmp_path), StubClaudeProvider())
    skills = tmp_path / ".claude" / "skills"
    skills.mkdir(parents=True)
    for name, text in (
        ("dataset--revoked", "a dataset this run lost"),
        ("prior-job--hidden", "an earlier job this run lost"),
        ("workflow--report-rules", "a global skill"),
    ):
        (skills / name).mkdir()
        (skills / name / "SKILL.md").write_text(text)
    (tmp_path / RUN_SKILLS_FILE).write_text(
        json.dumps(
            [
                {
                    "category": "dataset",
                    "slug": "atlas",
                    "name": "Mouse atlas",
                    "description": "Single-cell atlas",
                    "content": "Mounted read-only at `/datasets/atlas`.",
                },
                {
                    "category": "prior-job",
                    "slug": "fibrosis",
                    "name": "Fibrosis drivers",
                    "description": "Report, findings and data of the earlier job",
                    "content": "Mounted read-only at `/agent/prior-jobs/fibrosis`.",
                },
            ]
        )
    )

    agent._write_run_skills(skills)

    assert sorted(path.name for path in skills.iterdir()) == [
        "dataset--atlas",
        "prior-job--fibrosis",
        "workflow--report-rules",
    ]
    assert "`/datasets/atlas`" in (skills / "dataset--atlas" / "SKILL.md").read_text()

    (tmp_path / RUN_SKILLS_FILE).unlink()
    agent._write_run_skills(skills)
    assert [path.name for path in skills.iterdir()] == ["workflow--report-rules"]


def test_a_skill_directory_of_an_earlier_job_this_run_lost_is_removed(tmp_path: Path) -> None:
    agent = OmpAgent(AgentConfig(job_dir=tmp_path), StubClaudeProvider())
    skills = tmp_path / ".omp" / "skills"
    (skills / "prior-job--hidden").mkdir(parents=True)
    (skills / "prior-job--hidden" / "SKILL.md").write_text("an earlier job this run lost")
    (skills / "workflow--report-rules").mkdir()

    agent._write_run_skills(skills)

    assert [path.name for path in skills.iterdir()] == ["workflow--report-rules"]
