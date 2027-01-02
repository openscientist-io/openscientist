"""The tools the discovery instructions require in every iteration.

The first iteration's prompt names them, and the tools server marks them to
load at session start, so a fresh session needs no tool search to reach them.
"""

CONTRACT_TOOLS: dict[str, str] = {
    "execute_code": "analysis, stats, plots",
    "search_pubmed": "literature",
    "read_knowledge_state": "list and search what the job has recorded",
    "update_knowledge_state": "record a finding with its evidence",
    "save_iteration_summary": "end-of-iteration recap",
    "set_consensus_answer": "the final answer, once the report is written",
}

HYPOTHESIS_CONTRACT_TOOLS: dict[str, str] = {
    "add_hypothesis": "record a hypothesis before testing it",
    "update_hypothesis": "record the result of testing a hypothesis",
}


def contract_tools(*, use_hypotheses: bool) -> dict[str, str]:
    """Each contract tool of a job, with the role the prompt gives it."""
    if use_hypotheses:
        return CONTRACT_TOOLS | HYPOTHESIS_CONTRACT_TOOLS
    return CONTRACT_TOOLS
