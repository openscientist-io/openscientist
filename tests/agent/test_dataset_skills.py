"""A discovery or report run's agent holds the skills of exactly the datasets it mounts."""

from __future__ import annotations

import json
from pathlib import Path

from openscientist.agent.base import AgentConfig
from openscientist.agent.claude_code_agent import ClaudeCodeAgent
from openscientist.agent.skills import DATASET_SKILLS_FILE
from tests.helpers import StubClaudeProvider


def test_the_dataset_skills_are_replaced_by_the_run_ones(tmp_path: Path) -> None:
    agent = ClaudeCodeAgent(AgentConfig(job_dir=tmp_path), StubClaudeProvider())
    skills = tmp_path / ".claude" / "skills"
    skills.mkdir(parents=True)
    (skills / "dataset--revoked.md").write_text("a dataset this run lost")
    (skills / "workflow--report-rules.md").write_text("a global skill")
    (tmp_path / DATASET_SKILLS_FILE).write_text(
        json.dumps(
            [
                {
                    "slug": "atlas",
                    "name": "Mouse atlas",
                    "description": "Single-cell atlas",
                    "content": "Mounted read-only at `/datasets/atlas`.",
                }
            ]
        )
    )

    agent._write_dataset_skills(skills)

    assert sorted(path.name for path in skills.iterdir()) == [
        "dataset--atlas.md",
        "workflow--report-rules.md",
    ]
    assert "`/datasets/atlas`" in (skills / "dataset--atlas.md").read_text()

    (tmp_path / DATASET_SKILLS_FILE).unlink()
    agent._write_dataset_skills(skills)
    assert [path.name for path in skills.iterdir()] == ["workflow--report-rules.md"]
