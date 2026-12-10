"""The start and stop command sequences through an injected command runner."""

import http.server
import re
import subprocess
import threading
from collections.abc import Mapping
from itertools import pairwise
from pathlib import Path

import pytest

from openscientist.cli import stack
from tests.cli.conftest import REPO_ROOT


def _recorded(run):
    return [argv for argv, _ in run]


def test_start_runs_the_four_builds_then_up_in_order(checkout: Path, monkeypatch):
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 0

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: True)
    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "f" * 64)
    assert stack.start(checkout, run) == 0
    argvs = [argv for argv, _ in calls]
    assert argvs[0] == (
        "docker",
        "build",
        "-f",
        "Dockerfile.base",
        "-t",
        "openscientist-base:latest",
        ".",
    )
    assert calls[0][1]["DOCKER_DEFAULT_PLATFORM"] == "linux/amd64"
    assert argvs[3][:5] == ("docker", "compose", "-f", "docker-compose.yml", "build")
    assert calls[3][1]["DOCKER_DEFAULT_PLATFORM"] == "linux/amd64"
    assert argvs[3].count("--build-arg") == 3
    assert "BASE_IMAGE=openscientist-base:latest" in argvs[3]
    assert any(arg.startswith("OPENSCIENTIST_COMMIT=") for arg in argvs[3])
    assert any(arg.startswith("BUILD_TIME=") for arg in argvs[3])
    build_args = tuple(argvs[3][5:])
    assert argvs[1] == (
        "docker",
        "build",
        "-f",
        "Dockerfile.executor",
        "-t",
        "openscientist-executor:latest",
        *build_args,
        ".",
    )
    assert argvs[2] == (
        "docker",
        "build",
        "-f",
        "Dockerfile.agent",
        "-t",
        "openscientist-agent:latest",
        *build_args,
        ".",
    )
    assert argvs[4] == _jobs_group_command(checkout)
    assert argvs[6] == (
        "docker",
        "compose",
        "-f",
        "docker-compose.yml",
        "up",
        "-d",
        "--remove-orphans",
        "openscientist",
    )


def test_start_records_the_checkout_path_before_any_compose_call(checkout: Path, monkeypatch):
    """Compose interpolates the launcher's jobs mount from the recorded path, so
    a moved checkout is recorded again before the first build."""
    (checkout / ".env").write_text("OPENSCIENTIST_HOST_PROJECT_DIR=/old/place\n", encoding="utf-8")
    recorded_at_first_call: list[str | None] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        if not recorded_at_first_call:
            values = stack.envfiles.file_values(checkout, "env")
            recorded_at_first_call.append(values.get("OPENSCIENTIST_HOST_PROJECT_DIR"))
        return 0

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: True)
    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "f" * 64)
    assert stack.start(checkout, run) == 0
    assert recorded_at_first_call == [str(checkout.resolve())]


def test_start_records_the_digests_before_any_compose_call(checkout: Path, monkeypatch):
    """Compose refuses to run any command until the two digests are set, so a
    fresh checkout holds them before the first compose command."""
    recorded: list[bool] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        if argv[:2] == ("docker", "compose"):
            values = stack.envfiles.file_values(checkout, "env")
            recorded.append(
                bool(values.get("AGENT_IMAGE_DIGESTS") and values.get("EXECUTOR_IMAGE_DIGESTS"))
            )
        return 0

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: True)
    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "f" * 64)
    assert stack.start(checkout, run) == 0
    assert recorded == [True, True]


def _jobs_group_command(
    checkout: Path, image: str = "openscientist-base:latest"
) -> tuple[str, ...]:
    return (
        "docker",
        "run",
        "--rm",
        "--user",
        "root",
        "-v",
        f"{checkout.resolve() / 'jobs'}:/jobs",
        image,
        "sh",
        "-c",
        stack.JOBS_TREE_SCRIPT,
    )


def test_start_gives_a_fresh_jobs_directory_to_the_jobs_group_before_up(
    checkout: Path, monkeypatch
):
    """Compose refuses the launcher's jobs mount when the directory is missing,
    and the non-root web needs the jobs group's setgid tree, so start makes it
    before up."""
    argvs: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        argvs.append(argv)
        return 0

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: True)
    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "f" * 64)
    assert stack.start(checkout, run) == 0
    assert (checkout / "jobs").is_dir()
    up = next(i for i, argv in enumerate(argvs) if "up" in argv)
    assert argvs.index(_jobs_group_command(checkout)) < up


#: The pinned image the root one-shot and the tree probes run in.
_SLIM_IMAGE = (
    "python:3.12-slim@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30"
)


def _require_docker() -> None:
    docker = pytest.importorskip("docker")
    try:
        docker.from_env().ping()
    except docker.errors.DockerException as exc:
        pytest.skip(f"Docker not available: {exc}")


def _in_container(work: Path, user: str, script: str) -> subprocess.CompletedProcess[str]:
    """Run ``script`` as ``user`` with ``work`` mounted at /work."""
    return subprocess.run(
        ("docker", "run", "--rm", "--user", user, "-v", f"{work}:/work", _SLIM_IMAGE)
        + ("sh", "-c", script),
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_jobs_group_command_leaves_a_setgid_jobs_group_directory(tmp_path: Path):
    """The one-shot runs as root in a container, so it works for an operator
    outside the jobs group and on a tree an older root web left behind."""
    _require_docker()
    assert stack.prepare_jobs_dir(tmp_path, stack.run_command, _SLIM_IMAGE) == 0
    st = (tmp_path / "jobs").stat()
    assert st.st_gid == 1001
    assert st.st_mode & 0o7777 == 0o2770


#: A job the old root web wrote: root:root 777 at the top, operator-owned 755/644
#: entries inside, and a link out of the tree that the fix must not follow.
_LEGACY_TREE = """
set -e
mkdir -p /work/jobs/legacy-job/plots /work/outside
chmod 777 /work/jobs/legacy-job
echo report > /work/jobs/legacy-job/report.md
echo plot > /work/jobs/legacy-job/plots/a.png
chown 1000:1000 /work/jobs/legacy-job/report.md /work/jobs/legacy-job/plots /work/jobs/legacy-job/plots/a.png
chmod 644 /work/jobs/legacy-job/report.md /work/jobs/legacy-job/plots/a.png
chmod 755 /work/jobs/legacy-job/plots
echo secret > /work/outside/secret
chmod 600 /work/outside/secret
ln -s ../../outside/secret /work/jobs/legacy-job/escape
"""


def test_the_root_one_shot_lets_the_web_write_into_and_delete_a_legacy_job(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
):
    """The non-root web deletes a job the old root web wrote, and writes into it
    for chat, once start has run. A re-run changes nothing."""
    _require_docker()
    try:
        built = _in_container(tmp_path, "root", _LEGACY_TREE)
        assert built.returncode == 0, built.stderr
        capfd.readouterr()

        assert stack.prepare_jobs_dir(tmp_path, stack.run_command, _SLIM_IMAGE) == 0
        assert "5 entries" in capfd.readouterr().out
        secret = _in_container(tmp_path / "outside", "1002:1001", "stat -c '%g %a' /work/secret")
        assert secret.returncode == 0, secret.stderr
        assert secret.stdout.strip() == "0 600"
        assert stack.prepare_jobs_dir(tmp_path, stack.run_command, _SLIM_IMAGE) == 0
        assert "0 entries" in capfd.readouterr().out

        outsider = _in_container(tmp_path / "jobs", "1003:1003", "touch /work/legacy-job/blocked")
        assert outsider.returncode != 0
        assert "Permission denied" in outsider.stderr

        # Mounted the way compose mounts it, since the checkout above it is the operator's.
        web = _in_container(
            tmp_path / "jobs",
            "1002:1001",
            "set -e\n"
            "test \"$(stat -c '%g' /work/legacy-job/escape)\" = 1001\n"
            "echo chat > /work/legacy-job/plots/chat.md\n"
            "echo more >> /work/legacy-job/report.md\n"
            "rm -rf /work/legacy-job\n"
            "test ! -e /work/legacy-job",
        )
        assert web.returncode == 0, web.stderr
    finally:
        _in_container(tmp_path, "root", "rm -rf /work/jobs /work/outside")


def test_image_tags_come_from_the_env_file(checkout: Path, monkeypatch: pytest.MonkeyPatch):
    (checkout / ".env").write_text(
        "OPENSCIENTIST_BASE_IMAGE=openscientist-base:staging\n"
        "OPENSCIENTIST_EXECUTOR_IMAGE=openscientist-executor:staging\n"
        "OPENSCIENTIST_AGENT_IMAGE=openscientist-agent:staging\n",
        encoding="utf-8",
    )
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 0

    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "e" * 64)
    assert stack.build_images(run, checkout) == 0
    tags = [argv[argv.index("-t") + 1] for argv, _ in calls if "-t" in argv]
    assert tags == [
        "openscientist-base:staging",
        "openscientist-executor:staging",
        "openscientist-agent:staging",
    ]
    env = stack.envfiles.file_values(checkout, "env")
    assert env["AGENT_IMAGE_DIGESTS"] == "sha256:" + "e" * 64
    assert env["EXECUTOR_IMAGE_DIGESTS"] == "sha256:" + "e" * 64


def test_image_tags_fall_back_to_latest_when_unset_or_empty(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
):
    (checkout / ".env").write_text(
        "OPENSCIENTIST_BASE_IMAGE=\nOPENSCIENTIST_EXECUTOR_IMAGE=\nOPENSCIENTIST_AGENT_IMAGE=\n",
        encoding="utf-8",
    )
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 0

    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "d" * 64)
    assert stack.build_images(run, checkout) == 0
    tags = [argv[argv.index("-t") + 1] for argv, _ in calls if "-t" in argv]
    assert tags == [
        "openscientist-base:latest",
        "openscientist-executor:latest",
        "openscientist-agent:latest",
    ]
    env = stack.envfiles.file_values(checkout, "env")
    assert env["AGENT_IMAGE_DIGESTS"] == "sha256:" + "d" * 64
    assert env["EXECUTOR_IMAGE_DIGESTS"] == "sha256:" + "d" * 64


def test_prod_tags_reach_every_build_and_no_latest_tag_remains(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
):
    """A second checkout on the host builds its images FROM its own base, so a
    staging build never replaces an image production runs."""
    (checkout / ".env").write_text(
        "OPENSCIENTIST_BASE_IMAGE=openscientist-base:prod\n"
        "OPENSCIENTIST_LAUNCHER_IMAGE=openscientist-launcher:prod\n"
        "OPENSCIENTIST_EXECUTOR_IMAGE=openscientist-executor:prod\n"
        "OPENSCIENTIST_AGENT_IMAGE=openscientist-agent:prod\n",
        encoding="utf-8",
    )
    argvs: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        argvs.append(argv)
        return 0

    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "c" * 64)
    assert stack.build_images(run, checkout) == 0
    base_build, *from_base = argvs
    assert base_build[:5] == ("docker", "build", "-f", "Dockerfile.base", "-t")
    assert [argv[:3] for argv in from_base] == [
        ("docker", "build", "-f"),
        ("docker", "build", "-f"),
        ("docker", "compose", "-f"),
    ]
    for argv in from_base:
        assert ("--build-arg", "BASE_IMAGE=openscientist-base:prod") in pairwise(argv), argv
    assert not [arg for argv in argvs for arg in argv if ":latest" in arg]


def test_start_stops_at_the_first_failing_build(checkout: Path, monkeypatch):
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 1 if len(calls) == 3 else 0

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: True)
    assert stack.start(checkout, run) == 1
    assert len(calls) == 3
    assert "up" not in calls[-1][0]


def test_start_stops_when_up_fails(checkout: Path, monkeypatch):
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 7 if "up" in argv else 0

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: True)
    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "a" * 64)
    assert stack.start(checkout, run) == 7
    assert len(calls) == 7


def test_start_fails_when_health_never_answers(checkout: Path, monkeypatch):
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 0

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: False)
    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "b" * 64)
    assert stack.start(checkout, run) == 1
    assert len(calls) == 7


def test_stop_runs_compose_down_and_propagates_the_exit_code(checkout: Path):
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 0

    assert stack.stop(checkout, run) == 0
    assert [argv for argv, _ in calls] == [
        ("docker", "compose", "-f", "docker-compose.yml", "down", "--remove-orphans")
    ]
    assert stack.stop(checkout, lambda argv, env: 3) == 3


def test_wait_for_health_polls_until_the_server_answers(checkout: Path):
    class HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert stack.wait_for_health(
            f"http://127.0.0.1:{server.server_address[1]}", timeout=5, interval=0.1
        )
    finally:
        server.shutdown()
        server.server_close()
    assert not stack.wait_for_health("http://127.0.0.1:1", timeout=1, interval=0.1)


def test_run_command_runs_with_exactly_the_environment_it_gets(checkout: Path):
    assert stack.run_command(("sh", "-c", 'test "$FOO" = bar'), {"FOO": "bar", "PATH": "/bin"}) == 0
    assert stack.run_command(("sh", "-c", 'test -z "$HOME"'), {"PATH": "/bin:/usr/bin"}) == 0
    assert stack.run_command(("true",), {"PATH": "/bin:/usr/bin"}) == 0
    assert stack.run_command(("false",), {"PATH": "/bin:/usr/bin"}) == 1


@pytest.mark.parametrize("failing_call", [1, 2, 4])
def test_build_images_stops_at_the_failing_build(checkout: Path, monkeypatch, failing_call: int):
    calls: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append(argv)
        return 3 if len(calls) == failing_call else 0

    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "f" * 64)
    assert stack.build_images(run, checkout) == 3
    assert len(calls) == failing_call


def test_commit_reports_the_short_head_sha(checkout: Path, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)
    assert re.fullmatch(r"[0-9a-f]{7,40}", stack._commit())


def _start_with(checkout: Path, monkeypatch, airgapped: str, count: int, accept: bool):
    """Run stack.start with the mirror count and the offer answer controlled.

    Returns the executed commands and the prompts the mirror offer showed.
    """
    (checkout / ".env").write_text(
        f"OPENSCIENTIST_PROVIDER=vllm\nOPENSCIENTIST_AIRGAPPED={airgapped}\n",
        encoding="utf-8",
    )
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []
    prompts: list[str] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 0

    def confirm(prompt: str) -> bool:
        prompts.append(prompt)
        return accept

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: True)
    monkeypatch.setattr(stack, "pubmed_mirror_count", lambda root: count)
    monkeypatch.setattr(stack, "_confirm", confirm)
    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "c" * 64)
    assert stack.start(checkout, run) == 0
    return calls, prompts


def _loaded(calls: list[tuple[tuple[str, ...], Mapping[str, str]]]) -> bool:
    return any("openscientist.pubmed_mirror" in " ".join(argv) for argv, _ in calls)


def test_mirror_offered_when_airgapped_and_empty(checkout: Path, monkeypatch):
    calls, prompts = _start_with(checkout, monkeypatch, airgapped="true", count=0, accept=False)
    # The offer is made but declined, so the load command never runs.
    assert prompts and prompts[0].startswith("Load the PubMed mirror")
    assert not _loaded(calls)


def test_mirror_loaded_when_the_offer_is_accepted(checkout: Path, monkeypatch):
    calls, prompts = _start_with(checkout, monkeypatch, airgapped="true", count=0, accept=True)
    assert prompts
    assert _loaded(calls)


def test_mirror_not_offered_when_airgapped_is_off(checkout: Path, monkeypatch):
    calls, prompts = _start_with(checkout, monkeypatch, airgapped="false", count=0, accept=True)
    assert prompts == []
    assert not _loaded(calls)


def test_mirror_not_offered_when_not_empty(checkout: Path, monkeypatch):
    calls, prompts = _start_with(checkout, monkeypatch, airgapped="true", count=7, accept=True)
    assert prompts == []
    assert not _loaded(calls)


def test_mirror_count_reads_the_psql_row_count(checkout: Path, monkeypatch):
    seen: list[tuple[str, ...]] = []

    class _Proc:
        returncode = 0
        stdout = "7\n"

    def fake_run(argv, *args, **kwargs):
        seen.append(argv)
        return _Proc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack.envfiles, "file_values", lambda root, file: {})
    assert stack.pubmed_mirror_count(checkout) == 7
    # Without a .env the default user and database are used for the psql login.
    assert seen[0][7:] == (
        "psql",
        "-U",
        "openscientist",
        "-d",
        "openscientist",
        "-tAc",
        "SELECT count(*) FROM pubmed_articles;",
    )


def test_mirror_count_is_none_when_the_row_count_is_unreadable(checkout: Path, monkeypatch):
    (checkout / ".env").write_text(
        "POSTGRES_USER=custuser\nPOSTGRES_DB=customdb\n", encoding="utf-8"
    )
    seen: list[tuple[str, ...]] = []

    class _FailedProc:
        returncode = 1
        stdout = "psql: connection refused"

    class _EmptyProc:
        returncode = 0
        stdout = ""

    def fake_run(argv, *args, **kwargs):
        seen.append(argv)
        return _FailedProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.pubmed_mirror_count(checkout) is None
    assert seen[0][7:12] == ("psql", "-U", "custuser", "-d", "customdb")
    # A failed psql prints nothing, and neither does a successful one that
    # prints no rows; both read as "cannot be read".
    monkeypatch.setattr(stack.subprocess, "run", lambda argv, *args, **kwargs: _EmptyProc())
    assert stack.pubmed_mirror_count(checkout) is None


def test_mirror_load_failure_is_not_fatal(checkout: Path, monkeypatch):
    (checkout / ".env").write_text(
        "OPENSCIENTIST_PROVIDER=vllm\nOPENSCIENTIST_AIRGAPPED=true\n", encoding="utf-8"
    )
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> int:
        calls.append((argv, env))
        return 9 if "openscientist.pubmed_mirror" in " ".join(argv) else 0

    monkeypatch.setattr(stack, "wait_for_health", lambda url, timeout=300.0, interval=3.0: True)
    monkeypatch.setattr(stack, "pubmed_mirror_count", lambda root: 0)
    monkeypatch.setattr(stack, "_confirm", lambda prompt: True)
    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "e" * 64)
    assert stack.start(checkout, run) == 0
    assert _loaded(calls)


def test_confirm_reads_the_yes_no_answer(monkeypatch):
    import click

    def fixed_prompt(value: str):
        def prompt(*args, **kwargs):
            return value

        return prompt

    for answer, expected in (("y", True), ("yes", True), ("n", False), ("", False)):
        monkeypatch.setattr(click, "prompt", fixed_prompt(answer))
        assert stack._confirm("Load the PubMed mirror now? (y/N) ") is expected


def test_prepare_update_dir_permissions(checkout: Path) -> None:
    commands: list[tuple[str, ...]] = []

    def run(command: tuple[str, ...], environment: Mapping[str, str]) -> int:
        commands.append(command)
        return 0

    assert stack.prepare_update_dir(checkout, run, "base-image") == 0
    assert (checkout / "update").is_dir()
    assert commands[0][:5] == ("docker", "run", "--rm", "--user", "root")
    assert f"{checkout.resolve() / 'update'}:/update" in commands[0]
    script = commands[0][-1]
    assert "chown 1002:1001 /update/request" in script
    assert "chmod 0755 /update /update/request" in script


@pytest.mark.parametrize("deploy", [False, True])
def test_update_directory_failure_prevents_stack_start(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    deploy: bool,
) -> None:
    commands: list[tuple[str, ...]] = []

    def run(command: tuple[str, ...], environment: Mapping[str, str]) -> int:
        commands.append(command)
        return 7 if f"{checkout.resolve() / 'update'}:/update" in command else 0

    monkeypatch.setattr(stack, "_image_id", lambda image: "sha256:" + "a" * 64)
    if deploy:
        assert stack.deploy(checkout, "v999.0.0", run) == 1
    else:
        assert stack.start(checkout, run) == 7
    assert "Preparing the update directory failed (exit 7)." in capsys.readouterr().out
    assert all(stack.WEB_SERVICE not in command for command in commands if "up" in command)
    assert f"{checkout.resolve() / 'update'}:/update" in commands[-1]


@pytest.mark.parametrize(
    "interactive, installed, accept",
    [(False, False, True), (True, True, True), (True, False, False), (True, False, True)],
)
def test_updater_install_offer(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    interactive: bool,
    installed: bool,
    accept: bool,
) -> None:
    from openscientist.cli import updater

    prompts: list[str] = []
    installs: list[Path] = []
    monkeypatch.setattr(stack.sys.stdin, "isatty", lambda: interactive)
    monkeypatch.setattr(updater, "installed", lambda root: installed)

    def confirm(prompt: str) -> bool:
        prompts.append(prompt)
        return accept

    def install(root: Path) -> int:
        installs.append(root)
        return 0

    monkeypatch.setattr(stack, "_confirm", confirm)
    monkeypatch.setattr(updater, "install", install)
    stack._offer_updater(checkout)
    assert bool(prompts) == (interactive and not installed)
    assert installs == ([checkout] if interactive and not installed and accept else [])
