"""Tests for providers factory and base provider."""

import os
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from openscientist.exceptions import ProviderError
from openscientist.providers import get_provider, provider_class, provider_ids
from openscientist.providers.anthropic import AnthropicProvider
from openscientist.providers.base import CostInfo, Provider
from openscientist.providers.bedrock import BedrockProvider
from openscientist.providers.cborg import CborgProvider
from openscientist.providers.foundry import FoundryProvider
from openscientist.providers.vertex import VertexProvider
from openscientist.settings import clear_settings_cache, get_settings

# ─── Concrete stub for testing the Provider base ──────────────────────


class StubProvider(Provider):
    """Minimal concrete provider for testing Provider validation and budget logic."""

    def __init__(
        self,
        cost_info: CostInfo | None = None,
        required_errors: list[str] | None = None,
        optional_warnings: list[str] | None = None,
    ):
        self._cost_info = cost_info
        self._required_errors = required_errors or []
        self._optional_warnings = optional_warnings or []
        super().__init__()

    @property
    def id(self) -> str:
        return "stub"

    display_name = "StubProvider"

    def validate_required_config(self) -> list[str]:
        return self._required_errors

    def _validate_optional_config(self) -> list[str]:
        return self._optional_warnings

    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        _ = lookback_hours
        if self._cost_info is None:
            raise ProviderError("No cost info configured")
        return self._cost_info

    def harness_env(self, *, proxy: str | None) -> dict[str, str]:
        return {}


# ─── Tests ────────────────────────────────────────────────────────────


class TestGetProvider:
    """Tests for the provider factory function."""

    def setup_method(self):
        """Clear settings cache before each test."""
        clear_settings_cache()

    def teardown_method(self):
        """Clear settings cache after each test."""
        clear_settings_cache()

    @patch.dict(
        os.environ,
        {
            "OPENSCIENTIST_PROVIDER": "cborg",
            "ANTHROPIC_AUTH_TOKEN": "tok",
            "ANTHROPIC_BASE_URL": "https://api.cborg.lbl.gov",
        },
    )
    def test_cborg_provider(self):
        provider = get_provider()
        assert provider.display_name.lower() == "cborg"

    def test_vertex_provider(self, tmp_path):
        creds_file = tmp_path / "creds.json"
        creds_file.write_text('{"type": "service_account"}')
        with patch.dict(
            os.environ,
            {
                "OPENSCIENTIST_PROVIDER": "vertex",
                "ANTHROPIC_VERTEX_PROJECT_ID": "proj",
                "GOOGLE_APPLICATION_CREDENTIALS": str(creds_file),
                "GCP_BILLING_ACCOUNT_ID": "012345-ABCDEF",
                "CLOUD_ML_REGION": "us-east5",
            },
        ):
            provider = get_provider()
            assert "vertex" in provider.display_name.lower()

    @patch.dict(
        os.environ,
        {
            "OPENSCIENTIST_PROVIDER": "bedrock",
            "AWS_REGION": "us-east-1",
            "AWS_ACCESS_KEY_ID": "test-key",
            "AWS_SECRET_ACCESS_KEY": "test-secret",
        },
    )
    def test_bedrock_provider(self):
        """Bedrock provider initializes with valid AWS config."""
        provider = get_provider()
        assert "bedrock" in provider.display_name.lower()

    @patch.dict(os.environ, {"OPENSCIENTIST_PROVIDER": "unknown_provider"})
    def test_unknown_provider_raises(self):
        with pytest.raises(ValueError, match="Unknown provider"):
            get_provider()


class TestAgentBackendForProvider:
    """`agent_class_for_provider_id` maps a provider id to its agent backend
    without instantiating the provider, which would validate auth (no auth env
    is set here)."""

    def test_codex_compatible_provider_maps_to_codex(self):
        from openscientist.agent.base import AgentBackend
        from openscientist.agent.factory import agent_class_for_provider_id

        assert agent_class_for_provider_id("openai").backend is AgentBackend.CODEX
        assert agent_class_for_provider_id("azure-openai").backend is AgentBackend.CODEX
        # Ollama, vLLM and llama.cpp are OpenAI-wire but not Codex backends, so
        # omp is their only harness.
        assert agent_class_for_provider_id("ollama").backend is AgentBackend.OMP
        assert agent_class_for_provider_id("vllm").backend is AgentBackend.OMP
        assert agent_class_for_provider_id("llamacpp").backend is AgentBackend.OMP

    def test_claude_compatible_providers_map_to_claude_code(self):
        from openscientist.agent.base import AgentBackend
        from openscientist.agent.factory import agent_class_for_provider_id

        for pid in ("anthropic", "cborg", "vertex", "bedrock", "foundry"):
            assert agent_class_for_provider_id(pid).backend is AgentBackend.CLAUDE_CODE

    def test_unknown_provider_defaults_to_claude_code(self):
        from openscientist.agent.base import AgentBackend
        from openscientist.agent.factory import agent_class_for_provider_id

        assert agent_class_for_provider_id("does-not-exist").backend is AgentBackend.CLAUDE_CODE


class TestProviderInit:
    """Tests for Provider initialisation and validation."""

    def test_valid_config_no_errors(self):
        provider = StubProvider()
        assert provider.display_name == "StubProvider"

    def test_required_config_errors_raise(self):
        with pytest.raises(ValueError, match="configuration errors"):
            StubProvider(required_errors=["TOKEN is missing"])


class TestCostInfo:
    """Tests for CostInfo dataclass."""

    def test_basic_creation(self):
        info = CostInfo(
            provider_name="test",
            month_spend_usd=100.0,
            recent_spend_usd=10.0,
            recent_period_hours=24,
        )
        assert info.provider_name == "test"
        assert info.month_spend_usd == 100.0
        assert info.budget_limit_usd is None

    def test_optional_fields(self):
        info = CostInfo(
            provider_name="test",
            month_spend_usd=50.0,
            recent_spend_usd=5.0,
            recent_period_hours=24,
            budget_limit_usd=200.0,
            budget_remaining_usd=150.0,
            data_lag_note="Data current as of 6:35 AM",
        )
        assert info.budget_remaining_usd == 150.0
        assert info.data_lag_note == "Data current as of 6:35 AM"


# ─── check_provider_config ────────────────────────────────────────────


class TestCheckProviderConfig:
    """Tests for check_provider_config()."""

    def setup_method(self):
        clear_settings_cache()

    def teardown_method(self):
        clear_settings_cache()

    @patch.dict(os.environ, {"SIMULATE_PROVIDER_ERROR": "true"})
    def test_simulate_error(self):
        from openscientist.providers import check_provider_config

        ok, name, errors = check_provider_config()
        assert ok is False
        assert name == "anthropic"
        assert len(errors) == 2
        assert any("ANTHROPIC_API_KEY" in e for e in errors)

    @patch.dict(os.environ, {"OPENSCIENTIST_PROVIDER": "totally_bogus"})
    def test_unknown_provider(self):
        from openscientist.providers import check_provider_config

        ok, name, errors = check_provider_config()
        assert ok is False
        assert name == "totally_bogus"
        assert any("Unknown provider" in e for e in errors)

    @patch.dict(
        os.environ,
        {
            "OPENSCIENTIST_PROVIDER": "anthropic",
            "ANTHROPIC_API_KEY": "sk-test-valid",
        },
    )
    def test_valid_anthropic(self):
        from openscientist.providers import check_provider_config

        ok, name, errors = check_provider_config()
        assert ok is True
        assert name == "anthropic"
        assert errors == []

    @patch.dict(
        os.environ,
        {
            "OPENSCIENTIST_PROVIDER": "cborg",
            "ANTHROPIC_AUTH_TOKEN": "tok",
            "ANTHROPIC_BASE_URL": "https://api.cborg.lbl.gov",
        },
    )
    def test_valid_cborg(self):
        from openscientist.providers import check_provider_config

        ok, name, errors = check_provider_config()
        assert ok is True
        assert name == "cborg"
        assert errors == []


class TestGetProviderAllNames:
    """Tests for get_provider() with each valid provider name."""

    def setup_method(self):
        clear_settings_cache()

    def teardown_method(self):
        clear_settings_cache()

    @patch.dict(
        os.environ,
        {"OPENSCIENTIST_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-test"},
    )
    def test_anthropic(self):
        provider = get_provider()
        assert provider.display_name == "Anthropic"

    @patch.dict(
        os.environ,
        {
            "OPENSCIENTIST_PROVIDER": "cborg",
            "ANTHROPIC_AUTH_TOKEN": "tok",
            "ANTHROPIC_BASE_URL": "https://api.cborg.lbl.gov",
        },
    )
    def test_cborg(self):
        provider = get_provider()
        assert provider.display_name == "CBORG"

    @patch.dict(
        os.environ,
        {
            "OPENSCIENTIST_PROVIDER": "bedrock",
            "AWS_REGION": "us-east-1",
            "AWS_ACCESS_KEY_ID": "test",
            "AWS_SECRET_ACCESS_KEY": "secret",
        },
    )
    def test_bedrock(self):
        provider = get_provider()
        assert provider.display_name == "AWS Bedrock"

    def test_vertex(self, tmp_path):
        creds = tmp_path / "creds.json"
        creds.write_text('{"type": "service_account"}')
        with patch.dict(
            os.environ,
            {
                "OPENSCIENTIST_PROVIDER": "vertex",
                "ANTHROPIC_VERTEX_PROJECT_ID": "proj",
                "GOOGLE_APPLICATION_CREDENTIALS": str(creds),
                "GCP_BILLING_ACCOUNT_ID": "012345-ABCDEF",
                "CLOUD_ML_REGION": "us-east5",
            },
        ):
            provider = get_provider()
            assert provider.display_name == "Vertex AI"

    @patch.dict(os.environ, {"OPENSCIENTIST_PROVIDER": "unknown_xyz"})
    def test_unknown_raises_with_valid_options(self):
        with pytest.raises(ValueError, match="Valid options"):
            get_provider()


class TestProviderEnvironmentSwitching:
    """Regression tests for provider switching in the same process."""

    @staticmethod
    def _foundry_settings() -> MagicMock:
        settings = MagicMock()
        settings.provider.anthropic_foundry_resource = "lab-foundry"
        settings.provider.anthropic_foundry_base_url = None
        settings.provider.anthropic_foundry_api_key = "foundry-key"
        settings.provider.anthropic_default_sonnet_model = "claude-sonnet-4-5"
        settings.provider.anthropic_default_haiku_model = None
        settings.provider.anthropic_default_opus_model = None
        return settings

    @staticmethod
    def _anthropic_settings() -> MagicMock:
        settings = MagicMock()
        settings.provider.anthropic_api_key = "sk-ant-test-key"
        settings.provider.claude_code_oauth_token = None
        settings.provider.model = "claude-sonnet-4-6"
        return settings

    @staticmethod
    def _cborg_settings() -> MagicMock:
        settings = MagicMock()
        settings.provider.anthropic_auth_token = "cborg-token"
        settings.provider.anthropic_base_url = "https://api.cborg.lbl.gov"
        settings.provider.model = "claude-sonnet-4-6"
        return settings

    @staticmethod
    def _vertex_settings() -> MagicMock:
        settings = MagicMock()
        settings.provider.anthropic_vertex_project_id = "vertex-project"
        settings.provider.google_application_credentials = "/tmp/vertex-creds.json"
        settings.provider.gcp_billing_account_id = "012345-ABCDEF"
        settings.provider.cloud_ml_region = "us-east5"
        settings.provider.model = "claude-sonnet-4-5@20250929"
        settings.provider.vertex_region_claude_4_5_sonnet = None
        settings.provider.vertex_region_claude_4_5_haiku = None
        return settings

    @staticmethod
    def _bedrock_settings() -> MagicMock:
        settings = MagicMock()
        settings.provider.aws_region = "us-east-1"
        settings.provider.aws_access_key_id = "AKIA..."
        settings.provider.aws_secret_access_key = "secret"
        settings.provider.aws_profile = None
        settings.provider.aws_bearer_token_bedrock = None
        settings.provider.model = "claude-sonnet-4-5"
        settings.provider.anthropic_small_fast_model = "claude-haiku-4-5"
        return settings

    @pytest.mark.parametrize(
        (
            "provider_cls",
            "settings_patch_target",
            "settings_factory_name",
            "expects_bedrock_flag",
        ),
        [
            (
                AnthropicProvider,
                "openscientist.providers.anthropic.get_settings",
                "_anthropic_settings",
                False,
            ),
            (
                CborgProvider,
                "openscientist.providers.cborg.get_settings",
                "_cborg_settings",
                False,
            ),
            (
                VertexProvider,
                "openscientist.providers.vertex.get_settings",
                "_vertex_settings",
                False,
            ),
            (
                BedrockProvider,
                "openscientist.providers.bedrock.get_settings",
                "_bedrock_settings",
                True,
            ),
        ],
    )
    def test_switching_away_from_foundry_clears_foundry_flag(
        self,
        provider_cls: type[AnthropicProvider | CborgProvider | VertexProvider | BedrockProvider],
        settings_patch_target: str,
        settings_factory_name: str,
        expects_bedrock_flag: bool,
    ) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with patch(
                "openscientist.providers.foundry.get_settings",
                return_value=self._foundry_settings(),
            ):
                FoundryProvider().setup_environment()

            assert os.environ.get("CLAUDE_CODE_USE_FOUNDRY") == "1"

            settings_factory = getattr(self, settings_factory_name)
            patchers = [patch(settings_patch_target, return_value=settings_factory())]
            if provider_cls is VertexProvider:
                patchers.append(
                    patch("openscientist.providers.vertex.os.path.exists", return_value=True)
                )
            # The base reads the shared settings for the model warning.
            if provider_cls in (AnthropicProvider, CborgProvider):
                patchers.append(
                    patch(
                        "openscientist.providers.base.get_settings", return_value=settings_factory()
                    )
                )

            with ExitStack() as stack:
                for patcher in patchers:
                    stack.enter_context(patcher)
                provider_cls().setup_environment()

            assert "CLAUDE_CODE_USE_FOUNDRY" not in os.environ
            if expects_bedrock_flag:
                assert os.environ.get("CLAUDE_CODE_USE_BEDROCK") == "1"


def test_base_provider_does_not_resolve_context_window_app_side() -> None:
    """Only self-hosted providers probe a live server, so the base (and hosted
    providers) inject no window at launch."""
    from types import SimpleNamespace

    stub = StubProvider()
    assert stub.probe_context_window() is None
    with patch(
        "openscientist.providers.base.get_settings",
        return_value=SimpleNamespace(
            provider=SimpleNamespace(model_context_tokens=None, model_image_input=None)
        ),
    ):
        assert stub.prelaunch_model_env() == {}


# ─── live_check dispatch ─────────────────────────────────────────────────────


def test_live_check_reports_settings_validation_errors() -> None:
    """A settings-level error (the model format) fails the check without reaching the network."""
    result = AnthropicProvider.live_check(
        "anthropic", {"ANTHROPIC_API_KEY": "sk-test", "OPENSCIENTIST_MODEL": "gpt-4o"}
    )
    assert not result.ok
    assert "OPENSCIENTIST_MODEL" in result.detail


def test_live_check_without_a_provider_override_reports_no_check() -> None:
    """A provider that leaves the base _live_check in place reports no check."""
    result = StubProvider.live_check("stub", {})
    assert result.ok


@pytest.fixture
def provider_credentials(monkeypatch, tmp_path):
    credentials = {
        key: f"sk-real-{key.lower()}"
        for key in (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_OAUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "ANTHROPIC_FOUNDRY_API_KEY",
            "OPENAI_API_KEY",
            "CODEX_API_KEY",
            "AZURE_OPENAI_API_KEY",
            "AZURE_CLIENT_SECRET",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_BEARER_TOKEN_BEDROCK",
            "GOOGLE_CLOUD_ACCESS_TOKEN",
            "VLLM_API_KEY",
            "LLAMACPP_API_KEY",
        )
    }
    gcp_credentials = tmp_path / "gcp.json"
    gcp_credentials.write_text('{"type": "service_account"}')
    credentials["GOOGLE_APPLICATION_CREDENTIALS"] = str(gcp_credentials)
    for key, value in credentials.items():
        monkeypatch.setenv(key, value)
    for key, value in {
        "ANTHROPIC_BASE_URL": "https://api.cborg.lbl.gov",
        "ANTHROPIC_FOUNDRY_RESOURCE": "foundry-resource",
        "ANTHROPIC_FOUNDRY_BASE_URL": "https://foundry-resource.services.ai.azure.com/anthropic",
        "AZURE_OPENAI_RESOURCE": "azure-resource",
        "ANTHROPIC_VERTEX_PROJECT_ID": "vertex-project",
        "GCP_BILLING_ACCOUNT_ID": "012345-ABCDEF",
        "CLOUD_ML_REGION": "us-east5",
        "AWS_REGION": "us-east-1",
        "AWS_PROFILE": "bedrock-profile",
        "CODEX_AUTH_HOST_PATH": str(tmp_path / "codex-auth.json"),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("OPENSCIENTIST_MODEL", raising=False)
    clear_settings_cache()
    yield credentials
    clear_settings_cache()


def _alternative_choices() -> list[object]:
    """Every provider once per member of its alternatives, so each credential path is checked."""
    return [
        pytest.param(provider_id, keep, id=f"{provider_id}-{keep}")
        for provider_id in provider_ids()
        for keep in range(
            max(
                (len(group) for group in provider_class(provider_id).setup_alternatives()),
                default=1,
            )
        )
    ]


def _keep_one_alternative(monkeypatch, provider_id: str, keep: int) -> None:
    """Unset every alternative but member ``keep`` of each group, since a provider refuses several together."""
    for group in provider_class(provider_id).setup_alternatives():
        for index, member in enumerate(group):
            if index != keep % len(group):
                for alias in member:
                    monkeypatch.delenv(alias, raising=False)
    clear_settings_cache()


@pytest.mark.parametrize(("provider_id", "keep"), _alternative_choices())
@pytest.mark.parametrize("proxy_mode", ["routed", "no-route", "credential-override"])
def test_proxied_container_env_excludes_every_real_credential(
    monkeypatch, provider_credentials, provider_id, keep, proxy_mode
):
    monkeypatch.setenv("OPENSCIENTIST_PROVIDER", provider_id)
    if provider_id in ("vllm", "llamacpp", "azure-openai"):
        monkeypatch.setenv("OPENSCIENTIST_MODEL", "served-model")
    _keep_one_alternative(monkeypatch, provider_id, keep)
    provider = get_provider()
    if proxy_mode == "no-route":
        monkeypatch.setattr(provider, "proxy_env_overrides", lambda **kwargs: {})
    elif proxy_mode == "credential-override":
        monkeypatch.setattr(
            provider,
            "proxy_env_overrides",
            lambda **kwargs: provider.container_env(get_settings().provider),
        )
    env = provider.proxied_container_env(
        proxy_base_url="http://proxy:8081", placeholder="job-placeholder"
    )
    for secret in provider_credentials.values():
        assert all(secret not in value for value in env.values()), env


@pytest.mark.parametrize(
    ("provider_id", "oauth_only", "container_key", "harness_key"),
    [
        ("anthropic", False, "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
        ("anthropic", True, "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_OAUTH_TOKEN"),
        ("cborg", False, "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"),
    ],
)
def test_proxied_anthropic_credentials_reach_both_harnesses(
    monkeypatch, provider_credentials, provider_id, oauth_only, container_key, harness_key
):
    monkeypatch.setenv("OPENSCIENTIST_PROVIDER", provider_id)
    _keep_one_alternative(monkeypatch, provider_id, 1 if oauth_only else 0)
    provider = get_provider()
    proxy = "http://proxy:8081"
    env = provider.proxied_container_env(proxy_base_url=proxy, placeholder="job-placeholder")
    assert env[container_key] == "job-placeholder"
    for key in provider_credentials:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    clear_settings_cache()
    env.update(get_provider().harness_env(proxy=proxy))
    assert env[harness_key] == "job-placeholder"
    for secret in provider_credentials.values():
        assert all(secret not in value for value in env.values()), env
