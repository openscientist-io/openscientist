"""CBORG provider (model access and cost tracking via the CBORG API)."""

import hashlib
import logging
import os
from datetime import UTC, datetime, timedelta

import requests

from openscientist.exceptions import ProviderError
from openscientist.providers.base import (
    AirgapEgress,
    AirgapPosture,
    BillingAccount,
    ClaudeCompatible,
    CostInfo,
    LiveCheckResult,
    LlmUpstream,
    SetupQuestion,
    StaticHeadersSigning,
    _listing_live_check,
    listed_model_ids,
    month_start,
)
from openscientist.settings import ProviderSettings

from ._anthropic_common import ANTHROPIC_CREDENTIAL_ENV_KEYS, anthropic_container_env

logger = logging.getLogger(__name__)


class CborgProvider(ClaudeCompatible):
    """CBORG API provider.

    Newer Claude CLI versions send headers CBORG rejects with HTTP 400, so on
    auth or request errors check the CLI version.
    """

    @property
    def id(self) -> str:
        return "cborg"

    display_name = "CBORG"
    credential_env_keys = ANTHROPIC_CREDENTIAL_ENV_KEYS

    model_format_description = "an Anthropic model name on CBORG (expected to start with 'claude-')"

    @classmethod
    def required_config_errors(cls, provider: ProviderSettings) -> list[str]:
        errors = []
        if not provider.anthropic_auth_token:
            errors.append("ANTHROPIC_AUTH_TOKEN not set (required for CBORG)")
        if not provider.anthropic_base_url:
            errors.append("ANTHROPIC_BASE_URL not set (should be https://api.cborg.lbl.gov)")
        return errors

    @classmethod
    def setup_questions(cls) -> tuple[SetupQuestion, ...]:
        return (
            SetupQuestion("ANTHROPIC_AUTH_TOKEN", kind="secret", help="CBORG token"),
            SetupQuestion(
                "ANTHROPIC_BASE_URL",
                help="CBORG endpoint, https://api.cborg.lbl.gov unless it differs",
            ),
            *super().setup_questions(),
        )

    @classmethod
    def _live_check(cls, p: ProviderSettings) -> LiveCheckResult:
        if not p.anthropic_base_url or not p.anthropic_auth_token:
            return LiveCheckResult(
                ok=True, detail="No CBORG endpoint or token to check with; skipped."
            )
        base = p.anthropic_base_url.rstrip("/")
        headers = {"authorization": f"Bearer {p.anthropic_auth_token}"}
        return _listing_live_check(f"{base}/v1/models", headers, cls.display_name)

    @classmethod
    def served_models(cls, provider: ProviderSettings, timeout: float) -> frozenset[str] | None:
        if not provider.anthropic_base_url or not provider.anthropic_auth_token:
            return None
        headers = {"authorization": f"Bearer {provider.anthropic_auth_token}"}
        return listed_model_ids(
            f"{provider.anthropic_base_url.rstrip('/')}/v1/models", headers, timeout
        )

    def claude_sdk_env(self) -> dict[str, str]:
        """Auth env vars the claude-agent-sdk CLI must see."""
        env: dict[str, str] = {}
        if self.settings.anthropic_auth_token:
            env["ANTHROPIC_AUTH_TOKEN"] = self.settings.anthropic_auth_token
        if self.settings.anthropic_base_url:
            env["ANTHROPIC_BASE_URL"] = self.settings.anthropic_base_url
        return env

    @classmethod
    def container_env(cls, provider: ProviderSettings) -> dict[str, str]:
        return anthropic_container_env(provider)

    def llm_upstream(self) -> LlmUpstream | None:
        s = self.settings
        if s.anthropic_base_url and s.anthropic_auth_token:
            base = s.anthropic_base_url.rstrip("/")
            return LlmUpstream(
                base, StaticHeadersSigning({"authorization": f"Bearer {s.anthropic_auth_token}"})
            )
        return None

    def proxy_env_overrides(self, *, proxy_base_url: str, placeholder: str) -> dict[str, str]:
        s = self.settings
        if s.anthropic_base_url and s.anthropic_auth_token:
            return {"ANTHROPIC_BASE_URL": proxy_base_url, "ANTHROPIC_AUTH_TOKEN": placeholder}
        return {}

    @classmethod
    def airgap_posture(cls, provider: ProviderSettings) -> AirgapPosture:
        if provider.anthropic_base_url and provider.anthropic_auth_token:
            return AirgapPosture(AirgapEgress.PROXY)
        return AirgapPosture(
            AirgapEgress.UNSUPPORTED,
            reason=f"{cls.display_name} cannot be air-gapped.",
        )

    def harness_env(self, *, proxy: str | None) -> dict[str, str]:
        """Route omp at the CBORG gateway.

        omp never reads ``ANTHROPIC_AUTH_TOKEN``, the name the container env and
        proxy override publish, so copy it to ``ANTHROPIC_API_KEY``. Avoid
        ``ANTHROPIC_OAUTH_TOKEN``, because omp's OAuth path also attaches
        Anthropic's OAuth beta header, which a gateway has no reason to accept,
        and proxied the proxy takes either header anyway.
        """
        s = self.settings
        base = proxy or s.anthropic_base_url
        env = {}
        if base:
            env["ANTHROPIC_BASE_URL"] = base
        # Proxied, the runner has already swapped in the job placeholder, so the
        # container env holds it and settings still hold the real token.
        token = os.environ.get("ANTHROPIC_AUTH_TOKEN") if proxy else s.anthropic_auth_token
        if token:
            env["ANTHROPIC_API_KEY"] = token
        return env

    def _conflicting_env_vars(self) -> tuple[str, ...]:
        return ("ANTHROPIC_API_KEY",)

    def setup_environment(self) -> None:
        """CBORG environment should be configured via .env and docker-compose.yml."""
        super().setup_environment()
        logger.info("CBORG provider initialized (configuration from environment)")

    def billing_account(self) -> BillingAccount | None:
        """The CBORG key, as a digest, since the bill is the key's spend."""
        token = self.settings.anthropic_auth_token
        if not token:
            return None
        return BillingAccount(("cborg", hashlib.sha256(token.encode()).hexdigest()), self)

    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        """Get CBORG cost information."""
        token = self.settings.anthropic_auth_token
        if not token:
            raise ValueError("ANTHROPIC_AUTH_TOKEN not set")

        try:
            info_response = requests.get(
                "https://api.cborg.lbl.gov/key/info",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
            info_response.raise_for_status()
            info = info_response.json()["info"]

            key_spend = info["spend"]
            max_budget = info.get("max_budget")
            key_expires = info.get("expires")

        except (requests.RequestException, KeyError, ValueError) as e:
            logger.error("Failed to fetch CBORG /key/info: %s", e)
            raise ProviderError(f"Failed to fetch CBORG /key/info: {e}") from e

        data_lag_note: str | None = None
        end_time = datetime.now(UTC)
        try:
            month_spend = _activity_spend(token, month_start(end_time), end_time)
            recent_spend = _activity_spend(
                token, end_time - timedelta(hours=lookback_hours), end_time
            )
        except (requests.RequestException, KeyError, ValueError) as e:
            logger.warning("Failed to fetch CBORG activity data: %s", e)
            # Preserve "unknown" semantics so budget checks can warn appropriately.
            month_spend = None
            recent_spend = None
            data_lag_note = "Activity data unavailable"

        budget_remaining = None
        if max_budget is not None:
            budget_remaining = max_budget - key_spend

        return CostInfo(
            provider_name="CBORG",
            month_spend_usd=month_spend,
            recent_spend_usd=recent_spend,
            recent_period_hours=lookback_hours,
            budget_limit_usd=max_budget,
            budget_remaining_usd=budget_remaining,
            last_updated=datetime.now(UTC),
            data_lag_note=data_lag_note,
            key_expires=key_expires,
        )


def _activity_spend(token: str, start: datetime, end: datetime) -> float:
    """The key's spend between ``start`` and ``end`` from CBORG's daily activity."""
    response = requests.get(
        "https://api.cborg.lbl.gov/user/daily/activity",
        params={
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "page": "1",
            "page_size": "1000",
        },
        headers={"x-litellm-api-key": token},
        timeout=10,
    )
    response.raise_for_status()
    return float(sum(record.get("spend", 0) for record in response.json().get("data", [])))
