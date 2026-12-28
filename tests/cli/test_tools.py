"""The tools step: re-asks on a directory runs would misread, accepts a tools tree with Phenix."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from openscientist.cli import app as cli_app
from openscientist.cli.steps.tools import ToolsStep
from tests.cli.conftest import env_value

runner = CliRunner()


def _tools_tree(root: Path) -> Path:
    """A tools directory holding a minimal Phenix 2.x install: phenix/bin/phenix.about."""
    tree = root / "tools"
    (tree / "phenix" / "bin").mkdir(parents=True)
    (tree / "phenix" / "bin" / "phenix.about").write_text("Phenix 2.0", encoding="utf-8")
    return tree


def _head() -> list[str]:
    return [
        "1",
        "sk-test-123",
        "",  # CLAUDE_CODE_OAUTH_TOKEN
        "",  # OPENSCIENTIST_MODEL
        "",  # OPENSCIENTIST_BASE_URL
        "",  # PORT
        "",  # OPENSCIENTIST_BIND_ADDRESS
        "",  # POSTGRES_PORT
        "",  # OPENSCIENTIST_HARNESS
        "",  # OPENSCIENTIST_MAX_CONCURRENT_JOBS
        "",  # GOOGLE_CLIENT_ID
        "",  # GOOGLE_CLIENT_SECRET
        "",  # GITHUB_CLIENT_ID
        "",  # GITHUB_CLIENT_SECRET
        "",  # ORCID_CLIENT_ID
        "",  # ORCID_CLIENT_SECRET
        "",  # OIDC_ISSUER_URL
        "",  # OIDC_CLIENT_ID
        "",  # OIDC_CLIENT_SECRET
        "",  # OIDC_DISPLAY_NAME
        "true",  # OPENSCIENTIST_DEV_MODE
        "",  # BOOTSTRAP_ADMIN_EMAILS
        "",  # OPENSCIENTIST_AIRGAPPED
    ]


def test_tools_reasks_on_a_directory_that_does_not_exist(checkout: Path):
    valid = _tools_tree(checkout)
    lines = [
        *_head(),
        "/tmp/no-such-tools-directory",  # tools round one: no directory
        str(valid),  # tools round two: the real tools tree
    ]
    result = runner.invoke(cli_app.app, ["setup"], input="\n".join(lines) + "\n")
    assert result.exit_code == 0
    # The rejected first pass was re-asked. The second pass's valid tree is what
    # got saved.
    assert env_value(checkout, ".env", "OPENSCIENTIST_TOOLS_DIR") == str(valid)


def test_tools_accepts_a_tree_holding_a_phenix_install(checkout: Path):
    valid = _tools_tree(checkout)
    lines = [
        *_head(),
        str(valid),  # tools: the real tools tree
    ]
    # The input holds exactly one tools answer, so a re-ask would run out of
    # input and abort the run. The clean exit proves the first pass was
    # accepted without a re-ask.
    result = runner.invoke(cli_app.app, ["setup"], input="\n".join(lines) + "\n")
    assert result.exit_code == 0
    assert env_value(checkout, ".env", "OPENSCIENTIST_TOOLS_DIR") == str(valid)


@pytest.mark.parametrize("tools_dir", ["tools", "/opt/tools/../../etc"])
def test_validate_rejects_a_relative_or_traversing_path(tools_dir: str):
    errors = ToolsStep().validate({"OPENSCIENTIST_TOOLS_DIR": tools_dir})
    assert len(errors) == 1
    assert "OPENSCIENTIST_TOOLS_DIR" in errors[0]


def test_validate_rejects_a_phenix_directory_that_is_no_install(tmp_path: Path):
    (tmp_path / "phenix" / "bin").mkdir(parents=True)
    [error] = ToolsStep().validate({"OPENSCIENTIST_TOOLS_DIR": str(tmp_path)})
    assert "bin/phenix.about" in error


def test_validate_rejects_a_symlinked_tool(tmp_path: Path):
    """The launcher never mounts a symlinked tool, so a linked install would vanish from runs."""
    install = _tools_tree(tmp_path) / "phenix"
    tools = tmp_path / "linked-tools"
    tools.mkdir()
    (tools / "phenix").symlink_to(install)
    [error] = ToolsStep().validate({"OPENSCIENTIST_TOOLS_DIR": str(tools)})
    assert "phenix" in error
    assert "symlink" in error
