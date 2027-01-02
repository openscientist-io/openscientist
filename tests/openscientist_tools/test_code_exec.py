"""Tests for the execute_code tool as a broker client.
In-process tests mock the broker HTTP call. Subprocess tests use a real broker.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import TextContent
from PIL import Image
from sqlalchemy import delete

from openscientist import container_manager, exec_broker, exec_broker_client
from openscientist.container_manager import get_container_manager
from openscientist.database import async_session_local
from openscientist.database.models.job import Job
from openscientist.exec_broker_client import BrokerError
from openscientist.image_previews import FIGURE_VIEW_EDGE_PX
from openscientist.job_container.secrets import issue_run_credentials, revoke_run_credentials
from openscientist.knowledge_state import KnowledgeState
from openscientist.prompts.claude import CLAUDE_FRAGMENTS
from openscientist.prompts.common import build_job_doc, build_system_prompt
from openscientist.report.figures import build_figure_inventory
from openscientist.settings import clear_settings_cache
from openscientist_tools import code_exec as code_exec_module
from openscientist_tools.code_exec import MAX_FIGURE_CORRECTIONS, execute_code
from openscientist_tools.knowledge import read_knowledge_state
from openscientist_tools.state import STATE
from tests.bound_job import bound_job
from tests.launcher import (
    EXECUTOR_IMAGE,
    Launcher,
    image_digest,
    remove_instance_containers,
)
from tests.stored_log import last_logged_entry


@pytest.fixture
def exec_broker_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Generator[str, None, None]:
    """Run a real broker and a real launcher for subprocess tests, confining to
    tmp_path/jobs/<job_id>. host_project_dir is unset so host<->container
    translation is an identity.
    """
    import docker

    fake_settings = SimpleNamespace(
        secret_key=os.environ["OPENSCIENTIST_SECRET_KEY"],
        container=SimpleNamespace(
            container_app_dir=str(tmp_path),
            host_project_dir=None,
            executor_max_concurrent_per_job=2,
        ),
    )
    monkeypatch.setattr(exec_broker, "get_settings", lambda: fake_settings)

    # The broker's manager runs in this process, so point its launcher client
    # at a real launcher whose job root is the same tmp_path the broker confines.
    docker_client = docker.from_env()
    digest = image_digest(docker_client, EXECUTOR_IMAGE)
    (tmp_path / "jobs").mkdir(exist_ok=True)
    launcher = Launcher.start(
        tmp_path,
        tmp_path / "jobs",
        AGENT_IMAGE_DIGESTS=digest,
        EXECUTOR_IMAGE_DIGESTS=digest,
    )
    monkeypatch.setenv("OPENSCIENTIST_LAUNCHER_SOCKET_PATH", str(launcher.socket_path))
    clear_settings_cache()
    previous_manager = container_manager._container_manager
    container_manager._container_manager = None

    app = exec_broker.create_exec_broker_app(manager=get_container_manager)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("execution broker failed to start")
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        while _issued_roles:
            revoke_run_credentials(_issued_roles.pop())
        container_manager._container_manager = previous_manager
        clear_settings_cache()
        launcher.close()
        remove_instance_containers(docker_client)


#: Login roles of the runs :func:`_broker_env` started, ended with the broker.
_issued_roles: list[str] = []


def _broker_env(job_id: UUID, broker_url: str) -> dict[str, str]:
    """Subprocess env pointing the tool at the test broker with a live run's token."""
    role = f"agent_{uuid4().hex}"
    _issued_roles.append(role)
    return {
        "OPENSCIENTIST_EXEC_BROKER_URL": broker_url,
        "OPENSCIENTIST_EXEC_TOKEN": issue_run_credentials(
            str(job_id), role, "discovery", airgapped=False
        ).exec_token,
    }


@asynccontextmanager
async def _spawned_for_job(
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    job_dir: Path,
    test_database_url: str,
    job_id: UUID,
    *,
    env_overrides: dict[str, str] | None = None,
) -> AsyncGenerator[ClientSession, None]:
    async with async_session_local() as setup:
        setup.add(
            Job(
                id=job_id,
                research_question="code_exec subprocess test",
                llm_provider="mock",
                llm_config={"model": "mock-model-v1"},
                status="pending",
            )
        )
        await setup.commit()
    try:
        env = server_env(job_dir, OPENSCIENTIST_JOB_ID=str(job_id))
        env["DATABASE_URL"] = test_database_url
        env["OPENSCIENTIST_SECRET_KEY"] = os.environ["OPENSCIENTIST_SECRET_KEY"]
        if env_overrides:
            env.update(env_overrides)
        params = server_params(env)
        params.cwd = str(job_dir)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
    finally:
        async with async_session_local() as cleanup:
            await cleanup.execute(delete(Job).where(Job.id == job_id))
            await cleanup.commit()


def _text(result: object) -> str:
    blocks = result.content  # type: ignore[attr-defined]
    (block,) = blocks
    assert isinstance(block, TextContent)
    return block.text


@pytest.fixture(autouse=True)
def _state_job_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(STATE, "job_id", "test-job-uuid")


@pytest.fixture
def state_job_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point STATE.job_dir at tmp_path."""
    monkeypatch.setattr(STATE, "job_dir", tmp_path)
    monkeypatch.setattr(STATE, "data_file", None)
    monkeypatch.setattr(STATE, "data_files", ())
    return tmp_path


@pytest.fixture(autouse=True)
def _clear_data_caches() -> None:
    """Module-level data caches leak across tests, so reset each run."""
    code_exec_module._DATA_CACHE.clear()
    code_exec_module._DATA_LOADED.clear()
    code_exec_module._DATA_ERROR.clear()


def _mock_broker(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, Any], executor_timeout: int = 240
) -> MagicMock:
    """Patch the broker client to return ``result``, with identity path settings and
    ``executor_timeout`` as the job's launch env sets it."""
    broker = MagicMock(return_value=result)
    monkeypatch.setattr(code_exec_module, "execute_code_via_broker", broker)
    monkeypatch.setattr(
        code_exec_module,
        "get_settings",
        lambda: SimpleNamespace(
            container=SimpleNamespace(host_project_dir=None, container_app_dir="/app")
        ),
    )
    monkeypatch.setattr(
        exec_broker_client,
        "get_settings",
        lambda: SimpleNamespace(container=SimpleNamespace(executor_timeout=executor_timeout)),
    )
    return broker


# ----- In-process branch coverage (broker HTTP mocked) -----


async def test_execute_code_python_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    broker = _mock_broker(
        monkeypatch,
        {"success": True, "output": "hello world", "execution_time": 0.5, "plots": []},
    )

    result = await execute_code("print('hello world')")

    assert "hello world" in result
    assert "successfully" in result.lower() or "✅" in result
    broker.assert_called_once()
    call_kwargs = broker.call_args.kwargs
    assert call_kwargs["language"] == "python"
    assert call_kwargs["timeout"] == 240
    assert call_kwargs["job_id"] == state_job_dir.name
    # The output dir is forwarded as a host-absolute path.
    assert call_kwargs["output_dir"] == str((state_job_dir / "provenance").resolve())

    last_log = patched_ks_persistence.data["analysis_log"][-1]
    assert last_log["action"] == "execute_code"
    assert last_log["success"] is True


async def test_execute_code_rust_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    broker = _mock_broker(
        monkeypatch,
        {"success": True, "output": "42", "execution_time": 1.2, "plots": []},
    )

    await execute_code('fn main(){println!("42");}', language="rust")

    call_kwargs = broker.call_args.kwargs
    assert call_kwargs["language"] == "rust"
    assert call_kwargs["timeout"] == 300
    assert "data_files" not in call_kwargs
    assert "data_path" not in call_kwargs


async def test_execute_code_rust_asks_for_an_executor_timeout_above_its_floor(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    broker = _mock_broker(
        monkeypatch,
        {"success": True, "output": "42", "execution_time": 1.2, "plots": []},
        executor_timeout=900,
    )

    await execute_code('fn main(){println!("42");}', language="rust")

    assert broker.call_args.kwargs["timeout"] == 900


async def test_execute_code_sparql_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    broker = _mock_broker(
        monkeypatch,
        {"success": True, "output": "rows: 0", "execution_time": 0.3, "plots": []},
    )

    await execute_code("SELECT * WHERE { ?s ?p ?o } LIMIT 1", language="sparql")

    call_kwargs = broker.call_args.kwargs
    assert call_kwargs["language"] == "sparql"
    assert call_kwargs["timeout"] == 240


def _run_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the code in the real executor program, reporting plots under the
    executor container's mount as the broker does."""

    def run(**request: Any) -> dict[str, Any]:
        done = subprocess.run(
            [sys.executable, "-m", "openscientist_executor"],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            check=True,
        )
        result: dict[str, Any] = json.loads(done.stdout)
        result["plots"] = [f"/output/{Path(plot).name}" for plot in result["plots"]]
        return result

    _mock_broker(monkeypatch, {}).side_effect = run


_DRAW = "plt.figure(figsize=(12, 9))\nplt.plot([1, 2, 3])\nplt.show()"


async def test_a_figure_comes_with_a_copy_the_agent_can_open(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    _run_locally(monkeypatch)
    await execute_code(_DRAW)

    result = await execute_code(_DRAW)

    assert "/output/" not in result
    assert "plot_1.png" not in result
    assert "provenance/plot_2.png" in result
    view = ".figure_views/plot_2.png.jpg"
    assert view in result
    with Image.open(state_job_dir / view) as image:
        assert max(image.size) == FIGURE_VIEW_EDGE_PX
    assert patched_ks_persistence.data["analysis_log"][-1]["plots"] == ["provenance/plot_2.png"]


async def test_a_run_without_figures_says_nothing_about_them(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    _run_locally(monkeypatch)
    assert "figure" not in await execute_code("print(1)")


async def test_a_corrected_figure_takes_the_place_of_the_flawed_one(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    _run_locally(monkeypatch)
    await execute_code(_DRAW)

    await execute_code(_DRAW, replaces="plot_1.png")

    assert [card.filename for card in build_figure_inventory(state_job_dir)] == ["plot_2.png"]
    names = {path.name for path in state_job_dir.rglob("plot_*")}
    assert names == {"plot_2.png", "plot_2.json", "plot_2.png.jpg"}


@pytest.mark.parametrize("code", ["print('no figure')", "1 / 0"])
async def test_a_correction_that_saves_no_figure_keeps_the_old_one(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
    code: str,
) -> None:
    _run_locally(monkeypatch)
    await execute_code(_DRAW)

    result = await execute_code(code, replaces="plot_1.png")

    assert (state_job_dir / "provenance" / "plot_1.png").is_file()
    assert "plot_1.png was kept" in result


@pytest.mark.parametrize("target", ["../data/scan.png", "missing.png", "iter1_transcript.json"])
async def test_only_a_saved_figure_can_be_replaced(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
    target: str,
) -> None:
    _run_locally(monkeypatch)
    kept = [state_job_dir / "data" / "scan.png", state_job_dir / "provenance/iter1_transcript.json"]
    for path in kept:
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"kept")

    result = await execute_code(_DRAW, replaces=target)

    assert "No saved figure" in result
    assert all(path.is_file() for path in kept)


async def test_corrections_of_one_figure_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    _run_locally(monkeypatch)
    results = [await execute_code(_DRAW)]
    for number in range(1, MAX_FIGURE_CORRECTIONS + 1):
        results.append(await execute_code(_DRAW, replaces=f"plot_{number}.png"))

    assert ["Do not redraw it again" in result for result in results] == [False, False, True]


async def test_a_figure_linking_out_of_the_job_gets_no_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    outside = tmp_path_factory.mktemp("outside") / "figure.png"
    Image.new("RGB", (8, 8)).save(outside)
    _run_locally(monkeypatch)

    result = await execute_code(f"import os\nos.symlink({str(outside)!r}, 'linked.png')")

    assert "linked.png" not in result
    assert not (state_job_dir / ".figure_views").exists()


async def test_execute_code_r_gets_the_data_files_and_is_logged_as_r(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    data_file = state_job_dir / "a.csv"
    data_file.write_text("col\n1\n")
    monkeypatch.setattr(STATE, "data_files", (data_file,))
    (state_job_dir / "provenance").mkdir()
    Image.new("RGB", (8, 8)).save(state_job_dir / "provenance" / "plot_1.png")
    broker = _mock_broker(
        monkeypatch,
        {
            "success": True,
            "output": "[1] 1",
            "execution_time": 0.3,
            "plots": ["/output/plot_1.png"],
        },
    )

    result = await execute_code("nrow(data)\nplot(1)", language="R")

    assert ".figure_views/plot_1.png.jpg" in result
    assert (state_job_dir / ".figure_views/plot_1.png.jpg").is_file()

    call_kwargs = broker.call_args.kwargs
    assert call_kwargs["language"] == "r"
    assert call_kwargs["timeout"] == 240
    assert call_kwargs["data_path"] == str(data_file.resolve())
    assert [entry["name"] for entry in call_kwargs["data_files"]] == ["a.csv"]
    assert patched_ks_persistence.data["analysis_log"][-1]["language"] == "r"


async def test_execute_code_invalid_language_returns_error(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    result = await execute_code("anything", language="lisp")
    # The unsupported language is reported and nothing is executed or logged
    assert result.startswith("❌")
    assert "lisp" in result
    assert patched_ks_persistence.data["analysis_log"] == []


async def test_execute_code_failure_returns_error_format(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    _mock_broker(
        monkeypatch,
        {
            "success": False,
            "output": "partial output here",
            "error": "ZeroDivisionError: division by zero",
            "traceback": "Traceback (most recent call last):\n  ...",
            "execution_time": 0.1,
            "plots": [],
        },
    )

    result = await execute_code("print(1/0)")
    assert "❌" in result or "failed" in result.lower()
    assert "ZeroDivisionError" in result or "division by zero" in result

    last_log = patched_ks_persistence.data["analysis_log"][-1]
    assert last_log["success"] is False


async def test_a_failed_run_keeps_its_error_and_traceback(
    monkeypatch: pytest.MonkeyPatch, state_job_dir: Path, _apply_migrations_once: None
) -> None:
    _mock_broker(
        monkeypatch,
        {
            "success": False,
            "output": "partial output here",
            "error": "ZeroDivisionError: division by zero",
            "traceback": "Traceback (most recent call last):\n  File cell, line 1",
            "execution_time": 0.1,
            "plots": [],
        },
    )
    async with bound_job(monkeypatch):
        await execute_code("print(1/0)", description="divide")
        details = await read_knowledge_state(ids=["R001"])
    assert "partial output here" in details
    assert "ZeroDivisionError: division by zero" in details
    assert "Traceback (most recent call last):\n  File cell, line 1" in details


async def test_execute_code_broker_unavailable_returns_error(
    monkeypatch: pytest.MonkeyPatch, state_job_dir: Path, _apply_migrations_once: None
) -> None:
    broker = _mock_broker(monkeypatch, {})
    broker.side_effect = BrokerError("connection refused")

    async with bound_job(monkeypatch):
        result = await execute_code("print('hi')", description="greet")
        failed = await read_knowledge_state(kind="runs", status="failed")
        details = await read_knowledge_state(ids=["R001"])
    # The transport error is surfaced, so the agent can tell a dead service
    # apart from a failed execution
    assert result.startswith("❌")
    assert "connection refused" in result
    assert "R001 · iteration 1 · execute_code python · failed · greet" in failed
    assert "print('hi')" in details
    assert "code execution service unavailable: connection refused" in details


async def test_execute_code_python_with_data_files(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    (state_job_dir / "a.csv").write_text("col\n1\n2\n")
    (state_job_dir / "b.csv").write_text("col\n3\n4\n")
    monkeypatch.setattr(STATE, "data_files", (state_job_dir / "a.csv", state_job_dir / "b.csv"))

    broker = _mock_broker(
        monkeypatch,
        {"success": True, "output": "", "execution_time": 0.1, "plots": []},
    )

    await execute_code("pass")

    call_kwargs = broker.call_args.kwargs
    assert call_kwargs["data_path"] == str((state_job_dir / "a.csv").resolve())
    assert len(call_kwargs["data_files"]) == 2
    assert {f["name"] for f in call_kwargs["data_files"]} == {"a.csv", "b.csv"}
    # Data-file paths are forwarded host-absolute (here an identity resolve).
    assert {f["path"] for f in call_kwargs["data_files"]} == {
        str((state_job_dir / "a.csv").resolve()),
        str((state_job_dir / "b.csv").resolve()),
    }


async def test_execute_code_python_data_load_failure(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    missing = state_job_dir / "missing.csv"
    monkeypatch.setattr(STATE, "data_file", missing)
    broker = _mock_broker(
        monkeypatch,
        {"success": True, "output": "", "execution_time": 0, "plots": []},
    )

    def _raise_load(_path: Path) -> None:
        raise FileNotFoundError(str(_path))

    monkeypatch.setattr(code_exec_module, "load_data_file", _raise_load)
    # `_ensure_data_loaded` looks at file size before calling load_data_file,
    # so make sure the file exists so we hit the load branch.
    missing.write_text("dummy")

    result = await execute_code("print('hi')")
    # The error names the failing stage and the file that could not be loaded
    assert result.startswith("❌")
    assert "data file" in result.lower()
    assert str(missing) in result
    broker.assert_not_called()


async def test_execute_code_cache_hits_on_second_call(
    monkeypatch: pytest.MonkeyPatch,
    state_job_dir: Path,
    patched_ks_persistence: KnowledgeState,
) -> None:
    data_file = state_job_dir / "data.csv"
    data_file.write_text("col\n1\n2\n")
    monkeypatch.setattr(STATE, "data_file", data_file)

    call_count = {"n": 0}

    def _counting_loader(_path: Path) -> object:
        call_count["n"] += 1
        fake = MagicMock()
        fake.shape = (2, 1)
        return fake

    monkeypatch.setattr(code_exec_module, "load_data_file", _counting_loader)
    _mock_broker(
        monkeypatch,
        {"success": True, "output": "", "execution_time": 0, "plots": []},
    )

    await execute_code("pass")
    await execute_code("pass")

    assert call_count["n"] == 1


# ----- Full-call subprocess + real broker + real-DB + real-Docker -----


@pytest.mark.requires_executor_image
async def test_execute_python_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    job_dir.mkdir(parents=True)
    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides=_broker_env(job_id, exec_broker_url),
    ) as mcp:
        response = await mcp.call_tool(
            "execute_code",
            {
                "code": "print('hello world')",
                "language": "python",
                "description": "smoke test description",
            },
        )
        text = _text(response)
        assert "hello world" in text

        last_log = await last_logged_entry(job_id)
        assert last_log["action"] == "execute_code"
        assert last_log["success"] is True
        assert last_log["description"] == "smoke test description"


def _offered_libraries(text: str) -> set[str]:
    """The names in the one list of Python libraries ``text`` offers."""
    (listed,) = re.findall(r"\bpandas,[^.;]*?,\s+and more", text)
    names = re.sub(r"\([^)]*\)", "", listed).removesuffix("and more").split(",")
    return {name.strip() for name in names if name.strip()}


@pytest.mark.requires_executor_image
async def test_every_offered_library_imports_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    offered = {
        name
        for text in (
            build_system_prompt(CLAUDE_FRAGMENTS),
            build_job_doc(frags=CLAUDE_FRAGMENTS),
            execute_code.__doc__ or "",
        )
        for name in _offered_libraries(text)
    }
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    job_dir.mkdir(parents=True)
    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides=_broker_env(job_id, exec_broker_url),
    ) as mcp:
        imports = "\n".join(f"import {name}" for name in sorted(offered))
        response = await mcp.call_tool(
            "execute_code", {"code": f"{imports}\nprint('imported all')"}
        )
        assert "imported all" in _text(response)


@pytest.mark.requires_executor_image
async def test_imports_load_precompiled_bytecode_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    """The executor's root filesystem is read-only, so a module the image does
    not ship compiled is compiled again in every run."""
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    job_dir.mkdir(parents=True)
    code = (
        "import os, sys\n"
        "import umap\n"
        "cached = {n: getattr(m, '__cached__', None) for n, m in list(sys.modules.items())}\n"
        "print('uncompiled:', sorted(n for n, c in cached.items() if c and not os.path.exists(c)))\n"
    )
    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides=_broker_env(job_id, exec_broker_url),
    ) as mcp:
        response = await mcp.call_tool("execute_code", {"code": code})
        assert "uncompiled: []" in _text(response)


@pytest.mark.requires_executor_image
async def test_umap_runs_on_the_prebuilt_numba_cache_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    """Without the cache umap-learn takes most of the executor's time limit to
    compile, and numba drops a cache whose sources or CPU do not match."""
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    job_dir.mkdir(parents=True)
    code = (
        "import sys\n"
        "import numpy as np, umap\n"
        "from numba.core.registry import CPUDispatcher\n"
        "umap.UMAP(random_state=0).fit(np.random.default_rng(1).normal(size=(300, 10)))\n"
        "stats = {\n"
        "    f'{name}.{attribute}': value.stats\n"
        "    for name, module in list(sys.modules.items())\n"
        "    if name.split('.')[0] in ('umap', 'pynndescent')\n"
        "    for attribute, value in list(vars(module).items())\n"
        "    if isinstance(value, CPUDispatcher) and value.stats.cache_path\n"
        "}\n"
        "print('loaded:', any(s.cache_hits for s in stats.values()))\n"
        "print('recompiled:', sorted(n for n, s in stats.items() if s.cache_misses))\n"
    )
    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides=_broker_env(job_id, exec_broker_url),
    ) as mcp:
        text = _text(await mcp.call_tool("execute_code", {"code": code}))
        assert "loaded: True" in text
        assert "recompiled: []" in text


@pytest.mark.requires_executor_image
async def test_execute_rust_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    job_dir.mkdir(parents=True)
    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides=_broker_env(job_id, exec_broker_url),
    ) as mcp:
        response = await mcp.call_tool(
            "execute_code",
            {
                "code": 'fn main() { println!("hi from rust"); }',
                "language": "rust",
            },
        )
        text = _text(response)
        assert "hi from rust" in text

        last_log = await last_logged_entry(job_id)
        assert last_log["action"] == "execute_code"
        assert last_log["success"] is True


@pytest.mark.requires_executor_image
async def test_execute_python_with_plot_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    job_dir.mkdir(parents=True)
    code = (
        "import matplotlib\n"
        "matplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\n"
        "plt.plot([1, 2, 3], [1, 4, 9])\n"
        "plt.title('subprocess test plot')\n"
        "plt.show()\n"
    )

    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides=_broker_env(job_id, exec_broker_url),
    ) as mcp:
        response = await mcp.call_tool(
            "execute_code",
            {"code": code, "language": "python"},
        )
        text = _text(response)
        assert "provenance/plot_1.png" in text
        assert (job_dir / "provenance" / "plot_1.png").is_file()
        assert ".figure_views/plot_1.png.jpg" in text
        with Image.open(job_dir / ".figure_views" / "plot_1.png.jpg") as image:
            assert max(image.size) <= FIGURE_VIEW_EDGE_PX

        last_log = await last_logged_entry(job_id)
        assert last_log["success"] is True
        assert last_log["plots"] == ["provenance/plot_1.png"]

        response = await mcp.call_tool(
            "execute_code",
            {"code": code, "language": "python", "replaces": "plot_1.png"},
        )
        assert "provenance/plot_2.png" in _text(response)
        assert not (job_dir / "provenance" / "plot_1.png").exists()


@pytest.mark.requires_executor_image
async def test_execute_python_with_data_file_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    """Mount a CSV into the executor and read it from Python end-to-end."""
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    data_dir = job_dir / "data"
    data_dir.mkdir(parents=True)
    csv_path = data_dir / "sample.csv"
    csv_path.write_text("value\nsentinel-42\nother\n")

    code = (
        "import pandas as pd\n"
        "df = pd.read_csv(data_files[0]['path'])\n"
        "print('rows:', len(df))\n"
        "print('first:', df.iloc[0]['value'])\n"
    )

    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides={
            **_broker_env(job_id, exec_broker_url),
            "OPENSCIENTIST_DATA_FILES": str(csv_path),
        },
    ) as mcp:
        response = await mcp.call_tool(
            "execute_code",
            {"code": code, "language": "python"},
        )
        text = _text(response)
        assert "rows: 2" in text
        assert "first: sentinel-42" in text

        last_log = await last_logged_entry(job_id)
        assert last_log["success"] is True


# NOTE: the SPARQL execution path is covered hermetically in
# tests/test_code_executor.py (mocked SPARQLWrapper: endpoint parsing,
# result formatting, error handling, and the Wikidata-compliant
# User-Agent). A live-Wikidata smoke is intentionally not kept here --
# it gates CI on a third-party service whose rate limits we do not
# control, and adds nothing beyond that hermetic coverage plus the
# container-execution path already exercised by the python tests below.


@pytest.mark.requires_executor_image
async def test_execute_python_with_multiple_data_files_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    """Mount two CSVs via os.pathsep-joined env and read both inside the container."""
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    data_dir = job_dir / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "a.csv").write_text("value\nalpha\n")
    (data_dir / "b.csv").write_text("value\nbravo\n")

    joined = os.pathsep.join([str(data_dir / "a.csv"), str(data_dir / "b.csv")])
    code = (
        "import pandas as pd\n"
        "print('count:', len(data_files))\n"
        "for entry in data_files:\n"
        "    df = pd.read_csv(entry['path'])\n"
        "    print('cell:', df.iloc[0]['value'])\n"
    )

    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides={
            **_broker_env(job_id, exec_broker_url),
            "OPENSCIENTIST_DATA_FILES": joined,
        },
    ) as mcp:
        response = await mcp.call_tool(
            "execute_code",
            {"code": code, "language": "python"},
        )
        text = _text(response)
        assert "count: 2" in text
        assert "cell: alpha" in text
        assert "cell: bravo" in text


@pytest.mark.requires_executor_image
async def test_execute_python_failure_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    exec_broker_url: str,
    _apply_migrations_once: None,
) -> None:
    job_id = uuid4()
    job_dir = tmp_path / "jobs" / str(job_id)
    job_dir.mkdir(parents=True)
    async with _spawned_for_job(
        server_env,
        server_params,
        job_dir,
        test_database_url,
        job_id,
        env_overrides=_broker_env(job_id, exec_broker_url),
    ) as mcp:
        response = await mcp.call_tool(
            "execute_code",
            {"code": "print(1 / 0)", "language": "python"},
        )
        text = _text(response)
        assert "ZeroDivisionError" in text or "division by zero" in text

        last_log = await last_logged_entry(job_id)
        assert last_log["action"] == "execute_code"
        assert last_log["success"] is False
