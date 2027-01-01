"""Execution of R code in its own process, inside the executor container."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image

from openscientist.code_executor import (
    FIGURE_DPI,
    FIGURE_STYLE,
    _execution_failure,
    _figure_versions,
    _next_plot_number,
    _plot_metadata,
)

_RUNTIME_DIR = Path(__file__).resolve().parent / "r_runtime"


def _describe_saved_figures(
    plots_dir: Path, before: dict[Path, int], metadata: dict[str, Any]
) -> list[Path]:
    """Write metadata for the PNG files the code saved by name, as with ``ggsave``."""
    saved = []
    for png, modified in sorted(_figure_versions(plots_dir).items()):
        if before.get(png) == modified:
            continue
        companion = png.with_suffix(".json")
        # Another execution of the job writes its own metadata beside its figure.
        if companion.exists() and companion.stat().st_mtime_ns >= modified:
            continue
        described = _plot_metadata(filename=png.name, fallback_to_filename=True, **metadata)
        companion.write_text(json.dumps(described, indent=2), encoding="utf-8")
        saved.append(png)
    return saved


def _is_blank(figure: Path) -> bool:
    """Whether nothing was drawn, as on the page ``survminer`` opens before its plot."""
    with Image.open(figure) as image:
        return image.convert("RGB").getcolors(maxcolors=1) is not None


def _keep_figure(figure: Path, plots_dir: Path, metadata: dict[str, Any]) -> Path:
    """Copy one drawn figure to the next free ``plot_<n>.png``, with its metadata."""
    number = _next_plot_number(plots_dir) + 1
    while True:
        try:
            # Creating the metadata claims the number from a concurrent execution.
            claimed = (plots_dir / f"plot_{number}.json").open("x", encoding="utf-8")
            break
        except FileExistsError:
            number += 1
    target = plots_dir / f"plot_{number}.png"
    described = _plot_metadata(filename=target.name, fallback_to_filename=False, **metadata)
    described["plot_number"] = number
    with claimed:
        json.dump(described, claimed, indent=2)
    shutil.copyfile(figure, target)
    return target


def _run(command: list[str], *, cwd: Path, output: Path, timeout: int) -> int | None:
    """Run ``command`` with its output in a file. Returns None when it timed out."""
    with output.open("wb") as stream:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            cwd=cwd,
            env={
                **os.environ,
                "LC_ALL": "C.UTF-8",
                "FONTCONFIG_FILE": str(_RUNTIME_DIR / "fonts.conf"),
            },
            start_new_session=True,
        )
        if sys.platform == "linux":
            # Out of memory, the kernel then ends R or its workers and never the
            # process that reports the result.
            Path(f"/proc/{process.pid}/oom_score_adj").write_text("1000", encoding="ascii")
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            return None


def _failure_of(status: int, error_file: Path) -> dict[str, str]:
    """The error and traceback of an R process that ended with ``status``."""
    if error_file.exists():
        failure: dict[str, str] = json.loads(error_file.read_text(encoding="utf-8"))
        return failure
    if status == -signal.SIGKILL:
        return {"error": "R was killed, most likely because it reached the memory limit"}
    if status < 0:
        return {"error": f"R crashed with signal {signal.Signals(-status).name}"}
    return {"error": f"R exited with status {status}"}


def execute_r_code(
    code: str,
    plots_dir: Path,
    timeout: int = 60,
    description: str = "",
    iteration: int = 0,
    data_path: str | None = None,
    data_files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute R code in a fresh process with ``plots_dir`` as its working directory.

    Figures drawn on R's default device land in ``plots_dir`` as
    ``plot_<n>.png`` with the same metadata files as Python's.
    """
    start_time = time.time()
    plots_dir = plots_dir.resolve()
    plots_dir.mkdir(parents=True, exist_ok=True)
    metadata: dict[str, Any] = {
        "code": code,
        "description": description,
        "iteration": iteration,
        "save_code_with_plots": True,
        "language": "r",
    }
    before = _figure_versions(plots_dir)

    with tempfile.TemporaryDirectory(prefix="r-") as scratch_name:
        scratch = Path(scratch_name)
        figures_dir = scratch / "figures"
        figures_dir.mkdir()
        error_file = scratch / "error.json"
        output_file = scratch / "output.txt"
        request_file = scratch / "request.json"
        request = {
            "code": code,
            "data_path": data_path,
            "data_files": data_files or [],
            "figures_dir": str(figures_dir),
            "figure_dpi": FIGURE_DPI,
            "figure_colours": FIGURE_STYLE["axes.prop_cycle"].by_key()["color"],
            "error_file": str(error_file),
            "python": sys.executable,
            "parquet_to_csv": str(_RUNTIME_DIR / "parquet_to_csv.py"),
        }
        request_file.write_text(json.dumps(request), encoding="utf-8")

        try:
            status = _run(
                ["Rscript", "--vanilla", str(_RUNTIME_DIR / "runner.R"), str(request_file)],
                cwd=plots_dir,
                output=output_file,
                timeout=timeout,
            )
        except FileNotFoundError:
            return _execution_failure(error="Rscript not found. Ensure R is installed.")
        execution_time = float(timeout) if status is None else time.time() - start_time

        output = output_file.read_text(encoding="utf-8", errors="replace")
        saved = _describe_saved_figures(plots_dir, before, metadata)
        drawn = [
            _keep_figure(figure, plots_dir, metadata)
            for figure in sorted(figures_dir.glob("*.png"))
            if not _is_blank(figure)
        ]
        plots = [str(path) for path in [*drawn, *saved]]

        if status == 0:
            return {
                "success": True,
                "output": output,
                "plots": plots,
                "error": None,
                "execution_time": execution_time,
            }
        if status is None:
            failure = {"error": f"Code execution timed out after {timeout} seconds"}
        else:
            failure = _failure_of(status, error_file)
        return _execution_failure(
            error=failure["error"],
            trace=failure.get("traceback"),
            output=output,
            execution_time=execution_time,
            plots=plots,
        )
