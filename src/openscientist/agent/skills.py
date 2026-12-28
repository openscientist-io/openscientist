"""SKILL.md rendering shared by the agents that materialise skills."""

from __future__ import annotations

from openscientist.database.models import Skill

#: The category of a dataset's skill, rendered per job and never stored.
DATASET_SKILL_CATEGORY = "dataset"
#: The category of an earlier job's skill, rendered per run and never stored.
PRIOR_JOB_SKILL_CATEGORY = "prior-job"
#: The categories of the skills a run's mounts give, replaced at every run.
RUN_SKILL_CATEGORIES = (DATASET_SKILL_CATEGORY, PRIOR_JOB_SKILL_CATEGORY)
#: The file in the job directory holding the dataset and earlier-job skills
#: of the next discovery or report run, written by the web before it
#: launches the run.
RUN_SKILLS_FILE = ".run_skills.json"


def _yaml_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def skill_document(name: str, description: str, fallback: str, body: str) -> str:
    """An Agent Skills ``SKILL.md``, frontmatter and ``body``.

    The ``name`` is capped at 64 chars and ``description`` collapsed to one line
    (max 1024), ``fallback`` standing in for an empty one, since some providers
    drop a skill whose description is empty.
    """
    one_line = " ".join(description.split())[:1024] or fallback
    frontmatter = (
        f"---\nname: {_yaml_quote(name[:64])}\ndescription: {_yaml_quote(one_line)}\n---\n"
    )
    return frontmatter + body


def render_skill_md(skill: Skill) -> str:
    """Render a skill as an Agent Skills ``SKILL.md``."""
    return skill_document(
        f"{skill.category}--{skill.slug}",
        skill.description or "",
        f"{skill.category} skill: {skill.name}",
        skill.content,
    )
