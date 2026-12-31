"""Tests for code_executor module."""

import ast
import itertools
import json
import os
import shutil
import urllib.request
import warnings
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pyoxigraph
import pytest
from matplotlib.colors import to_rgb
from matplotlib.figure import Figure
from PIL import Image

from openscientist import code_executor
from openscientist.code_executor import (
    FIGURE_DPI,
    FIGURE_STYLE,
    SPARQL_USER_AGENT,
    execute_code,
    execute_rust_code,
    execute_sparql_code,
    format_execution_result,
    load_data,
)

cargo_available = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")


class TestExecuteCode:
    """Tests for sandboxed code execution."""

    @pytest.fixture
    def plots_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "plots"
        d.mkdir()
        return d

    def test_successful_print(self, plots_dir):
        result = execute_code("print('hello')", data=None, plots_dir=plots_dir)
        assert result["success"] is True
        assert "hello" in result["output"]

    def test_relative_writes_land_in_the_plots_dir(self, plots_dir):
        """The executor's own workdir is root-owned, so the chdir to the
        output dir is the only relative write path."""
        before = os.getcwd()
        result = execute_code(
            "open('rel-out.txt', 'w').write('x')",
            data=None,
            plots_dir=plots_dir,
        )
        assert result["success"] is True
        assert (plots_dir / "rel-out.txt").read_text() == "x"
        assert os.getcwd() == before

    def test_data_available_in_namespace(self, plots_dir):
        df = pd.DataFrame({"x": [1, 2, 3]})
        result = execute_code("print(data.shape)", data=df, plots_dir=plots_dir)
        assert result["success"] is True
        assert "(3, 1)" in result["output"]

    def test_any_installed_module_can_be_imported(self, plots_dir):
        code = "import io, pathlib, subprocess, warnings; print('imported')"
        result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is True, result["error"]
        assert "imported" in result["output"]

    def test_syntax_error_fails(self, plots_dir):
        result = execute_code("def f(\n", data=None, plots_dir=plots_dir)
        assert result["success"] is False
        assert "Syntax" in result["error"] or "syntax" in result["error"].lower()

    def test_runtime_error_captured(self, plots_dir):
        result = execute_code("x = 1/0", data=None, plots_dir=plots_dir)
        assert result["success"] is False
        assert "ZeroDivisionError" in result["error"]

    def test_numpy_available(self, plots_dir):
        result = execute_code(
            "import numpy as np; print(np.array([1,2,3]).sum())",
            data=None,
            plots_dir=plots_dir,
        )
        assert result["success"] is True
        assert "6" in result["output"]

    def test_execution_time_tracked(self, plots_dir):
        result = execute_code("x = sum(range(1000))", data=None, plots_dir=plots_dir)
        assert result["success"] is True
        assert result["execution_time"] >= 0.0

    def test_plot_show_saves_file(self, plots_dir):
        code = """
import matplotlib
import matplotlib.pyplot as plt
plt.figure()
plt.plot([1,2,3])
plt.show()
"""
        result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is True
        png_files = list(plots_dir.glob("plot_*.png"))
        assert len(png_files) >= 1

    def test_plot_savefig_redirected(self, plots_dir):
        code = """
import matplotlib
import matplotlib.pyplot as plt
plt.figure()
plt.plot([1,2,3])
plt.savefig('custom.png')
"""
        result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is True
        # savefig should redirect to plots_dir
        assert (plots_dir / "custom.png").exists()

    @pytest.mark.parametrize("filename", ["first.png", "second.png"])
    def test_pymol_pictures_get_plot_metadata_and_leave_pymol_unhooked(self, plots_dir, filename):
        code = (
            "from pymol import cmd\n"
            "cmd.fragment('ala')\n"
            f"cmd.do('png {filename}, width=80, height=60, ray=1')\n"
        )

        # Importing PyMOL sets PYMOL_PATH and its other variables.
        with patch.dict(os.environ):
            pymol = pytest.importorskip("pymol", exc_type=ImportError)
            original_png = pymol._cmd.png
            result = execute_code(code, None, plots_dir, description="Alanine", iteration=4)

        assert result["success"] is True, result
        assert f'wrote 80x60 pixel image to file "{filename}"' in result["output"]
        metadata = json.loads((plots_dir / filename).with_suffix(".json").read_text("utf-8"))
        assert metadata.pop("timestamp")
        assert metadata == {
            "filename": filename,
            "iteration": 4,
            "description": "Alanine",
            "language": "python",
            "code": code,
        }
        assert pymol._cmd.png is original_png

    def test_reports_only_the_figures_the_run_wrote(self, plots_dir):
        for name in ("plot_1.png", "kept.png"):
            (plots_dir / name).write_bytes(b"an earlier figure")
        code = """
import matplotlib.pyplot as plt
fig, ax = plt.subplots()
ax.plot([1, 2, 3])
fig.savefig("kept.png")
fig.savefig("named.png")
plt.show()
"""
        result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is True, result["error"]
        assert sorted(Path(plot).name for plot in result["plots"]) == [
            "kept.png",
            "named.png",
            "plot_2.png",
        ]

    def test_a_failed_run_reports_the_figures_it_saved(self, plots_dir):
        code = "import matplotlib.pyplot as plt\nplt.plot([1, 2])\nplt.show()\n1 / 0"
        result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is False
        assert [Path(plot).name for plot in result["plots"]] == ["plot_1.png"]

    def test_every_way_of_saving_uses_the_figure_resolution(self, plots_dir):
        code = """
import matplotlib.pyplot as plt
fig = plt.figure(figsize=(4, 3))
fig.add_axes((0, 0, 1, 1)).plot([1, 2, 3])
fig.savefig("own.png", bbox_inches=None)
plt.savefig("pyplot.png", bbox_inches=None)
plt.show()
"""
        result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is True, result["error"]
        for name in ("own.png", "pyplot.png", "plot_1.png"):
            with Image.open(plots_dir / name) as image:
                assert round(image.info["dpi"][0]) == FIGURE_DPI, name

    def test_default_colours_stay_apart_for_colour_blind_readers(self, plots_dir):
        """Machado et al. (2009) matrices for full protanopia and deuteranopia."""
        code = """
import matplotlib.pyplot as plt
print(plt.rcParams["axes.prop_cycle"].by_key()["color"])
"""
        result = execute_code(code, data=None, plots_dir=plots_dir)
        colours = np.array([to_rgb(name) for name in ast.literal_eval(result["output"])])
        linear = np.where(colours <= 0.04045, colours / 12.92, ((colours + 0.055) / 1.055) ** 2.4)
        blindness = {
            "protanopia": [
                [0.152286, 1.052583, -0.204868],
                [0.114503, 0.786281, 0.099216],
                [-0.003882, -0.048116, 1.051998],
            ],
            "deuteranopia": [
                [0.367322, 0.860646, -0.227968],
                [0.280085, 0.672501, 0.047413],
                [-0.011820, 0.042940, 0.968881],
            ],
        }
        for name, matrix in blindness.items():
            seen = np.clip(linear @ np.array(matrix).T, 0, 1)
            seen = np.where(seen <= 0.0031308, seen * 12.92, 1.055 * seen ** (1 / 2.4) - 0.055)
            gaps = [np.linalg.norm(a - b) for a, b in itertools.combinations(seen, 2)]
            assert min(gaps) > 0.1, name

    def test_restores_the_matplotlib_style_after_execution(self, plots_dir):
        before = {name: matplotlib.rcParams[name] for name in FIGURE_STYLE}
        execute_code("x = 1", data=None, plots_dir=plots_dir)
        assert {name: matplotlib.rcParams[name] for name in FIGURE_STYLE} == before

    def test_cjk_labels_are_drawn_after_a_seaborn_theme(self, plots_dir):
        code = """
import matplotlib
import matplotlib.pyplot as plt
import seaborn as sns
sns.set_theme(style="whitegrid")
fig, ax = plt.subplots()
ax.plot([1, 2, 3], label="线粒体")
ax.set_title("细胞代谢研究")
ax.set_xlabel("ひらがなとカタカナ")
ax.set_ylabel("세포 대사")
ax.set_xticks([1, 2, 3], ["一", "二", "三"])
ax.legend()
plt.show()
"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is True
        assert [str(w.message) for w in caught if "missing from font" in str(w.message)] == []

    @pytest.mark.parametrize(
        "figure",
        [
            "fig, ax = plt.subplots()\nax.set_title('细胞代谢研究')\nfig.savefig('figure.png')",
            "grid = sns.FacetGrid(pd.DataFrame({'x': [1, 2], 'g': ['一', '二']}), col='g')\n"
            "grid.set_titles('{col_name} 세포 대사')\ngrid.savefig('grid.png')",
            "fig, ax = plt.subplots()\nax.set_xlabel('ひらがなとカタカナ')\nplt.tight_layout()\n"
            "plt.show()",
            "fig, ax = plt.subplots()\nax.set_title('细胞代谢研究', fontfamily='serif')\n"
            "fig.savefig('serif.png')",
        ],
        ids=["figure_savefig", "facet_grid", "tight_layout", "explicit_family"],
    )
    def test_cjk_labels_are_measured_and_drawn(self, plots_dir, figure):
        code = f"""
import matplotlib
import matplotlib.pyplot as plt
import pandas as pd
import seaborn as sns
sns.set_theme(style="whitegrid")
{figure}
"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is True, result["error"]
        assert [str(w.message) for w in caught if "missing from font" in str(w.message)] == []

    def test_plot_metadata_saved(self, plots_dir):
        code = """
import matplotlib
import matplotlib.pyplot as plt
plt.figure()
plt.plot([1,2,3])
plt.show()
"""
        result = execute_code(
            code,
            data=None,
            plots_dir=plots_dir,
            description="Test plot",
            iteration=3,
        )
        assert result["success"] is True
        json_files = list(plots_dir.glob("plot_*.json"))
        assert len(json_files) >= 1

    def test_data_files_available(self, plots_dir):
        files = [{"path": "/tmp/file.csv", "name": "file.csv", "file_type": "tabular"}]
        code = "print(len(data_files))"
        result = execute_code(code, data=None, plots_dir=plots_dir, data_files=files)
        assert result["success"] is True
        assert "1" in result["output"]

    def test_plot_counter_respects_existing_plots(self, plots_dir):
        """New plots should not overwrite existing ones."""
        # Create an existing plot
        (plots_dir / "plot_5.png").write_bytes(b"fake png")

        code = """
import matplotlib
import matplotlib.pyplot as plt
plt.figure()
plt.plot([1,2])
plt.show()
"""
        result = execute_code(code, data=None, plots_dir=plots_dir)
        assert result["success"] is True
        # New plot should be plot_6.png, not plot_1.png
        assert (plots_dir / "plot_6.png").exists()

    @pytest.mark.parametrize(
        ("set_family", "kept_family"),
        [
            ("'serif'", ["serif"]),
            ("['Noto Sans CJK JP', 'serif']", ["Noto Sans CJK JP", "serif"]),
            ("'Noto Sans CJK JP'", ["Noto Sans CJK JP"]),
        ],
    )
    def test_restores_matplotlib_hooks_after_execution(self, plots_dir, set_family, kept_family):
        """execute_code should not leave global matplotlib hooks patched, and
        keeps the font family the code chose."""
        original_show = plt.show
        original_savefig = plt.savefig
        original_figure_savefig = Figure.savefig
        original_family_validator = matplotlib.RcParams.validate["font.family"]

        with matplotlib.rc_context():
            result = execute_code(
                f"import matplotlib.pyplot as plt\nplt.rcParams['font.family'] = {set_family}",
                data=None,
                plots_dir=plots_dir,
            )
            family = matplotlib.rcParams["font.family"]

        assert result["success"] is True
        assert plt.show is original_show
        assert plt.savefig is original_savefig
        assert Figure.savefig is original_figure_savefig
        assert matplotlib.RcParams.validate["font.family"] is original_family_validator
        assert family == kept_family


class TestLoadData:
    """Tests for executor data loading helper."""

    def test_none_path_returns_none(self):
        assert load_data(None) is None

    def test_missing_path_raises(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            load_data(str(tmp_path / "missing.csv"))

    def test_load_csv(self, tmp_path: Path):
        csv_path = tmp_path / "data.csv"
        csv_path.write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
        df = load_data(str(csv_path))
        assert df is not None
        assert list(df.columns) == ["a", "b"]
        assert len(df) == 2

    def test_load_tsv(self, tmp_path: Path):
        tsv_path = tmp_path / "data.tsv"
        tsv_path.write_text("a\tb\n1\t2\n", encoding="utf-8")
        df = load_data(str(tsv_path))
        assert df is not None
        assert list(df.columns) == ["a", "b"]
        assert len(df) == 1

    def test_csv_fallback_for_unknown_extension(self, tmp_path: Path):
        data_path = tmp_path / "data.custom"
        data_path.write_text("x,y\n5,6\n", encoding="utf-8")
        df = load_data(str(data_path))
        assert df is not None
        assert list(df.columns) == ["x", "y"]

    def test_h5ad_returns_none_instead_of_crashing(self, tmp_path: Path):
        h5ad_path = tmp_path / "data.h5ad"
        h5ad_path.write_bytes(b"\x89HDF\r\n\x1a\nnot really hdf5 but binary")
        assert load_data(str(h5ad_path)) is None

    def test_binary_unknown_extension_returns_none_not_raise(self, tmp_path: Path):
        data_path = tmp_path / "data.bin"
        data_path.write_bytes(bytes(range(256)))
        assert load_data(str(data_path)) is None


class TestExecuteRustCode:
    """Tests for Rust code compilation and execution."""

    @pytest.fixture
    def plots_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "plots"
        d.mkdir()
        return d

    def test_rustc_not_found_returns_error(self, plots_dir):
        with patch("subprocess.run", side_effect=FileNotFoundError):
            result = execute_rust_code('fn main() { println!("hi"); }', plots_dir)
        assert result["success"] is False
        assert "not found" in result["error"]
        assert result["plots"] == []

    @cargo_available
    def test_hello_world(self, plots_dir):
        code = 'fn main() { println!("hello from rust"); }'
        result = execute_rust_code(code, plots_dir)
        assert result["success"] is True
        assert "hello from rust" in result["output"]
        assert result["plots"] == []

    @cargo_available
    def test_compilation_error_captured(self, plots_dir):
        result = execute_rust_code("fn main() { this is not rust }", plots_dir)
        assert result["success"] is False
        assert result["error"] is not None
        # cargo outputs compiler diagnostics to stderr; the error or output should
        # contain something useful (e.g. rustc's "error[E...]" lines)
        combined = (result["error"] or "") + (result["output"] or "")
        assert "error" in combined.lower()

    @cargo_available
    def test_runtime_exit_code_nonzero(self, plots_dir):
        code = "fn main() { std::process::exit(1); }"
        result = execute_rust_code(code, plots_dir)
        assert result["success"] is False
        assert "exit" in result["error"].lower() or "1" in result["error"]

    @cargo_available
    def test_execution_time_tracked(self, plots_dir):
        code = 'fn main() { println!("done"); }'
        result = execute_rust_code(code, plots_dir)
        assert result["success"] is True
        assert result["execution_time"] >= 0.0

    @cargo_available
    def test_no_plots_produced(self, plots_dir):
        code = 'fn main() { println!("no plots here"); }'
        result = execute_rust_code(code, plots_dir)
        assert result["plots"] == []

    def test_seeded_target_preparation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seeded_cargo = tmp_path / "cargo"
        seeded_files = seeded_cargo / "target" / "seed"
        seeded_files.mkdir(parents=True)
        artifact = seeded_files / "artifact"
        artifact.write_text("compiled dependency", encoding="utf-8")
        (seeded_files / "alias").symlink_to("artifact")
        (seeded_files / ".cargo-lock").write_text("seed lock", encoding="utf-8")
        target = tmp_path / "execution" / "target"
        monkeypatch.setenv("CARGO_HOME", str(tmp_path / "other-cargo"))
        monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "other-target"))
        monkeypatch.setenv("OPENSCIENTIST_RUST_TEST", "preserved")

        command, env = code_executor._prepare_rust_environment(seeded_cargo, target)

        assert command == ["cargo", "run", "--offline"]
        assert env["CARGO_HOME"] == str(seeded_cargo)
        assert env["CARGO_TARGET_DIR"] == str(target)
        assert env["OPENSCIENTIST_RUST_TEST"] == "preserved"
        assert os.environ["CARGO_HOME"] == str(tmp_path / "other-cargo")
        assert os.environ["CARGO_TARGET_DIR"] == str(tmp_path / "other-target")
        assert target.is_dir()
        copied = target / "seed"
        assert copied.is_dir()
        assert not copied.is_symlink()
        assert (copied / "artifact").is_symlink()
        assert (copied / "artifact").readlink() == artifact
        assert (copied / "alias").readlink() == Path("artifact")
        assert (copied / "alias").read_text(encoding="utf-8") == "compiled dependency"
        assert not (copied / ".cargo-lock").exists()
        assert artifact.read_text(encoding="utf-8") == "compiled dependency"
        assert not artifact.is_symlink()
        assert (seeded_files / ".cargo-lock").read_text(encoding="utf-8") == "seed lock"

    def test_unseeded_target_preparation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seeded_cargo = tmp_path / "absent-cargo"
        target = tmp_path / "target"
        monkeypatch.setenv("CARGO_HOME", str(tmp_path / "user-cargo"))
        monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "user-target"))

        command, env = code_executor._prepare_rust_environment(seeded_cargo, target)

        assert command == ["cargo", "run"]
        assert env["CARGO_HOME"] == str(tmp_path / "user-cargo")
        assert env["CARGO_TARGET_DIR"] == str(tmp_path / "user-target")
        assert not target.exists()


class TestExecuteSparqlCode:
    """Tests for SPARQL query execution against remote endpoints."""

    @pytest.fixture
    def plots_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "plots"
        d.mkdir()
        return d

    def test_missing_endpoint_returns_error(self, plots_dir):
        query = "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1"
        result = execute_sparql_code(query, plots_dir)
        assert result["success"] is False
        assert "ENDPOINT" in result["error"]
        assert result["plots"] == []

    def test_sets_descriptive_user_agent(self, plots_dir):
        """A descriptive User-Agent is required by Wikidata's policy (generic
        library defaults get throttled/blocked), so the request sent to the endpoint
        must carry our constant."""
        sparql_json = {"head": {"vars": []}, "results": {"bindings": []}}
        query = "# ENDPOINT: https://example.org/sparql\nSELECT ?s WHERE { }"
        sent_requests: list[urllib.request.Request] = []

        def fake_urlopen(request: urllib.request.Request, data=None, timeout=None):
            sent_requests.append(request)
            response = MagicMock()
            response.read.return_value = json.dumps(sparql_json).encode()
            response.info.return_value = {"Content-Type": "application/sparql-json"}
            return response

        with patch("SPARQLWrapper.Wrapper.urlopener", fake_urlopen):
            result = execute_sparql_code(query, plots_dir)

        assert result["success"] is True
        assert "OpenScientist" in SPARQL_USER_AGENT
        assert sent_requests[0].get_header("User-agent") == SPARQL_USER_AGENT

    def test_endpoint_parsed_case_insensitive(self, plots_dir):
        """# endpoint: (lowercase) should also be accepted."""
        sparql_json = {"head": {"vars": ["s"]}, "results": {"bindings": []}}
        query = "# endpoint: https://example.org/sparql\nSELECT ?s WHERE { ?s ?p ?o }"
        with patch("SPARQLWrapper.SPARQLWrapper") as mock_cls:
            mock_instance = mock_cls.return_value
            mock_instance.query.return_value.convert.return_value = sparql_json
            result = execute_sparql_code(query, plots_dir)
        assert result["success"] is True

    def test_zero_results_message(self, plots_dir):
        sparql_json = {"head": {"vars": ["item"]}, "results": {"bindings": []}}
        query = "# ENDPOINT: https://example.org/sparql\nSELECT ?item WHERE { }"
        with patch("SPARQLWrapper.SPARQLWrapper") as mock_cls:
            mock_instance = mock_cls.return_value
            mock_instance.query.return_value.convert.return_value = sparql_json
            result = execute_sparql_code(query, plots_dir)
        assert result["success"] is True
        assert "0 results" in result["output"]

    def test_results_formatted_as_table(self, plots_dir):
        sparql_json = {
            "head": {"vars": ["name", "value"]},
            "results": {
                "bindings": [
                    {"name": {"value": "Alice"}, "value": {"value": "42"}},
                    {"name": {"value": "Bob"}, "value": {"value": "7"}},
                ]
            },
        }
        query = "# ENDPOINT: https://example.org/sparql\nSELECT ?name ?value WHERE { }"
        with patch("SPARQLWrapper.SPARQLWrapper") as mock_cls:
            mock_instance = mock_cls.return_value
            mock_instance.query.return_value.convert.return_value = sparql_json
            result = execute_sparql_code(query, plots_dir)
        assert result["success"] is True
        assert "Alice" in result["output"]
        assert "Bob" in result["output"]
        assert "2 result(s)" in result["output"]
        assert result["plots"] == []

    def test_sparqlwrapper_exception_returns_error(self, plots_dir):
        from SPARQLWrapper.SPARQLExceptions import SPARQLWrapperException

        query = "# ENDPOINT: https://example.org/sparql\nSELECT ?s WHERE { }"
        with patch("SPARQLWrapper.SPARQLWrapper") as mock_cls:
            mock_instance = mock_cls.return_value
            mock_instance.query.side_effect = SPARQLWrapperException("bad query")
            result = execute_sparql_code(query, plots_dir)
        assert result["success"] is False
        assert "SPARQL query error" in result["error"]

    def test_execution_time_tracked(self, plots_dir):
        sparql_json = {"head": {"vars": []}, "results": {"bindings": []}}
        query = "# ENDPOINT: https://example.org/sparql\nSELECT * WHERE { }"
        with patch("SPARQLWrapper.SPARQLWrapper") as mock_cls:
            mock_instance = mock_cls.return_value
            mock_instance.query.return_value.convert.return_value = sparql_json
            result = execute_sparql_code(query, plots_dir)
        assert result["execution_time"] >= 0.0


class TestExecuteSparqlLocalStore:
    """A dataset holding an Oxigraph store answers ``# ENDPOINT: /datasets/<slug>``."""

    @pytest.fixture
    def plots_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "plots"
        d.mkdir()
        return d

    @pytest.fixture
    def dataset(self, tmp_path: Path) -> Iterator[Path]:
        root = tmp_path / "mondo"
        root.mkdir()
        store = pyoxigraph.Store(str(root / "oxigraph"))
        label = pyoxigraph.NamedNode("http://www.w3.org/2000/01/rdf-schema#label")
        sub_class = pyoxigraph.NamedNode("http://www.w3.org/2000/01/rdf-schema#subClassOf")
        disease = pyoxigraph.NamedNode("http://purl.obolibrary.org/obo/MONDO_0000001")
        diabetes = pyoxigraph.NamedNode("http://purl.obolibrary.org/obo/MONDO_0005015")
        store.extend(
            [
                pyoxigraph.Quad(disease, label, pyoxigraph.Literal("disease")),
                pyoxigraph.Quad(diabetes, label, pyoxigraph.Literal("diabetes mellitus")),
                pyoxigraph.Quad(diabetes, sub_class, disease),
            ]
        )
        store.flush()
        del store
        # Jobs see datasets on a read-only mount.
        for path in [root, *root.rglob("*")]:
            path.chmod(0o555 if path.is_dir() else 0o444)
        yield root
        for path in [root, *root.rglob("*")]:
            path.chmod(0o755 if path.is_dir() else 0o644)

    def test_select_reads_a_read_only_store(self, plots_dir: Path, dataset: Path) -> None:
        query = (
            f"# ENDPOINT: {dataset}\n"
            "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
            "SELECT ?label WHERE { ?d rdfs:subClassOf+ ?top . ?d rdfs:label ?label }"
        )
        result = execute_sparql_code(query, plots_dir)
        assert result["success"] is True, result["error"]
        assert "1 result(s)" in result["output"]
        assert "diabetes mellitus" in result["output"]

    def test_ask_answers_true_or_false(self, plots_dir: Path, dataset: Path) -> None:
        query = f"# ENDPOINT: {dataset}\nASK {{ ?s ?p 'disease' }}"
        result = execute_sparql_code(query, plots_dir)
        assert result["success"] is True, result["error"]
        assert result["output"] == "true"

    def test_construct_lists_triples(self, plots_dir: Path, dataset: Path) -> None:
        query = (
            f"# ENDPOINT: {dataset}\n"
            "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
            "CONSTRUCT { ?d rdfs:subClassOf ?top } WHERE { ?d rdfs:subClassOf ?top }"
        )
        result = execute_sparql_code(query, plots_dir)
        assert result["success"] is True, result["error"]
        assert "1 triple(s)" in result["output"]
        assert "MONDO_0005015" in result["output"]

    def test_directory_without_store_is_refused(self, plots_dir: Path, tmp_path: Path) -> None:
        result = execute_sparql_code(f"# ENDPOINT: {tmp_path}\nASK {{ ?s ?p ?o }}", plots_dir)
        assert result["success"] is False
        assert str(tmp_path / "oxigraph") in result["error"]

    def test_python_code_queries_the_store(self, plots_dir: Path, dataset: Path) -> None:
        code = (
            "import pyoxigraph\n"
            f"store = pyoxigraph.Store.read_only({str(dataset / 'oxigraph')!r})\n"
            "print(len(store))\n"
        )
        result = execute_code(code, None, plots_dir)
        assert result["success"] is True, result["error"]
        assert result["output"].strip() == "3"

    def test_bad_query_reports_the_syntax_error(self, plots_dir: Path, dataset: Path) -> None:
        result = execute_sparql_code(f"# ENDPOINT: {dataset}\nSELEC ?s", plots_dir)
        assert result["success"] is False
        assert "SPARQL query error" in result["error"]


class TestFormatExecutionResult:
    """Tests for result formatting."""

    def test_success_format(self):
        result = {
            "success": True,
            "output": "hello world",
            "plots": [],
            "execution_time": 1.23,
        }
        text = format_execution_result(result)
        assert "successfully" in text
        assert "hello world" in text
        assert "1.23" in text

    def test_failure_format(self):
        result = {
            "success": False,
            "error": "ZeroDivisionError: division by zero",
            "output": "",
            "plots": [],
        }
        text = format_execution_result(result)
        assert "failed" in text
        assert "ZeroDivisionError" in text

    def test_failure_with_partial_output(self):
        result = {
            "success": False,
            "error": "TimeoutError",
            "output": "partial output",
            "plots": [],
            "traceback": "Traceback ...",
        }
        text = format_execution_result(result)
        assert "partial output" in text
        assert "Traceback" in text
