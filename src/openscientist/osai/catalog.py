"""What a research plan may choose from in this deployment."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin_settings import current_admin_settings
from openscientist.database.models import Skill
from openscientist.osai.agents import AGENT_PROFILES
from openscientist.osai.plan import (
    Catalog,
    CatalogAgent,
    CatalogMcpServer,
    CatalogSkill,
    CatalogTool,
    Limits,
    excerpt,
)
from openscientist.osai.tools import available_tools
from openscientist.prompts import get_enabled_skills
from openscientist.settings import get_settings

#: The one MCP server every job has.
BUILTIN_MCP_SERVER = "openscientist-tools"

_DESCRIPTION_LENGTH = 300


def skill_key(skill: Skill) -> str:
    """The skill's key in a plan, which is the name of its file in a job."""
    return f"{skill.category}--{skill.slug}"


async def build_catalog(session: AsyncSession, data_files: Sequence[str]) -> Catalog:
    """The catalog for a plan job being created by the user of ``session``."""
    tools = available_tools(phenix_available=get_settings().phenix.is_available)
    skills = await get_enabled_skills(session)
    cap = (await current_admin_settings()).max_iterations
    return Catalog(
        agents=[
            CatalogAgent(
                key=profile.key,
                name=profile.name,
                summary=profile.summary,
                instructions=profile.instructions,
                tools=[tool for tool in profile.tools if tool in tools],
                needs_data=profile.needs_data,
                needs_inputs=profile.needs_inputs,
                use_hypotheses=profile.use_hypotheses,
            )
            for profile in AGENT_PROFILES.values()
        ],
        skills=[
            CatalogSkill(
                key=skill_key(skill),
                name=skill.name,
                category=skill.category,
                description=excerpt(skill.description, _DESCRIPTION_LENGTH),
            )
            for skill in skills
        ],
        tools=[CatalogTool(key=key, summary=summary) for key, summary in tools.items()],
        mcp_servers=[
            CatalogMcpServer(
                key=BUILTIN_MCP_SERVER,
                name="OpenScientist tools",
                summary="The tools every run has: code execution, PubMed search and the job's records",
                tools=sorted(tools),
                attached=True,
            )
        ],
        data_files=list(data_files),
        limits=Limits(max_iterations=cap),
    )
