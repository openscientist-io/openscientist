"""Host update requests and service installation."""

import plistlib
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from packaging.version import Version

from openscientist.cli import updater
from openscientist.releases import Release
from openscientist.update_handoff import Heartbeat, Phase, UpdateFolder, UpdateRequest, UpdateStatus

NOW = datetime(2026, 12, 2, tzinfo=UTC)


class Runner:
    def __init__(self, fail: tuple[str, ...] = ()) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail = fail

    def __call__(
        self, command: tuple[str, ...], root: Path, timeout: float, log: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(command)
        if log is not None:
            with log.open("a") as output:
                output.write("\n".join(f"line {number}" for number in range(50)) + "\n")
        return subprocess.CompletedProcess(command, int(command == self.fail), "main\n", "")


def folder(root: Path, tag: str = "v999.0.0", age: int = 0) -> UpdateFolder:
    handoff = UpdateFolder(root / "update")
    handoff.request_dir.mkdir(parents=True)
    handoff.create_request(UpdateRequest("request-1", tag, "admin", NOW - timedelta(seconds=age)))
    return handoff


def releases() -> list[Release]:
    return [Release("v999.0.0", Version("999.0.0"), False, "https://example.test/release")]


def test_handled_id_is_skipped(tmp_path: Path) -> None:
    handoff = folder(tmp_path)
    previous = UpdateStatus("request-1", "v999.0.0", Phase.STARTED, "Started", "", NOW)
    handoff.write_status(previous)
    runner = Runner()
    assert not updater.process_request(tmp_path, runner, releases, lambda: NOW, "/bin/uv")
    assert handoff.read_status() == previous
    assert runner.calls == []


@pytest.mark.parametrize(
    ("tag", "age", "message"),
    [
        ("v999.0.0", 121, "expired"),
        ("--bad", 0, "Invalid"),
        ("v998.0.0", 0, "published"),
        ("v0.0.0", 0, "downgrade"),
    ],
)
def test_refused_requests(tmp_path: Path, tag: str, age: int, message: str) -> None:
    handoff = folder(tmp_path, tag, age)
    runner = Runner()
    available = releases() + [Release("v0.0.0", Version("0.0.0"), False, "https://example.test")]
    assert not updater.process_request(tmp_path, runner, lambda: available, lambda: NOW, "/bin/uv")
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.FAILED
    assert message in status.message
    assert runner.calls == []


@pytest.mark.parametrize(
    "command",
    [("git", "fetch", "--tags", "--force", "origin"), ("git", "checkout", "--detach", "v999.0.0")],
)
def test_git_failure_stops_deploy(tmp_path: Path, command: tuple[str, ...]) -> None:
    handoff = folder(tmp_path)
    runner = Runner(command)
    assert not updater.process_request(tmp_path, runner, releases, lambda: NOW, "/bin/uv")
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.FAILED
    assert runner.calls[-1] == command
    assert all("deploy" not in call for call in runner.calls)


def test_deploy_failure_restores_ref_and_log_tail(tmp_path: Path) -> None:
    handoff = folder(tmp_path)
    runner = Runner(("/bin/uv", "run", "--locked", "openscientist", "deploy", "v999.0.0"))
    assert not updater.process_request(tmp_path, runner, releases, lambda: NOW, "/bin/uv")
    assert runner.calls[-1] == ("git", "checkout", "main")
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.FAILED
    assert status.log_tail.splitlines() == [f"line {number}" for number in range(10, 50)]
    assert handoff.read_request() is not None


def test_success_exits_loop(tmp_path: Path) -> None:
    handoff = folder(tmp_path)
    assert updater.run(tmp_path, Runner(), releases, lambda: NOW, uv="/bin/uv") == 0
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.SUCCEEDED
    assert handoff.read_heartbeat() == Heartbeat(updater.__version__, NOW)


def test_heartbeat_cadence(tmp_path: Path) -> None:
    handoff = UpdateFolder(tmp_path / "update")
    handoff.root.mkdir()
    elapsed = 0.0
    observed: list[datetime] = []

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        heartbeat = handoff.read_heartbeat()
        assert heartbeat is not None
        observed.append(heartbeat.beat_at)
        elapsed += seconds
        if elapsed > 65:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        updater.run(
            tmp_path,
            Runner(),
            releases,
            lambda: NOW + timedelta(seconds=elapsed),
            sleep,
            uv="/bin/uv",
        )
    assert observed[:12] == [NOW] * 12
    assert observed[12:] == [NOW + timedelta(seconds=60)] * 2


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_install_service(tmp_path: Path, platform: str) -> None:
    runner = Runner()
    assert (
        updater.install(
            tmp_path,
            runner,
            platform=platform,
            uv="/bin/uv",
            home=tmp_path,
            username="operator",
            user_id=1234,
            path="/bin:/usr/bin",
        )
        == 0
    )
    name = updater.service_name(tmp_path)
    if platform == "linux":
        source = tmp_path / "update" / f"{name}.service"
        text = source.read_text()
        assert f'WorkingDirectory="{tmp_path}"' in text
        assert 'ExecStart="/bin/uv" run --locked openscientist updater' in text
        assert "User=operator" in text
        assert "Restart=always\nRestartSec=5" in text
        assert 'Environment="PATH=/bin:/usr/bin"' in text
        assert runner.calls == [
            ("sudo", "install", "-m", "0644", str(source), f"/etc/systemd/system/{name}.service"),
            ("sudo", "systemctl", "daemon-reload"),
            ("sudo", "systemctl", "enable", "--now", f"{name}.service"),
        ]
    else:
        target = tmp_path / "Library" / "LaunchAgents" / f"{name}.plist"
        document = plistlib.loads(target.read_bytes())
        assert document["ProgramArguments"] == [
            "/bin/uv",
            "run",
            "--locked",
            "openscientist",
            "updater",
        ]
        assert document["WorkingDirectory"] == str(tmp_path)
        assert document["RunAtLoad"] and document["KeepAlive"]
        assert document["StandardOutPath"] == str(tmp_path / "update" / "updater.log")
        assert runner.calls == [
            ("launchctl", "print", f"gui/1234/{name}"),
            ("launchctl", "bootout", f"gui/1234/{name}"),
            ("launchctl", "bootstrap", "gui/1234", str(target)),
        ]


def test_checkout_service_names_are_distinct(tmp_path: Path) -> None:
    assert updater.service_name(tmp_path / "one") != updater.service_name(tmp_path / "two")


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_uninstall_service(tmp_path: Path, platform: str) -> None:
    runner = Runner()
    target = updater.service_path(tmp_path, platform, tmp_path)
    if platform == "darwin":
        target.parent.mkdir(parents=True)
        target.write_text("installed")
    assert (
        updater.install(
            tmp_path, runner, uninstall=True, platform=platform, home=tmp_path, user_id=1234
        )
        == 0
    )
    name = updater.service_name(tmp_path)
    if platform == "linux":
        assert runner.calls == [
            ("sudo", "systemctl", "disable", "--now", f"{name}.service"),
            ("sudo", "rm", "-f", str(target)),
            ("sudo", "systemctl", "daemon-reload"),
        ]
    else:
        assert runner.calls == [
            ("launchctl", "print", f"gui/1234/{name}"),
            ("launchctl", "bootout", f"gui/1234/{name}"),
        ]
        assert not target.exists()


def test_unsupported_service_platform(tmp_path: Path) -> None:
    runner = Runner()
    assert updater.install(tmp_path, runner, platform="win32") == 1
    assert runner.calls == []


def test_idle_iteration(tmp_path: Path) -> None:
    runner = Runner()
    assert not updater.process_request(tmp_path, runner, releases, lambda: NOW)
    assert runner.calls == []


def test_detached_head_is_recorded(tmp_path: Path) -> None:
    folder(tmp_path)
    runner = Runner(("git", "symbolic-ref", "-q", "--short", "HEAD"))
    assert updater.process_request(tmp_path, runner, releases, lambda: NOW, "/bin/uv")
    assert runner.calls[1] == ("git", "rev-parse", "HEAD")


def test_release_check_failure_is_reported(tmp_path: Path) -> None:
    from openscientist.releases import ReleaseCheckError

    handoff = folder(tmp_path)
    runner = Runner()

    def unavailable() -> list[Release]:
        raise ReleaseCheckError("Unavailable")

    assert not updater.process_request(tmp_path, runner, unavailable, lambda: NOW)
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.FAILED
    assert runner.calls == []


def test_deploy_timeout_restores_checkout(tmp_path: Path) -> None:
    handoff = folder(tmp_path)
    runner = Runner()

    def timeout_runner(
        command: tuple[str, ...], root: Path, timeout: float, log: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        if "deploy" in command:
            assert timeout == 1800
            raise subprocess.TimeoutExpired(command, timeout)
        assert timeout == 120
        return runner(command, root, timeout, log)

    assert not updater.process_request(tmp_path, timeout_runner, releases, lambda: NOW, "/bin/uv")
    assert runner.calls[-1] == ("git", "checkout", "main")
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.FAILED


def test_cli_install_and_uninstall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from openscientist.cli.app import app

    installs: list[tuple[Path, bool]] = []

    def install(root: Path, *, uninstall: bool = False) -> int:
        installs.append((root, uninstall))
        return 0

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(updater, "install", install)
    cli = CliRunner()
    assert cli.invoke(app, ["updater", "--install"]).exit_code == 0
    assert cli.invoke(app, ["updater", "--uninstall"]).exit_code == 0
    assert cli.invoke(app, ["updater", "--install", "--uninstall"]).exit_code != 0
    assert installs == [(tmp_path, False), (tmp_path, True)]


def test_timeout_kills_deploy_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal
    from unittest.mock import MagicMock

    (tmp_path / "update").mkdir()
    process = MagicMock()
    process.pid = 12345
    process.wait.side_effect = [subprocess.TimeoutExpired("deploy", 60), 0]
    context = MagicMock()
    context.__enter__.return_value = process
    popen = MagicMock(return_value=context)
    monkeypatch.setattr(updater.subprocess, "Popen", popen)
    times = iter([0.0, 0.0, 1800.0])
    monkeypatch.setattr(updater.time, "monotonic", lambda: next(times))
    killed: list[tuple[int, int]] = []

    def killpg(process_id: int, signal_number: int) -> None:
        killed.append((process_id, signal_number))

    monkeypatch.setattr(updater.os, "killpg", killpg)
    with pytest.raises(subprocess.TimeoutExpired):
        updater.run_command(("uv", "run"), tmp_path, 1800, tmp_path / "update" / "deploy.log")
    assert popen.call_args.kwargs["start_new_session"] is True
    assert killed == [(12345, signal.SIGKILL)]


@pytest.mark.parametrize("logged", [False, True])
def test_run_command_preserves_exit_and_output(tmp_path: Path, logged: bool) -> None:
    import sys

    log = tmp_path / "deploy.log" if logged else None
    command = (
        sys.executable,
        "-c",
        "import sys; print('deployment output'); print('deployment error', file=sys.stderr); sys.exit(7)",
    )
    result = updater.run_command(command, tmp_path, 10, log)
    assert result.returncode == 7
    if log is not None:
        assert set(log.read_text().splitlines()) == {"deployment output", "deployment error"}
    else:
        assert result.stdout == "deployment output\n"
        assert result.stderr == "deployment error\n"


def test_uv_path_resolves_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = tmp_path / "uv"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert updater.uv_path() == str(executable)


def test_missing_uv_refuses_deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handoff = folder(tmp_path)
    monkeypatch.setenv("PATH", "")
    runner = Runner()
    assert not updater.process_request(tmp_path, runner, releases, lambda: NOW)
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.FAILED
    assert status.message == "Could not check out the release."
    assert runner.calls == []


@pytest.mark.parametrize("returncode, output", [(1, ""), (0, " \n")])
def test_missing_checkout_ref_refuses_deployment(
    tmp_path: Path, returncode: int, output: str
) -> None:
    handoff = folder(tmp_path)
    commands: list[tuple[str, ...]] = []

    def run(
        command: tuple[str, ...], root: Path, timeout: float, log: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, returncode, output, "")

    assert not updater.process_request(tmp_path, run, releases, lambda: NOW, "/bin/uv")
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.FAILED
    assert status.message == "Could not record the current checkout."
    assert all(command[1] in ("symbolic-ref", "rev-parse") for command in commands)


@pytest.mark.parametrize("raises", [False, True])
def test_failed_restore_is_reported(tmp_path: Path, raises: bool) -> None:
    handoff = folder(tmp_path)
    runner = Runner(("/bin/uv", "run", "--locked", "openscientist", "deploy", "v999.0.0"))

    def run(
        command: tuple[str, ...], root: Path, timeout: float, log: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        if command == ("git", "checkout", "main"):
            if raises:
                raise OSError("Checkout unavailable")
            return subprocess.CompletedProcess(command, 1, "", "")
        return runner(command, root, timeout, log)

    assert not updater.process_request(tmp_path, run, releases, lambda: NOW, "/bin/uv")
    status = handoff.read_status()
    assert status is not None and status.phase == Phase.FAILED
    assert status.message == "The deployment failed. The previous checkout could not be restored."
    assert status.log_tail.splitlines() == [f"line {number}" for number in range(10, 50)]


def test_installed_service_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updater.sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert not updater.installed(tmp_path)
    target = updater.service_path(tmp_path, "darwin", tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("installed")
    assert updater.installed(tmp_path)
    assert not updater.installed(tmp_path / "other-checkout")
    monkeypatch.setattr(updater.sys, "platform", "win32")
    assert not updater.installed(tmp_path)


def test_failed_bootout_keeps_service_file(tmp_path: Path) -> None:
    target = updater.service_path(tmp_path, "darwin", tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("installed")
    command = ("launchctl", "bootout", f"gui/1234/{updater.service_name(tmp_path)}")
    runner = Runner(command)
    assert (
        updater.install(
            tmp_path, runner, uninstall=True, platform="darwin", home=tmp_path, user_id=1234
        )
        == 1
    )
    assert target.read_text() == "installed"
    assert runner.calls[-1] == command


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_install_adds_uv_directory_to_service_path(tmp_path: Path, platform: str) -> None:
    assert (
        updater.install(
            tmp_path,
            Runner(),
            platform=platform,
            uv="/opt/uv/bin/uv",
            home=tmp_path,
            user_id=1234,
            path="/usr/bin",
        )
        == 0
    )
    name = updater.service_name(tmp_path)
    if platform == "linux":
        source = tmp_path / "update" / f"{name}.service"
        assert 'Environment="PATH=/opt/uv/bin:/usr/bin"' in source.read_text()
    else:
        target = updater.service_path(tmp_path, platform, tmp_path)
        assert (
            plistlib.loads(target.read_bytes())["EnvironmentVariables"]["PATH"]
            == "/opt/uv/bin:/usr/bin"
        )


@pytest.mark.parametrize("failure", ["stderr", "empty", "oserror", "timeout"])
def test_service_management_failure_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    commands: list[tuple[str, ...]] = []

    def run(
        command: tuple[str, ...], root: Path, timeout: float, log: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if failure == "oserror":
            raise OSError("sudo unavailable")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(
            command, 7, "", "Permission denied" if failure == "stderr" else ""
        )

    result = updater.install(tmp_path, run, uninstall=True, platform="linux")
    assert result == (7 if failure in ("stderr", "empty") else 1)
    output = capsys.readouterr().out
    assert ("Permission denied" if failure == "stderr" else "Service management failed.") in output
    assert commands == [
        ("sudo", "systemctl", "disable", "--now", f"{updater.service_name(tmp_path)}.service")
    ]
