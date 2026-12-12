"""Azure AI Foundry provider (API key or Entra ID auth, cost via Azure Cost Management)."""

import logging
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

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
    UpstreamCredentialError,
    UpstreamSigning,
    _completion_live_check,
    month_start,
)
from openscientist.settings import ProviderSettings

from ._env_cleanup import VERTEX_PROVIDER_ENV_VARS, clear_empty_env_vars

if TYPE_CHECKING:
    from azure.core.credentials import AccessToken, TokenCredential

logger = logging.getLogger(__name__)

# Foundry accepts an Entra ID token only for this audience, and only as a bearer token.
ENTRA_SCOPE = "https://ai.azure.com/.default"

# A cached token is minted again once it has less than this left to live.
_ENTRA_REFRESH_MARGIN_SECONDS = 300

#: The optional billing settings that let the project spend limits read the
#: Azure bill from Azure Cost Management, in the order messages name them.
AZURE_BILLING_KEYS = (
    "AZURE_SUBSCRIPTION_ID",
    "AZURE_TENANT_ID",
    "AZURE_CLIENT_ID",
    "AZURE_CLIENT_SECRET",
)

_LEDGER_ONLY = (
    "With Foundry, the project spend limits count only OpenScientist's own cost record, "
    "priced from token counts, and never the Azure bill."
)


@dataclass(frozen=True)
class AzureBill:
    """Whether the Foundry project spend limits count the Azure bill, and the
    sentence telling an operator so."""

    counted: bool
    message: str


def _names(keys: list[str]) -> str:
    return keys[0] if len(keys) == 1 else f"{', '.join(keys[:-1])} and {keys[-1]}"


def azure_bill(values: Mapping[str, Any]) -> AzureBill:
    """Which bill the Foundry project spend limits count, from the Azure
    billing settings in ``values`` keyed by env name. An empty value counts as unset."""
    present = [key for key in AZURE_BILLING_KEYS if values.get(key)]
    if not present:
        return AzureBill(
            False,
            f"{_LEDGER_ONLY} {_names(list(AZURE_BILLING_KEYS))} are optional billing settings "
            "that let them also count the Azure bill from Azure Cost Management.",
        )
    missing = [key for key in AZURE_BILLING_KEYS if key not in present]
    if missing:
        return AzureBill(
            False,
            f"{_LEDGER_ONLY} {_names(present)} {'is' if len(present) == 1 else 'are'} set, "
            f"but {_names(missing)} {'is' if len(missing) == 1 else 'are'} not. "
            "Set all four to count the Azure bill.",
        )
    resource_group = values.get("AZURE_RESOURCE_GROUP")
    scope = (
        f"resource group {resource_group}"
        if resource_group
        else "the whole subscription, which includes the spend of every other deployment "
        "sharing it. Set AZURE_RESOURCE_GROUP to count one resource group only"
    )
    return AzureBill(
        True,
        "With Foundry, the project spend limits count the larger of OpenScientist's own "
        f"cost record and the Azure bill of {scope}.",
    )


class EntraTokenSigning(UpstreamSigning):
    """Signs each forwarded request with a Microsoft Entra ID token from the
    web's credential. The token is cached and minted again near its expiry,
    under a lock so concurrent requests share one mint."""

    def __init__(self, credential: "TokenCredential") -> None:
        self._credential = credential
        self._lock = threading.Lock()
        self._token: AccessToken | None = None

    def credential_headers(
        self, *, method: str, path: str, query: str, body: bytes
    ) -> dict[str, str]:
        return {"authorization": f"Bearer {self._access_token()}"}

    def _access_token(self) -> str:
        from azure.core.exceptions import ClientAuthenticationError  # noqa: PLC0415

        with self._lock:
            token = self._token
            if token is None or token.expires_on - time.time() < _ENTRA_REFRESH_MARGIN_SECONDS:
                try:
                    token = self._credential.get_token(ENTRA_SCOPE)
                except ClientAuthenticationError as exc:
                    raise UpstreamCredentialError(f"Entra ID token failed: {exc}") from exc
                self._token = token
            return token.token


_entra_signing: EntraTokenSigning | None = None
_entra_signing_lock = threading.Lock()


def entra_signing() -> EntraTokenSigning:
    """The web-side Entra ID signing over Azure's default credential chain,
    built once per process."""
    global _entra_signing
    from azure.identity import DefaultAzureCredential  # noqa: PLC0415

    with _entra_signing_lock:
        if _entra_signing is None:
            _entra_signing = EntraTokenSigning(DefaultAzureCredential())
        return _entra_signing


def _query_azure_cost_usd(
    client: Any,
    scope: str,
    start: datetime,
    end: datetime,
) -> float:
    """Total cost between start and end from Azure Cost Management.

    The currency is the subscription's billing currency, typically USD.
    """
    from azure.mgmt.costmanagement.models import (  # noqa: PLC0415
        QueryAggregation,
        QueryDataset,
        QueryDefinition,
        QueryTimePeriod,
    )

    params = QueryDefinition(
        type="Usage",
        timeframe="Custom",
        time_period=QueryTimePeriod(from_property=start, to=end),
        dataset=QueryDataset(
            granularity="None",
            aggregation={"totalCost": QueryAggregation(name="Cost", function="Sum")},
        ),
    )
    result = client.query.usage(scope, params)
    if result is None or not result.rows:
        return 0.0
    return float(result.rows[0][0])


class FoundryProvider(ClaudeCompatible):
    """Azure AI Foundry provider."""

    streams_tool_input = True

    @property
    def id(self) -> str:
        return "foundry"

    display_name = "Azure AI Foundry"
    credential_env_keys = ("ANTHROPIC_FOUNDRY_API_KEY",)

    mode_flag = "CLAUDE_CODE_USE_FOUNDRY"

    # Foundry mode rejects resource and base URL together, so when routing
    # through the proxy the resource is dropped and only the base URL remains.
    proxied_env_condition_key = "ANTHROPIC_FOUNDRY_BASE_URL"
    proxied_env_strip_keys = ("ANTHROPIC_FOUNDRY_RESOURCE",)

    @classmethod
    def validate_model_format(cls, model: str | None) -> str | None:
        # Deployment names are user-defined Azure identifiers, so no pattern.
        return None

    @classmethod
    def required_config_errors(cls, provider: ProviderSettings) -> list[str]:
        errors = []
        if not (provider.anthropic_foundry_resource or provider.anthropic_foundry_base_url):
            errors.append(
                "Azure Foundry resource not configured. Set either "
                "ANTHROPIC_FOUNDRY_RESOURCE (resource name) or "
                "ANTHROPIC_FOUNDRY_BASE_URL (full endpoint URL)"
            )
        if not provider.anthropic_foundry_api_key:
            try:
                import azure.identity  # noqa: F401, PLC0415
            except ImportError:
                errors.append(
                    "ANTHROPIC_FOUNDRY_API_KEY not set and azure-identity is not installed. "
                    "Either set ANTHROPIC_FOUNDRY_API_KEY or install: pip install azure-identity"
                )
            else:
                logger.info(
                    "ANTHROPIC_FOUNDRY_API_KEY not set. "
                    "Will use Azure default credential chain (Entra ID authentication)"
                )
        return errors

    @classmethod
    def setup_questions(cls) -> tuple[SetupQuestion, ...]:
        return (
            SetupQuestion(
                "ANTHROPIC_FOUNDRY_RESOURCE",
                help="Foundry resource name. Leave empty to give the full endpoint URL instead",
            ),
            SetupQuestion(
                "ANTHROPIC_FOUNDRY_BASE_URL",
                help="full Foundry endpoint URL. Leave empty if you gave the resource name",
            ),
            SetupQuestion("ANTHROPIC_FOUNDRY_API_KEY", kind="secret"),
            *super().setup_questions(),
            SetupQuestion("AZURE_SUBSCRIPTION_ID"),
            SetupQuestion("AZURE_RESOURCE_GROUP"),
            SetupQuestion("AZURE_TENANT_ID"),
            SetupQuestion("AZURE_CLIENT_ID"),
            SetupQuestion("AZURE_CLIENT_SECRET", kind="secret"),
        )

    @classmethod
    def setup_alternatives(cls) -> Alternatives:
        return ((("ANTHROPIC_FOUNDRY_RESOURCE",), ("ANTHROPIC_FOUNDRY_BASE_URL",)),)

    @classmethod
    def live_check_billed(cls) -> bool:
        # Foundry has no free listing; the check is a one-token completion.
        return True

    @classmethod
    def _live_check(cls, p: ProviderSettings) -> LiveCheckResult:
        if p.anthropic_foundry_base_url:
            base_url = p.anthropic_foundry_base_url
        elif p.anthropic_foundry_resource:
            base_url = cls._build_base_url_from_resource(p.anthropic_foundry_resource)
        else:
            return LiveCheckResult(ok=True, detail="No Foundry endpoint to check with; skipped.")
        if p.anthropic_foundry_api_key:
            auth = {"x-api-key": p.anthropic_foundry_api_key}
        else:
            # No API key, so mint a short-lived Entra ID token via the default chain.
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError:
                return LiveCheckResult(
                    ok=False,
                    detail="No Foundry API key and azure-identity is not installed.",
                )
            try:
                token = DefaultAzureCredential().get_token(ENTRA_SCOPE).token
            except Exception as exc:  # noqa: BLE001 - surface any credential error
                return LiveCheckResult(ok=False, detail=f"Foundry Entra ID token failed: {exc}")
            auth = {"authorization": f"Bearer {token}"}
        url = f"{base_url.rstrip('/')}/v1/messages"
        body = {
            "model": p.model or "claude-sonnet-4-5",
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
        headers = {**auth, "anthropic-version": "2023-06-01"}
        return _completion_live_check(url, headers, body, cls.display_name)

    @classmethod
    def container_env(cls, provider: ProviderSettings) -> dict[str, str]:
        env = {"CLAUDE_CODE_USE_FOUNDRY": "1"}
        # Claude Code treats resource and base_url as mutually exclusive.
        if provider.anthropic_foundry_resource:
            env["ANTHROPIC_FOUNDRY_RESOURCE"] = provider.anthropic_foundry_resource
        elif provider.anthropic_foundry_base_url:
            env["ANTHROPIC_FOUNDRY_BASE_URL"] = provider.anthropic_foundry_base_url
        if provider.anthropic_foundry_api_key:
            env["ANTHROPIC_FOUNDRY_API_KEY"] = provider.anthropic_foundry_api_key
        return env

    def claude_sdk_env(self) -> dict[str, str]:
        """Foundry routing/auth env for the claude-agent-sdk CLI (its container env)."""
        return type(self).container_env(self.settings)

    def llm_upstream(self) -> LlmUpstream | None:
        p = self.settings
        if not (p.anthropic_foundry_base_url or p.anthropic_foundry_resource):
            return None
        signing: UpstreamSigning = (
            StaticHeadersSigning({"x-api-key": p.anthropic_foundry_api_key})
            if p.anthropic_foundry_api_key
            else entra_signing()
        )
        return LlmUpstream(self._resolve_base_url(), signing)

    def proxy_env_overrides(self, *, proxy_base_url: str, placeholder: str) -> dict[str, str]:
        p = self.settings
        if not (p.anthropic_foundry_base_url or p.anthropic_foundry_resource):
            return {}
        return {
            "ANTHROPIC_FOUNDRY_BASE_URL": proxy_base_url,
            "ANTHROPIC_FOUNDRY_API_KEY": placeholder,
        }

    @classmethod
    def airgap_posture(cls, provider: ProviderSettings) -> AirgapPosture:
        if provider.anthropic_foundry_base_url or provider.anthropic_foundry_resource:
            return AirgapPosture(AirgapEgress.PROXY)
        return AirgapPosture(
            AirgapEgress.UNSUPPORTED,
            reason=f"{cls.display_name} cannot be air-gapped.",
        )

    def harness_env(self, *, proxy: str | None) -> dict[str, str]:
        """Route omp at Foundry.

        omp keys Foundry mode off ``CLAUDE_CODE_USE_FOUNDRY`` and reads
        ``FOUNDRY_BASE_URL``, not the ``ANTHROPIC_FOUNDRY_BASE_URL`` that Claude
        Code and the container env use, so it must be set explicitly. An unset
        name falls through to ``https://api.anthropic.com``, which the air-gap
        firewall drops. Foundry mode sends the credential as ``Authorization:
        Bearer``, which the proxy already accepts, so the placeholder needs no
        special handling.
        """
        p = self.settings
        if not (p.anthropic_foundry_base_url or p.anthropic_foundry_resource):
            return {}
        return {
            "CLAUDE_CODE_USE_FOUNDRY": "1",
            "FOUNDRY_BASE_URL": proxy or self._resolve_base_url(),
        }

    def _validate_optional_config(self) -> list[str]:
        warnings = []

        if not self.settings.anthropic_default_sonnet_model:
            warnings.append(
                "ANTHROPIC_DEFAULT_SONNET_MODEL not set "
                "(will use default deployment name 'claude-sonnet-4-5')"
            )

        if not self.settings.anthropic_default_haiku_model:
            warnings.append(
                "ANTHROPIC_DEFAULT_HAIKU_MODEL not set "
                "(will use default deployment name 'claude-haiku-4-5')"
            )

        if not self.settings.anthropic_default_opus_model:
            warnings.append(
                "ANTHROPIC_DEFAULT_OPUS_MODEL not set "
                "(will use default deployment name 'claude-opus-4-6')"
            )

        return warnings

    def _set_own_flag(self) -> None:
        os.environ["CLAUDE_CODE_USE_FOUNDRY"] = "1"  # env-ok

    def _conflicting_env_vars(self) -> tuple[str, ...]:
        return VERTEX_PROVIDER_ENV_VARS + (
            "AWS_BEARER_TOKEN_BEDROCK",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
        )

    def setup_environment(self) -> None:
        super().setup_environment()

        # Clear empty vars that interfere with auth. docker-compose passes
        # VAR=${VAR} through when the var is unset.
        empty_vars_to_clear = [
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
        ]
        clear_empty_env_vars(logger, empty_vars_to_clear)

        auth_method = "API key" if self.settings.anthropic_foundry_api_key else "Entra ID"
        logger.info("Azure Foundry provider initialized (using %s authentication)", auth_method)

    @staticmethod
    def _build_base_url_from_resource(resource: str) -> str:
        """Build Azure Foundry Anthropic endpoint URL from resource name."""
        return f"https://{resource}.services.ai.azure.com/anthropic"

    def _resolve_base_url(self) -> str:
        """Resolve Foundry base URL from explicit URL or resource name."""
        if self.settings.anthropic_foundry_base_url:
            return self.settings.anthropic_foundry_base_url
        if self.settings.anthropic_foundry_resource:
            return self._build_base_url_from_resource(self.settings.anthropic_foundry_resource)
        raise ValueError(
            "Azure Foundry endpoint not configured. Set ANTHROPIC_FOUNDRY_BASE_URL "
            "or ANTHROPIC_FOUNDRY_RESOURCE."
        )

    def billing_account(self) -> BillingAccount | None:
        """The Azure subscription, or the resource group the profile scopes its
        bill to, held inside its subscription's account."""
        p = self.settings
        if not (
            p.azure_subscription_id
            and p.azure_tenant_id
            and p.azure_client_id
            and p.azure_client_secret
        ):
            return None
        key = ("foundry", p.azure_subscription_id)
        if not p.azure_resource_group:
            return BillingAccount(key, self)
        subscription = type(self)(p.model_copy(update={"azure_resource_group": None}))
        return BillingAccount(
            (*key, p.azure_resource_group), self, BillingAccount(key, subscription)
        )

    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        """Get Azure Foundry cost information from Azure Cost Management.

        Requires AZURE_SUBSCRIPTION_ID and the AZURE_TENANT_ID, AZURE_CLIENT_ID
        and AZURE_CLIENT_SECRET service principal. AZURE_RESOURCE_GROUP
        optionally scopes the query to one resource group. Cost data typically
        has a 1–3 day lag in Azure.
        """
        now = datetime.now(UTC)
        provider = self.settings
        subscription_id = provider.azure_subscription_id
        tenant_id = provider.azure_tenant_id
        client_id = provider.azure_client_id
        client_secret = provider.azure_client_secret

        if not (subscription_id and tenant_id and client_id and client_secret):
            resource_name = provider.anthropic_foundry_resource or "Azure AI Foundry"
            return CostInfo(
                provider_name=f"Azure AI Foundry ({resource_name})",
                month_spend_usd=None,
                recent_spend_usd=None,
                recent_period_hours=lookback_hours,
                last_updated=now,
                data_lag_note=azure_bill(provider.model_dump(by_alias=True)).message,
                metadata={"resource": resource_name},
            )

        try:
            from azure.mgmt.costmanagement import CostManagementClient  # noqa: PLC0415
        except ImportError:
            logger.warning(
                "Azure Cost Management SDK not installed. "
                "Run: pip install azure-identity azure-mgmt-costmanagement"
            )
            return CostInfo(
                provider_name="Azure AI Foundry",
                month_spend_usd=None,
                recent_spend_usd=None,
                recent_period_hours=lookback_hours,
                last_updated=now,
                data_lag_note=(
                    "Install azure-mgmt-costmanagement to enable billing: "
                    "pip install azure-mgmt-costmanagement"
                ),
            )

        resource_group = provider.azure_resource_group
        if resource_group:
            scope = f"/subscriptions/{subscription_id}/resourceGroups/{resource_group}"
        else:
            scope = f"/subscriptions/{subscription_id}"

        try:
            from azure.identity import ClientSecretCredential  # noqa: PLC0415

            credential = ClientSecretCredential(
                tenant_id=tenant_id,
                client_id=client_id,
                client_secret=client_secret,
            )
            client = CostManagementClient(credential)

            month_spend = _query_azure_cost_usd(client, scope, month_start(now), now)

            recent_start = now - timedelta(hours=lookback_hours)
            recent_spend = _query_azure_cost_usd(client, scope, recent_start, now)

            resource_name = provider.anthropic_foundry_resource or "Azure AI Foundry"
            return CostInfo(
                provider_name=f"Azure AI Foundry ({resource_name})",
                month_spend_usd=month_spend,
                recent_spend_usd=recent_spend,
                recent_period_hours=lookback_hours,
                last_updated=now,
                data_lag_note="Azure billing data may have 1–3 day lag",
                metadata={
                    "scope": scope,
                    "resource": provider.anthropic_foundry_resource,
                },
            )

        except Exception as e:
            logger.warning("Azure Cost Management query failed: %s", e)
            return CostInfo(
                provider_name="Azure AI Foundry",
                month_spend_usd=None,
                recent_spend_usd=None,
                recent_period_hours=lookback_hours,
                last_updated=now,
                data_lag_note=(
                    "Azure Cost Management unavailable. "
                    "Check Azure credentials. See server logs for details."
                ),
            )
