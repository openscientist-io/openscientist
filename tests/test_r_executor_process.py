"""Tests for how the R process is run and its figures collected, with R on this host.

``test_r_executor.py`` covers what the executor image offers R code.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openscientist.r_executor import execute_r_code


@pytest.mark.requires_r
def test_figures_are_collected_beside_those_of_other_runs(tmp_path: Path) -> None:
    (tmp_path / "earlier.png").write_bytes(b"an earlier figure")
    # A concurrent run claimed the first number and has not copied its figure yet.
    (tmp_path / "plot_1.json").write_text("{}")
    code = (
        "plot.new()\nplot(1)\n"
        'ragg::agg_png("named.png")\nplot(2)\ninvisible(dev.off())\n'
        'file.copy("named.png", "described.png")\nwriteLines("{}", "described.json")\n'
        'cat("drawn")'
    )

    result = execute_r_code(code, tmp_path, description="Growth", iteration=2)

    assert result["success"] is True, result
    assert result["output"].endswith("drawn")
    assert [Path(plot).name for plot in result["plots"]] == ["plot_2.png", "named.png"]
    for name in ("plot_2", "named"):
        metadata = json.loads((tmp_path / f"{name}.json").read_text())
        assert (metadata["filename"], metadata["language"], metadata["iteration"]) == (
            f"{name}.png",
            "r",
            2,
        )
    assert (tmp_path / "plot_1.json").read_text() == "{}"
    assert (tmp_path / "described.json").read_text() == "{}\n"


@pytest.mark.requires_r
def test_an_error_is_reported_with_its_line_and_calls(tmp_path: Path) -> None:
    result = execute_r_code('fit <- function() stop("singular")\ncat("before")\nfit()', tmp_path)
    assert result["success"] is False
    assert result["error"] == "Error on line 3 in fit(): singular"
    assert result["traceback"] == "fit()"
    assert result["output"] == "before"


@pytest.mark.requires_r
@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("tools::pskill(Sys.getpid(), tools::SIGKILL)", "memory limit"),
        ("tools::pskill(Sys.getpid(), 6L)", "SIGABRT"),
        ('quit(save = "no", status = 3)', "status 3"),
    ],
)
def test_the_end_of_the_r_process_is_explained(tmp_path: Path, code: str, error: str) -> None:
    result = execute_r_code(f'cat("before")\n{code}\nSys.sleep(5)', tmp_path)
    assert result["success"] is False
    assert error in result["error"]


@pytest.mark.requires_r
def test_a_run_past_its_timeout_is_stopped(tmp_path: Path) -> None:
    result = execute_r_code("plot(1)\nplot(2)\nSys.sleep(60)", tmp_path, timeout=5)
    assert result["success"] is False
    assert result["error"] == "Code execution timed out after 5 seconds"
    assert result["execution_time"] == 5


def test_a_missing_r_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    result = execute_r_code("1", tmp_path)
    assert result["success"] is False
    assert "Rscript not found" in result["error"]
