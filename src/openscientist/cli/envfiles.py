"""The three env files the wizard reads and writes."""

from __future__ import annotations

import os
import re
import secrets
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path

#: The wizard's file names and the examples they start from.
ENV_FILES = {"env": ".env", "db": ".env.db", "owner": ".env.owner"}
EXAMPLE_FILES = {"env": ".env.example", "db": ".env.db.example", "owner": ".env.owner.example"}

#: Secrets the wizard generates once and never replaces again.
GENERATED_SECRETS = {
    "POSTGRES_WEB_PASSWORD": "env",
    "POSTGRES_ADMIN_PASSWORD": "env",
    "OPENSCIENTIST_SECRET_KEY": "env",
    "LAUNCHER_INSTANCE_ID": "env",
    "POSTGRES_PASSWORD": "db",
    "POSTGRES_OWNER_PASSWORD": "owner",
}

# A value, then an optional whitespace-prefixed trailing comment.
_TRAILING_COMMENT = re.compile(r"^(.*?)(\s+#.*)?$")


def _file_path(root: Path, file: str) -> Path:
    return root / ENV_FILES[file]


def _baseline_lines(root: Path, file: str) -> list[str]:
    """The file's lines, starting from the example on a fresh checkout."""
    path = _file_path(root, file)
    source = path if path.is_file() else root / EXAMPLE_FILES[file]
    return source.read_text(encoding="utf-8").splitlines()


def _is_active(line: str, key: str) -> bool:
    """An uncommented KEY= line."""
    return re.match(rf"^{re.escape(key)}=", line) is not None


def _is_commented(line: str, key: str) -> bool:
    """A commented-out # KEY= line."""
    return re.match(rf"^\s*#\s*{re.escape(key)}=", line) is not None


def _rewritten_line(line: str, key: str, value: str) -> str:
    """The line rewritten for ``key``, keeping any trailing comment."""
    body = line.lstrip("#").lstrip()
    rest = body.split("=", 1)[1]
    match = _TRAILING_COMMENT.match(rest)
    trailing = match.group(2) if match and match.group(2) else ""
    return f"{key}={value}{trailing}"


#: The .env key holding the checkout's absolute host path.
HOST_PROJECT_DIR = "OPENSCIENTIST_HOST_PROJECT_DIR"
#: The .env key holding the host directory of the tools runs see at /opt/<name>.
TOOLS_DIR = "OPENSCIENTIST_TOOLS_DIR"
#: The checkout directory holding the tools when ``TOOLS_DIR`` is unset.
DEFAULT_TOOLS_DIR = "software"


def set_value(lines: list[str], key: str, value: str) -> list[str]:
    """Rewrite ``key``'s first active line and drop its later active duplicates,
    which would override it. A key with no active line un-comments its first
    commented example, and a key with neither is appended."""
    active = [index for index, line in enumerate(lines) if _is_active(line, key)]
    if active:
        target, duplicates = active[0], set(active[1:])
    else:
        target = next((index for index, line in enumerate(lines) if _is_commented(line, key)), -1)
        duplicates = set()
    if target < 0:
        return [*lines, f"{key}={value}"]
    return [
        _rewritten_line(line, key, value) if index == target else line
        for index, line in enumerate(lines)
        if index not in duplicates
    ]


def set_file_value(root: Path, file: str, key: str, value: str) -> None:
    """Rewrite one key of one env file on top of the baseline, atomically."""
    lines = set_value(_baseline_lines(root, file), key, value)
    write_file(_file_path(root, file), lines)


def record_host_project_dir(root: Path) -> None:
    """Record the checkout's absolute path in .env. Compose mounts the launcher's
    jobs directory from it at the same path, since Docker resolves bind sources
    on the host."""
    path = str(root.resolve())
    if file_values(root, "env").get(HOST_PROJECT_DIR) != path:
        set_file_value(root, "env", HOST_PROJECT_DIR, path)


#: The launcher keys older checkouts keep in .env.owner. Start moves a real
#: value into .env, so the stack's marker label and digest set survive.
LEGACY_OWNER_KEYS = ("LAUNCHER_INSTANCE_ID", "AGENT_IMAGE_DIGESTS", "EXECUTOR_IMAGE_DIGESTS")


def migrate_owner_launcher_keys(root: Path) -> None:
    """A real legacy launcher key in .env.owner that .env lacks moves to .env,
    and its line leaves .env.owner."""
    owner_path = _file_path(root, "owner")
    if not owner_path.is_file():
        return
    owner_lines = owner_path.read_text(encoding="utf-8").splitlines()
    owner_values = parse_values(owner_lines)
    env_values = file_values(root, "env")
    moved = {
        key: value
        for key in LEGACY_OWNER_KEYS
        if (value := owner_values.get(key)) and not env_values.get(key)
    }
    if not moved:
        return
    for key, value in moved.items():
        set_file_value(root, "env", key, value)
    write_file(
        owner_path,
        [line for line in owner_lines if not any(_is_active(line, key) for key in moved)],
    )


#: Keys a pre-split .env held under the names the code read then.
LEGACY_RENAMES = {
    "CLAUDE_PROVIDER": "OPENSCIENTIST_PROVIDER",
    "ANTHROPIC_MODEL": "OPENSCIENTIST_MODEL",
}
#: Keys a pre-split .env held that the stack no longer reads from it. Compose
#: builds the web's database URLs, and the old ones carry the superuser password.
LEGACY_DROPPED = (
    "DATABASE_URL",
    "ADMIN_DATABASE_URL",
    "DATA_DIR",
    "JOBS_DIR",
    "CLEAN_STORAGE",
    "CLEAN_PLOTS",
    "TOKEN_ENCRYPTION_KEY",
    "SKILLS_ENABLED",
    "ALLOW_SKILLS_TOGGLE",
    "ORCID_API_BASE",
)


def split_legacy_env(root: Path) -> list[str]:
    """Split a .env from before .env.db and .env.owner existed into the three files.

    The superuser password moves to .env.db unchanged, because the existing
    volume accepts no other, and only the secrets that did not exist yet are
    generated. Returns what changed, by key name only, and nothing for any
    other layout."""
    env_path = _file_path(root, "env")
    if not env_path.is_file() or any(_file_path(root, f).exists() for f in ("db", "owner")):
        return []
    original = env_path.read_text(encoding="utf-8")
    lines = original.splitlines()
    values = parse_values(lines)
    if not values.get("POSTGRES_PASSWORD"):
        return []
    backup = root / f"{ENV_FILES['env']}.pre-split-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    _write_text(backup, original)

    present = assigned_keys(lines)
    moved = {key: file for key, file in GENERATED_SECRETS.items() if file != "env"}
    kept: list[str] = []
    renamed: list[str] = []
    dropped: list[str] = []
    for line in lines:
        key = next((assigned for assigned, _ in _assignments([line])), None)
        if key in moved:
            continue
        if key in LEGACY_DROPPED or (key in LEGACY_RENAMES and LEGACY_RENAMES[key] in present):
            dropped.append(key)
            continue
        if key in LEGACY_RENAMES:
            line = _rewritten_line(line, LEGACY_RENAMES[key], values.get(key, ""))
            renamed.append(f"{key} to {LEGACY_RENAMES[key]}")
        kept.append(line)
    copy_app_url = bool(values.get("APP_URL")) and not values.get("OPENSCIENTIST_BASE_URL")
    if copy_app_url:
        kept = set_value(kept, "OPENSCIENTIST_BASE_URL", values["APP_URL"])
    carried = {key: file for key, file in moved.items() if values.get(key)}
    for key, file in carried.items():
        set_file_value(root, file, key, values[key])
    write_file(env_path, kept)
    generated = [
        key
        for key, file in GENERATED_SECRETS.items()
        if not _is_real_secret(root, file, key, values.get(key, ""))
    ]
    write_env_files(root, {})

    changes = [f"Split .env into .env, .env.db and .env.owner. The original is {backup.name}."]
    changes += [f"Moved {key} to {ENV_FILES[file]}." for key, file in carried.items()]
    changes += [f"Renamed {pair}." for pair in renamed]
    if copy_app_url:
        changes.append("Copied APP_URL to OPENSCIENTIST_BASE_URL.")
    if dropped:
        changes.append(f"Removed {', '.join(dropped)}, which the stack no longer reads from .env.")
    if generated:
        changes.append(f"Generated {', '.join(generated)}.")
    return changes


def _assignments(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Every uncommented KEY=VALUE pair in order, empty values included, with trailing comments dropped."""
    for line in lines:
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, _, rest = line.partition("=")
        match = _TRAILING_COMMENT.match(rest)
        if key.strip():
            yield key.strip(), (match.group(1) if match else rest).strip()


def parse_values(lines: Iterable[str]) -> dict[str, str]:
    """Uncommented KEY=VALUE pairs, last one wins, with trailing comments dropped."""
    return {key: value for key, value in _assignments(lines) if value}


def assigned_keys(lines: Iterable[str]) -> set[str]:
    """Every key with an uncommented assignment, an empty ``KEY=`` included."""
    return {key for key, _ in _assignments(lines)}


def write_file(path: Path, lines: list[str]) -> None:
    """Write the file atomically with owner-only permissions."""
    _write_text(path, "\n".join(lines).rstrip() + "\n")


def _write_text(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _generate_secret(key: str) -> str:
    if key == "OPENSCIENTIST_SECRET_KEY":
        return secrets.token_hex(32)
    if key == "LAUNCHER_INSTANCE_ID":
        # A label value, not a credential: short and readable.
        return secrets.token_hex(6)
    return secrets.token_urlsafe(32)


def file_values(root: Path, file: str) -> dict[str, str]:
    """The current values of one file, from the example when it does not exist yet."""
    return parse_values(_baseline_lines(root, file))


def current_values(root: Path) -> dict[str, str]:
    """The values of the env files that exist, db and owner first so the web's file wins on a clash."""
    values: dict[str, str] = {}
    for file in ("db", "owner", "env"):
        path = _file_path(root, file)
        if path.is_file():
            values.update(parse_values(path.read_text(encoding="utf-8").splitlines()))
    return values


def docker_env(root: Path, overlay: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a docker or compose command run in ``root``.

    It is this process's environment without any key one of the three env
    files defines, then ``overlay``. Compose prefers a variable from its
    environment over .env when it fills the compose file, so a value the CLI
    wrote to the files during this run reaches the containers only when no
    copy of the key comes along. The files are read at each call for that
    reason, and a value set for such a key in the shell is dropped too.
    """
    defined: set[str] = set()
    for file in ENV_FILES:
        path = _file_path(root, file)
        if path.is_file():
            defined.update(assigned_keys(path.read_text(encoding="utf-8").splitlines()))
    env = {key: value for key, value in os.environ.items() if key not in defined}
    env.update(overlay or {})
    return env


def _example_value(root: Path, file: str, key: str) -> str:
    example = root / EXAMPLE_FILES[file]
    if not example.is_file():
        return ""
    return parse_values(example.read_text(encoding="utf-8").splitlines()).get(key, "")


def _is_real_secret(root: Path, file: str, key: str, value: str) -> bool:
    """Set, and not the example's placeholder, which a hand-copied file still carries."""
    return bool(value) and value != _example_value(root, file, key)


def _current_secret(root: Path, file: str, key: str) -> str:
    """The value of a generated secret, in its file, or in .env.owner where
    older checkouts keep the launcher's marker label."""
    for name in dict.fromkeys((file, "owner")):
        value = file_values(root, name).get(key, "")
        if value:
            return value
    return ""


def write_env_files(root: Path, answers: Mapping[str, Mapping[str, str]]) -> None:
    """Write the three env files, generating the missing secrets once."""
    for file in ("env", "db", "owner"):
        existed = _file_path(root, file).is_file()
        values = dict(answers.get(file, {}))
        for key, target in GENERATED_SECRETS.items():
            if target != file:
                continue
            current = _current_secret(root, file, key)
            if existed and _is_real_secret(root, file, key, current):
                values[key] = current
            else:
                values[key] = _generate_secret(key)
        write_file(_file_path(root, file), build_content(root, file, values))


def build_content(root: Path, file: str, values: Mapping[str, str]) -> list[str]:
    """The file's lines after applying ``values`` on top of the baseline."""
    lines = _baseline_lines(root, file)
    for key, value in values.items():
        lines = set_value(lines, key, value)
    return lines


def is_configured(root: Path) -> bool:
    """A checkout is configured when the three files hold the five secrets and a provider."""
    for file in ENV_FILES:
        if not _file_path(root, file).is_file():
            return False
    for file in ENV_FILES:
        present = parse_values(_file_path(root, file).read_text(encoding="utf-8").splitlines())
        for key, target in GENERATED_SECRETS.items():
            if target == file and not _is_real_secret(root, file, key, present.get(key, "")):
                return False
    values: dict[str, str] = {}
    for file in ENV_FILES:
        values.update(parse_values(_file_path(root, file).read_text(encoding="utf-8").splitlines()))
    return bool(values.get("OPENSCIENTIST_PROVIDER"))
