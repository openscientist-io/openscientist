"""Setup re-runs: switching between alternative answers, clearing saved values, host paths."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from openscientist.cli import app as cli_app
from openscientist.cli import envfiles, livecheck
from openscientist.providers.base import LiveCheckResult
from openscientist.settings import AirgapSettings, DevSettings
from tests.cli.conftest import env_value, wizard_input, wizard_tail

runner = CliRunner()

FOUNDRY_URL = "https://res.services.ai.azure.com/anthropic"
#: Enter on each of Foundry's five optional Azure billing settings.
NO_BILLING = [""] * 5


def _setup(answers: str) -> str:
    result = runner.invoke(cli_app.app, ["setup"], input=answers)
    assert result.exit_code == 0, result.output
    return result.output


def _rerun(provider_answers: list[str], tail: list[str] | None = None) -> str:
    """A re-run: the provider choice is already saved, so the provider's own
    questions come first, then the later steps, at their saved values unless given."""
    lines = [*provider_answers, *(tail if tail is not None else [""] * len(wizard_tail()))]
    return _setup("\n".join(lines) + "\n")


def _assigned(checkout: Path, key: str) -> bool:
    """Whether .env holds an uncommented assignment of ``key``, empty or not."""
    lines = (checkout / ".env").read_text(encoding="utf-8").splitlines()
    return any(line.startswith(f"{key}=") for line in lines)


def test_switching_foundry_from_resource_to_url_keeps_only_the_url(checkout: Path, monkeypatch):
    _setup(wizard_input("5", ["res", "", "key", "", *NO_BILLING, "n"]))
    _rerun(["", FOUNDRY_URL, "", "", *NO_BILLING, "n"])
    assert env_value(checkout, ".env", "ANTHROPIC_FOUNDRY_RESOURCE") == ""
    assert _assigned(checkout, "ANTHROPIC_FOUNDRY_RESOURCE")
    assert env_value(checkout, ".env", "ANTHROPIC_FOUNDRY_BASE_URL") == FOUNDRY_URL
    # A resource still exported in the shell never reaches compose over the cleared one.
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_RESOURCE", "res")
    assert "ANTHROPIC_FOUNDRY_RESOURCE" not in envfiles.docker_env(checkout)


def test_switching_foundry_from_url_to_resource_keeps_only_the_resource(checkout: Path):
    _setup(wizard_input("5", ["", FOUNDRY_URL, "key", "", *NO_BILLING, "n"]))
    _rerun(["res", "", "", "", *NO_BILLING, "n"])
    assert env_value(checkout, ".env", "ANTHROPIC_FOUNDRY_RESOURCE") == "res"
    assert env_value(checkout, ".env", "ANTHROPIC_FOUNDRY_BASE_URL") == ""


def test_switching_anthropic_from_api_key_to_oauth_token_keeps_only_the_token(checkout: Path):
    _setup(wizard_input("1", ["sk-test", "", ""]))
    _rerun(["", "oauth-token", ""])
    assert env_value(checkout, ".env", "ANTHROPIC_API_KEY") == ""
    assert env_value(checkout, ".env", "CLAUDE_CODE_OAUTH_TOKEN") == "oauth-token"


def test_a_fix_round_switches_against_the_answers_it_started_from(checkout: Path, monkeypatch):
    _setup(wizard_input("1", ["sk-test", "", ""]))
    monkeypatch.setattr(
        livecheck,
        "perform_live_check",
        lambda provider_id, answers: LiveCheckResult(ok=False, detail="refused"),
    )
    # Round one switches to a token and fixes. Round two types the key back and
    # keeps the token with Enter, then saves anyway.
    _rerun(["", "bad-oauth", "", "f", "sk-test", "", "", "s"])
    assert env_value(checkout, ".env", "ANTHROPIC_API_KEY") == "sk-test"
    assert env_value(checkout, ".env", "CLAUDE_CODE_OAUTH_TOKEN") == ""


def test_switching_bedrock_from_a_profile_to_access_keys_keeps_the_keys_and_the_bearer_token(
    checkout: Path,
):
    model = "us.anthropic.claude-sonnet-5-5-v2:0"
    _setup(wizard_input("4", ["us-east-1", "", "", "dev", "bearer", model]))
    _rerun(["", "AKIATEST", "secret", "", "", ""])
    assert env_value(checkout, ".env", "AWS_PROFILE") == ""
    assert env_value(checkout, ".env", "AWS_ACCESS_KEY_ID") == "AKIATEST"
    assert env_value(checkout, ".env", "AWS_SECRET_ACCESS_KEY") == "secret"
    assert env_value(checkout, ".env", "AWS_BEARER_TOKEN_BEDROCK") == "bearer"


def test_switching_openai_from_api_key_to_chatgpt_login_keeps_only_the_login(
    checkout: Path, tmp_path: Path
):
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    _setup(wizard_input("6", ["sk-openai", "", ""]))
    _rerun(["", str(auth), ""])
    assert env_value(checkout, ".env", "OPENAI_API_KEY") == ""
    assert env_value(checkout, ".env", "CODEX_AUTH_FILE") == str(auth)


def test_switching_openai_from_chatgpt_login_to_api_key_clears_the_login_for_compose(
    checkout: Path, tmp_path: Path, monkeypatch
):
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    _setup(wizard_input("6", ["", str(auth), ""]))
    _rerun(["sk-openai", "", ""])
    assert env_value(checkout, ".env", "CODEX_AUTH_FILE") == ""
    assert _assigned(checkout, "CODEX_AUTH_FILE")
    monkeypatch.setenv("CODEX_AUTH_FILE", str(auth))
    assert "CODEX_AUTH_FILE" not in envfiles.docker_env(checkout)


def _tools_dir(tmp_path: Path) -> Path:
    tools = tmp_path / "tools"
    (tools / "phenix" / "bin").mkdir(parents=True)
    (tools / "phenix" / "bin" / "phenix.about").write_text("")
    return tools


def test_a_dash_clears_saved_text_path_and_secret_answers(
    checkout: Path, tmp_path: Path, monkeypatch
):
    tools = _tools_dir(tmp_path)
    tail = wizard_tail()
    tail[6], tail[7] = "google-id", "google-secret"  # GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET
    tail[19] = str(tools)  # OPENSCIENTIST_TOOLS_DIR
    _setup("\n".join(["5", "res", "", "key", "claude-x", *NO_BILLING, "n", *tail]) + "\n")
    assert env_value(checkout, ".env", "GOOGLE_CLIENT_SECRET") == "google-secret"

    rerun_tail = [""] * len(tail)
    rerun_tail[6], rerun_tail[7], rerun_tail[19] = "-", "-", "-"
    _rerun(["", "", "", "-", *NO_BILLING, "n"], rerun_tail)

    saved = envfiles.current_values(checkout)
    for key in (
        "OPENSCIENTIST_MODEL",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "OPENSCIENTIST_TOOLS_DIR",
    ):
        assert key not in saved, key
        assert _assigned(checkout, key), key
    # A tools directory still exported in the shell never reaches compose over the cleared one.
    monkeypatch.setenv("OPENSCIENTIST_TOOLS_DIR", str(tools))
    assert "OPENSCIENTIST_TOOLS_DIR" not in envfiles.docker_env(checkout)


def test_a_dash_on_a_setting_with_a_default_restores_the_default(checkout: Path, monkeypatch):
    tail = wizard_tail()
    tail[0] = "http://127.0.0.1:9000"  # OPENSCIENTIST_BASE_URL
    tail[6], tail[7] = "google-id", "google-secret"  # GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET
    _setup("\n".join(["5", "res", "", "key", "claude-x", *NO_BILLING, "n", *tail]) + "\n")
    assert env_value(checkout, ".env", "OPENSCIENTIST_DEV_MODE") == "true"

    rerun_tail = [""] * len(tail)
    rerun_tail[0], rerun_tail[16], rerun_tail[18] = "-", "-", "-"
    _rerun(["", "", "", "", *NO_BILLING, "n"], rerun_tail)

    assert env_value(checkout, ".env", "OPENSCIENTIST_BASE_URL") == "http://localhost:8080"
    for key in ("OPENSCIENTIST_DEV_MODE", "OPENSCIENTIST_AIRGAPPED"):
        monkeypatch.delenv(key, raising=False)
    assert DevSettings().dev_mode is False
    assert AirgapSettings().enabled is False


def test_both_foundry_endpoints_saved_are_rejected_until_one_is_cleared(checkout: Path):
    _setup(wizard_input("5", ["res", "", "key", "", *NO_BILLING, "n"]))
    envfiles.set_file_value(checkout, "env", "ANTHROPIC_FOUNDRY_BASE_URL", FOUNDRY_URL)
    # Enter keeps both and is refused, then a dash clears the resource.
    output = _rerun(["", "", "", "", *NO_BILLING, "-", "", "", "", *NO_BILLING, "n"])
    assert "ANTHROPIC_FOUNDRY_RESOURCE" in output
    assert "Those answers do not validate" in output
    assert env_value(checkout, ".env", "ANTHROPIC_FOUNDRY_RESOURCE") == ""
    assert env_value(checkout, ".env", "ANTHROPIC_FOUNDRY_BASE_URL") == FOUNDRY_URL


def _vertex_env(checkout: Path, credentials: str, host_file: str | None) -> None:
    """A saved Vertex setup as an earlier wizard or a hand edit left it."""
    _setup(wizard_input("1", ["sk-test", "", ""]))
    for key, value in {
        "OPENSCIENTIST_PROVIDER": "vertex",
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_VERTEX_PROJECT_ID": "proj",
        "GOOGLE_APPLICATION_CREDENTIALS": credentials,
        "GCP_BILLING_ACCOUNT_ID": "AAAAAA-BBBBBB-CCCCCC",
        "CLOUD_ML_REGION": "us-east5",
    }.items():
        envfiles.set_file_value(checkout, "env", key, value)
    if host_file is not None:
        envfiles.set_file_value(checkout, "env", "GCP_CREDENTIALS_FILE", host_file)


@pytest.fixture
def service_account(tmp_path: Path) -> Path:
    path = tmp_path / "sa.json"
    path.write_text("{}")
    return path


def test_vertex_asks_the_host_path_compose_mounts(checkout: Path, service_account: Path):
    _setup(
        wizard_input(
            "3", ["proj", str(service_account), "AAAAAA-BBBBBB-CCCCCC", "us-east5", "", "n"]
        )
    )
    assert env_value(checkout, ".env", "GCP_CREDENTIALS_FILE") == str(service_account)
    assert env_value(checkout, ".env", "GOOGLE_APPLICATION_CREDENTIALS") == ""


def test_a_host_path_the_old_wizard_saved_moves_to_the_mounted_variable(
    checkout: Path, service_account: Path
):
    _vertex_env(checkout, str(service_account), None)
    output = _rerun(["", "", "", "", "", "n"])
    assert f"GCP_CREDENTIALS_FILE [{service_account}]" in output
    assert env_value(checkout, ".env", "GCP_CREDENTIALS_FILE") == str(service_account)
    assert env_value(checkout, ".env", "GOOGLE_APPLICATION_CREDENTIALS") == ""
    assert _assigned(checkout, "GOOGLE_APPLICATION_CREDENTIALS")


def test_a_container_path_saved_by_hand_is_kept(checkout: Path, service_account: Path):
    _vertex_env(checkout, "/app/gcp-credentials.json", str(service_account))
    _rerun(["", "", "", "", "", "n"])
    assert env_value(checkout, ".env", "GCP_CREDENTIALS_FILE") == str(service_account)
    assert (
        env_value(checkout, ".env", "GOOGLE_APPLICATION_CREDENTIALS") == "/app/gcp-credentials.json"
    )
