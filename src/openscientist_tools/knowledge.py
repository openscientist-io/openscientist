"""Standalone knowledge-state tools (`read_knowledge_state`,
`update_knowledge_state`, `add_hypothesis`, `update_hypothesis`).

`add_hypothesis` and `update_hypothesis` are registered only when
`STATE.use_hypotheses` is true (bound from the
`OPENSCIENTIST_USE_HYPOTHESES` env var). All three function bodies
are defined unconditionally so tests can import and call them
in-process regardless of the env state.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from openscientist.knowledge_state import HYPOTHESIS_OUTCOMES, HYPOTHESIS_STATUSES, KnowledgeState
from openscientist_tools.server import mcp
from openscientist_tools.state import STATE

_STATUS_EMOJI = {
    "testing": "🔬",
    "supported": "✅",
    "partially_supported": "🟡",
    "rejected": "❌",
    "inconclusive": "❔",
}


def _finding_entry(finding: Mapping[str, object]) -> str:
    return f"- {finding['id']}: {finding['title']}\n  Evidence: {finding['evidence']}"


def _hypothesis_entry(hypothesis: Mapping[str, object]) -> str:
    entry = f"- {hypothesis['id']} [{hypothesis['status']}]: {hypothesis['statement']}"
    result = hypothesis["result"]
    if isinstance(result, Mapping) and (
        parts := [str(value) for value in result.values() if value]
    ):
        entry += f"\n  Result: {' | '.join(parts)}"
    return entry


def _paper_entry(paper: Mapping[str, object]) -> str:
    return f"- {paper['id']} PMID:{paper['pmid']}: {paper['title']}"


_SECTIONS: tuple[tuple[str, str, Callable[[Mapping[str, object]], str]], ...] = (
    ("Findings", "findings", _finding_entry),
    ("Hypotheses", "hypotheses", _hypothesis_entry),
    ("Literature", "literature", _paper_entry),
)


async def read_knowledge_state(query: str = "") -> str:
    """List the findings, hypotheses and literature recorded for this job.

    Call it before recording a finding to check whether it is already recorded,
    since the iteration summary shows only the latest findings.

    Args:
        query: Words that each must appear in an item as listed, such as a
            title, a status or a PMID, case-insensitive. Empty lists everything.

    Returns:
        Findings with their evidence, hypotheses with status and result, and
        papers with their PMID
    """
    ks = await KnowledgeState.load_from_database(STATE.job_id)
    words = query.lower().split()

    lines: list[str] = []
    for heading, key, render in _SECTIONS:
        items = ks.data[key]
        entries = [
            entry for entry in map(render, items) if all(word in entry.lower() for word in words)
        ]
        if entries:
            lines.append(f"## {heading} ({len(entries)} of {len(items)})")
            lines.extend(entries)
    if not lines:
        return f"Nothing recorded matches '{query}'." if words else "Nothing recorded yet."
    return "\n".join(lines)


async def update_knowledge_state(
    title: str,
    evidence: str,
    interpretation: str = "",
    description: str = "",
    citations: list[dict[str, str]] | None = None,
) -> str:
    """Record a confirmed finding to the knowledge graph.

    Args:
        title: Finding title (concise description)
        evidence: Statistical evidence (p-values, effect sizes, etc.)
        interpretation: Biological/mechanistic interpretation (optional)
        description: Why you're recording this finding
        citations: List of supporting citations from the literature. Each
            citation is a dict with keys:
            - pmid: PubMed ID of the cited paper
            - snippet: Exact quote from the paper's abstract
            - explanation: Why this quote supports the finding
            Snippets are validated against stored abstracts at recording time.

    Returns:
        Confirmation with finding number and citation validation results
    """
    ks = await KnowledgeState.load_from_database(STATE.job_id)
    finding_id = ks.add_finding(title=title, evidence=evidence, citations=citations)
    for f in ks.data["findings"]:
        if f["id"] == finding_id:
            f["biological_interpretation"] = interpretation
            break
    ks.log_analysis(
        action="update_knowledge_state",
        finding_id=finding_id,
        title=title,
        description=description,
    )
    await ks.save_to_database(STATE.job_id)
    finding_count = len(ks.data["findings"])

    parts = [f"✅ Finding #{finding_count} recorded: {title}"]
    for f in ks.data["findings"]:
        if f["id"] == finding_id:
            for c in f.get("citations", []):
                status = c.get("validation_status", "unchecked")
                pmid = c.get("pmid", "?")
                if status == "mismatch":
                    parts.append(f"⚠️  Citation PMID:{pmid} — snippet not found in abstract")
                elif status == "unchecked":
                    parts.append(f"ℹ️  Citation PMID:{pmid} — paper not in literature list")
            break
    return "\n".join(parts)


async def add_hypothesis(statement: str) -> str:
    """Add a new hypothesis to test.

    Args:
        statement: The hypothesis statement (e.g., 'X increases Y under Z conditions')

    Returns:
        Confirmation with hypothesis ID
    """
    ks = await KnowledgeState.load_from_database(STATE.job_id)
    hyp_id = ks.add_hypothesis(statement=statement, proposed_by="agent")
    ks.log_analysis(action="add_hypothesis", hypothesis_id=hyp_id, statement=statement)
    await ks.save_to_database(STATE.job_id)
    return f"✅ Hypothesis {hyp_id} added: {statement}"


async def update_hypothesis(
    hypothesis_id: str,
    status: str,
    result_summary: str = "",
    p_value: str = "",
    effect_size: str = "",
    conclusion: str = "",
) -> str:
    """Update a hypothesis with test results.

    Args:
        hypothesis_id: Hypothesis ID (e.g., 'H001')
        status: New status - must be one of:
                - "pending" - not yet tested
                - "testing" - currently being tested
                - "supported" - evidence supports the hypothesis
                - "partially_supported" - evidence supports part of the hypothesis
                - "rejected" - evidence contradicts the hypothesis
                - "inconclusive" - the test could not decide either way
        result_summary: Brief summary of test results
        p_value: P-value from statistical test (as string, e.g., "p=0.003")
        effect_size: Effect size (e.g., "Cohen's d=0.8", "r=0.45")
        conclusion: What this means for the research question

    Returns:
        Confirmation of update
    """
    if status not in HYPOTHESIS_STATUSES:
        return f"❌ Invalid status '{status}'. Must be one of: {', '.join(HYPOTHESIS_STATUSES)}"

    ks = await KnowledgeState.load_from_database(STATE.job_id)

    updates: dict[str, object] = {"status": status}
    if status in HYPOTHESIS_OUTCOMES:
        updates["tested_at_iteration"] = ks.data["iteration"]
        updates["result"] = {
            "summary": result_summary,
            "p_value": p_value,
            "effect_size": effect_size,
            "conclusion": conclusion,
        }

    try:
        ks.update_hypothesis(hypothesis_id=hypothesis_id, updates=updates)
    except ValueError as e:
        return f"❌ {e}"

    ks.log_analysis(
        action="update_hypothesis",
        hypothesis_id=hypothesis_id,
        status=status,
        result_summary=result_summary,
    )
    await ks.save_to_database(STATE.job_id)

    emoji = _STATUS_EMOJI.get(status, "📝")
    return f"{emoji} Hypothesis {hypothesis_id} updated to '{status}'"


mcp.tool()(read_knowledge_state)
mcp.tool()(update_knowledge_state)

if STATE.use_hypotheses:
    mcp.tool()(add_hypothesis)
    mcp.tool()(update_hypothesis)
