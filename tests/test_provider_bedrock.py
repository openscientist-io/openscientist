"""Tests for AWS Bedrock provider."""

import os
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from openscientist.providers.bedrock import BedrockProvider, SigV4Signing, sigv4_signing_for


def verify_sigv4(
    recorded: dict, *, access_key: str, secret: str, region: str, service: str = "bedrock-runtime"
) -> None:
    """Recompute the SigV4 signature over the stub's received request and check
    the ``Authorization`` header the proxy sent. A match means the forwarded
    request verifies against the web's credential.

    botocore stamps a request with the current time as it signs, so the clock
    is set to the recorded ``X-Amz-Date`` and the check signs at that instant."""
    from botocore.auth import SIGV4_TIMESTAMP, SigV4Auth  # type: ignore[import-untyped]
    from botocore.awsrequest import AWSRequest  # type: ignore[import-untyped]
    from botocore.credentials import Credentials  # type: ignore[import-untyped]

    url = f"https://{recorded['host']}{recorded['path']}"
    if recorded["query"]:
        url = f"{url}?{recorded['query']}"
    request = AWSRequest(method=recorded["method"], url=url)
    if recorded["body"]:
        request.data = recorded["body"]
    signed_at = datetime.strptime(recorded["headers"]["x-amz-date"], SIGV4_TIMESTAMP)
    with patch("botocore.auth.get_current_datetime", return_value=signed_at):
        SigV4Auth(Credentials(access_key, secret), service, region).add_auth(request)
    assert request.headers["Authorization"] == recorded["headers"]["authorization"]


class TestBedrockProviderValidation:
    """Tests for Bedrock provider configuration validation."""

    def test_no_region_raises(self):
        mock_settings = MagicMock()
        mock_settings.provider.aws_region = None
        mock_settings.provider.aws_access_key_id = "key"
        mock_settings.provider.aws_secret_access_key = "secret"
        mock_settings.provider.aws_profile = None
        mock_settings.provider.aws_bearer_token_bedrock = None
        mock_settings.provider.model = "model"
        mock_settings.provider.anthropic_small_fast_model = "haiku"

        with pytest.raises(ValueError, match="AWS_REGION"):
            BedrockProvider((mock_settings).provider)

    def test_no_credentials_raises(self):
        mock_settings = MagicMock()
        mock_settings.provider.aws_region = "us-east-1"
        mock_settings.provider.aws_access_key_id = None
        mock_settings.provider.aws_secret_access_key = None
        mock_settings.provider.aws_profile = None
        mock_settings.provider.aws_bearer_token_bedrock = None
        mock_settings.provider.model = "model"
        mock_settings.provider.anthropic_small_fast_model = "haiku"

        with pytest.raises(ValueError, match="AWS credentials"):
            BedrockProvider((mock_settings).provider)

    def test_valid_access_key_config(self):
        mock_settings = MagicMock()
        mock_settings.provider.aws_region = "us-east-1"
        mock_settings.provider.aws_access_key_id = "AKIA..."
        mock_settings.provider.aws_secret_access_key = "secret"
        mock_settings.provider.aws_profile = None
        mock_settings.provider.aws_bearer_token_bedrock = None
        mock_settings.provider.model = "model"
        mock_settings.provider.anthropic_small_fast_model = "haiku"

        provider = BedrockProvider((mock_settings).provider)
        assert "bedrock" in provider.display_name.lower()

    def test_valid_profile_config(self):
        mock_settings = MagicMock()
        mock_settings.provider.aws_region = "us-west-2"
        mock_settings.provider.aws_access_key_id = None
        mock_settings.provider.aws_secret_access_key = None
        mock_settings.provider.aws_profile = "my-profile"
        mock_settings.provider.aws_bearer_token_bedrock = None
        mock_settings.provider.model = "model"
        mock_settings.provider.anthropic_small_fast_model = "haiku"

        provider = BedrockProvider((mock_settings).provider)
        assert provider.display_name == "AWS Bedrock"

    def test_valid_bearer_token_config(self):
        mock_settings = MagicMock()
        mock_settings.provider.aws_region = "eu-west-1"
        mock_settings.provider.aws_access_key_id = None
        mock_settings.provider.aws_secret_access_key = None
        mock_settings.provider.aws_profile = None
        mock_settings.provider.aws_bearer_token_bedrock = "bearer-tok"
        mock_settings.provider.model = "model"
        mock_settings.provider.anthropic_small_fast_model = "haiku"

        provider = BedrockProvider((mock_settings).provider)
        assert provider.display_name == "AWS Bedrock"


class TestBedrockSetupEnvironment:
    """Tests for setup_environment()."""

    def _make_provider(self):
        mock_settings = MagicMock()
        mock_settings.provider.aws_region = "us-east-1"
        mock_settings.provider.aws_access_key_id = "AKIA..."
        mock_settings.provider.aws_secret_access_key = "secret"
        mock_settings.provider.aws_profile = None
        mock_settings.provider.aws_bearer_token_bedrock = None
        mock_settings.provider.model = "model"
        mock_settings.provider.anthropic_small_fast_model = "haiku"
        return mock_settings

    def test_sets_bedrock_flag(self):
        mock_settings = self._make_provider()

        with patch.dict(os.environ, {}, clear=False):
            provider = BedrockProvider((mock_settings).provider)
            provider.setup_environment()
            assert os.environ.get("CLAUDE_CODE_USE_BEDROCK") == "1"

    def test_clears_vertex_vars(self):
        mock_settings = self._make_provider()

        with patch.dict(
            os.environ, {"CLAUDE_CODE_USE_VERTEX": "1", "ANTHROPIC_VERTEX_PROJECT_ID": "proj"}
        ):
            provider = BedrockProvider((mock_settings).provider)
            provider.setup_environment()
            assert "CLAUDE_CODE_USE_VERTEX" not in os.environ
            assert "ANTHROPIC_VERTEX_PROJECT_ID" not in os.environ

    def test_clears_empty_vars(self):
        mock_settings = self._make_provider()

        with patch.dict(os.environ, {"AWS_BEARER_TOKEN_BEDROCK": "", "ANTHROPIC_AUTH_TOKEN": ""}):
            provider = BedrockProvider((mock_settings).provider)
            provider.setup_environment()
            # Empty string vars should be removed
            assert "AWS_BEARER_TOKEN_BEDROCK" not in os.environ
            assert "ANTHROPIC_AUTH_TOKEN" not in os.environ

    def test_clears_api_key(self):
        mock_settings = self._make_provider()

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test"}):
            provider = BedrockProvider((mock_settings).provider)
            provider.setup_environment()
            assert "ANTHROPIC_API_KEY" not in os.environ


def _mock_settings(
    *,
    region: str | None = "us-east-1",
    access_key: str | None = "AKIATEST",
    secret: str | None = "secret-key",
    token: str | None = None,
    profile: str | None = None,
    bearer: str | None = None,
    model: str | None = "claude-sonnet-4-6",
) -> MagicMock:
    mock_settings = MagicMock()
    mock_settings.provider.aws_region = region
    mock_settings.provider.aws_access_key_id = access_key
    mock_settings.provider.aws_secret_access_key = secret
    mock_settings.provider.aws_session_token = token
    mock_settings.provider.aws_profile = profile
    mock_settings.provider.aws_bearer_token_bedrock = bearer
    mock_settings.provider.model = model
    return mock_settings


class TestBedrockClaudeCompatible:
    """Tests for the ClaudeCompatible family methods."""

    def test_id_is_bedrock(self) -> None:
        assert BedrockProvider((_mock_settings()).provider).id == "bedrock"

    def test_display_name_is_aws_bedrock(self) -> None:
        assert BedrockProvider((_mock_settings()).provider).display_name == "AWS Bedrock"

    def test_is_claude_compatible_and_provider(self) -> None:
        from openscientist.providers.base import (
            ClaudeCompatible,
            CodexCompatible,
            Provider,
        )

        provider = BedrockProvider((_mock_settings()).provider)
        assert isinstance(provider, Provider)
        assert isinstance(provider, ClaudeCompatible)
        assert not isinstance(provider, CodexCompatible)

    def test_validate_required_config_ok(self) -> None:
        assert BedrockProvider.required_config_errors(_mock_settings().provider) == []

    def test_validate_required_config_errors_when_unset(self) -> None:
        unset = _mock_settings(region=None, access_key=None, secret=None)
        errors = BedrockProvider.required_config_errors(unset.provider)
        assert len(errors) == 2
        assert any("AWS_REGION" in e for e in errors)
        assert any("credentials" in e.lower() for e in errors)

    def test_claude_sdk_env_holds_no_aws_credential(self) -> None:
        # The web signs every request, so the container env carries only the
        # routing flag and the region, never the AWS credential.
        settings = _mock_settings(region="eu-west-1", access_key="AKIA9", secret="shh")
        env = BedrockProvider((settings).provider).claude_sdk_env()
        assert env == {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "AWS_REGION": "eu-west-1",
        }

    def test_claude_sdk_env_omits_bearer_and_profile(self) -> None:
        settings = _mock_settings(
            region="us-east-1",
            access_key=None,
            secret=None,
            profile="bedrock-prof",
            bearer="bt-real",
        )
        env = BedrockProvider.container_env(settings.provider)
        assert env == {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "AWS_REGION": "us-east-1",
        }

    def test_claude_model_name_uses_configured_model(self) -> None:
        settings = _mock_settings(model="bedrock-custom")
        assert BedrockProvider((settings).provider).claude_model_name() == "bedrock-custom"


class TestSigV4Signing:
    """The proxy-side AWS SigV4 signing: resolves through botocore's chain,
    refreshes as botocore does, and signs the bedrock-runtime host."""

    def test_signs_with_the_web_credentials(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "TESTAKID")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "TESTSECRET")
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        signing = SigV4Signing(region="us-east-1")
        headers = signing.credential_headers(
            method="POST", path="/model/m/invoke", query="", body=b"{}"
        )
        assert headers["authorization"].startswith("AWS4-HMAC-SHA256")
        assert "/us-east-1/bedrock-runtime/aws4_request" in headers["authorization"]
        assert "x-amz-date" in headers

    def test_signature_verifies_against_the_web_credential(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "TESTAKID")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "TESTSECRET")
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        signing = SigV4Signing(region="eu-west-2")
        path = "/model/us.anthropic.claude-sonnet-5-5/invoke-with-response-stream"
        headers = signing.credential_headers(method="POST", path=path, query="", body=b"{}")
        # The stub receives the request to the regional host; verify it.
        verify_sigv4(
            {
                "method": "POST",
                "host": "bedrock-runtime.eu-west-2.amazonaws.com",
                "path": path,
                "query": "",
                "headers": {
                    "authorization": headers["authorization"],
                    "x-amz-date": headers["x-amz-date"],
                },
                "body": b"{}",
            },
            access_key="TESTAKID",
            secret="TESTSECRET",
            region="eu-west-2",
        )

    def test_a_signature_made_in_an_earlier_second_still_verifies(self, monkeypatch) -> None:
        """The check uses the date the request was signed with, so a signature
        made a second before the check still verifies."""
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "TESTAKID")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "TESTSECRET")
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        signing = SigV4Signing(region="us-east-1")
        path = "/model/m/invoke"
        with patch("botocore.auth.get_current_datetime", return_value=datetime(2020, 1, 1)):
            headers = signing.credential_headers(method="POST", path=path, query="", body=b"{}")
        verify_sigv4(
            {
                "method": "POST",
                "host": "bedrock-runtime.us-east-1.amazonaws.com",
                "path": path,
                "query": "",
                "headers": {
                    "authorization": headers["authorization"],
                    "x-amz-date": headers["x-amz-date"],
                },
                "body": b"{}",
            },
            access_key="TESTAKID",
            secret="TESTSECRET",
            region="us-east-1",
        )

    def test_a_wrong_credential_fails_verification(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "TESTAKID")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "TESTSECRET")
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        signing = SigV4Signing(region="us-east-1")
        path = "/model/m/invoke"
        headers = signing.credential_headers(method="POST", path=path, query="", body=b"{}")
        with pytest.raises(AssertionError):
            verify_sigv4(
                {
                    "method": "POST",
                    "host": "bedrock-runtime.us-east-1.amazonaws.com",
                    "path": path,
                    "query": "",
                    "headers": {
                        "authorization": headers["authorization"],
                        "x-amz-date": headers["x-amz-date"],
                    },
                    "body": b"{}",
                },
                access_key="OTHERAKID",
                secret="OTHERSECRET",
                region="us-east-1",
            )

    def test_the_session_token_is_signed(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "TESTAKID")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "TESTSECRET")
        monkeypatch.setenv("AWS_SESSION_TOKEN", "sess-token")
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        signing = SigV4Signing(region="us-east-1")
        headers = signing.credential_headers(
            method="POST", path="/model/m/invoke", query="", body=b"{}"
        )
        assert headers["x-amz-security-token"] == "sess-token"
        assert "x-amz-security-token" in headers["authorization"].lower().split("signedheaders=")[1]

    def test_upstream_url_is_the_bedrock_host(self) -> None:
        signing = SigV4Signing(region="us-east-1")
        assert signing.base_url == "https://bedrock-runtime.us-east-1.amazonaws.com"
        assert (
            signing.upstream_url(base_url=signing.base_url, path="/model/m/invoke", query="x=1")
            == "https://bedrock-runtime.us-east-1.amazonaws.com/model/m/invoke?x=1"
        )

    def test_missing_credentials_refuse_to_sign(self, monkeypatch) -> None:
        for key in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_PROFILE",
        ):
            monkeypatch.delenv(key, raising=False)

        class _EmptySession:
            def get_credentials(self):
                return None

        from openscientist.exceptions import ProviderError

        signing = SigV4Signing(region="us-east-1", session=_EmptySession())
        with pytest.raises(ProviderError, match="AWS credentials"):
            signing.credential_headers(method="POST", path="/x", query="", body=b"{}")


class _FrozenCreds:
    def __init__(self, access: str, secret: str) -> None:
        self.access_key = access
        self.secret_key = secret
        self.token = None


class _RefreshableCreds:
    """Mimics a refreshable botocore credential: each frozen read returns the
    next key in a sequence, so a refresh yields a different signature."""

    def __init__(self) -> None:
        self._seq = 0

    def get_frozen_credentials(self) -> _FrozenCreds:
        self._seq += 1
        return _FrozenCreds(f"AK-{self._seq}", f"SK-{self._seq}")


class _FakeSession:
    def __init__(self, credentials: object) -> None:
        self._credentials = credentials

    def get_credentials(self):
        return self._credentials


class TestSigV4Refresh:
    """The signing re-reads the credential's frozen value per request, the way
    botocore refreshes a credential past its staleness window."""

    def test_a_refreshed_credential_changes_the_signature(self) -> None:
        signing = SigV4Signing(region="us-east-1", session=_FakeSession(_RefreshableCreds()))
        first = signing.credential_headers(method="POST", path="/x", query="", body=b"{}")
        second = signing.credential_headers(method="POST", path="/x", query="", body=b"{}")
        assert first["authorization"] != second["authorization"]
        # Each signature verifies against the key it was frozen with.
        verify_sigv4(
            {
                "method": "POST",
                "host": "bedrock-runtime.us-east-1.amazonaws.com",
                "path": "/x",
                "query": "",
                "headers": {
                    "authorization": first["authorization"],
                    "x-amz-date": first["x-amz-date"],
                },
                "body": b"{}",
            },
            access_key="AK-1",
            secret="SK-1",
            region="us-east-1",
        )
        verify_sigv4(
            {
                "method": "POST",
                "host": "bedrock-runtime.us-east-1.amazonaws.com",
                "path": "/x",
                "query": "",
                "headers": {
                    "authorization": second["authorization"],
                    "x-amz-date": second["x-amz-date"],
                },
                "body": b"{}",
            },
            access_key="AK-2",
            secret="SK-2",
            region="us-east-1",
        )

    def test_sigv4_signing_for_caches_per_region_and_credential(self) -> None:
        first = _mock_settings(access_key="AK-ONE", secret="SK-ONE").provider
        again = _mock_settings(access_key="AK-ONE", secret="SK-ONE").provider
        other_key = _mock_settings(access_key="AK-TWO", secret="SK-TWO").provider
        signing = sigv4_signing_for("us-east-1", first)
        assert signing is sigv4_signing_for("us-east-1", again)
        assert signing is not sigv4_signing_for("us-east-1", other_key)
        assert signing is not sigv4_signing_for("eu-west-1", first)


def _signed_with(signing: object, *, access_key: str, secret: str, region: str) -> None:
    """Check that a request ``signing`` signs verifies against the given key."""
    path = "/model/m/invoke"
    headers = signing.credential_headers(  # type: ignore[attr-defined]
        method="POST", path=path, query="", body=b"{}"
    )
    verify_sigv4(
        {
            "method": "POST",
            "host": f"bedrock-runtime.{region}.amazonaws.com",
            "path": path,
            "query": "",
            "headers": {
                "authorization": headers["authorization"],
                "x-amz-date": headers["x-amz-date"],
            },
            "body": b"{}",
        },
        access_key=access_key,
        secret=secret,
        region=region,
    )


class TestProfileCredentials:
    """Each profile signs with the AWS credentials it holds, whatever the web
    process's own environment holds."""

    @pytest.fixture(autouse=True)
    def _ambient_keys(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AMBIENTAK")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "AMBIENTSK")
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
        credentials = tmp_path / "credentials"
        credentials.write_text(
            "[named]\naws_access_key_id = NAMEDAK\naws_secret_access_key = NAMEDSK\n"
        )
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))

    def test_a_profile_holding_keys_signs_with_them(self) -> None:
        settings = _mock_settings(region="eu-west-1", access_key="PROFILEAK", secret="PROFILESK")
        upstream = BedrockProvider(settings.provider).llm_upstream()
        assert upstream is not None
        _signed_with(
            upstream.signing, access_key="PROFILEAK", secret="PROFILESK", region="eu-west-1"
        )

    def test_two_profiles_in_one_region_sign_with_their_own_keys(self) -> None:
        for access_key, secret in (("FIRSTAK", "FIRSTSK"), ("SECONDAK", "SECONDSK")):
            settings = _mock_settings(region="us-east-1", access_key=access_key, secret=secret)
            upstream = BedrockProvider(settings.provider).llm_upstream()
            assert upstream is not None
            _signed_with(upstream.signing, access_key=access_key, secret=secret, region="us-east-1")

    def test_a_profile_naming_an_aws_profile_signs_with_that_profile(self) -> None:
        settings = _mock_settings(region="us-east-1", access_key=None, secret=None, profile="named")
        upstream = BedrockProvider(settings.provider).llm_upstream()
        assert upstream is not None
        _signed_with(upstream.signing, access_key="NAMEDAK", secret="NAMEDSK", region="us-east-1")

    def test_the_profile_session_token_is_signed(self) -> None:
        settings = _mock_settings(
            region="us-east-1", access_key="PROFILEAK", secret="PROFILESK", token="profile-token"
        )
        upstream = BedrockProvider(settings.provider).llm_upstream()
        assert upstream is not None
        headers = upstream.signing.credential_headers(
            method="POST", path="/model/m/invoke", query="", body=b"{}"
        )
        assert headers["x-amz-security-token"] == "profile-token"


class TestBedrockUpstream:
    """The proxy's upstream for Bedrock: the web signs (SigV4) or injects the
    bearer, and the container holds no credential of its own."""

    def test_sigv4_upstream_signs_with_the_web_credential(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "TESTAKID")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "TESTSECRET")
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
        settings = _mock_settings(region="eu-west-1", bearer=None)
        upstream = BedrockProvider((settings).provider).llm_upstream()
        assert upstream is not None
        assert upstream.base_url == "https://bedrock-runtime.eu-west-1.amazonaws.com"
        assert isinstance(upstream.signing, SigV4Signing)

    def test_bearer_upstream_injects_the_bearer(self) -> None:
        settings = _mock_settings(
            region="us-east-1", access_key=None, secret=None, bearer="bt-real"
        )
        upstream = BedrockProvider((settings).provider).llm_upstream()
        assert upstream is not None
        assert upstream.base_url == "https://bedrock-runtime.us-east-1.amazonaws.com"
        assert upstream.signing is not None

    def test_upstream_is_none_without_a_region(self) -> None:
        # Constructed with a valid region, then reads a region-less config:
        # no region, no host, so the proxy has no upstream to forward to.
        valid = _mock_settings(region="us-east-1", access_key="AKIA9", secret="shh")
        provider = BedrockProvider((valid).provider)
        no_region = _mock_settings(region=None, access_key="AKIA9", secret="shh")
        provider.settings = (no_region).provider
        assert provider.llm_upstream() is None


class TestBedrockProxiedContainerEnv:
    """The container env for Bedrock: routed at the proxy, holding no AWS
    credential, with the gateway bearer (SigV4) or the Bedrock bearer."""

    def test_sigv4_gateway_mode_routes_the_container_through_the_proxy(self) -> None:
        settings = _mock_settings(region="us-east-1", access_key="AKIA9", secret="shh", bearer=None)
        env = BedrockProvider((settings).provider).proxy_env_overrides(
            proxy_base_url="http://openscientist:8081", placeholder="job-1.tok"
        )
        assert env == {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "ANTHROPIC_BEDROCK_BASE_URL": "http://openscientist:8081",
            "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
            "ANTHROPIC_AUTH_TOKEN": "job-1.tok",
        }

    def test_bearer_mode_sets_the_bedrock_bearer(self) -> None:
        settings = _mock_settings(
            region="us-east-1", access_key=None, secret=None, bearer="bt-real"
        )
        env = BedrockProvider((settings).provider).proxy_env_overrides(
            proxy_base_url="http://openscientist:8081", placeholder="job-1.tok"
        )
        assert env["ANTHROPIC_BEDROCK_BASE_URL"] == "http://openscientist:8081"
        assert env["AWS_BEARER_TOKEN_BEDROCK"] == "job-1.tok"
        assert "CLAUDE_CODE_SKIP_BEDROCK_AUTH" not in env

    def test_airgap_posture_is_the_proxy(self) -> None:
        from openscientist.providers.base import AirgapEgress

        sigv4 = _mock_settings(region="us-east-1", access_key="AKIA9", secret="shh")
        assert BedrockProvider.airgap_posture(sigv4.provider).mode == AirgapEgress.PROXY
        bearer = _mock_settings(region="us-east-1", access_key=None, secret=None, bearer="bt-real")
        assert BedrockProvider.airgap_posture(bearer.provider).mode == AirgapEgress.PROXY


class TestBedrockOmpHarness:
    """omp at Bedrock is refused: it cannot be routed through the proxy, so it
    fails fast at launch with no direct egress and no in-container credential."""

    def test_omp_sigv4_is_refused(self) -> None:
        settings = _mock_settings(region="us-east-1", access_key="AKIA9", secret="shh")
        with pytest.raises(ValueError, match="omp harness"):
            BedrockProvider((settings).provider).harness_env(proxy="http://openscientist:8081")

    def test_omp_bearer_is_refused(self) -> None:
        settings = _mock_settings(
            region="us-east-1", access_key=None, secret=None, bearer="bt-real"
        )
        with pytest.raises(ValueError, match="omp harness"):
            BedrockProvider((settings).provider).harness_env(proxy="http://openscientist:8081")
