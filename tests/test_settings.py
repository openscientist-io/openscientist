"""Tests for centralized settings module."""

import logging
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from openscientist.settings import (
    AuthSettings,
    BudgetSettings,
    ContainerSettings,
    DatabaseSettings,
    FileSettings,
    OmpSettings,
    PhenixSettings,
    ProviderSettings,
    ReportPdfSettings,
    clear_settings_cache,
    get_settings,
    phenix_installation_ok,
)


class TestOmpSettings:
    """The omp harness reads its own config file, so the operator's temperature
    has to reach it through settings rather than the provider environment."""

    def test_temperature_is_unset_by_default(self):
        assert OmpSettings(_env_file=None).temperature is None

    def test_temperature_accepts_zero(self):
        assert OmpSettings(_env_file=None, OPENSCIENTIST_OMP_TEMPERATURE="0").temperature == 0.0


class TestProviderSettings:
    """Tests for provider configuration validation.

    The provider validator is warn-only — missing credentials log a warning
    but do not prevent the settings object from being constructed.  The
    authoritative validation lives in each provider's ``__init__``.
    """

    def test_anthropic_missing_api_key_warns(self, caplog):
        """Anthropic provider warns when no credentials are set."""
        with caplog.at_level(logging.WARNING, logger="openscientist.settings"):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="anthropic",
                ANTHROPIC_API_KEY=None,
                CLAUDE_CODE_OAUTH_TOKEN=None,
            )
        assert settings.provider_id == "anthropic"
        assert "ANTHROPIC_API_KEY" in caplog.text

    def test_anthropic_valid_config(self):
        """Valid Anthropic configuration passes validation."""
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="anthropic",
            ANTHROPIC_API_KEY="sk-ant-test-key",
        )
        assert settings.provider_id == "anthropic"
        assert settings.anthropic_api_key == "sk-ant-test-key"

    def test_anthropic_valid_with_oauth_token(self, caplog):
        """Anthropic provider accepts CLAUDE_CODE_OAUTH_TOKEN as alternative."""
        with caplog.at_level(logging.WARNING, logger="openscientist.settings"):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="anthropic",
                ANTHROPIC_API_KEY=None,
                CLAUDE_CODE_OAUTH_TOKEN="oauth-token-value",
            )
        assert settings.provider_id == "anthropic"
        assert "ANTHROPIC_API_KEY" not in caplog.text

    def test_cborg_missing_auth_token_warns(self, caplog):
        """CBORG provider warns when ANTHROPIC_AUTH_TOKEN is missing."""
        with caplog.at_level(logging.WARNING, logger="openscientist.settings"):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="cborg",
                ANTHROPIC_AUTH_TOKEN=None,
            )
        assert settings.provider_id == "cborg"
        assert "ANTHROPIC_AUTH_TOKEN" in caplog.text

    def test_cborg_missing_base_url_warns(self, caplog):
        """CBORG provider warns when ANTHROPIC_BASE_URL is missing."""
        with caplog.at_level(logging.WARNING, logger="openscientist.settings"):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="cborg",
                ANTHROPIC_AUTH_TOKEN="test-token",
                ANTHROPIC_BASE_URL=None,
            )
        assert settings.provider_id == "cborg"
        assert "ANTHROPIC_BASE_URL" in caplog.text

    def test_cborg_valid_config(self):
        """Valid CBORG configuration passes validation."""
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="cborg",
            ANTHROPIC_AUTH_TOKEN="test-token",
            ANTHROPIC_BASE_URL="https://api.cborg.lbl.gov",
        )
        assert settings.provider_id == "cborg"

    def test_vertex_missing_project_id_warns(self, caplog):
        """Vertex AI provider warns when project ID is missing."""
        with (
            patch("os.path.exists", return_value=True),
            caplog.at_level(
                logging.WARNING,
                logger="openscientist.settings",
            ),
        ):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="vertex",
                ANTHROPIC_VERTEX_PROJECT_ID=None,
                GOOGLE_APPLICATION_CREDENTIALS="/path/to/creds.json",
                GCP_BILLING_ACCOUNT_ID="123-456-789",
                CLOUD_ML_REGION="us-east5",
            )
        assert settings.provider_id == "vertex"
        assert "ANTHROPIC_VERTEX_PROJECT_ID" in caplog.text

    def test_vertex_missing_credentials_file_warns(self, caplog):
        """Vertex AI provider warns when credentials file is missing."""
        with (
            patch("os.path.exists", return_value=False),
            caplog.at_level(
                logging.WARNING,
                logger="openscientist.settings",
            ),
        ):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="vertex",
                ANTHROPIC_VERTEX_PROJECT_ID="my-project",
                GOOGLE_APPLICATION_CREDENTIALS="/nonexistent/creds.json",
                GCP_BILLING_ACCOUNT_ID="123-456-789",
                CLOUD_ML_REGION="us-east5",
            )
        assert settings.provider_id == "vertex"
        assert "not found" in caplog.text

    def test_bedrock_missing_region_warns(self, caplog):
        """Bedrock provider warns when AWS_REGION is missing."""
        with caplog.at_level(logging.WARNING, logger="openscientist.settings"):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="bedrock",
                AWS_REGION=None,
                AWS_ACCESS_KEY_ID="AKIAIOSFODNN7EXAMPLE",
                AWS_SECRET_ACCESS_KEY="secret",
            )
        assert settings.provider_id == "bedrock"
        assert "AWS_REGION" in caplog.text

    def test_bedrock_missing_credentials_warns(self, caplog):
        """Bedrock provider warns when no credential method is set."""
        with caplog.at_level(logging.WARNING, logger="openscientist.settings"):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="bedrock",
                AWS_REGION="us-east-1",
                AWS_ACCESS_KEY_ID=None,
                AWS_SECRET_ACCESS_KEY=None,
                AWS_PROFILE=None,
                AWS_BEARER_TOKEN_BEDROCK=None,
            )
        assert settings.provider_id == "bedrock"
        assert "credentials" in caplog.text.lower()

    def test_bedrock_valid_with_access_key(self):
        """Bedrock with access key/secret is valid."""
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="bedrock",
            AWS_REGION="us-east-1",
            AWS_ACCESS_KEY_ID="AKIAIOSFODNN7EXAMPLE",
            AWS_SECRET_ACCESS_KEY="secret",
        )
        assert settings.provider_id == "bedrock"

    def test_bedrock_valid_with_profile(self):
        """Bedrock with profile is valid."""
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="bedrock",
            AWS_REGION="us-east-1",
            AWS_PROFILE="default",
        )
        assert settings.provider_id == "bedrock"

    def test_unknown_provider_warns(self, caplog):
        """Unknown provider logs a warning (does not raise)."""
        with caplog.at_level(logging.WARNING, logger="openscientist.settings"):
            settings = ProviderSettings(OPENSCIENTIST_PROVIDER="unknown-provider")
        assert settings.provider_id == "unknown-provider"
        assert "Unknown provider" in caplog.text

    def test_foundry_accepted_as_valid_provider(self, caplog):
        """Foundry with a resource and API key is recognized and warns nothing."""
        with caplog.at_level(logging.WARNING, logger="openscientist.settings"):
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="foundry",
                ANTHROPIC_FOUNDRY_RESOURCE="my-resource",
                ANTHROPIC_FOUNDRY_API_KEY="key",
            )
        assert settings.provider_id == "foundry"
        assert caplog.text == ""


class TestHarnessSelection:
    """Tests for the OPENSCIENTIST_HARNESS selector and its validation."""

    def test_defaults_to_auto(self):
        settings = ProviderSettings(OPENSCIENTIST_PROVIDER="anthropic")
        assert settings.harness == "auto"

    def test_accepts_and_normalizes_known_values(self):
        for raw, expected in [("omp", "omp"), ("CODEX", "codex"), (" Claude_Code ", "claude_code")]:
            settings = ProviderSettings(
                OPENSCIENTIST_PROVIDER="anthropic", OPENSCIENTIST_HARNESS=raw
            )
            assert settings.harness == expected

    def test_rejects_unknown_harness(self):
        with pytest.raises(ValidationError, match="OPENSCIENTIST_HARNESS"):
            ProviderSettings(OPENSCIENTIST_PROVIDER="anthropic", OPENSCIENTIST_HARNESS="bogus")

    def test_container_env_forwards_harness(self):
        settings = ProviderSettings(OPENSCIENTIST_PROVIDER="anthropic", OPENSCIENTIST_HARNESS="omp")
        assert settings.get_container_env_vars()["OPENSCIENTIST_HARNESS"] == "omp"


class TestProviderIdEnvVar:
    """Tests for the OPENSCIENTIST_PROVIDER env var."""

    def test_canonical_env_var_resolves(self, monkeypatch, tmp_path):
        """OPENSCIENTIST_PROVIDER is the canonical env-var name."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("OPENSCIENTIST_PROVIDER", "anthropic")
        settings = ProviderSettings()
        assert settings.provider_id == "anthropic"


class TestModelEnvVar:
    """Tests for the OPENSCIENTIST_MODEL env var."""

    def test_canonical_env_var_resolves(self, monkeypatch, tmp_path):
        """OPENSCIENTIST_MODEL is the canonical env-var name."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("OPENSCIENTIST_MODEL", "claude-sonnet-4-6")
        settings = ProviderSettings()
        assert settings.model == "claude-sonnet-4-6"


class TestModelFormatValidation:
    """Tests that ProviderSettings rejects model ids that do not match the
    selected provider's naming convention."""

    def test_anthropic_accepts_claude_prefix(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="anthropic",
            OPENSCIENTIST_MODEL="claude-sonnet-4-6",
        )
        assert settings.model == "claude-sonnet-4-6"

    def test_anthropic_rejects_non_claude_model(self):
        with pytest.raises(ValueError, match="does not look like an Anthropic model"):
            ProviderSettings(
                OPENSCIENTIST_PROVIDER="anthropic",
                OPENSCIENTIST_MODEL="gpt-5.2",
            )

    def test_cborg_rejects_non_claude_model(self):
        with pytest.raises(ValueError, match="claude-"):
            ProviderSettings(
                OPENSCIENTIST_PROVIDER="cborg",
                OPENSCIENTIST_MODEL="gpt-5.2",
            )

    def test_vertex_accepts_dated_claude_model(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="vertex",
            OPENSCIENTIST_MODEL="claude-sonnet-4-5@20250929",
        )
        assert settings.model == "claude-sonnet-4-5@20250929"

    def test_vertex_rejects_undated_claude_model(self):
        with pytest.raises(ValueError, match="Vertex"):
            ProviderSettings(
                OPENSCIENTIST_PROVIDER="vertex",
                OPENSCIENTIST_MODEL="claude-sonnet-4-6",
            )

    def test_bedrock_accepts_region_prefixed_model(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="bedrock",
            OPENSCIENTIST_MODEL="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        )
        assert settings.model == "us.anthropic.claude-sonnet-4-5-20250929-v1:0"

    def test_bedrock_accepts_inference_profile_arn(self):
        arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/abcd"
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="bedrock",
            OPENSCIENTIST_MODEL=arn,
        )
        assert settings.model == arn

    def test_bedrock_rejects_bare_claude_model(self):
        with pytest.raises(ValueError, match="Bedrock"):
            ProviderSettings(
                OPENSCIENTIST_PROVIDER="bedrock",
                OPENSCIENTIST_MODEL="claude-sonnet-4-6",
            )

    def test_foundry_does_not_enforce_a_pattern(self):
        """Foundry deployment names are user-defined, so we do not validate."""
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="foundry",
            OPENSCIENTIST_MODEL="any-deployment-name",
        )
        assert settings.model == "any-deployment-name"

    def test_unset_model_skips_validation(self):
        """An unset model is always valid (the provider falls back to defaults)."""
        settings = ProviderSettings(OPENSCIENTIST_PROVIDER="vertex")
        assert settings.model is None


class TestProviderContainerEnvVars:
    """Tests for ProviderSettings.get_container_env_vars()."""

    def test_vertex_env_vars_carry_no_gcp_credential(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="vertex",
            ANTHROPIC_VERTEX_PROJECT_ID="vertex-proj",
            GOOGLE_APPLICATION_CREDENTIALS="/host/creds.json",
            GCP_BILLING_ACCOUNT_ID="123-456-789",
            CLOUD_ML_REGION="us-east5",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "vertex"
        assert env["CLAUDE_CODE_USE_VERTEX"] == "1"
        assert env["ANTHROPIC_VERTEX_PROJECT_ID"] == "vertex-proj"
        # The web's credential is never published into the container env.
        assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
        assert "CLAUDE_CODE_USE_BEDROCK" not in env

    def test_bedrock_env_vars_hold_no_aws_credential(self):
        # The web signs every Bedrock request, so the container env carries the
        # routing flag and region but never the AWS credential.
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="bedrock",
            AWS_REGION="us-east-1",
            AWS_ACCESS_KEY_ID="AKIAIOSFODNN7EXAMPLE",
            AWS_SECRET_ACCESS_KEY="secret",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "bedrock"
        assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
        assert env["AWS_REGION"] == "us-east-1"
        assert "AWS_ACCESS_KEY_ID" not in env
        assert "AWS_SECRET_ACCESS_KEY" not in env
        assert "AWS_PROFILE" not in env
        assert "AWS_SESSION_TOKEN" not in env
        assert "CLAUDE_CODE_USE_VERTEX" not in env

    def test_openai_api_key_passed_for_codex_provider(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="openai",
            OPENAI_API_KEY="sk-openai-test",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "openai"
        assert env["OPENAI_API_KEY"] == "sk-openai-test"

    def test_openai_api_key_omitted_when_unset(self):
        settings = ProviderSettings(OPENSCIENTIST_PROVIDER="openai")
        assert "OPENAI_API_KEY" not in settings.get_container_env_vars()

    def test_azure_openai_vars_passed_for_codex_provider(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="azure-openai",
            AZURE_OPENAI_API_KEY="az-key",
            AZURE_OPENAI_RESOURCE="myres",
            AZURE_OPENAI_API_VERSION="2025-04-01-preview",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "azure-openai"
        assert env["AZURE_OPENAI_API_KEY"] == "az-key"
        assert env["AZURE_OPENAI_RESOURCE"] == "myres"
        assert env["AZURE_OPENAI_API_VERSION"] == "2025-04-01-preview"

    def test_azure_openai_vars_omitted_when_unset(self, monkeypatch, tmp_path):
        # A dev .env reaches settings through the env_file, and the shell may
        # export the same variables. Neutralize both: chdir to an empty dir so
        # env_file resolves to nothing, and drop any real Azure values in
        # os.environ.
        monkeypatch.chdir(tmp_path)
        for var in (
            "AZURE_OPENAI_API_KEY",
            "AZURE_OPENAI_RESOURCE",
            "AZURE_OPENAI_API_VERSION",
        ):
            monkeypatch.delenv(var, raising=False)
        settings = ProviderSettings(OPENSCIENTIST_PROVIDER="azure-openai")
        env = settings.get_container_env_vars()
        assert "AZURE_OPENAI_API_KEY" not in env
        assert "AZURE_OPENAI_RESOURCE" not in env

    def test_ollama_vars_passed_for_ollama_provider(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="ollama",
            OLLAMA_BASE_URL="http://host.docker.internal:11434/v1",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "ollama"
        assert env["OLLAMA_BASE_URL"] == "http://host.docker.internal:11434/v1"

    def test_ollama_vars_default_when_unset(self, monkeypatch, tmp_path):
        # A dev .env reaches settings through the env_file, and the shell may
        # export the same variables. Neutralize both.
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        settings = ProviderSettings(OPENSCIENTIST_PROVIDER="ollama")
        env = settings.get_container_env_vars()
        assert env["OLLAMA_BASE_URL"] == "http://localhost:11434/v1"

    def test_vllm_vars_passed_for_codex_provider(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="vllm",
            VLLM_BASE_URL="http://host.docker.internal:8000/v1",
            OPENSCIENTIST_MODEL="Qwen/Qwen3-32B",
            VLLM_API_KEY="vk-real",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "vllm"
        assert env["VLLM_BASE_URL"] == "http://host.docker.internal:8000/v1"
        assert env["OPENSCIENTIST_MODEL"] == "Qwen/Qwen3-32B"
        assert env["VLLM_API_KEY"] == "vk-real"

    def test_vllm_optional_vars_default_or_are_omitted(self, monkeypatch, tmp_path):
        # A dev .env reaches settings through the env_file, and the shell may
        # export the same variables. Neutralize both.
        monkeypatch.chdir(tmp_path)
        for var in ("VLLM_BASE_URL", "OPENSCIENTIST_MODEL", "VLLM_API_KEY"):
            monkeypatch.delenv(var, raising=False)
        settings = ProviderSettings(OPENSCIENTIST_PROVIDER="vllm")
        env = settings.get_container_env_vars()
        assert env["VLLM_BASE_URL"] == "http://localhost:8000/v1"
        # There is no default served model and no default key, so neither is
        # invented for the container.
        assert "OPENSCIENTIST_MODEL" not in env
        assert "VLLM_API_KEY" not in env

    def test_llamacpp_vars_passed_for_provider(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="llamacpp",
            LLAMACPP_BASE_URL="http://host.docker.internal:8080/v1",
            OPENSCIENTIST_MODEL="meta-llama/Llama-3.1-8B-Instruct",
            LLAMACPP_API_KEY="lk-real",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "llamacpp"
        assert env["LLAMACPP_BASE_URL"] == "http://host.docker.internal:8080/v1"
        assert env["OPENSCIENTIST_MODEL"] == "meta-llama/Llama-3.1-8B-Instruct"
        assert env["LLAMACPP_API_KEY"] == "lk-real"

    def test_llamacpp_optional_vars_default_or_are_omitted(self, monkeypatch, tmp_path):
        # A dev .env reaches settings through the env_file, and the shell may
        # export the same variables. Neutralize both.
        monkeypatch.chdir(tmp_path)
        for var in ("LLAMACPP_BASE_URL", "OPENSCIENTIST_MODEL", "LLAMACPP_API_KEY"):
            monkeypatch.delenv(var, raising=False)
        settings = ProviderSettings(OPENSCIENTIST_PROVIDER="llamacpp")
        env = settings.get_container_env_vars()
        assert env["LLAMACPP_BASE_URL"] == "http://localhost:8080/v1"
        # There is no default served model and no default key, so neither is
        # invented for the container.
        assert "OPENSCIENTIST_MODEL" not in env
        assert "LLAMACPP_API_KEY" not in env

    def test_optional_model_and_token_env_vars_are_included(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="anthropic",
            ANTHROPIC_API_KEY="sk-ant-test-key",
            CLAUDE_CODE_OAUTH_TOKEN="oauth-token",
            ANTHROPIC_AUTH_TOKEN="auth-token",
            ANTHROPIC_BASE_URL="https://api.example.com",
            OPENSCIENTIST_MODEL="claude-sonnet-test",
            ANTHROPIC_SMALL_FAST_MODEL="model-b",
            GITHUB_TOKEN="ghp_example",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "anthropic"
        assert env["ANTHROPIC_API_KEY"] == "sk-ant-test-key"
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-token"
        assert env["ANTHROPIC_AUTH_TOKEN"] == "auth-token"
        assert env["ANTHROPIC_BASE_URL"] == "https://api.example.com"
        assert env["OPENSCIENTIST_MODEL"] == "claude-sonnet-test"
        assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "model-b"
        # GITHUB_TOKEN is web-side only (skill sync), never handed to the container.
        assert "GITHUB_TOKEN" not in env

    def test_foundry_resource_still_exports_api_key(self):
        settings = ProviderSettings(
            OPENSCIENTIST_PROVIDER="foundry",
            ANTHROPIC_FOUNDRY_RESOURCE="lab-foundry",
            ANTHROPIC_FOUNDRY_API_KEY="foundry-key",
        )

        env = settings.get_container_env_vars()

        assert env["OPENSCIENTIST_PROVIDER"] == "foundry"
        assert env["CLAUDE_CODE_USE_FOUNDRY"] == "1"
        assert env["ANTHROPIC_FOUNDRY_RESOURCE"] == "lab-foundry"
        assert env["ANTHROPIC_FOUNDRY_API_KEY"] == "foundry-key"
        assert "ANTHROPIC_FOUNDRY_BASE_URL" not in env


class TestDatabaseSettings:
    """Tests for database configuration."""

    def test_database_url_required(self, monkeypatch, tmp_path):
        """DATABASE_URL is required."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with pytest.raises(ValidationError, match="DATABASE_URL"):
            DatabaseSettings()

    def test_effective_database_url(self):
        """effective_database_url returns DATABASE_URL."""
        settings = DatabaseSettings(DATABASE_URL="postgresql+asyncpg://user:pass@host:5432/db")
        assert settings.effective_database_url == "postgresql+asyncpg://user:pass@host:5432/db"

    def test_missing_admin_url_is_refused(self, monkeypatch, tmp_path):
        """Admin sessions bypass RLS, so falling back to DATABASE_URL would run
        them under the app login. Agent containers load these settings without
        the admin URL, so only asking for it fails."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("ADMIN_DATABASE_URL", raising=False)
        settings = DatabaseSettings(DATABASE_URL="postgresql+asyncpg://user:pass@host:5432/db")
        with pytest.raises(ValueError, match="ADMIN_DATABASE_URL"):
            settings.required_admin_database_url()

    def test_admin_url_used_when_set(self, monkeypatch, tmp_path):
        """Admin URL is used when explicitly set."""
        monkeypatch.chdir(tmp_path)
        settings = DatabaseSettings(
            DATABASE_URL="postgresql+asyncpg://user:pass@host:5432/db",
            ADMIN_DATABASE_URL="postgresql+asyncpg://admin:pass@host:5432/db",
        )
        assert (
            settings.required_admin_database_url() == "postgresql+asyncpg://admin:pass@host:5432/db"
        )

    def test_sql_echo_default_false(self):
        """SQL_ECHO defaults to False."""
        settings = DatabaseSettings(DATABASE_URL="postgresql+asyncpg://x:x@localhost/x")
        assert settings.sql_echo is False


class TestAuthSettings:
    """Tests for authentication configuration."""

    def test_github_oauth_requires_both_id_and_secret(self):
        """GitHub OAuth requires both client ID and secret."""
        with pytest.raises(ValidationError) as exc_info:
            AuthSettings(
                GITHUB_CLIENT_ID="test-id",
                GITHUB_CLIENT_SECRET=None,
            )
        assert "GITHUB_CLIENT_SECRET" in str(exc_info.value)

    def test_github_oauth_requires_id_if_secret_set(self):
        """GitHub OAuth requires ID if secret is set."""
        with pytest.raises(ValidationError) as exc_info:
            AuthSettings(
                GITHUB_CLIENT_ID=None,
                GITHUB_CLIENT_SECRET="test-secret",
            )
        assert "GITHUB_CLIENT_ID" in str(exc_info.value)

    def test_google_oauth_requires_both_id_and_secret(self):
        """Google OAuth requires both client ID and secret."""
        with pytest.raises(ValidationError) as exc_info:
            AuthSettings(
                GOOGLE_CLIENT_ID="test-id",
                GOOGLE_CLIENT_SECRET=None,
            )
        assert "GOOGLE_CLIENT_SECRET" in str(exc_info.value)

    def test_orcid_oauth_requires_both_id_and_secret(self):
        """ORCID OAuth requires both client ID and secret."""
        with pytest.raises(ValidationError) as exc_info:
            AuthSettings(
                ORCID_CLIENT_ID="APP-TEST1234567890",
                ORCID_CLIENT_SECRET=None,
            )
        assert "ORCID_CLIENT_SECRET" in str(exc_info.value)

    def test_orcid_oauth_requires_id_if_secret_set(self):
        """ORCID OAuth requires ID if secret is set."""
        with pytest.raises(ValidationError) as exc_info:
            AuthSettings(
                ORCID_CLIENT_ID=None,
                ORCID_CLIENT_SECRET="test-secret",
            )
        assert "ORCID_CLIENT_ID" in str(exc_info.value)

    @pytest.mark.parametrize(
        "missing",
        ["OIDC_ISSUER_URL", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"],
    )
    def test_oidc_requires_issuer_id_and_secret_together(self, missing: str):
        """An OIDC login needs its issuer, client id and client secret together."""
        values: dict[str, str | None] = {
            "OIDC_ISSUER_URL": "https://sso.example.org/realms/science",
            "OIDC_CLIENT_ID": "openscientist",
            "OIDC_CLIENT_SECRET": "oidc-secret",
        }
        values[missing] = None
        with pytest.raises(ValidationError) as exc_info:
            AuthSettings.model_validate(values)
        assert missing in str(exc_info.value)

    def test_oidc_refuses_a_plain_http_issuer_off_this_machine(self):
        """The client secret travels to the issuer, so a remote one needs https."""
        with pytest.raises(ValidationError) as exc_info:
            AuthSettings(
                OIDC_ISSUER_URL="http://sso.example.org/realms/science",
                OIDC_CLIENT_ID="openscientist",
                OIDC_CLIENT_SECRET="oidc-secret",
            )
        assert "OIDC_ISSUER_URL" in str(exc_info.value)

    def test_oidc_accepts_a_plain_http_issuer_on_this_machine(self):
        """A Keycloak on localhost serves development over plain http."""
        settings = AuthSettings(
            OIDC_ISSUER_URL="http://localhost:8180/realms/science",
            OIDC_CLIENT_ID="openscientist",
            OIDC_CLIENT_SECRET="oidc-secret",
        )
        assert settings.is_oauth_configured is True
        assert settings.oidc_display_name == "Single sign-on"

    def test_bootstrap_admin_emails_parses_and_normalizes(self):
        """BOOTSTRAP_ADMIN_EMAILS parses comma-separated emails into normalized set."""
        settings = AuthSettings(
            BOOTSTRAP_ADMIN_EMAILS=" Admin@Example.com,other@example.com,admin@example.com ",
        )
        assert settings.bootstrap_admin_emails_set == {
            "admin@example.com",
            "other@example.com",
        }

    def test_bootstrap_admin_emails_rejects_invalid_entry(self):
        """Invalid email entries in BOOTSTRAP_ADMIN_EMAILS should raise validation errors."""
        with pytest.raises(ValidationError) as exc_info:
            AuthSettings(BOOTSTRAP_ADMIN_EMAILS="valid@example.com,not-an-email")
        assert "BOOTSTRAP_ADMIN_EMAILS" in str(exc_info.value)

    def test_bootstrap_admin_emails_defaults_to_empty_set(self):
        """BOOTSTRAP_ADMIN_EMAILS is empty when unset."""
        settings = AuthSettings()
        assert settings.bootstrap_admin_emails_set == set()

    def test_valid_github_oauth(self):
        """Valid GitHub OAuth configuration passes."""
        settings = AuthSettings(
            GITHUB_CLIENT_ID="test-id",
            GITHUB_CLIENT_SECRET="test-secret",
        )
        assert settings.github_client_id == "test-id"
        assert settings.is_oauth_configured is True

    def test_valid_orcid_oauth(self):
        """Valid ORCID OAuth configuration passes."""
        settings = AuthSettings(
            ORCID_CLIENT_ID="APP-TEST1234567890",
            ORCID_CLIENT_SECRET="test-secret",
        )
        assert settings.orcid_client_id == "APP-TEST1234567890"
        assert settings.is_oauth_configured is True

    def test_is_oauth_configured_false_when_none_set(self):
        """is_oauth_configured is False when nothing is configured."""
        settings = AuthSettings()
        assert settings.is_oauth_configured is False


class TestBudgetSettings:
    """Tests for budget configuration."""

    def test_positive_budget_values_required(self):
        """Budget values must be positive."""
        with pytest.raises(ValidationError) as exc_info:
            BudgetSettings(MAX_JOB_COST_USD=-10.0)
        assert "must be positive" in str(exc_info.value)

    def test_zero_budget_rejected(self):
        """Zero budget is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            BudgetSettings(MAX_JOB_COST_USD=0)
        assert "must be positive" in str(exc_info.value)

    def test_valid_budget_values(self):
        """Valid budget values pass validation."""
        settings = BudgetSettings(
            MAX_JOB_COST_USD=5.0,
            MAX_PROJECT_SPEND_MONTH_USD=1000.0,
            MAX_PROJECT_SPEND_24H_USD=50.0,
            WARN_PROJECT_SPEND_24H_USD=40.0,
        )
        assert settings.max_job_cost_usd == 5.0
        assert settings.max_project_spend_month_usd == 1000.0
        assert settings.warn_project_spend_24h_usd == 40.0


class TestPhenixSettings:
    """Tests for Phenix configuration validation."""

    def test_phenix_path_absolute_required(self):
        """PHENIX_PATH must be an absolute path."""
        with pytest.raises(ValidationError) as exc_info:
            PhenixSettings(PHENIX_PATH="relative/path")
        assert "absolute path" in str(exc_info.value)

    def test_phenix_path_no_traversal(self):
        """PHENIX_PATH must not contain path traversal."""
        with (
            patch("os.path.exists", return_value=True),
            patch(
                "os.path.isdir",
                return_value=True,
            ),
            pytest.raises(ValidationError) as exc_info,
        ):
            PhenixSettings(PHENIX_PATH="/opt/../etc/phenix")
        assert "path traversal" in str(exc_info.value)

    def test_phenix_host_path_absolute_required(self):
        """PHENIX_HOST_PATH must be an absolute path."""
        with pytest.raises(ValidationError) as exc_info:
            PhenixSettings(PHENIX_HOST_PATH="relative/path")
        assert "absolute path" in str(exc_info.value)

    def test_phenix_host_path_no_traversal(self):
        """PHENIX_HOST_PATH must not contain path traversal."""
        with pytest.raises(ValidationError) as exc_info:
            PhenixSettings(PHENIX_HOST_PATH="/opt/../etc/phenix")
        assert "path traversal" in str(exc_info.value)

    def test_phenix_nonexistent_path_accepted(self):
        """PHENIX_PATH with valid format but nonexistent path is accepted (existence checked by is_available)."""
        # Nonexistent path is accepted at validation time
        settings = PhenixSettings(PHENIX_PATH="/nonexistent/phenix/path")
        assert settings.phenix_path == "/nonexistent/phenix/path"
        # But is_available returns False
        assert settings.is_available is False

    def test_phenix_file_instead_of_directory(self, tmp_path):
        """PHENIX_PATH pointing to a file (not directory) results in is_available=False."""
        file = tmp_path / "phenix.txt"
        file.write_text("not a directory")
        settings = PhenixSettings(PHENIX_PATH=str(file))
        assert settings.phenix_path == str(file)
        # But is_available returns False because it's not a directory
        assert settings.is_available is False

    def test_phenix_path_none_is_valid(self):
        """None PHENIX_PATH is valid (Phenix is optional)."""
        settings = PhenixSettings(PHENIX_PATH=None)
        assert settings.phenix_path is None
        assert settings.is_available is False

    def test_phenix_host_path_none_is_valid(self):
        """None PHENIX_HOST_PATH is valid (Phenix is optional)."""
        settings = PhenixSettings(PHENIX_HOST_PATH=None)
        assert settings.phenix_host_path is None

    def test_phenix_is_available_checks_phenix_about(self, tmp_path):
        """is_available is True when bin/phenix.about is a regular file (2.x layout)."""
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin" / "phenix.about").write_text("phenix 2.x")
        settings = PhenixSettings(PHENIX_PATH=str(tmp_path))
        assert settings.is_available is True

    def test_phenix_not_available_without_phenix_about(self, tmp_path):
        """is_available is False when bin/phenix.about is missing."""
        (tmp_path / "bin").mkdir()
        settings = PhenixSettings(PHENIX_PATH=str(tmp_path))
        assert settings.is_available is False

    def test_phenix_installation_ok_on_real_trees(self, tmp_path):
        """phenix_installation_ok on real temp trees: regular file ok, dir, missing file and missing bin not."""
        about = tmp_path / "bin" / "phenix.about"
        about.parent.mkdir()
        about.write_text("phenix 2.x")
        assert phenix_installation_ok(str(tmp_path)) is True
        (tmp_path / "dirabout" / "bin" / "phenix.about").mkdir(parents=True)
        assert phenix_installation_ok(str(tmp_path / "dirabout")) is False
        (tmp_path / "nofile" / "bin").mkdir(parents=True)
        assert phenix_installation_ok(str(tmp_path / "nofile")) is False
        (tmp_path / "nobin").mkdir()
        assert phenix_installation_ok(str(tmp_path / "nobin")) is False


class TestFileSettings:
    """Tests for file settings."""

    def test_max_file_size_must_be_positive(self):
        """MAX_FILE_SIZE_MB must be positive."""
        with pytest.raises(ValidationError) as exc_info:
            FileSettings(MAX_FILE_SIZE_MB=-100)
        assert "must be positive" in str(exc_info.value)

    def test_default_file_size(self):
        """Default file size is 1000 MB."""
        settings = FileSettings()
        assert settings.max_file_size_mb == 1000


class TestContainerSettings:
    """Tests for container settings."""

    def test_default_values(self, monkeypatch, tmp_path):
        """Default container settings are reasonable."""
        # A dev .env reaches settings through the env_file, and the shell may
        # export the same variables. Neutralize both.
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("OPENSCIENTIST_AGENT_IMAGE", raising=False)
        monkeypatch.delenv("OPENSCIENTIST_EXECUTOR_IMAGE", raising=False)
        settings = ContainerSettings()
        assert settings.executor_image == "openscientist-executor:latest"
        assert settings.agent_image == "openscientist-agent:latest"
        assert settings.executor_memory == "2g"
        assert settings.executor_cpu == 0.5
        assert settings.executor_timeout == 120
        assert settings.agent_pids_limit == 4096
        assert settings.executor_pids_limit == 4096
        assert settings.executor_max_concurrent_per_job == 2

    def test_custom_values(self):
        """Custom container settings are applied."""
        settings = ContainerSettings(
            OPENSCIENTIST_EXECUTOR_IMAGE="custom-executor:v1",
            OPENSCIENTIST_AGENT_IMAGE="custom-agent:v1",
            OPENSCIENTIST_EXECUTOR_MEMORY="4g",
            OPENSCIENTIST_EXECUTOR_CPU=1.0,
            OPENSCIENTIST_EXECUTOR_TIMEOUT=300,
            OPENSCIENTIST_AGENT_PIDS_LIMIT=1024,
            OPENSCIENTIST_EXECUTOR_PIDS_LIMIT=256,
            OPENSCIENTIST_EXECUTOR_MAX_CONCURRENT_PER_JOB=4,
        )
        assert settings.executor_image == "custom-executor:v1"
        assert settings.agent_image == "custom-agent:v1"
        assert settings.executor_memory == "4g"
        assert settings.executor_cpu == 1.0
        assert settings.executor_timeout == 300
        assert settings.agent_pids_limit == 1024
        assert settings.executor_pids_limit == 256
        assert settings.executor_max_concurrent_per_job == 4

    @pytest.mark.parametrize(
        "field",
        [
            "OPENSCIENTIST_AGENT_PIDS_LIMIT",
            "OPENSCIENTIST_EXECUTOR_PIDS_LIMIT",
            "OPENSCIENTIST_EXECUTOR_MAX_CONCURRENT_PER_JOB",
        ],
    )
    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_process_limits_must_be_positive(
        self, monkeypatch: pytest.MonkeyPatch, field: str, value: str
    ) -> None:
        monkeypatch.setenv(field, value)
        with pytest.raises(ValidationError):
            ContainerSettings()

    def test_agent_image_picks_up_env_override(self, monkeypatch):
        """OPENSCIENTIST_AGENT_IMAGE env var overrides the default."""
        monkeypatch.setenv("OPENSCIENTIST_AGENT_IMAGE", "openscientist-agent:staging")
        settings = ContainerSettings()
        assert settings.agent_image == "openscientist-agent:staging"


class TestGetSettings:
    """Tests for settings singleton."""

    def setup_method(self):
        """Clear settings cache before each test."""
        clear_settings_cache()

    def teardown_method(self):
        """Clear settings cache after each test."""
        clear_settings_cache()

    @pytest.mark.parametrize("configured, expected", [(None, 4), ("2", 2)])
    def test_concurrent_chat_limit(self, monkeypatch, tmp_path, configured, expected):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PHENIX_PATH", raising=False)
        monkeypatch.delenv("OPENSCIENTIST_MAX_CONCURRENT_CHATS", raising=False)
        if configured is not None:
            monkeypatch.setenv("OPENSCIENTIST_MAX_CONCURRENT_CHATS", configured)
        assert get_settings().max_concurrent_chats == expected

    def test_get_settings_returns_singleton(self, monkeypatch, tmp_path):
        """get_settings returns the same instance on multiple calls."""
        # Change to temp directory without .env file to avoid picking up project .env
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PHENIX_PATH", raising=False)

        settings1 = get_settings()
        settings2 = get_settings()
        assert settings1 is settings2

    def test_clear_cache_allows_reload(self, monkeypatch, tmp_path):
        """clear_settings_cache allows settings to be reloaded."""
        # Change to temp directory without .env file to avoid picking up project .env
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PHENIX_PATH", raising=False)

        settings1 = get_settings()
        clear_settings_cache()
        settings2 = get_settings()
        # Different instances (but same values)
        assert settings1 is not settings2


class TestReportPdfSettings:
    @pytest.mark.parametrize(
        ("retired", "replacement"),
        [
            ("OPENSCIENTIST_PUBLIC_PDF_MEMORY_MB", "OPENSCIENTIST_REPORT_PDF_MEMORY_MB"),
            ("OPENSCIENTIST_PUBLIC_PDF_CPU_SECONDS", "OPENSCIENTIST_REPORT_PDF_CPU_SECONDS"),
            (
                "OPENSCIENTIST_PUBLIC_PDF_TIMEOUT_SECONDS",
                "OPENSCIENTIST_REPORT_PDF_TIMEOUT_SECONDS",
            ),
            (
                "OPENSCIENTIST_PUBLIC_PDF_MAX_CONCURRENT",
                "OPENSCIENTIST_REPORT_PDF_PUBLIC_MAX_CONCURRENT",
            ),
        ],
    )
    def test_a_retired_public_pdf_variable_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, retired: str, replacement: str
    ) -> None:
        monkeypatch.setenv(retired, "4")
        with pytest.raises(ValidationError, match=f"{retired}.*{replacement}"):
            ReportPdfSettings()
