"""Documentation page."""

from textwrap import dedent

from nicegui import ui

from openscientist.auth import require_auth
from openscientist.webapp_components.components.common import (
    render_page_title,
    render_project_resource_links,
)
from openscientist.webapp_components.components.navigation import render_navigator

DOCS_PAGE_CONTENT_MARKDOWN = dedent(
    """
    The full documentation (installation, deployment, air-gapped mode, REST API, architecture)
    lives at [docs.openscientist.io](https://docs.openscientist.io). This page is a short
    in-app guide.

    ## What is OpenScientist?

    OpenScientist is an autonomous AI scientist that analyzes scientific data to discover mechanistic
    insights through iterative hypothesis testing.

    ## How it works

    ![OpenScientist workflow: scientist submits a task and optional data, the agent iterates through literature search, analysis, and knowledge accumulation with optional user feedback, then compiles a final report.](/assets/openscientist-schematic.png)

    1. **Submit a job**: Provide a research question and optionally upload data files.
    2. **Autonomous discovery**: OpenScientist runs for N iterations, analyzing data and searching literature.
    3. **View results**: Track progress in the Timeline view, see key findings in Summary, and download the final report.

    ## Features

    - **Autonomous**: Runs without human intervention.
    - **Domain-agnostic**: Works for metabolomics, genomics, structural biology, and more.
    - **Literature-grounded**: Searches PubMed for mechanistic insights.
    - **Progressive disclosure**: See high-level summaries first, drill into details on demand.
    - **Downloadable visualizations**: Export plots and the final report as PDF.

    ## Supported data formats

    OpenScientist accepts various file types:

    - **Tabular**: CSV, TSV, Excel (.xlsx), Parquet, JSON.
    - **Structures**: PDB, mmCIF (for structural biology).
    - **Sequences**: FASTA.
    - **Images**: PNG, JPG.

    And many others. Data files are optional; you can also run literature-only investigations.

    ## Understanding results

    ### Summary tab

    Shows key discoveries at a glance: the most important findings with statistical evidence.

    ### Timeline tab

    Chronological view of the investigation. Each iteration shows:

    - What the agent investigated (plain-language summary).
    - Visualizations generated (expandable).
    - Literature searched (expandable with paper links).
    - Findings recorded.

    ### Report tab

    The final scientific report includes:

    - Summary.
    - Detailed findings with evidence.
    - Mechanistic interpretation.
    - Suggested follow-up experiments.

    Download the report as Markdown or PDF.

    ## API documentation

    OpenScientist provides a REST API for programmatic access. Create an API key from the
    [API keys](/api-keys) page, then use it with the `Authorization: Bearer <name>:<secret>` header.

    **Interactive API documentation:**

    - [Swagger UI](/api-docs): Try API calls interactively.
    - [ReDoc](/api-redoc): Detailed endpoint reference.

    ## Tips for success

    1. **Clear research question**: Be specific about what you want to discover.
    2. **Clean data**: Ensure files are properly formatted. Provide a detailed explanation of the
       data file in your query when possible, including how it is formatted, what the column headers
       mean, and how the file relates to the research question.
    3. **Appropriate iterations**: Ten iterations are sufficient for many analyses. More iterations may
       help with more complicated questions.

    ## Support

    For issues or questions, contact your system administrator.
    """
).strip()


@ui.page("/docs")
@require_auth
async def docs_page() -> None:
    """Documentation page with user guide."""
    ui.page_title("Docs - OpenScientist")
    render_navigator(active_page="docs", narrow=True)

    with ui.card().classes("w-full"):
        render_page_title("OpenScientist documentation", visible=True)
        ui.markdown("**Scientific Hypothesis Agent for Novel Discovery**")
        render_project_resource_links()
        ui.separator().classes("w-full my-2")
        ui.markdown(DOCS_PAGE_CONTENT_MARKDOWN)
