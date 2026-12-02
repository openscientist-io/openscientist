"""Host-side updates and service installation."""

from __future__ import annotations

import getpass
import hashlib
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from packaging.version import Version
from rich.console import Console

from openscientist.releases import Release, ReleaseCheckError, fetch_releases_sync
from openscientist.update_handoff import (
    HEARTBEAT_SECONDS,
    LOG_TAIL_LINES,
    POLL_SECONDS,
    REQUEST_ACK_SECONDS,
    Heartbeat,
    Phase,
    UpdateFolder,
    UpdateStatus,
)
from openscientist.version import __version__

console = Console()
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")


class CommandRunner(Protocol):
    def __call__(
        self, command: tuple[str, ...], root: Path, timeout: float, log: Path | None = None
    ) -> subprocess.CompletedProcess[str]: ...


def now() -> datetime:
    return datetime.now(UTC)


def run_command(
    command: tuple[str, ...], root: Path, timeout: float, log: Path | None = None
) -> subprocess.CompletedProcess[str]:
    if log is None:
        return subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=timeout)
    with log.open("a") as output:
        with subprocess.Popen(
            command, cwd=root, stdout=output, stderr=subprocess.STDOUT, start_new_session=True
        ) as process:
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    code = process.wait(timeout=min(HEARTBEAT_SECONDS, remaining))
                    return subprocess.CompletedProcess(command, code, "", "")
                except subprocess.TimeoutExpired:
                    UpdateFolder(root / "update").write_heartbeat(Heartbeat(__version__, now()))


def uv_path() -> str:
    executable = shutil.which("uv")
    if executable is None:
        raise OSError("uv is not on PATH.")
    return str(Path(executable).absolute())


def process_request(
    root: Path,
    runner: CommandRunner = run_command,
    fetch_releases: Callable[[], list[Release]] = fetch_releases_sync,
    clock: Callable[[], datetime] = now,
    uv: str | None = None,
) -> bool:
    folder = UpdateFolder(root / "update")
    request = folder.read_request()
    status = folder.read_status()
    if request is None or (status is not None and status.request_id == request.id):
        return False

    def record(phase: Phase, message: str, log_tail: str = "") -> None:
        folder.write_status(
            UpdateStatus(request.id, request.tag, phase, message, log_tail, clock())
        )

    if (clock() - request.requested_at).total_seconds() > REQUEST_ACK_SECONDS:
        record(Phase.FAILED, "The update request expired.")
        return False
    record(Phase.STARTED, "Checking the release.")
    if _TAG.fullmatch(request.tag) is None:
        record(Phase.FAILED, "Invalid release tag.")
        return False
    try:
        release = next(
            (release for release in fetch_releases() if release.tag == request.tag), None
        )
    except ReleaseCheckError:
        record(Phase.FAILED, "Could not check published releases.")
        return False
    if release is None:
        record(Phase.FAILED, "The tag is not a published release.")
        return False
    if release.version < Version(__version__):
        record(Phase.FAILED, "A downgrade is not allowed.")
        return False
    try:
        executable = uv or uv_path()
        previous = runner(("git", "symbolic-ref", "-q", "--short", "HEAD"), root, 120)
        if previous.returncode:
            previous = runner(("git", "rev-parse", "HEAD"), root, 120)
        if previous.returncode or not previous.stdout.strip():
            record(Phase.FAILED, "Could not record the current checkout.")
            return False
        previous_ref = previous.stdout.strip()
        for command in (
            ("git", "fetch", "--tags", "--force", "origin"),
            ("git", "checkout", "--detach", request.tag),
        ):
            if runner(command, root, 120).returncode:
                record(Phase.FAILED, "Could not check out the release.")
                return False
    except (OSError, subprocess.SubprocessError):
        record(Phase.FAILED, "Could not check out the release.")
        return False
    record(Phase.DEPLOYING, "Deploying the release.")
    try:
        result = runner(
            (executable, "run", "--locked", "openscientist", "deploy", request.tag),
            root,
            1800,
            folder.log_path,
        )
        succeeded = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        succeeded = False
    if succeeded:
        record(Phase.SUCCEEDED, "The update succeeded.")
        return True
    try:
        restored = runner(("git", "checkout", previous_ref), root, 120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        restored = False
    try:
        with folder.log_path.open(errors="replace") as output:
            log_tail = "".join(deque(output, maxlen=LOG_TAIL_LINES))
    except OSError:
        log_tail = ""
    message = "The deployment failed."
    if not restored:
        message += " The previous checkout could not be restored."
    record(Phase.FAILED, message, log_tail)
    return False


def run(
    root: Path,
    runner: CommandRunner = run_command,
    fetch_releases: Callable[[], list[Release]] = fetch_releases_sync,
    clock: Callable[[], datetime] = now,
    sleep: Callable[[float], None] = time.sleep,
    *,
    uv: str | None = None,
) -> int:
    folder = UpdateFolder(root / "update")
    folder.root.mkdir(exist_ok=True)
    last_heartbeat: datetime | None = None
    while True:
        current = clock()
        if (
            last_heartbeat is None
            or (current - last_heartbeat).total_seconds() >= HEARTBEAT_SECONDS
        ):
            folder.write_heartbeat(Heartbeat(__version__, current))
            last_heartbeat = current
        if process_request(root, runner, fetch_releases, clock, uv):
            return 0
        sleep(POLL_SECONDS)


def service_name(root: Path) -> str:
    digest = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()[:16]
    return f"openscientist-updater-{digest}"


def service_path(root: Path, platform: str, home: Path) -> Path:
    name = service_name(root)
    if platform == "linux":
        return Path("/etc/systemd/system") / f"{name}.service"
    return home / "Library" / "LaunchAgents" / f"{name}.plist"


def installed(root: Path) -> bool:
    return (
        sys.platform in ("linux", "darwin")
        and service_path(root, sys.platform, Path.home()).exists()
    )


def _systemd_quote(value: str) -> str:
    return (
        '"'
        + value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        + '"'
    )


def install(
    root: Path,
    runner: CommandRunner = run_command,
    *,
    uninstall: bool = False,
    platform: str = sys.platform,
    uv: str | None = None,
    home: Path | None = None,
    username: str | None = None,
    user_id: int | None = None,
    path: str | None = None,
) -> int:
    if platform not in ("linux", "darwin"):
        console.print("The updater supports Linux and macOS only.")
        return 1
    root = root.resolve()
    target = service_path(root, platform, home or Path.home())
    name = service_name(root)
    console.print(f"{'Remove' if uninstall else 'Install'} the updater service at {target}.")
    if platform == "linux":
        console.print("Service management requires sudo.")
    try:
        commands: list[tuple[str, ...]]
        if uninstall:
            if platform == "linux":
                commands = [
                    ("sudo", "systemctl", "disable", "--now", f"{name}.service"),
                    ("sudo", "rm", "-f", str(target)),
                    ("sudo", "systemctl", "daemon-reload"),
                ]
            else:
                domain = f"gui/{os.getuid() if user_id is None else user_id}"
                if runner(("launchctl", "print", f"{domain}/{name}"), root, 120).returncode == 0:
                    if runner(("launchctl", "bootout", f"{domain}/{name}"), root, 120).returncode:
                        return 1
                target.unlink(missing_ok=True)
                return 0
        else:
            executable = uv or uv_path()
            environment_path = (
                path if path is not None else os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
            )
            if str(Path(executable).parent) not in environment_path.split(os.pathsep):
                environment_path = str(Path(executable).parent) + os.pathsep + environment_path
            folder = root / "update"
            folder.mkdir(exist_ok=True)
            if platform == "linux":
                source = folder / f"{name}.service"
                source.write_text(
                    "[Unit]\nDescription=OpenScientist updater\nAfter=network-online.target docker.service\n"
                    "Wants=network-online.target\n\n[Service]\n"
                    f"User={username or getpass.getuser()}\n"
                    f"WorkingDirectory={_systemd_quote(str(root))}\n"
                    f"ExecStart={_systemd_quote(executable)} run --locked openscientist updater\n"
                    f"Environment={_systemd_quote('PATH=' + environment_path)}\n"
                    "Restart=always\nRestartSec=5\n\n[Install]\nWantedBy=multi-user.target\n"
                )
                commands = [
                    ("sudo", "install", "-m", "0644", str(source), str(target)),
                    ("sudo", "systemctl", "daemon-reload"),
                    ("sudo", "systemctl", "enable", "--now", f"{name}.service"),
                ]
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(
                    plistlib.dumps(
                        {
                            "Label": name,
                            "ProgramArguments": [
                                executable,
                                "run",
                                "--locked",
                                "openscientist",
                                "updater",
                            ],
                            "WorkingDirectory": str(root),
                            "RunAtLoad": True,
                            "KeepAlive": True,
                            "EnvironmentVariables": {"PATH": environment_path},
                            "StandardOutPath": str(folder / "updater.log"),
                            "StandardErrorPath": str(folder / "updater.log"),
                        }
                    )
                )
                domain = f"gui/{os.getuid() if user_id is None else user_id}"
                commands = []
                if runner(("launchctl", "print", f"{domain}/{name}"), root, 120).returncode == 0:
                    commands.append(("launchctl", "bootout", f"{domain}/{name}"))
                commands.append(("launchctl", "bootstrap", domain, str(target)))
        for command in commands:
            result = runner(command, root, 120)
            if result.returncode:
                console.print(result.stderr or "Service management failed.")
                return result.returncode
    except (OSError, subprocess.SubprocessError) as error:
        console.print(f"Service management failed. {error}")
        return 1
    return 0
