"""R code run through the real launcher in the real executor image, with no network."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from PIL import Image

import docker
from openscientist.code_executor import FIGURE_STYLE
from openscientist.report.figures import build_figure_inventory
from tests.launcher import EXECUTOR_IMAGE, Launcher, image_digest

pytestmark = pytest.mark.requires_executor_image

JOB_ID = "11111111-2222-3333-4444-555555555555"

RunR = Callable[..., dict[str, Any]]


@pytest.fixture(scope="module")
def launcher(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Launcher]:
    jobs_root = tmp_path_factory.mktemp("r") / "jobs"
    jobs_root.mkdir()
    digest = image_digest(docker.from_env(), EXECUTOR_IMAGE)
    started = Launcher.start(
        jobs_root.parent,
        jobs_root,
        AGENT_IMAGE_DIGESTS=digest,
        EXECUTOR_IMAGE_DIGESTS=digest,
    )
    try:
        yield started
    finally:
        started.close()


@pytest.fixture
def job_dir(launcher: Launcher) -> Iterator[Path]:
    """A job directory emptied after each test, so plot numbers start at 1."""
    job = Path(launcher.env["JOBS_ROOT"]) / JOB_ID
    (job / "data").mkdir(parents=True)
    provenance = job / "provenance"
    provenance.mkdir()
    provenance.chmod(0o777)
    yield job
    job.rename(job.with_name(f"done-{len(list(job.parent.iterdir()))}"))


@pytest.fixture
def run_r(launcher: Launcher, job_dir: Path) -> RunR:
    def run(
        code: str, *files: Path, timeout: int = 120, memory_mib: int = 2048, description: str = ""
    ) -> dict[str, Any]:
        body = {
            "job_id": JOB_ID,
            "timeout_seconds": timeout + 30,
            "memory_mib": memory_mib,
            "cpu": 1.0,
            "airgapped": True,
            "input": {
                "code": code,
                "language": "r",
                "data_path": str(files[0]) if files else None,
                "output_dir": str(job_dir / "provenance"),
                "timeout": timeout,
                "description": description,
                "iteration": 3,
                "data_files": [{"path": str(path), "name": path.name} for path in files],
            },
        }
        with launcher.client() as client:
            response = client.post("/v1/exec", json=body, timeout=timeout + 60)
        assert response.status_code == 200, response.text
        result: dict[str, Any] = json.loads(response.json()["stdout"])
        return result

    return run


def _succeeded(result: dict[str, Any]) -> str:
    assert result["success"], f"{result['error']}\n{result['output']}"
    output: str = result["output"]
    return output


def _figures(job_dir: Path) -> list[str]:
    return sorted(path.name for path in (job_dir / "provenance").glob("*.png"))


class TestSession:
    def test_top_level_values_print_and_invisible_ones_do_not(self, run_r: RunR) -> None:
        output = _succeeded(run_r('x <- 41\nx + 1\ninvisible("hidden")\ncat("done\\n")'))
        assert "[1] 42" in output
        assert "hidden" not in output
        assert "done" in output

    def test_each_call_is_a_fresh_process(self, run_r: RunR) -> None:
        _succeeded(run_r("leaked <- 1"))
        assert "FALSE" in _succeeded(run_r('exists("leaked")'))

    def test_the_runner_leaves_only_the_data_in_the_workspace(self, run_r: RunR) -> None:
        output = _succeeded(run_r('cat(sort(ls()), sep = ",")'))
        assert output.strip() == "data,data_files,read_parquet"

    def test_attaching_packages_is_silent_but_messages_are_kept(self, run_r: RunR) -> None:
        output = _succeeded(run_r('library(dplyr)\nlibrary(DESeq2)\nmessage("kept")'))
        assert output.strip() == "kept"

    def test_files_written_by_relative_path_reach_the_job(self, run_r: RunR, job_dir: Path) -> None:
        _succeeded(run_r('write.csv(data.frame(a = 1), "table.csv", row.names = FALSE)'))
        assert (job_dir / "provenance" / "table.csv").read_text() == '"a"\n1\n'


class TestErrors:
    def test_an_error_names_the_call_the_line_and_the_way_there(self, run_r: RunR) -> None:
        result = run_r(
            'inner <- function(x) stop("dose must be positive")\n'
            "outer <- function(x) inner(x)\n"
            'cat("before\\n")\n'
            "outer(-1)\n"
            'cat("after\\n")\n'
        )
        assert not result["success"]
        assert result["error"] == "Error on line 4 in inner(x): dose must be positive"
        assert result["output"].strip() == "before"
        assert result["traceback"].splitlines()[:2] == ["outer(-1)", "inner(x)"]
        assert "r_runtime" not in result["traceback"]

    def test_a_syntax_error_names_its_place(self, run_r: RunR) -> None:
        result = run_r("x <- 1\ny <- (2 +")
        assert not result["success"]
        assert "unexpected end of input" in result["error"]
        assert "2: y <- (2 +" in result["error"]

    def test_a_tidyverse_error_keeps_its_cause(self, run_r: RunR) -> None:
        result = run_r("library(dplyr)\nmutate(tibble(a = 1), b = missing_column)")
        assert not result["success"]
        assert "missing_column" in result["error"]
        assert "\x1b[" not in result["error"]

    def test_a_caught_error_does_not_fail_the_run(self, run_r: RunR) -> None:
        output = _succeeded(
            run_r('r <- tryCatch(stop("no"), error = function(e) "caught")\nr\ntry(log("a"))\n7')
        )
        assert "caught" in output
        assert "[1] 7" in output

    def test_warnings_appear_where_they_were_raised(self, run_r: RunR) -> None:
        output = _succeeded(run_r('cat("one\\n")\nas.numeric("a")\ncat("two\\n")'))
        assert output.index("one") < output.index("NAs introduced by coercion")
        assert output.index("NAs introduced by coercion") < output.index("two")

    def test_infinite_recursion_is_reported(self, run_r: RunR) -> None:
        result = run_r("f <- function() f()\nf()")
        assert not result["success"]
        assert "recursion" in result["error"] or "stack" in result["error"]

    def test_quitting_with_a_status_is_a_failure(self, run_r: RunR) -> None:
        result = run_r('cat("partial\\n")\nquit(status = 3)')
        assert not result["success"]
        assert "3" in result["error"]
        assert "partial" in result["output"]


class TestLimits:
    def test_a_slow_run_times_out_and_keeps_its_output(self, run_r: RunR) -> None:
        result = run_r('cat("started\\n")\nSys.sleep(60)', timeout=5)
        assert not result["success"]
        assert result["error"] == "Code execution timed out after 5 seconds"
        assert "started" in result["output"]
        assert result["execution_time"] == 5.0

    def test_a_timeout_also_ends_what_the_code_started(self, run_r: RunR) -> None:
        result = run_r(
            "parallel::mclapply(1:2, function(i) Sys.sleep(60), mc.cores = 2)", timeout=5
        )
        assert result["error"] == "Code execution timed out after 5 seconds"

    def test_running_out_of_memory_says_so(self, run_r: RunR) -> None:
        result = run_r(
            'cat("allocating\\n")\nx <- lapply(1:100, function(i) rnorm(1e7))', memory_mib=512
        )
        assert not result["success"]
        assert "memory" in result["error"]
        assert "allocating" in result["output"]

    def test_workers_that_run_out_of_memory_do_not_lose_the_result(self, run_r: RunR) -> None:
        # Each worker stays smaller than the Python process that reports the result.
        # Together they need 1.9 GB, as Docker grants the limit again as swap.
        result = run_r(
            'cat("allocating\\n")\n'
            "x <- parallel::mclapply(1:16, function(i) {\n"
            "  y <- rep(1, 15e6); Sys.sleep(10); sum(y)\n"
            "}, mc.cores = 16)",
            memory_mib=512,
        )
        assert "allocating" in result["output"]
        assert not result["success"] or "did not deliver" in result["output"]


class TestData:
    @pytest.fixture
    def table(self) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "sample id": ["007", "08", None],
                "dose": [1.5, None, -2.0],
                "treated": [True, False, True],
                "βeta": ["α", "", "NA"],
            }
        )

    @pytest.mark.parametrize("suffix", ["csv", "tsv", "xlsx"])
    def test_data_is_the_primary_table(
        self, run_r: RunR, job_dir: Path, table: pd.DataFrame, suffix: str
    ) -> None:
        path = job_dir / "data" / f"study.{suffix}"
        if suffix == "xlsx":
            table.to_excel(path, index=False)
        else:
            table.to_csv(path, index=False, sep="," if suffix == "csv" else "\t")
        output = _succeeded(
            run_r('cat(nrow(data), names(data), sum(data$dose, na.rm = TRUE), sep = "|")', path)
        )
        assert output == "3|sample id|dose|treated|βeta|-0.5"

    def test_parquet_keeps_types_missing_values_and_awkward_text(
        self, run_r: RunR, job_dir: Path, table: pd.DataFrame
    ) -> None:
        table["n"] = [1, 2, 3_000_000_000]
        table["big"] = [2**60 + 1, 1, 2]
        table["day"] = [datetime(2026, 1, 2, 3, 4, 5), None, datetime(2026, 1, 3)]
        table["note"] = [' padded, "quoted"\nline', "x", "y"]
        table["ratio"] = [np.inf, 0.1 + 0.2, 1e-300]
        table["group"] = pd.Categorical(["b", "a", "b"], categories=["b", "a"])
        path = job_dir / "data" / "study.parquet"
        table.to_parquet(path, index=False)
        output = _succeeded(
            run_r(
                "stopifnot(\n"
                '  identical(data$`sample id`, c("007", "08", NA)),\n'
                "  identical(data$dose, c(1.5, NA, -2)),\n"
                "  identical(data$treated, c(TRUE, FALSE, TRUE)),\n"
                '  identical(data$`βeta`, c("α", "", "NA")),\n'
                "  identical(data$n, c(1, 2, 3e9)),\n"
                '  identical(data$big[1], "1152921504606846977"),\n'
                '  identical(format(data$day[1], "%Y-%m-%d %H:%M:%S"), "2026-01-02 03:04:05"),\n'
                "  is.na(data$day[2]),\n"
                "  identical(data$note[1], ' padded, \"quoted\"\\nline'),\n"
                "  identical(data$ratio, c(Inf, 0.1 + 0.2, 1e-300)),\n"
                '  identical(data$group, factor(c("b", "a", "b"), levels = c("b", "a"))),\n'
                "  identical(read_parquet(data_files[[1]]$path), data)\n"
                ')\ncat("same")',
                path,
            )
        )
        assert output == "same"

    def test_a_value_first_seen_late_in_a_column_is_kept(self, run_r: RunR, job_dir: Path) -> None:
        path = job_dir / "data" / "sparse.csv"
        path.write_text("a,b\n" + "1,\n" * 5000 + "1,late\n", encoding="utf-8")
        assert "late" in _succeeded(run_r("cat(tail(data$b, 1))", path))

    def test_data_files_lists_every_file(self, run_r: RunR, job_dir: Path) -> None:
        first, second = job_dir / "data" / "a.csv", job_dir / "data" / "b.csv"
        first.write_text("v\nalpha\n")
        second.write_text("v\nbravo\n")
        output = _succeeded(
            run_r("for (f in data_files) cat(f$name, read.csv(f$path)$v, '')", first, second)
        )
        assert output == "a.csv alpha b.csv bravo "

    def test_data_is_null_without_a_table(self, run_r: RunR, job_dir: Path) -> None:
        assert "NULL" in _succeeded(run_r("data"))
        structure = job_dir / "data" / "model.pdb"
        structure.write_text("HEADER\n")
        assert "NULL" in _succeeded(run_r("data", structure))

    def test_an_unreadable_table_fails_only_the_code_that_uses_it(
        self, run_r: RunR, job_dir: Path
    ) -> None:
        path = job_dir / "data" / "broken.xlsx"
        path.write_bytes(b"not a workbook")
        assert "[1] 2" in _succeeded(run_r("1 + 1", path))
        result = run_r("nrow(data)", path)
        assert not result["success"]
        assert "broken.xlsx" in result["error"]


class TestFigures:
    def test_a_printed_ggplot_is_saved_with_its_metadata(self, run_r: RunR, job_dir: Path) -> None:
        code = "library(ggplot2)\nggplot(mtcars, aes(wt, mpg)) + geom_point()"
        result = run_r(code, description="Weight and consumption")
        _succeeded(result)
        assert _figures(job_dir) == ["plot_1.png"]
        assert [Path(plot).name for plot in result["plots"]] == ["plot_1.png"]
        metadata = json.loads((job_dir / "provenance" / "plot_1.json").read_text())
        assert metadata.pop("timestamp")
        assert metadata == {
            "filename": "plot_1.png",
            "iteration": 3,
            "description": "Weight and consumption",
            "code": code,
            "language": "r",
            "plot_number": 1,
        }
        (card,) = build_figure_inventory(job_dir)
        assert (card.filename, card.iteration, card.description) == (
            "plot_1.png",
            3,
            "Weight and consumption",
        )

    def test_every_figure_is_saved_and_numbers_continue(self, run_r: RunR, job_dir: Path) -> None:
        _succeeded(run_r("library(ggplot2)\nfor (i in 1:2) print(qplot(1:3, 1:3))\nplot(1:3)"))
        assert _figures(job_dir) == ["plot_1.png", "plot_2.png", "plot_3.png"]
        result = run_r("par(mfrow = c(1, 2))\nhist(c(1, 2, 2))\nlines(1:2)\nplot(1)\ndev.off()")
        _succeeded(result)
        assert [Path(plot).name for plot in result["plots"]] == ["plot_4.png"]

    def test_code_without_a_figure_saves_none(self, run_r: RunR, job_dir: Path) -> None:
        _succeeded(run_r("library(ggplot2)\np <- ggplot(mtcars, aes(wt, mpg))\nmean(1:3)"))
        assert list((job_dir / "provenance").iterdir()) == []

    def test_a_blank_page_is_not_a_figure(self, run_r: RunR, job_dir: Path) -> None:
        _succeeded(run_r("plot.new()\nplot(1)"))
        assert _figures(job_dir) == ["plot_1.png"]

    def test_the_figure_size_can_be_set_between_figures(self, run_r: RunR, job_dir: Path) -> None:
        _succeeded(
            run_r("plot(1)\noptions(repr.plot.width = 4, repr.plot.height = 8)\nplot(2)\nplot(3)")
        )
        sizes = [Image.open(job_dir / "provenance" / name).size for name in _figures(job_dir)]
        assert sizes == [(1400, 1000), (800, 1600), (800, 1600)]

    def test_groups_get_the_default_colours_of_python_figures(self, run_r: RunR) -> None:
        output = _succeeded(
            run_r(
                "library(ggplot2)\n"
                "colours <- function(groups) {\n"
                "  frame <- data.frame(x = seq_len(groups), group = factor(seq_len(groups)))\n"
                "  layer_data(ggplot(frame, aes(x, x, colour = group, fill = group)) + geom_point())\n"
                "}\n"
                "hex <- function(names) rgb(t(col2rgb(names)), maxColorValue = 255)\n"
                "cat(hex(colours(7)$colour), '\\n')\n"
                "cat(hex(colours(7)$fill), '\\n')\n"
                "cat(hex(palette()), '\\n')\n"
                "cat(length(unique(colours(9)$colour)))"
            )
        )
        *defaults, distinct = output.splitlines()
        expected = FIGURE_STYLE["axes.prop_cycle"].by_key()["color"]
        assert [line.split() for line in defaults] == [expected] * 3
        assert distinct == "9"

    def test_a_figure_saved_by_name_gets_metadata_once(self, run_r: RunR, job_dir: Path) -> None:
        _succeeded(
            run_r('library(ggplot2)\nggsave("volcano.png", qplot(1:3, 1:3), width = 4, height = 3)')
        )
        assert _figures(job_dir) == ["volcano.png"]
        metadata = json.loads((job_dir / "provenance" / "volcano.json").read_text())
        assert metadata["iteration"] == 3
        assert metadata["language"] == "r"
        assert metadata["description"] == "Analysis: Volcano"

    def test_an_error_keeps_finished_figures_and_drops_the_open_one(
        self, run_r: RunR, job_dir: Path
    ) -> None:
        result = run_r('plot(1)\nplot(2)\nstop("late")')
        assert not result["success"]
        assert _figures(job_dir) == ["plot_1.png"]

    @pytest.mark.parametrize("text", ["β-amyloid Δ −3 µM", "海马体", "アルツハイマー", "해마"])
    def test_text_is_drawn_with_real_glyphs(self, run_r: RunR, job_dir: Path, text: str) -> None:
        """A missing glyph is a box, so a run of missing glyphs repeats one shape."""
        code = (
            "draw <- function(s) { par(mar = rep(0, 4)); plot.new(); text(0.5, 0.5, s, cex = 6) }\n"
            f'for (s in strsplit("{text}", "")[[1]]) if (s != " ") draw(s)\n'
            'draw("\\U10FFFD")\n'
        )
        _succeeded(run_r(code))
        provenance = job_dir / "provenance"
        characters = text.replace(" ", "")
        *images, missing = [
            np.asarray(Image.open(provenance / f"plot_{number}.png").convert("L")).tobytes()
            for number in range(1, len(characters) + 2)
        ]
        assert missing not in images
        assert len(set(images)) == len(characters)

    def test_a_glyph_from_another_font_keeps_the_weight_of_its_text(self, run_r: RunR) -> None:
        output = _succeeded(
            run_r(
                'for (glyph in c("−", "≥", "海", "ア", "해")) for (bold in c(FALSE, TRUE)) {\n'
                '  font <- systemfonts::font_fallback(glyph, family = "sans", bold = bold)\n'
                "  info <- systemfonts::font_info(path = font$path, index = font$index)\n"
                "  stopifnot(info$bold == bold)\n"
                "}\n"
                'cat("matched")'
            )
        )
        assert output == "matched"


class TestAnalyses:
    """The analyses the packages are there for, on made-up data."""

    def test_mixed_model(self, run_r: RunR) -> None:
        output = _succeeded(
            run_r(
                "library(lmerTest)\nset.seed(1)\n"
                "d <- expand.grid(subject = factor(1:20), week = 0:5)\n"
                "d$score <- 25 - 0.8 * d$week + rnorm(20)[d$subject] + rnorm(120, sd = 0.5)\n"
                "fit <- lmer(score ~ week + (1 | subject), d)\n"
                'cat(round(fixef(fit)[["week"]], 1), anova(fit)$`Pr(>F)` < 0.001)'
            )
        )
        assert output == "-0.8 TRUE"

    def test_survival_curve(self, run_r: RunR, job_dir: Path) -> None:
        _succeeded(
            run_r(
                "library(survival)\nlibrary(survminer)\n"
                "fit <- survfit(Surv(time, status) ~ sex, lung)\n"
                "ggsurvplot(fit, data = lung, risk.table = TRUE, pval = TRUE)"
            )
        )
        assert _figures(job_dir) == ["plot_1.png"]

    def test_forest_plot(self, run_r: RunR, job_dir: Path) -> None:
        output = _succeeded(
            run_r(
                "library(metafor)\n"
                "fit <- rma(yi = c(0.2, 0.4, 0.3), vi = c(0.01, 0.02, 0.03))\nforest(fit)\nfit"
            )
        )
        assert "Random-Effects Model" in output
        assert _figures(job_dir) == ["plot_1.png"]

    def test_differential_expression(self, run_r: RunR, job_dir: Path) -> None:
        output = _succeeded(
            run_r(
                "library(DESeq2)\nset.seed(1)\n"
                "counts <- matrix(rnbinom(6000, mu = 100, size = 10), ncol = 6)\n"
                "counts[1:10, 4:6] <- counts[1:10, 4:6] * 8L\n"
                'group <- data.frame(condition = factor(rep(c("ctrl", "ad"), each = 3), '
                'levels = c("ctrl", "ad")))\n'
                "dds <- DESeq(DESeqDataSetFromMatrix(counts, group, ~condition), quiet = TRUE)\n"
                "res <- results(dds)\nplotMA(res)\ncat(all(which(res$padj < 1e-6) == 1:10))"
            )
        )
        assert output.endswith("TRUE")
        assert _figures(job_dir) == ["plot_1.png"]
