"""Standalone `execute_code` tool.

Dispatches Python/R/Rust/SPARQL snippets into one-shot Docker
executor containers via the shared `ContainerManager`. Mirrors
the in-process tool's data-file caching, KS status updates, and
log_analysis writes.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import Any

from openscientist.code_executor import format_execution_result
from openscientist.code_languages import LANGUAGE_LABELS
from openscientist.exec_broker_client import (
    BrokerError,
    execute_code_via_broker,
    requested_timeout,
)
from openscientist.file_loader import get_file_info, load_data_file
from openscientist.image_previews import figure_view_path, write_figure_view
from openscientist.job_container.utils import to_host_path
from openscientist.knowledge_state import KnowledgeState
from openscientist.settings import get_settings
from openscientist_tools.job_paths import OutsideJobDirError, resolve_job_file
from openscientist_tools.server import mcp
from openscientist_tools.state import STATE

logger = logging.getLogger(__name__)

_LANGUAGES_WITH_DATA = frozenset({"python", "r"})

_DATA_CACHE: dict[str, object] = {}
_DATA_LOADED: dict[str, bool] = {}
_DATA_ERROR: dict[str, str | None] = {}

#: How often one figure is redrawn before the agent is told to move on.
MAX_FIGURE_CORRECTIONS = 2
#: The corrections behind each figure that replaced another, by file name.
_CORRECTIONS: dict[str, int] = {}


def _ensure_data_loaded() -> str | None:
    """Load STATE.data_file into the module-level cache. Returns error or None."""
    key = str(STATE.job_dir)
    if _DATA_LOADED.get(key):
        return _DATA_ERROR.get(key)

    _DATA_LOADED[key] = True

    if STATE.data_file is None:
        _DATA_ERROR[key] = None
        _DATA_CACHE[key] = None
        return None

    try:
        file_size_mb = STATE.data_file.stat().st_size / (1024 * 1024)
        print(
            f"⏳ Loading data: {STATE.data_file.name} ({file_size_mb:.1f} MB)",
            file=sys.stderr,
        )
        start = time.time()
        data = load_data_file(STATE.data_file)
        elapsed = time.time() - start

        if data is not None:
            print(
                f"✅ Loaded {data.shape[0]}x{data.shape[1]} in {elapsed:.1f}s",
                file=sys.stderr,
            )
        _DATA_CACHE[key] = data
        _DATA_ERROR[key] = None
        return None

    except Exception as e:
        err = f"Unable to load data file '{STATE.data_file.name}': {e}"
        print(f"❌ {err}", file=sys.stderr)
        _DATA_ERROR[key] = err
        _DATA_CACHE[key] = None
        return err


def _saved_figures(reported: list[str], provenance_dir: Path) -> list[Path]:
    """The figures behind the paths the executor reported, which name its own
    mount. The executor runs untrusted code, so only its file names are used."""
    figures: list[Path] = []
    for name in dict.fromkeys(Path(path).name for path in reported):
        try:
            figure = resolve_job_file(provenance_dir / name, STATE.job_dir)
        except (OutsideJobDirError, OSError):
            continue
        if figure.is_file():
            figures.append(figure)
    return figures


def _replace_figure(replaces: str, figures: list[Path], provenance_dir: Path) -> str:
    """Delete the flawed figure ``replaces`` now that ``figures`` took its
    place, and say what was done."""
    old = provenance_dir / replaces
    if Path(replaces).name != replaces or old.suffix != ".png" or not old.is_file():
        return f"No saved figure is named {replaces}, so none was deleted.\n"
    if not figures:
        return f"This run saved no figure, so {replaces} was kept.\n"
    corrections = _CORRECTIONS.pop(replaces, 0) + 1
    _CORRECTIONS.update((figure.name, corrections) for figure in figures)
    if old not in figures:
        for stale in (old, old.with_suffix(".json"), figure_view_path(replaces, STATE.job_dir)):
            stale.unlink(missing_ok=True)
    note = f"This figure takes the place of {replaces}.\n"
    if corrections >= MAX_FIGURE_CORRECTIONS:
        note += (
            f"It has been corrected {corrections} times. Do not redraw it again. "
            "If it is still hard to read, leave it out of the report.\n"
        )
    return note


def _describe_figures(figures: list[Path]) -> str:
    """The figures a run saved, each with the viewing copy written for it."""
    if not figures:
        return ""
    lines = ["Saved figures:"]
    for figure in figures:
        view = write_figure_view(figure, STATE.job_dir)
        shown = f", viewing copy {view.relative_to(STATE.job_dir)}" if view else ""
        lines.append(f"  - provenance/{figure.name}{shown}")
    lines.append("Look at the viewing copy of each figure meant for the report.")
    return "\n".join(lines) + "\n"


@mcp.tool()
async def execute_code(
    code: str, language: str = "python", description: str = "", replaces: str = ""
) -> str:
    """Execute code to analyze data.

    Supported languages:
    - "python" (default): Use for data analysis, statistical testing, and
      visualization. Your uploaded data files are ALREADY available in this
      tool's namespace. Do not open them by guessing filesystem paths, and do
      not reuse paths you saw in the shell (such as /agent/jobs/.../data): those
      paths do not exist in this executor. Access the data through:
        * `data`: a pandas DataFrame pre-loaded from the primary data file,
          if it's a tabular format (csv/tsv/parquet/xlsx/json). For
          non-tabular primary files (h5ad, structures, sequences, images),
          `data` is None -- load the file yourself, see below.
        * `data_files`: a list of dicts, one per uploaded file, each with a
          `path` key that already points to the file inside this executor
          (under /data). Read tabular files with
          `pd.read_csv(data_files[i]["path"])`. Load non-tabular files
          directly with the matching library, e.g.
          `scanpy.read_h5ad(data_files[i]["path"])` for `.h5ad`,
          `biopython`/`Bio.SeqIO` for sequence files, `PIL.Image.open(...)`
          for images, `pymol.cmd.load(...)` to draw structures.
      Also available: pandas, polars, numpy, scipy, matplotlib, seaborn,
      statsmodels, pingouin, sklearn, umap (umap-learn), igraph, leidenalg,
      networkx, Bio (Biopython), PIL (Pillow), scanpy, h5py, pydeseq2 (always
      pass `n_cpus=1`), pymol, and more.
      Figures shown with matplotlib's `plt.show()` and pictures PyMOL's
      `cmd.png()` writes to a bare file name are saved, and the result names a
      small viewing copy of each for you to look at. Choose Python unless a specific reason (a statistical
      method R does better, performance, structured knowledge lookup) justifies
      another language.
    - "r": Use when R has the better method: mixed models (lme4, lmerTest,
      glmmTMB, emmeans), survival curves (survival, survminer), meta-analysis
      and forest plots (metafor), multiple imputation (mice), exact and
      permutation tests (coin), differential expression (DESeq2, limma, edgeR),
      or a ggplot2 figure Python cannot match. Also available: dplyr, tidyr,
      readr, readxl, patchwork, ggrepel, ggpubr, ggbeeswarm, rstatix, broom,
      broom.mixed, car, pwr, pROC, ComplexHeatmap. No other package can be
      installed. Load packages with `library()`. Each call is a fresh process.
        * `data`: a tibble loaded from the primary data file when it is csv,
          tsv, txt, xlsx, xls, parquet or json, and NULL otherwise.
        * `data_files`: a list with one entry per uploaded file. Read one with
          `readr::read_csv(data_files[[i]]$path)`, or a Parquet file with
          `read_parquet(data_files[[i]]$path)`, which is already defined.
          Read h5ad and feather files in Python.
      Every figure left on the default device, such as a ggplot printed at top
      level, is saved automatically, so do not call `ggsave()` or `png()`. Set its
      size in inches with `options(repr.plot.width = 7, repr.plot.height = 5)`.
    - "rust": Use when Python is too slow — e.g., tight inner loops over >1M rows,
      custom numerical algorithms, or performance-critical computation. Compiled and
      run with cargo. Pre-seeded crates available without imports or downloads:
      rayon (parallel iteration), ndarray + ndarray-stats (N-dimensional arrays and
      statistics), statrs (statistical distributions), rand (random numbers),
      serde + serde_json (serialization), csv (CSV parsing), anyhow (error handling),
      itertools (iterator combinators), num-traits (Float, Zero, One, etc.).
      No data or plot integration; write results to stdout.
    - "sparql": Use to query structured knowledge bases for biological, chemical, or
      scientific facts (e.g., gene functions, protein interactions, drug targets,
      taxonomic relationships). The query must include a comment specifying the
      endpoint URL, e.g.:
          # ENDPOINT: https://query.wikidata.org/sparql
      Other common endpoints: https://sparql.uniprot.org/sparql (proteins),
      https://bio2rdf.org/sparql (life sciences). A dataset holding an ontology
      is queried locally by naming its directory, e.g.:
          # ENDPOINT: /datasets/mondo
      Results are returned as a formatted table. No data or plot integration.

    Args:
        code: Code or query to execute
        language: Language to use ("python", "r", "rust", or "sparql"). Default: "python"
        description: Optional description of what you're investigating
        replaces: File name of a flawed figure this run redraws, such as
            "plot_3.png". It is deleted once the run has saved the new one.

    Returns:
        Formatted execution result with output, plots (Python and R), and any errors
    """
    language = language.lower()
    if language not in LANGUAGE_LABELS:
        supported = ", ".join(f"'{name}'" for name in LANGUAGE_LABELS)
        return f"❌ ERROR: Unsupported language '{language}'. Supported: {supported}"

    load_error = _ensure_data_loaded()
    if load_error and language == "python":
        return f"❌ ERROR: Cannot execute code - data file failed to load.\n\n{load_error}"

    ks = await KnowledgeState.load_from_database(STATE.job_id)

    lang_label = LANGUAGE_LABELS[language]
    status_msg = f"Running {lang_label} script" if language != "sparql" else "Running SPARQL query"
    if description:
        suffix = description[:50] + "..." if len(description) > 50 else description
        status_msg = (
            f"Running {lang_label} {'query' if language == 'sparql' else 'script'}: {suffix}"
        )
    ks.set_agent_status(status_msg)
    await ks.save_to_database(STATE.job_id)

    provenance_dir = STATE.job_dir / "provenance"
    provenance_dir.mkdir(parents=True, exist_ok=True)

    cs = get_settings().container

    def _to_host(path: Path) -> str:
        # Resolve and map to the host path the broker mounts.
        return str(to_host_path(path.resolve(), cs))

    job_id = STATE.job_dir.name
    host_output_dir = _to_host(provenance_dir)

    result: dict[str, Any]
    try:
        if language in _LANGUAGES_WITH_DATA:
            data_files: list[dict[str, Any]] = []
            for df_path in STATE.data_files:
                if not df_path.exists():
                    raise FileNotFoundError(f"Data file not found: {df_path}")
                info = get_file_info(df_path)
                info["path"] = _to_host(Path(info["path"]))
                data_files.append(info)

            primary_data_path = _to_host(STATE.data_files[0]) if STATE.data_files else None

            result = await asyncio.to_thread(
                execute_code_via_broker,
                code=code,
                language=language,
                job_id=job_id,
                output_dir=host_output_dir,
                data_path=primary_data_path,
                data_files=data_files,
                description=description,
                iteration=int(ks.data["iteration"]),
                timeout=requested_timeout(language),
            )
        else:
            result = await asyncio.to_thread(
                execute_code_via_broker,
                code=code,
                language=language,
                job_id=job_id,
                output_dir=host_output_dir,
                description=description,
                iteration=int(ks.data["iteration"]),
                timeout=requested_timeout(language),
            )
    except BrokerError as exc:
        error = f"code execution service unavailable: {exc}"
        ks.log_analysis(
            action="execute_code",
            code=code,
            language=language,
            description=description,
            success=False,
            error=error,
        )
        await ks.save_to_database(STATE.job_id)
        return f"❌ ERROR: {error}"

    figures = _saved_figures(result.get("plots", []), provenance_dir)
    figure_notes = _describe_figures(figures)
    if replaces:
        figure_notes += _replace_figure(replaces, figures, provenance_dir)

    ks.log_analysis(
        action="execute_code",
        code=code,
        language=language,
        description=description,
        output=result.get("output", ""),
        error=result.get("error"),
        traceback=result.get("traceback"),
        success=result["success"],
        execution_time=result["execution_time"],
        plots=[f"provenance/{figure.name}" for figure in figures],
    )
    await ks.save_to_database(STATE.job_id)

    formatted = format_execution_result(result)
    return f"{formatted}\n\n{figure_notes}" if figure_notes else formatted
