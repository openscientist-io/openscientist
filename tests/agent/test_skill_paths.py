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


@pytest.mark.parametrize(
    ("agent_class", "provider"),
    [
        (ClaudeCodeAgent, StubClaudeProvider()),
        (CodexAgent, StubCodexProvider()),
        (OmpAgent, StubClaudeProvider()),
    ],
    ids=["claude", "codex", "omp"],
)
def test_the_files_of_a_skill_are_written_beside_its_skill_md(
    tmp_path: Path, agent_class: type[AbstractAgent[Provider]], provider: Provider
) -> None:
    executor = agent_class(AgentConfig(job_dir=tmp_path), provider)
    assert executor.skills_subdir is not None
    skills_root = tmp_path / executor.skills_subdir
    skill_dir = skills_root / "domain--phenix-tools-reference"

    def write(files: dict[str, str]) -> None:
        executor._write_skill(
            skills_root,
            Skill(
                name="phenix-tools-reference",
                slug="phenix-tools-reference",
                category="domain",
                description="Phenix commands",
                content="See [validation](references/validation-metrics.md).",
                files=files,
            ),
        )

    write(
        {
            "references/validation-metrics.md": "Call `run_phenix_tool` with phenix.clashscore.",
            "scripts/list.sh": "echo run_phenix_tool\n",
        }
    )

    prefix = executor.prompt_fragments().mcp_tool_prefix
    assert (skill_dir / "references" / "validation-metrics.md").read_text() == (
        f"Call `{prefix}run_phenix_tool` with phenix.clashscore."
    )
    assert (skill_dir / "scripts" / "list.sh").read_text() == "echo run_phenix_tool\n"

    write({"references/comparing-structures.md": "Superpose first."})

    assert sorted(
        path.relative_to(skill_dir).as_posix() for path in skill_dir.rglob("*") if path.is_file()
    ) == ["SKILL.md", "references/comparing-structures.md"]
