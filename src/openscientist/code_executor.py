"""
Code execution with sandboxing for OpenScientist.
"""

import ast
import ctypes
import importlib
import importlib.util
import io
import json
import os
import signal
import tempfile
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import FrameType
from typing import Any

import matplotlib
import numpy as np
import pandas as pd

matplotlib.use("Agg")  # Non-interactive backend
import matplotlib.pyplot as plt
import seaborn as sns
from matplotlib.figure import Figure
from matplotlib.text import Text

from openscientist.exceptions import CodeExecutionTimeoutError, ForbiddenImportError
from openscientist.file_loader import (
    HDF5_EXTENSIONS,
    IMAGE_EXTENSIONS,
    SEQUENCE_EXTENSIONS,
    STRUCTURE_EXTENSIONS,
)

# Reused from file_loader so the two file-kind classifications can't drift.
NON_TABULAR_EXTENSIONS = (
    HDF5_EXTENSIONS | STRUCTURE_EXTENSIONS | SEQUENCE_EXTENSIONS | IMAGE_EXTENSIONS
)

# matplotlib loads only the first face of a TTC collection, so SC and KR are unreachable.
CJK_FALLBACK_FAMILY = "Noto Sans CJK JP"


def _add_cjk_fallback(figure: Figure) -> None:
    """Give every text in the figure the CJK font for the glyphs its own font lacks."""
    for text in figure.findobj(Text):
        families = text.get_fontfamily()
        if CJK_FALLBACK_FAMILY not in families:
            text.set_fontfamily([*families, CJK_FALLBACK_FAMILY])


def _without_cjk_fallback(families: list[str]) -> list[str]:
    """``families`` without a trailing CJK fallback, keeping a family list of one."""
    if len(families) > 1 and families[-1] == CJK_FALLBACK_FAMILY:
        return families[:-1]
    return families


# Allowed imports for sandboxed Python execution.
ALLOWED_IMPORTS = [
    # Core scientific computing
    "pandas",
    "numpy",
    "scipy",
    "matplotlib",
    "seaborn",
    "statsmodels",
    "sklearn",
    # Standard library (safe modules)
    "math",
    "statistics",
    "collections",
    "itertools",
    "functools",
    "operator",
    "datetime",
    "time",
    "re",
    "json",
    "os",  # Environment variables (for API tokens)
    # HTTP/API access
    "requests",  # HTTP requests (for KBase, external APIs)
    # Domain-specific
    "networkx",  # Network/graph analysis (for pathways)
    "pyoxigraph",  # SPARQL over the Oxigraph stores of ontology datasets
    # Single-cell genomics
    "scanpy",
    "anndata",
    "h5py",
    # Structural biology
    "pymol",
]


def timeout_handler(_signum: int, _frame: FrameType | None) -> None:
    """Signal handler for execution timeout."""
    raise CodeExecutionTimeoutError("Code execution timed out")


def validate_imports(code: str, allowed_imports: list[str]) -> None:
    """Validate that code only imports allowed modules."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise SyntaxError(f"Syntax error in code: {e}") from e

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module_name = alias.name.split(".")[0]
                if module_name not in allowed_imports:
                    raise ForbiddenImportError(
                        f"Import of '{alias.name}' is not allowed. "
                        f"Allowed imports: {', '.join(allowed_imports)}"
                    )
        elif isinstance(node, ast.ImportFrom) and node.module:
            module_name = node.module.split(".")[0]
            if module_name not in allowed_imports:
                raise ForbiddenImportError(
                    f"Import from '{node.module}' is not allowed. "
                    f"Allowed imports: {', '.join(allowed_imports)}"
                )


def load_data(data_path: str | None) -> pd.DataFrame | None:
    """Load tabular data from disk for code execution.

    Returns None rather than raising for non-tabular formats because the
    caller keeps the raw path and ALLOWED_IMPORTS whitelists scanpy, anndata
    and h5py for exactly this case.
    """
    if not data_path:
        return None

    path = Path(data_path)
    if not path.exists():
        raise FileNotFoundError(f"Data file not found: {data_path}")

    suffix = path.suffix.lower()

    if suffix == ".csv":
        return pd.read_csv(path)
    if suffix == ".tsv":
        return pd.read_csv(path, sep="\t")
    if suffix == ".parquet":
        return pd.read_parquet(path)
    if suffix in (".xlsx", ".xls"):
        return pd.read_excel(path)
    if suffix == ".json":
        return pd.read_json(path)
    if suffix in NON_TABULAR_EXTENSIONS:
        return None
    # A wrong best-effort CSV guess for an unrecognized extension must not crash the executor.
    try:
        return pd.read_csv(path)
    except (UnicodeDecodeError, pd.errors.ParserError, OSError):
        return None


def _execution_failure(
    *,
    error: str,
    output: str = "",
    execution_time: float = 0.0,
    plots: list[str] | None = None,
    trace: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "success": False,
        "error": error,
        "output": output,
        "plots": plots or [],
        "execution_time": execution_time,
    }
    if trace:
        result["traceback"] = trace
    return result


def _build_execution_namespace(
    data: pd.DataFrame | None,
    data_files: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    return {
        "data": data,
        "data_files": data_files or [],
        "pd": pd,
        "np": np,
        "plt": plt,
        "sns": sns,
        "__builtins__": __builtins__,
    }


def _next_plot_number(plots_dir: Path) -> int:
    max_number = 0
    for plot_path in plots_dir.glob("plot_*.png"):
        try:
            number = int(plot_path.stem.split("_")[1])
        except (IndexError, ValueError):
            continue
        if number > max_number:
            max_number = number
    return max_number


def _set_timeout_alarm(timeout: int) -> None:
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(timeout)


def _clear_timeout_alarm() -> None:
    if hasattr(signal, "SIGALRM"):
        signal.alarm(0)


def _plot_metadata(
    *,
    filename: str,
    code: str,
    description: str,
    iteration: int,
    save_code_with_plots: bool,
    fallback_to_filename: bool,
) -> dict[str, Any]:
    resolved_description = description
    if not resolved_description and fallback_to_filename:
        resolved_description = f"Analysis: {Path(filename).stem.replace('_', ' ').title()}"
    return {
        "filename": filename,
        "iteration": iteration,
        "description": resolved_description,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "code": code if save_code_with_plots else None,
    }


@contextmanager
def _plot_hooks(
    *,
    plots_dir: Path,
    code: str,
    description: str,
    iteration: int,
    save_code_with_plots: bool,
    plot_counter: list[int],
) -> Iterator[None]:
    """Save shown and saved figures into ``plots_dir`` with their metadata, and
    give every text the CJK fallback font while it is measured and drawn."""
    original_show = plt.show
    original_savefig = plt.savefig
    original_figure_savefig = Figure.savefig
    original_family_validator = matplotlib.RcParams.validate["font.family"]

    def family_with_cjk_fallback(value: object) -> list[str]:
        families: list[str] = original_family_validator(value)
        return families if CJK_FALLBACK_FAMILY in families else [*families, CJK_FALLBACK_FAMILY]

    def save_plot_hook() -> None:
        """Hook to intercept plt.show() and save plots instead."""
        plot_counter[0] += 1
        plot_path = plots_dir / f"plot_{plot_counter[0]}.png"
        plt.savefig(plot_path, bbox_inches="tight", dpi=150)
        plt.close()

        metadata_path = plots_dir / f"plot_{plot_counter[0]}.json"
        metadata = _plot_metadata(
            filename=plot_path.name,
            code=code,
            description=description,
            iteration=iteration,
            save_code_with_plots=save_code_with_plots,
            fallback_to_filename=False,
        )
        metadata["plot_number"] = plot_counter[0]

        with open(metadata_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2)

    def savefig_hook(filename: str, *args: Any, **kwargs: Any) -> None:
        """Hook to intercept plt.savefig() and save to plots_dir with metadata."""
        plot_path = Path(filename)
        if not plot_path.is_absolute():
            plot_path = plots_dir / plot_path.name

        original_savefig(str(plot_path), *args, **kwargs)

        metadata_path = plot_path.with_suffix(".json")
        metadata = _plot_metadata(
            filename=plot_path.name,
            code=code,
            description=description,
            iteration=iteration,
            save_code_with_plots=save_code_with_plots,
            fallback_to_filename=True,
        )
        with open(metadata_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2)

    def figure_savefig_hook(figure: Figure, *args: Any, **kwargs: Any) -> None:
        _add_cjk_fallback(figure)
        original_figure_savefig(figure, *args, **kwargs)

    plt.show = save_plot_hook
    plt.savefig = savefig_hook
    # Themes and styles reset font.family, so the fallback rides on its validator.
    matplotlib.RcParams.validate["font.family"] = family_with_cjk_fallback
    matplotlib.rcParams["font.family"] = matplotlib.rcParams["font.family"]
    # Text given its own family misses the rc fallback, so it gets it on saving.
    Figure.savefig = figure_savefig_hook  # type: ignore[method-assign, assignment]
    try:
        yield
    finally:
        plt.show = original_show
        plt.savefig = original_savefig
        Figure.savefig = original_figure_savefig  # type: ignore[method-assign]
        matplotlib.RcParams.validate["font.family"] = original_family_validator
        matplotlib.rcParams["font.family"] = _without_cjk_fallback(
            matplotlib.rcParams["font.family"]
        )


@contextmanager
def _native_output(output: io.StringIO) -> Iterator[None]:
    """Append to ``output`` what compiled libraries and child processes write straight to
    file descriptors 1 and 2, where it would corrupt the JSON result printed there."""
    saved_stdout, saved_stderr = os.dup(1), os.dup(2)
    with tempfile.TemporaryFile() as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        try:
            yield
        finally:
            ctypes.CDLL(None).fflush(None)
            os.dup2(saved_stdout, 1)
            os.dup2(saved_stderr, 2)
            os.close(saved_stdout)
            os.close(saved_stderr)
            sink.seek(0)
            output.write(sink.read().decode("utf-8", "replace"))


@contextmanager
def _pymol_hook(
    *, code: str, description: str, iteration: int, save_code_with_plots: bool
) -> Iterator[None]:
    """Start PyMOL without a window for code that uses it, and write the metadata of
    every PNG it saves."""
    if "pymol" not in code or importlib.util.find_spec("pymol") is None:
        yield
        return

    pymol = importlib.import_module("pymol")
    pymol.invocation.parse_args(["pymol", "-cq"])
    # cmd.quit() would end the executor before it prints its result.
    pymol.invocation.options.no_quit = 1
    # With PyMOL already running, pymol.finish_launching() does nothing instead of
    # waiting forever for a window.
    session = importlib.import_module("pymol2").SingletonPyMOL()
    session.start()

    # cmd.png, cmd.save and the png command all end in this function.
    native = pymol._cmd
    original_png = native.png

    def png_hook(instance: object, filename: str, *args: object) -> object:
        result: object = original_png(instance, filename, *args)
        picture = Path(filename)
        if picture.suffix == ".png" and picture.exists():
            metadata = _plot_metadata(
                filename=picture.name,
                code=code,
                description=description,
                iteration=iteration,
                save_code_with_plots=save_code_with_plots,
                fallback_to_filename=True,
            )
            picture.with_suffix(".json").write_text(json.dumps(metadata, indent=2), "utf-8")
        return result

    native.png = png_hook
    try:
        yield
    finally:
        native.png = original_png
        session.stop()


def execute_code(
    code: str,
    data: pd.DataFrame | None,
    plots_dir: Path,
    timeout: int = 60,
    description: str = "",
    iteration: int = 0,
    data_files: list[dict[str, Any]] | None = None,
    save_code_with_plots: bool = True,
) -> dict[str, Any]:
    """Execute Python code in a sandboxed environment.

    Runs inside the executor Docker container for isolation. plt.show(),
    plt.savefig() and PyMOL's cmd.png() are hooked so plots land in plots_dir
    with metadata JSON files. The code runs against plots_dir as its working directory, so
    relative file writes land in the container's mounted output dir.
    """
    try:
        validate_imports(code, ALLOWED_IMPORTS)
    except (SyntaxError, ForbiddenImportError) as e:
        return _execution_failure(error=str(e))

    namespace = _build_execution_namespace(data, data_files)

    stdout_capture = io.StringIO()
    stderr_capture = io.StringIO()

    plots_dir.mkdir(parents=True, exist_ok=True)
    plot_counter = [_next_plot_number(plots_dir)]
    start_time = time.time()
    # The container workdir is root-owned, so relative writes must land in
    # the mounted output dir instead.
    original_cwd = os.getcwd()

    with _plot_hooks(
        plots_dir=plots_dir,
        code=code,
        description=description,
        iteration=iteration,
        save_code_with_plots=save_code_with_plots,
        plot_counter=plot_counter,
    ):
        try:
            _set_timeout_alarm(timeout)
            os.chdir(plots_dir)

            with (
                redirect_stdout(stdout_capture),
                redirect_stderr(stderr_capture),
                _native_output(stdout_capture),
                _pymol_hook(
                    code=code,
                    description=description,
                    iteration=iteration,
                    save_code_with_plots=save_code_with_plots,
                ),
            ):
                exec(code, namespace)

            execution_time = time.time() - start_time
            return {
                "success": True,
                "output": stdout_capture.getvalue(),
                "plots": [str(p) for p in plots_dir.glob("plot_*.png")],
                "error": None,
                "execution_time": execution_time,
            }

        except CodeExecutionTimeoutError:
            return _execution_failure(
                error=f"Code execution timed out after {timeout} seconds",
                output=stdout_capture.getvalue(),
                execution_time=float(timeout),
            )

        except Exception as e:
            return _execution_failure(
                error=f"{type(e).__name__}: {e!s}",
                output=stdout_capture.getvalue(),
                execution_time=time.time() - start_time,
                trace=traceback.format_exc(),
            )
        finally:
            os.chdir(original_cwd)
            _clear_timeout_alarm()


# Public SPARQL endpoints such as Wikidata require a descriptive User-Agent
# and throttle generic defaults, especially from datacenter IPs.
SPARQL_USER_AGENT = "OpenScientist/1.0 (+https://github.com/openscientist-io/openscientist)"

#: The directory of a dataset that holds its Oxigraph store.
OXIGRAPH_STORE_DIR = "oxigraph"


def _sparql_table(variables: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "Query returned 0 results."
    col_widths = [max(len(v), *(len(r[i]) for r in rows)) for i, v in enumerate(variables)]
    sep = "  ".join("-" * w for w in col_widths)
    header = "  ".join(v.ljust(col_widths[i]) for i, v in enumerate(variables))
    lines = [header, sep] + [
        "  ".join(cell.ljust(col_widths[i]) for i, cell in enumerate(row)) for row in rows
    ]
    return f"{len(rows)} result(s):\n\n" + "\n".join(lines)


def _query_local_store(dataset: Path, query: str) -> str:
    """Answer ``query`` from the Oxigraph store of a dataset directory, opened
    read-only because jobs mount datasets read-only."""
    import pyoxigraph

    store_path = dataset / OXIGRAPH_STORE_DIR
    if not store_path.is_dir():
        raise FileNotFoundError(f"No Oxigraph store at {store_path}")
    store = pyoxigraph.Store.read_only(str(store_path))
    results = store.query(query)
    if isinstance(results, pyoxigraph.QueryBoolean):
        return "true" if results else "false"
    if isinstance(results, pyoxigraph.QueryTriples):
        triples = [str(triple) for triple in results]
        return f"{len(triples)} triple(s):\n\n" + "\n".join(triples)
    variables = [variable.value for variable in results.variables]
    rows = [[term.value if term is not None else "" for term in solution] for solution in results]
    return _sparql_table(variables, rows)


def execute_sparql_code(
    code: str,
    plots_dir: Path,
    timeout: int = 60,
    description: str = "",
    iteration: int = 0,
    data_files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute a SPARQL query against a remote endpoint or a dataset's store.

    The query must include an endpoint comment on its own line, e.g.
    ``# ENDPOINT: https://query.wikidata.org/sparql``, or an absolute dataset
    directory such as ``# ENDPOINT: /datasets/mondo``.
    """
    _ = (plots_dir, description, iteration, data_files)
    start_time = time.time()

    endpoint: str | None = None
    for line in code.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("# endpoint:"):
            endpoint = stripped[len("# endpoint:") :].strip()
            break

    if not endpoint:
        return {
            "success": False,
            "error": (
                "No SPARQL endpoint specified. "
                "Add a comment to your query: # ENDPOINT: https://example.org/sparql"
            ),
            "output": "",
            "plots": [],
            "execution_time": time.time() - start_time,
        }

    if endpoint.startswith("/"):
        try:
            output = _query_local_store(Path(endpoint), code)
        except FileNotFoundError as e:
            return _execution_failure(error=str(e), execution_time=time.time() - start_time)
        except (SyntaxError, OSError) as e:
            return _execution_failure(
                error=f"SPARQL query error: {e}", execution_time=time.time() - start_time
            )
        return {
            "success": True,
            "output": output,
            "plots": [],
            "error": None,
            "execution_time": time.time() - start_time,
        }

    try:
        from SPARQLWrapper import JSON, SPARQLWrapper
        from SPARQLWrapper.SPARQLExceptions import SPARQLWrapperException
    except ImportError:
        return {
            "success": False,
            "error": "SPARQLWrapper is not installed. Run: pip install SPARQLWrapper",
            "output": "",
            "plots": [],
            "execution_time": time.time() - start_time,
        }

    try:
        sparql = SPARQLWrapper(endpoint, agent=SPARQL_USER_AGENT)
        sparql.setQuery(code)
        sparql.setReturnFormat(JSON)
        sparql.setTimeout(timeout)

        results = sparql.query().convert()
    except SPARQLWrapperException as e:
        return {
            "success": False,
            "error": f"SPARQL query error: {e}",
            "output": "",
            "plots": [],
            "execution_time": time.time() - start_time,
        }
    except Exception as e:
        return {
            "success": False,
            "error": f"{type(e).__name__}: {e}",
            "output": "",
            "plots": [],
            "execution_time": time.time() - start_time,
        }

    execution_time = time.time() - start_time

    if not isinstance(results, dict):
        results = {}
    bindings = results.get("results", {}).get("bindings", [])
    vars_ = results.get("head", {}).get("vars", [])
    output = _sparql_table(
        vars_, [[b.get(v, {}).get("value", "") for v in vars_] for b in bindings]
    )

    return {
        "success": True,
        "output": output,
        "plots": [],
        "error": None,
        "execution_time": execution_time,
    }


# Cargo.toml for every agent Rust execution. All listed crates are
# pre-compiled into the executor image (cargo-seed/), so cargo skips downloads.
_RUST_CARGO_TOML = """\
[package]
name = "analysis"
version = "0.1.0"
edition = "2021"

[dependencies]
rayon = "1"
ndarray = "0.16"
ndarray-stats = "0.6"
statrs = "0.18"
rand = "0.9"
serde = { version = "1", features = ["derive"] }
serde_json = "1"
csv = "1"
anyhow = "1"
itertools = "0.14"
num-traits = "0.2"
"""


def _prepare_rust_environment(seeded_cargo: Path, target: Path) -> tuple[list[str], dict[str, str]]:
    """Prepare a writable target with links to read-only seeded dependencies."""
    import shutil

    env = os.environ.copy()
    command = ["cargo", "run"]
    if seeded_cargo.is_dir():
        shutil.copytree(
            seeded_cargo / "target",
            target,
            symlinks=True,
            copy_function=os.symlink,
            ignore=shutil.ignore_patterns(".cargo-lock"),
        )
        # Registry paths must match the seeded fingerprints.
        env["CARGO_HOME"] = str(seeded_cargo)
        env["CARGO_TARGET_DIR"] = str(target)
        command.append("--offline")
    return command, env


def execute_rust_code(
    code: str,
    plots_dir: Path,
    timeout: int = 300,
    description: str = "",
    iteration: int = 0,
    data_files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute Rust in an on-disk Cargo project using read-only seeded dependencies."""
    import subprocess

    _ = (description, iteration, data_files)
    start_time = time.time()
    plots_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=plots_dir.resolve(), prefix=".rust-") as tmpdir:
        project = Path(tmpdir) / "analysis"
        src_dir = project / "src"
        src_dir.mkdir(parents=True)
        (project / "Cargo.toml").write_text(_RUST_CARGO_TOML, encoding="utf-8")
        (src_dir / "main.rs").write_text(code, encoding="utf-8")

        command, env = _prepare_rust_environment(Path("/usr/local/cargo"), Path(tmpdir) / "target")

        try:
            run_result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=project,
                env=env,
                check=False,
            )
        except FileNotFoundError:
            return {
                "success": False,
                "error": "cargo not found. Ensure Rust toolchain is installed.",
                "output": "",
                "plots": [],
                "execution_time": time.time() - start_time,
            }
        except subprocess.TimeoutExpired:
            return {
                "success": False,
                "error": f"Rust execution timed out after {timeout} seconds",
                "output": "",
                "plots": [],
                "execution_time": float(timeout),
            }

        execution_time = time.time() - start_time
        output = run_result.stdout
        if run_result.returncode != 0:
            if run_result.stderr:
                output += f"\nstderr:\n{run_result.stderr}"
            return {
                "success": False,
                "error": f"Process exited with code {run_result.returncode}\n{run_result.stderr}",
                "output": output,
                "plots": [],
                "execution_time": execution_time,
            }

        return {
            "success": True,
            "output": output,
            "plots": [],
            "error": None,
            "execution_time": execution_time,
        }


def format_execution_result(result: dict[str, Any]) -> str:
    """Format execution result for display to the agent."""
    if result["success"]:
        parts = [" Code executed successfully\n"]
        if result["output"]:
            parts.append(f"Output:\n{result['output']}\n")
        if result["plots"]:
            parts.append(f"Generated {len(result['plots'])} plot(s):\n")
            parts.extend(f"  - {plot}\n" for plot in result["plots"])
        parts.append(f"Execution time: {result['execution_time']:.2f}s")
        return "".join(parts)
    parts = ["L Code execution failed\n"]
    parts.append(f"Error: {result['error']}\n")
    if result.get("output"):
        parts.append(f"\nPartial output:\n{result['output']}\n")
    if result.get("traceback"):
        parts.append(f"\nTraceback:\n{result['traceback']}")
    return "".join(parts)
