"""The optional tools directory, whose subdirectories every run sees read-only at /opt/<name>."""

from __future__ import annotations

from pathlib import Path

from openscientist.cli.envfiles import DEFAULT_TOOLS_DIR, TOOLS_DIR
from openscientist.cli.step import Question, Step
from openscientist.settings import phenix_installation_ok


class ToolsStep(Step):
    key = "tools"
    title = "Tools"

    def questions(self, answers: dict[str, str]) -> list[Question]:
        return [
            Question.for_env(
                key="tools.dir",
                env=TOOLS_DIR,
                file="env",
                kind="path",
                help=(
                    "optional. host directory whose subdirectories every run sees read-only "
                    "at /opt/<name>, such as a Phenix 2.x install named phenix. "
                    f"Defaults to {DEFAULT_TOOLS_DIR}/ in the checkout"
                ),
            )
        ]

    def validate(self, values: dict[str, str]) -> list[str]:
        tools_dir = values.get(TOOLS_DIR, "")
        if not tools_dir:
            return []
        if not tools_dir.startswith("/"):
            return [
                f"{TOOLS_DIR} must be an absolute path (starting with '/'), got: {tools_dir!r}."
            ]
        if ".." in tools_dir:
            return [f"{TOOLS_DIR} must not contain path traversal (..): {tools_dir!r}."]
        root = Path(tools_dir)
        if not root.is_dir():
            return [f"{TOOLS_DIR}={tools_dir!r} is not a directory."]
        linked = sorted(entry.name for entry in root.iterdir() if entry.is_symlink())
        if linked:
            return [
                f"{', '.join(linked)} in {tools_dir} are symlinks, which runs never see. "
                "Move or copy each install into the directory instead."
            ]
        phenix = root / "phenix"
        if phenix.is_dir() and not phenix_installation_ok(str(phenix)):
            return [
                f"{phenix} is not a Phenix 2.x install (missing bin/phenix.about), "
                "and runs would see it as Phenix."
            ]
        return []

    def declared_envs(self) -> frozenset[str]:
        return frozenset({TOOLS_DIR})
