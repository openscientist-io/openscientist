"""Every skill the job doc names is a file the backend's agent holds."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from openscientist.agent.base import AbstractAgent, AgentConfig
from openscientist.agent.claude_code_agent import ClaudeCodeAgent
from openscientist.agent.codex_agent import CodexAgent
from openscientist.agent.omp_agent import OmpAgent
from openscientist.database.models import Skill
from openscientist.providers.base import Provider
from openscientist.skill_ingestion import SkillParser
from tests.helpers import StubClaudeProvider, StubCodexProvider

BUILTIN_SKILLS_DIR = Path(__file__).parents[2] / "skills"


def _builtin_skills() -> list[Skill]:
    parser = SkillParser()
    skills = []
    for path in sorted(BUILTIN_SKILLS_DIR.rglob("SKILL.md")):
        parsed = parser.parse_file(path)
        skills.append(
            Skill(
                name=parsed.name,
                slug=parsed.slug,
                category=parsed.category,
                description=parsed.description,
                content=parsed.content,
            )
        )
    return skills


@pytest.mark.parametrize(
    ("agent_class", "provider"),
    [
        (ClaudeCodeAgent, StubClaudeProvider()),
        (CodexAgent, StubCodexProvider()),
        (OmpAgent, StubClaudeProvider()),
    ],
    ids=["claude", "codex", "omp"],
)
def test_every_skill_the_job_doc_names_is_a_written_skill(
    tmp_path: Path, agent_class: type[AbstractAgent[Provider]], provider: Provider
) -> None:
    executor = agent_class(AgentConfig(job_dir=tmp_path), provider)
    assert executor.skills_subdir is not None
    skills_root = tmp_path / executor.skills_subdir
    for skill in _builtin_skills():
        executor._write_skill(skills_root, skill)

    doc = executor.job_doc(use_hypotheses=True, phenix_available=True)
    named = set(re.findall(r"`((?:workflow|domain)--[^`]+)`", doc))

    assert named
    for name in named:
        assert (skills_root / name / "SKILL.md").is_file(), name
