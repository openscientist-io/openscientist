"""AWS Bedrock provider (cost tracking via AWS Cost Explorer)."""

import logging
import os
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from openscientist.exceptions import ProviderError
from openscientist.providers.base import (
    AirgapEgress,
    AirgapPosture,
    Alternatives,
    BillingAccount,
    ClaudeCompatible,
    CostInfo,
    LiveCheckResult,
    LlmUpstream,
    SetupQuestion,
    StaticHeadersSigning,
    UpstreamSigning,
    env_from_pairs,
    month_start,
)
from openscientist.settings import ProviderSettings

from ._env_cleanup import VERTEX_PROVIDER_ENV_VARS, clear_empty_env_vars

logger = logging.getLogger(__name__)


class SigV4Signing(UpstreamSigning):
    """Signs each forwarded request with a web-side AWS credential (SigV4).

    The credential is resolved through the botocore session and refreshed as
    botocore does: each request reads its frozen value, renewing a refreshable
    credential past its staleness window. Region and service come from the
    provider settings, since the Bedrock host is fixed by them, not named by
    the request path.
    """

    def __init__(
        self, *, region: str, service: str = "bedrock-runtime", session: object = None
    ) -> None:
        if session is None:
            import botocore.session  # type: ignore[import-untyped]

            session = botocore.session.Session()
        self._session = session
        self._region = region
        self._service = service
        self._host = f"{service}.{region}.amazonaws.com"
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str:
        return f"https://{self._host}"

    def credential_headers(
        self, *, method: str, path: str, query: str, body: bytes
    ) -> dict[str, str]:
        import botocore.auth  # type: ignore[import-untyped]
        from botocore.awsrequest import AWSRequest  # type: ignore[import-untyped]

        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{query}"
        request = AWSRequest(method=method.upper(), url=url)
        if body:
            request.data = body
        botocore.auth.SigV4Auth(self._credentials(), self._service, self._region).add_auth(request)
        # Lowercase the keys, matching the other signers, so the proxy's header
        # filtering (which is case-insensitive) sees a uniform shape.
        return {key.lower(): value for key, value in request.headers.items()}

    def _credentials(self) -> object:
        with self._lock:
            credentials = self._session.get_credentials()  # type: ignore[attr-defined]
            if credentials is None:
                raise ProviderError(
                    "AWS credentials are not available, so the LLM proxy cannot sign Bedrock "
                    "SigV4 requests. Set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY (or "
                    "AWS_PROFILE) on the model profile."
                )
            # get_frozen_credentials renews a refreshable credential past its
            # staleness window, the way botocore itself refreshes it.
            return credentials.get_frozen_credentials()


def aws_session(provider: ProviderSettings) -> object:
    """A botocore session on the profile's own AWS credentials, its access keys
    or else its named AWS profile, never the web process's environment keys."""
    import botocore.session  # type: ignore[import-untyped]

    if provider.aws_access_key_id and provider.aws_secret_access_key:
        session = botocore.session.Session()
        session.set_credentials(
            provider.aws_access_key_id,
            provider.aws_secret_access_key,
            provider.aws_session_token,
        )
        return session
    return botocore.session.Session(profile=provider.aws_profile)


#: The web-side AWS SigV4 signing, cached per service, region and credential
#: for the process's life, so botocore's credential chain is resolved once.
_sigv4_signings: dict[tuple[str | None, ...], "SigV4Signing"] = {}
_sigv4_signings_lock = threading.Lock()


def sigv4_signing_for(
    region: str, provider: ProviderSettings, *, service: str = "bedrock-runtime"
) -> "SigV4Signing":
    """The SigV4 signing in ``region`` with ``provider``'s AWS credentials,
    built once per process."""
    key = (
        service,
        region,
        provider.aws_access_key_id,
        provider.aws_secret_access_key,
        provider.aws_session_token,
        provider.aws_profile,
    )
    with _sigv4_signings_lock:
        signing = _sigv4_signings.get(key)
        if signing is None:
            signing = SigV4Signing(region=region, service=service, session=aws_session(provider))
            _sigv4_signings[key] = signing
        return signing


def _bedrock_base_url(region: str) -> str:
    return f"https://bedrock-runtime.{region}.amazonaws.com"


class BedrockProvider(ClaudeCompatible):
    """AWS Bedrock provider."""

    streams_tool_input = True

    @property
    def id(self) -> str:
        return "bedrock"

    display_name = "AWS Bedrock"
    credential_env_keys = ("AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_AUTH_TOKEN")

    mode_flag = "CLAUDE_CODE_USE_BEDROCK"
    default_claude_model = "us.anthropic.claude-sonnet-5-5"

    @classmethod
    def validate_model_format(cls, model: str | None) -> str | None:
        return cls.model_format_error(
            model,
            r"^([a-z]+\.anthropic\.claude-.+-v\d+:\d+|arn:aws:bedrock:)",
            "a Bedrock model id ('<region>.anthropic.claude-<name>-v<n>:<n>' or an "
            "inference-profile ARN)",
        )

    @classmethod
    def required_config_errors(cls, provider: ProviderSettings) -> list[str]:
        errors = []
        if not provider.aws_region:
            errors.append("AWS_REGION not set (e.g., us-east-1)")
        has_access_key = provider.aws_access_key_id and provider.aws_secret_access_key
        if not (has_access_key or provider.aws_profile or provider.aws_bearer_token_bedrock):
            errors.append(
                "AWS credentials not configured. Set one of: "
                "AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, AWS_PROFILE, or AWS_BEARER_TOKEN_BEDROCK"
            )
        return errors

    @classmethod
    def setup_questions(cls) -> tuple[SetupQuestion, ...]:
        return (
            SetupQuestion("AWS_REGION", help="AWS region, e.g. us-east-1"),
            SetupQuestion("AWS_ACCESS_KEY_ID", kind="secret"),
            SetupQuestion("AWS_SECRET_ACCESS_KEY", kind="secret"),
            SetupQuestion("AWS_PROFILE", help="or an AWS profile, instead of access keys"),
            SetupQuestion(
                "AWS_BEARER_TOKEN_BEDROCK", kind="secret", help="or a Bedrock API bearer token"
            ),
            SetupQuestion(
                "OPENSCIENTIST_MODEL",
                help="Bedrock model id, e.g. us.anthropic.claude-sonnet-5-5-v2:0",
            ),
        )

    @classmethod
    def setup_alternatives(cls) -> Alternatives:
        # Cost Explorer signs with the keys or profile, so the bearer token stays out of the group.
        return ((("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"), ("AWS_PROFILE",)),)

    @classmethod
    def _live_check(cls, p: ProviderSettings) -> LiveCheckResult:
        if not p.aws_region:
            return LiveCheckResult(ok=True, detail="No AWS region to check with; skipped.")
        try:
            import boto3  # type: ignore[import-untyped]
            from botocore.config import Config  # type: ignore[import-untyped]
        except ImportError:
            return LiveCheckResult(ok=False, detail="boto3 is not installed; cannot reach Bedrock.")
        try:
            client = boto3.client(
                "bedrock-runtime",
                region_name=p.aws_region,
                config=Config(read_timeout=10, connect_timeout=10),
            )
            client.list_foundation_models()
        except Exception as exc:  # noqa: BLE001 - surface any SDK or auth error
            return LiveCheckResult(ok=False, detail=f"Bedrock ListFoundationModels failed: {exc}")
        return LiveCheckResult(ok=True, detail="Reached AWS Bedrock (ListFoundationModels).")

    @classmethod
    def container_env(cls, provider: ProviderSettings) -> dict[str, str]:
        """The container's Bedrock routing env. It carries no AWS credential, so
        the web signs every request (SigV4) or injects the bearer, and the
        container can hold none."""
        env = {"CLAUDE_CODE_USE_BEDROCK": "1"}
        env.update(env_from_pairs([("AWS_REGION", provider.aws_region)]))
        return env

    def claude_sdk_env(self) -> dict[str, str]:
        """Bedrock routing env for the claude-agent-sdk CLI (its container env)."""
        return type(self).container_env(self.settings)

    def llm_upstream(self) -> LlmUpstream | None:
        """The proxy's Bedrock upstream: the web signs (SigV4) or injects the
        bearer, and the request goes to the region's bedrock-runtime host."""
        p = self.settings
        if not p.aws_region:
            return None
        if p.aws_bearer_token_bedrock:
            return LlmUpstream(
                _bedrock_base_url(p.aws_region),
                StaticHeadersSigning({"authorization": f"Bearer {p.aws_bearer_token_bedrock}"}),
            )
        signing = sigv4_signing_for(p.aws_region, p)
        return LlmUpstream(signing.base_url, signing)

    def proxy_env_overrides(self, *, proxy_base_url: str, placeholder: str) -> dict[str, str]:
        """Route the container's Claude Code at the proxy's Bedrock gateway path.

        Claude Code sends the placeholder as a bearer, and the proxy signs it
        with the web's AWS credential (SigV4) or injects the real bearer."""
        p = self.settings
        if not p.aws_region:
            return {}
        if p.aws_bearer_token_bedrock:
            return {
                "CLAUDE_CODE_USE_BEDROCK": "1",
                "ANTHROPIC_BEDROCK_BASE_URL": proxy_base_url,
                "AWS_BEARER_TOKEN_BEDROCK": placeholder,
            }
        return {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "ANTHROPIC_BEDROCK_BASE_URL": proxy_base_url,
            "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
            "ANTHROPIC_AUTH_TOKEN": placeholder,
        }

    def harness_env(self, *, proxy: str | None) -> dict[str, str]:
        """Refuse omp at Bedrock: there is no safe route.

        omp signs Bedrock with SigV4 (the web's real credential) and exposes
        no endpoint-override env, so the proxy cannot verify its request.
        Refuse and fail fast at launch, rather than let omp reach AWS directly.
        """
        raise ValueError(
            "Bedrock cannot be routed under the omp harness: omp signs Bedrock with "
            "SigV4 and exposes no proxy endpoint override, so omp would reach AWS "
            "directly with the web's real credential. Run this provider under the "
            "claude_code harness, which the LLM proxy signs."
        )

    @classmethod
    def airgap_posture(cls, provider: ProviderSettings) -> AirgapPosture:
        # Bedrock traffic routes through the proxy, which signs with the web's
        # credential (SigV4) or injects the bearer, so an air-gapped job
        # reaches nothing but the proxy.
        return AirgapPosture(AirgapEgress.PROXY)

    def _validate_optional_config(self) -> list[str]:
        warnings = []

        if not self.settings.model:
            warnings.append("OPENSCIENTIST_MODEL not set (will use us.anthropic.claude-sonnet-5-5)")

        if not self.settings.anthropic_small_fast_model:
            warnings.append(
                "ANTHROPIC_SMALL_FAST_MODEL not set (will use us.anthropic.claude-haiku-4-5-20251001-v1:0)"
            )

        return warnings

    def _set_own_flag(self) -> None:
        os.environ["CLAUDE_CODE_USE_BEDROCK"] = "1"  # env-ok

    def _conflicting_env_vars(self) -> tuple[str, ...]:
        return VERTEX_PROVIDER_ENV_VARS + ("ANTHROPIC_API_KEY",)

    def setup_environment(self) -> None:
        super().setup_environment()

        # Clear empty vars that interfere with Bedrock auth. docker-compose
        # passes VAR=${VAR} through when the var is unset.
        empty_vars_to_clear = [
            "AWS_BEARER_TOKEN_BEDROCK",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
        ]
        clear_empty_env_vars(logger, empty_vars_to_clear)

        logger.info("Bedrock provider initialized (using AWS credentials)")

    def _holds_aws_credentials(self) -> bool:
        p = self.settings
        return bool((p.aws_access_key_id and p.aws_secret_access_key) or p.aws_profile)

    def _aws_client(self, service: str) -> Any:
        import boto3  # type: ignore[import-untyped]

        session = boto3.Session(botocore_session=aws_session(self.settings))
        return session.client(service, region_name=self.settings.aws_region or "us-east-1")

    def billing_account(self) -> BillingAccount | None:
        """The AWS account the profile's keys or AWS profile belong to, from
        STS. A Bedrock API key cannot read Cost Explorer, so it has none."""
        if not self._holds_aws_credentials():
            return None
        identity = self._aws_client("sts").get_caller_identity()
        return BillingAccount(("bedrock", identity["Account"]), self)

    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        """Get Bedrock cost information from AWS Cost Explorer."""
        now = datetime.now(UTC)
        if not self._holds_aws_credentials():
            return CostInfo.unavailable(
                self.display_name,
                "A Bedrock API key cannot read AWS Cost Explorer.",
                lookback_hours,
            )

        # AWS Cost Explorer requires ce:GetCostAndUsage permission
        try:
            ce_client = self._aws_client("ce")

            # Cost Explorer takes dates and leaves the End day out
            end_date = now.strftime("%Y-%m-%d")
            start_date_recent = (now - timedelta(hours=lookback_hours)).strftime("%Y-%m-%d")
            start_date_month = month_start(now).strftime("%Y-%m-%d")

            def get_bedrock_cost(start: str, end: str) -> float:
                response = ce_client.get_cost_and_usage(
                    TimePeriod={"Start": start, "End": end},
                    Granularity="DAILY",
                    Metrics=["UnblendedCost"],
                    Filter={"Dimensions": {"Key": "SERVICE", "Values": ["Amazon Bedrock"]}},
                )
                total = 0.0
                for result in response.get("ResultsByTime", []):
                    total += float(result["Total"]["UnblendedCost"]["Amount"])
                return total

            # On the 1st the month holds only today, which Cost Explorer has not billed.
            month_spend = (
                get_bedrock_cost(start_date_month, end_date) if start_date_month < end_date else 0.0
            )
            recent_spend = get_bedrock_cost(start_date_recent, end_date)
            data_lag_note = "AWS billing data has 24-48 hour lag"

        except ImportError:
            logger.warning("boto3 not installed. Cannot fetch AWS cost data.")
            month_spend = None
            recent_spend = None
            data_lag_note = "boto3 not installed (pip install boto3)"

        except Exception as e:
            logger.warning("Could not fetch AWS cost data: %s", e)
            month_spend = None
            recent_spend = None
            data_lag_note = f"Cost data unavailable: {e}"

        return CostInfo(
            provider_name="AWS Bedrock",
            month_spend_usd=month_spend,
            recent_spend_usd=recent_spend,
            recent_period_hours=lookback_hours,
            last_updated=now,
            data_lag_note=data_lag_note,
            metadata={"region": self.settings.aws_region},
        )
