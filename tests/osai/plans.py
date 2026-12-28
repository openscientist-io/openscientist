"""Catalogs and plans the OSAI tests build on."""

from __future__ import annotations

from typing import Any

from openscientist.osai.agents import AGENT_PROFILES
from openscientist.osai.catalog import BUILTIN_MCP_SERVER
from openscientist.osai.plan import (
    Catalog,
    CatalogAgent,
    CatalogMcpServer,
    CatalogSkill,
    CatalogTool,
    Limits,
    PlanSpec,
)
from openscientist.osai.tools import OPTIONAL_TOOLS


def catalog(
    *,
    data_files: tuple[str, ...] = (),
    max_iterations: int = 10,
) -> Catalog:
    return Catalog(
        agents=[
            CatalogAgent(
                key=profile.key,
                name=profile.name,
                summary=profile.summary,
                instructions=profile.instructions,
                tools=list(profile.tools),
                needs_data=profile.needs_data,
                needs_inputs=profile.needs_inputs,
                use_hypotheses=profile.use_hypotheses,
            )
            for profile in AGENT_PROFILES.values()
        ],
        skills=[
            CatalogSkill(
                key="workflow--discovery-loop", name="Discovery loop", category="workflow"
            ),
            CatalogSkill(
                key="statistics--mixed-models",
                name="Mixed models",
                category="statistics",
                description="Fit linear mixed-effects models to repeated measures",
            ),
            CatalogSkill(
                key="literature--systematic-search",
                name="Systematic search",
                category="literature",
                description="Plan and record a systematic literature search",
            ),
        ],
        tools=[CatalogTool(key=key, summary=summary) for key, summary in OPTIONAL_TOOLS.items()],
        mcp_servers=[
            CatalogMcpServer(key=BUILTIN_MCP_SERVER, name="OpenScientist tools", attached=True),
            CatalogMcpServer(key="allen-brain", name="Allen Brain Atlas", attached=False),
        ],
        data_files=list(data_files),
        limits=Limits(max_iterations=max_iterations),
    )


def run(key: str, agent: str = "literature-scout", **fields: Any) -> dict[str, Any]:
    return {
        "key": key,
        "title": f"The {key} run",
        "agent": agent,
        "research_question": f"What does the {key} run find about gut microbes and anxiety?",
        "objective": "An evidence table with PMIDs",
        "max_iterations": 3,
        **fields,
    }


def plan(*runs: dict[str, Any], **fields: Any) -> PlanSpec:
    return PlanSpec.model_validate(
        {
            "title": "Gut microbes and anxiety",
            "research_question": "How do gut microbes change anxiety-like behaviour in adult mice?",
            "summary": "Two literature scouts, then a synthesis.",
            "runs": list(runs) or [run("lit-a")],
            **fields,
        }
    )
