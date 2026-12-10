"""The tools of ``openscientist-tools`` a run may be given or go without.

The tools that keep a job's records (findings, summaries, status, title, the
final answer) are not listed, because every run needs them.
"""

from __future__ import annotations

OPTIONAL_TOOLS: dict[str, str] = {
    "execute_code": "Run Python, Rust or SPARQL in the sandboxed executor, with the uploaded data",
    "search_pubmed": "Search PubMed and record the papers found",
    "read_document": "Read PDF, Word and Excel files of the job as text",
}

#: Registered by the tools server only where Phenix is installed.
PHENIX_TOOLS: dict[str, str] = {
    "run_phenix_tool": "Run a Phenix command-line tool on structure files",
    "compare_structures": "Superpose and compare two protein structures with Phenix",
    "parse_alphafold_confidence": "Read pLDDT and PAE confidence from an AlphaFold model",
}

SELECTABLE_TOOLS: frozenset[str] = frozenset(OPTIONAL_TOOLS) | frozenset(PHENIX_TOOLS)


def available_tools(*, phenix_available: bool) -> dict[str, str]:
    """The optional tools of this deployment, each with what it does."""
    return {**OPTIONAL_TOOLS, **(PHENIX_TOOLS if phenix_available else {})}
