"""Provider base hierarchy (two-axis Provider x Agent model)."""

from __future__ import annotations

import abc
import enum
import inspect
import logging
import os
import re
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, NotRequired, TypedDict

from pydantic import ValidationError

from openscientist.models import ModelProfile, default_model_profile, probed_model_profile
from openscientist.settings import ProviderSettings

from . import pricing
from ._env_cleanup import clear_env_vars, clear_provider_mode_flags

if TYPE_CHECKING:
    import requests

logger = logging.getLogger(__name__)


def env_from_pairs(pairs: list[tuple[str, str | None]]) -> dict[str, str]:
    """Build an env dict from (name, value) pairs, dropping empty values."""
    return {key: value for key, value in pairs if value}


class OmpModelEntry(TypedDict):
    """One model row in an omp ``models.yml`` provider block."""

    id: str
    name: str
    contextWindow: int
    maxTokens: int
    reasoning: bool
    input: list[str]


class OmpProviderEntry(TypedDict):
    """One provider block in an omp ``models.yml``."""

    baseUrl: str
    auth: str
    api: str
    models: list[OmpModelEntry]
    apiKey: NotRequired[str]


class OmpModelCatalog(TypedDict):
    """The whole ``models.yml`` document."""

    providers: dict[str, OmpProviderEntry]


def self_hosted_omp_model_catalog(
    *,
    provider_id: str,
    name: str,
    base_url: str,
    model_id: str,
    context_window: int,
    api_key: str | None,
    max_output_tokens: int = 32768,
) -> OmpModelCatalog:
    """An omp ``models.yml`` declaring a self-hosted model.

    omp resolves ``--model`` against its own catalog, which ships hosted APIs
    only, so a self-hosted server's model cannot be selected until it is
    declared.
    ``auth`` accepts only apiKey, none or oauth.
    """
    entry: OmpProviderEntry = {
        "baseUrl": base_url,
        "auth": "apiKey" if api_key else "none",
        "api": "openai-completions",
        "models": [
            {
                "id": model_id,
                "name": name,
                "contextWindow": context_window,
                "maxTokens": max_output_tokens,
                "reasoning": True,
                "input": ["text"],
            }
        ],
    }
    if api_key:
        entry["apiKey"] = api_key
    return {"providers": {provider_id: entry}}


def month_start(now: datetime) -> datetime:
    """The start of ``now``'s calendar month in UTC, where the monthly limit resets."""
    return now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@dataclass
class CostInfo:
    """Provider-agnostic cost information."""

    provider_name: str

    # Spend since month_start(), and over the last recent_period_hours.
    # None = unknown/unavailable (e.g., permissions error)
    month_spend_usd: float | None
    recent_spend_usd: float | None
    recent_period_hours: int
    budget_limit_usd: float | None = None
    budget_remaining_usd: float | None = None
    last_updated: datetime = field(default_factory=lambda: datetime.now(UTC))
    data_lag_note: str | None = None  # e.g., "Data current as of 6:35 AM ET"
    key_expires: str | None = None  # CBORG only
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def unavailable(cls, provider_name: str, note: str, lookback_hours: int) -> CostInfo:
        """A CostInfo whose spend is unknown, with ``note`` saying why."""
        return cls(
            provider_name=provider_name,
            month_spend_usd=None,
            recent_spend_usd=None,
            recent_period_hours=lookback_hours,
            data_lag_note=note,
        )


@dataclass(frozen=True)
class BillingAccount:
    """The account a bill is read from. Profiles whose accounts share ``key``
    share one bill, read through ``provider``. ``enclosing`` is the wider
    account holding this one, read instead while another profile is on it."""

    key: tuple[str, ...]
    provider: Provider = field(compare=False)
    enclosing: BillingAccount | None = field(default=None, compare=False)


class UpstreamSigning(abc.ABC):
    """How the LLM proxy signs the requests it forwards to the real upstream.

    The signing owns the upstream credential (a fixed header set today, the
    web's GCP credential for Vertex), which the job container must never see.
    """

    @abc.abstractmethod
    def credential_headers(
        self, *, method: str, path: str, query: str, body: bytes
    ) -> dict[str, str]:
        """The upstream auth headers to send, replacing any the container sent."""

    def upstream_url(self, *, base_url: str, path: str, query: str) -> str:
        """The full upstream URL for a forwarded request, ``base_url`` with the
        path and query appended. A signing overrides it when the request's path
        names a host other than ``base_url``'s (a per-region Vertex endpoint)."""
        url = f"{base_url}{path}"
        return f"{url}?{query}" if query else url

    def upstream_websocket_url(self, *, base_url: str, path: str, query: str) -> str:
        """The websocket form of the upstream URL for an upgraded request: the
        same URL with the scheme switched to ``wss``/``ws``, as the codex client
        builds it for its Responses websocket."""
        url = self.upstream_url(base_url=base_url, path=path, query=query)
        if url.startswith("https://"):
            return "wss://" + url.removeprefix("https://")
        if url.startswith("http://"):
            return "ws://" + url.removeprefix("http://")
        return url


class UpstreamCredentialError(RuntimeError):
    """The upstream credential a signing owns is unusable (a rejected refresh
    grant, an unreadable file). The proxy refuses the request instead of
    forwarding it, and the harness surfaces the failure through its own path."""


@dataclass(frozen=True)
class StaticHeadersSigning(UpstreamSigning):
    """A fixed set of upstream headers, for a provider that authenticates with
    a key rather than a per-request signature."""

    headers: dict[str, str]

    def credential_headers(
        self, *, method: str, path: str, query: str, body: bytes
    ) -> dict[str, str]:
        return dict(self.headers)


@dataclass(frozen=True)
class LlmUpstream:
    """The real endpoint and its signing, which the LLM proxy forwards to."""

    base_url: str
    signing: UpstreamSigning


class AirgapEgress(enum.Enum):
    """How the job container reaches the LLM under air-gap, deciding the firewall allowlist."""

    PROXY = "proxy"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class AirgapPosture:
    """A provider's air-gapped egress posture for the active configuration."""

    mode: AirgapEgress
    reason: str = ""


# Injected into the job container so codex's in-container config.toml points its
# base_url at the proxy (codex has no base-URL env var, unlike the Claude CLI).
LLM_PROXY_URL_ENV = "OPENSCIENTIST_LLM_PROXY_URL"


@dataclass(frozen=True)
class HostMount:
    """A host path compose mounts into the web at ``container_path`` and hands
    the web as the ``alias`` setting."""

    alias: str
    container_path: str


@dataclass(frozen=True)
class SetupQuestion:
    """One env variable the setup wizard asks about this provider, in ask order.

    A question with ``mount`` asks the host path compose mounts, and its answer
    stands for the mounted setting wherever the host validates or checks it.
    """

    env: str
    kind: str = "text"  # text, secret, path, or file (an upload of the admin page)
    help: str | None = None
    mount: HostMount | None = None


#: Groups of settings aliases that exclude each other, each member a tuple of
#: aliases set together.
Alternatives = tuple[tuple[tuple[str, ...], ...], ...]


@dataclass(frozen=True)
class LiveCheckResult:
    """The setup wizard's live check outcome.

    ``detail`` is the human-readable result shown to the installer and must
    never contain a secret.
    """

    ok: bool
    detail: str = ""


@contextmanager
def _answers_env(values: Mapping[str, str]):
    """Hold the wizard's answers in the process environment for the duration of a check."""
    previous = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)
        yield
    finally:
        for key, old_value in previous.items():
            if old_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_value


# The longest provider error message a failed live check repeats.
_REASON_MAX_CHARS = 300


def _failure_reason(resp: requests.Response, headers: Mapping[str, str]) -> str:
    """The provider's error message from a failed response as `` (reason)``, or
    an empty string, with every credential the request carried redacted."""
    try:
        payload = resp.json()
    except ValueError:
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str) or not message.strip():
        return ""
    for value in headers.values():
        for secret in {value, *value.split()}:
            if len(secret) >= 8:
                message = message.replace(secret, "<redacted>")
    return f" ({' '.join(message.split())[:_REASON_MAX_CHARS]})"


def _listing_live_check(url: str, headers: dict[str, str], what: str) -> LiveCheckResult:
    """One free model-listing call: reachability plus a sane response body."""
    import requests

    try:
        resp = requests.get(url, headers=headers, timeout=10)
    except requests.RequestException as exc:
        return LiveCheckResult(ok=False, detail=f"Could not reach {what}: {exc}")
    if not 200 <= resp.status_code < 300:
        return LiveCheckResult(
            ok=False,
            detail=f"{what} listing returned HTTP {resp.status_code}"
            f"{_failure_reason(resp, headers)}.",
        )
    try:
        payload = resp.json()
    except ValueError:
        return LiveCheckResult(ok=False, detail=f"{what} listing returned a non-JSON body.")
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, list):
        return LiveCheckResult(ok=True, detail=f"Reached {what} ({len(data)} models).")
    return LiveCheckResult(ok=True, detail=f"Reached {what}.")


class ServedModelsError(Exception):
    """A served-models listing that failed, its message the reason for the admin."""


def listed_model_ids(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    params: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """The ``id`` of every entry in the ``data`` list of an OpenAI-shaped model listing.

    Raises:
        ServedModelsError: The server was unreachable, refused the call, or
            answered without a model list.
    """
    import requests

    try:
        resp = requests.get(url, headers=dict(headers), params=params, timeout=timeout)
    except requests.RequestException as exc:
        raise ServedModelsError(str(exc)) from exc
    if not 200 <= resp.status_code < 300:
        raise ServedModelsError(f"HTTP {resp.status_code}{_failure_reason(resp, headers)}")
    try:
        payload = resp.json()
    except ValueError:
        raise ServedModelsError("the listing is not JSON") from None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ServedModelsError("the listing holds no model list")
    return frozenset(
        entry["id"]
        for entry in data
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    )


def _completion_live_check(
    url: str, headers: dict[str, str], body: dict[str, object], what: str
) -> LiveCheckResult:
    """One minimal billed completion (max_tokens 1) as the live check."""
    import requests

    try:
        resp = requests.post(url, headers=headers, json=body, timeout=30)
    except requests.RequestException as exc:
        return LiveCheckResult(ok=False, detail=f"Could not reach {what}: {exc}")
    if not 200 <= resp.status_code < 300:
        return LiveCheckResult(
            ok=False,
            detail=f"{what} check returned HTTP {resp.status_code}{_failure_reason(resp, headers)}.",
        )
    return LiveCheckResult(ok=True, detail=f"Reached {what} with a one-token completion.")


class Provider(abc.ABC):
    """A model-hosting service. Family-specific behavior lives on the
    marker subclasses below; configuration validation and cost/budget
    tracking are shared here."""

    #: Credential keys may reach a proxied container only as explicit placeholders.
    credential_env_keys: ClassVar[tuple[str, ...]] = ()

    #: When ``proxy_env_overrides`` routes this provider's LLM traffic
    #: through the proxy (this env var equals the proxy URL), the keys in
    #: ``proxied_env_strip_keys`` are dropped from the container env.
    proxied_env_condition_key: ClassVar[str | None] = None
    proxied_env_strip_keys: ClassVar[tuple[str, ...]] = ()

    def __init__(self, settings: ProviderSettings) -> None:
        self.settings = settings
        errors = self.validate_required_config()
        if errors:
            raise ValueError(
                f"{self.display_name} provider configuration errors:\n"
                + "\n".join(f"  - {err}" for err in errors)
            )

        warnings = self._validate_optional_config()
        if warnings:
            logger.warning(
                "%s provider configuration warnings:\n%s",
                self.display_name,
                "\n".join(f"  - {warn}" for warn in warnings),
            )

    @property
    @abc.abstractmethod
    def id(self) -> str:
        """Stable identifier used by the factory selector."""

    #: Human-facing name, readable without instantiating (which would validate
    #: credentials). Enforced in ``__init_subclass__``.
    display_name: ClassVar[str]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if inspect.isabstract(cls):
            return
        if not getattr(cls, "display_name", None) or not isinstance(cls.display_name, str):
            raise TypeError(
                f"{cls.__name__} must set `display_name: ClassVar[str]` "
                "to the provider's human-facing name."
            )

    def validate_required_config(self) -> list[str]:
        """Config errors raised at construction."""
        return self.config_errors(self.settings)

    @classmethod
    def config_errors(cls, provider: ProviderSettings) -> list[str]:
        """Every config error for a settings snapshot, the provider's own and its alternatives'."""
        return [*cls.required_config_errors(provider), *cls.alternatives_errors(provider)]

    @classmethod
    def required_config_errors(cls, provider: ProviderSettings) -> list[str]:
        """Config errors for a settings snapshot, without instantiating."""
        return []

    @classmethod
    def setup_questions(cls) -> tuple[SetupQuestion, ...]:
        """Env variables the setup wizard asks for this provider, in order."""
        return ()

    @classmethod
    def setup_alternatives(cls) -> Alternatives:
        """The settings this provider takes one of, never several together."""
        return ()

    @classmethod
    def alternatives_errors(cls, provider: ProviderSettings) -> list[str]:
        """One error per alternatives group with more than one member set,
        naming the keys an operator edits in .env."""
        fields = {info.alias: name for name, info in ProviderSettings.model_fields.items()}
        env_names = {q.mount.alias: q.env for q in cls.setup_questions() if q.mount}
        errors = []
        for group in cls.setup_alternatives():
            set_members = [
                " with ".join(env_names.get(alias, alias) for alias in member)
                for member in group
                if any(getattr(provider, fields[alias]) for alias in member)
            ]
            if len(set_members) > 1:
                errors.append(
                    f"{' and '.join(set_members)} are alternatives, so only one may be set. "
                    "Clear the others in .env, or run `uv run openscientist setup` "
                    "and answer - to clear them."
                )
        return errors

    @classmethod
    def settings_values(cls, provider_id: str, answers: Mapping[str, str]) -> dict[str, str]:
        """The wizard's answers as the settings read them on the host, a mounted
        host path standing for its setting."""
        values = dict(answers)
        values["OPENSCIENTIST_PROVIDER"] = provider_id
        for question in cls.setup_questions():
            if question.mount:
                values[question.mount.alias] = answers.get(question.env, "")
        return values

    @classmethod
    def setup_answers_errors(cls, provider_id: str, answers: Mapping[str, str]) -> list[str]:
        """This provider's config errors against a setup wizard's answer set.

        Runs the validation the web runs at startup, holding the answers in the
        process environment for the duration of the check.
        """
        values = cls.settings_values(provider_id, answers)
        # The settings build logs the same errors the wizard will show, so the
        # wizard's caller only sees its own copy.
        settings_logger = logging.getLogger("openscientist.settings")
        previous_level = settings_logger.level
        settings_logger.setLevel(logging.ERROR)
        try:
            with _answers_env(values):
                try:
                    settings = ProviderSettings(_env_file=None)
                except ValidationError as exc:
                    return [
                        str(error["msg"]).removeprefix("Value error, ") for error in exc.errors()
                    ]
                errors = cls.config_errors(settings)
                model_error = cls.validate_model_format(settings.model)
                if model_error:
                    errors.append(model_error)
                return errors
        finally:
            settings_logger.setLevel(previous_level)

    @classmethod
    def live_check_billed(cls) -> bool:
        """Whether the live check makes a billed request (a minimal completion)."""
        return False

    @classmethod
    def live_check(cls, provider_id: str, answers: Mapping[str, str]) -> LiveCheckResult:
        """One real bounded-timeout call against the configured provider.

        Holds the wizard's answers in the process environment only for the
        duration of the call, then runs the provider-specific check.
        """
        values = cls.settings_values(provider_id, answers)
        settings_logger = logging.getLogger("openscientist.settings")
        previous_level = settings_logger.level
        settings_logger.setLevel(logging.ERROR)
        try:
            with _answers_env(values):
                try:
                    p = ProviderSettings(_env_file=None)
                except ValidationError as exc:
                    return LiveCheckResult(
                        ok=False,
                        detail="; ".join(str(error["msg"]) for error in exc.errors()),
                    )
                return cls._live_check(p)
        finally:
            settings_logger.setLevel(previous_level)

    @classmethod
    def _live_check(cls, p: ProviderSettings) -> LiveCheckResult:
        """Provider-specific live check against a settings snapshot. Base: none."""
        return LiveCheckResult(ok=True, detail="No live check for this provider.")

    @classmethod
    def served_models(cls, provider: ProviderSettings, timeout: float) -> frozenset[str] | None:
        """The model ids the provider serves, or None when it has no listing the
        settings' credential can call.

        Raises:
            ServedModelsError: The listing failed.
        """
        return None

    def _validate_optional_config(self) -> list[str]:
        """Warning messages for optional misconfiguration."""
        return []

    @abc.abstractmethod
    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        """Project spending information."""

    def billing_account(self) -> BillingAccount | None:
        """The account this provider's bill is read from, None for a provider
        whose bill is never read. May call the provider, so callers run it off
        the event loop."""
        return None

    def effective_model_name(self) -> str | None:
        """Model id this provider drives, or None when it defers to an account default."""
        return None

    def model_profile(self) -> ModelProfile:
        """The active model's profile (mainly its context window).

        May fetch the litellm database (cached 24 hours), so callers resolve it once
        per run off the event loop (``AbstractAgent.warm_model_profile``). A pinned
        window skips the fetch.
        """
        override = self.settings.model_context_tokens
        catalog = None if override else pricing._get_litellm_pricing()
        return default_model_profile(self.effective_model_name(), override, catalog)

    def probe_context_window(self) -> int | None:
        """Launched context window from a direct probe, or None (hosted APIs do not probe)."""
        return None

    def prelaunch_model_context_env(self) -> dict[str, str]:
        """Window resolved app-side and injected as ``OPENSCIENTIST_MODEL_CONTEXT_TOKENS``,
        because the proxied container cannot probe a root path like llama.cpp's ``/props``.
        Empty only when nothing is pinned and the provider does not probe.
        """
        pinned = self.settings.model_context_tokens
        if pinned is not None:
            # Pass the pin on rather than skip it. The container resolves the
            # window on its own side, so skipping it left the container probing
            # and silently taking the 8192 fallback.
            return {"OPENSCIENTIST_MODEL_CONTEXT_TOKENS": str(pinned)}
        window = self.probe_context_window()
        if not window:
            return {}
        return {"OPENSCIENTIST_MODEL_CONTEXT_TOKENS": str(window)}

    def llm_upstream(self) -> LlmUpstream | None:
        """Real endpoint and auth headers for the proxy, or None if not proxied."""
        return None

    def harness_routing_error(self) -> str | None:
        """A clear reason the active harness cannot route this provider's proxied traffic, or None."""
        return None

    def prelaunch_routing_error(self) -> str | None:
        """A clear reason the container's LLM traffic cannot be served through the proxy, or None; checked at launch."""
        if self.airgap_egress().mode is not AirgapEgress.PROXY:
            return None
        try:
            upstream = self.llm_upstream()
        except ValueError as exc:
            return str(exc)
        if upstream is None:
            return (
                f"{self.display_name} has no credential the LLM proxy can sign "
                "with; set the provider's auth (an API key, a host login file, "
                "or OMP_AUTH_HOST_PATH to a vault with a matching login)."
            )
        return self.harness_routing_error()

    def proxy_env_overrides(self, *, proxy_base_url: str, placeholder: str) -> dict[str, str]:
        """Env that routes this provider's LLM calls through the proxy, or {}."""
        return {}

    def airgap_egress(self) -> AirgapPosture:
        """Air-gapped egress posture for the active config, read by the firewall
        and proxy-start. Pure, no network."""
        return type(self).airgap_posture(self.settings)

    @classmethod
    def airgap_posture(cls, provider: ProviderSettings) -> AirgapPosture:
        """Air-gapped egress posture for a settings snapshot, without the full app.

        The setup wizard evaluates it from the provider's own settings before the
        database and other app settings exist, so it must not build the full
        settings. Pure, no network. The default is a provider that cannot be
        air-gapped; proxied providers override it.
        """
        return AirgapPosture(
            AirgapEgress.UNSUPPORTED,
            reason=f"{cls.display_name} cannot be air-gapped.",
        )

    def proxied_container_env(
        self,
        *,
        proxy_base_url: str,
        placeholder: str,
    ) -> dict[str, str]:
        """Job-container provider env with LLM traffic routed through the proxy."""
        env = self.settings.get_container_env_vars()
        overrides = self.proxy_env_overrides(proxy_base_url=proxy_base_url, placeholder=placeholder)
        env.update(overrides)
        for key in self.credential_env_keys:
            if overrides.get(key) != placeholder:
                env.pop(key, None)
        if (
            self.proxied_env_condition_key
            and env.get(self.proxied_env_condition_key) == proxy_base_url
        ):
            for key in self.proxied_env_strip_keys:
                env.pop(key, None)
        return env

    @classmethod
    def container_env(cls, provider: ProviderSettings) -> dict[str, str]:
        """Agent-container env (auth + routing). Takes ``ProviderSettings`` so it
        composes without instantiating the provider. Base: none."""
        return {}

    @abc.abstractmethod
    def harness_env(self, *, proxy: str | None) -> dict[str, str]:
        """Env a provider-agnostic harness (omp) needs to reach this provider.

        ``proxy`` is the in-container LLM proxy URL when active, in which case
        the returned env MUST route the harness at it. A provider nobody has
        wired must fail loudly, so every concrete provider answers for itself.
        Returning ``{}`` is valid for a provider that signs its own requests
        and is reached directly.
        """

    def omp_model_catalog(self, *, context_window: int) -> OmpModelCatalog | None:
        """``models.yml`` declaring this provider's model to the omp harness, or
        None when omp's built-in catalog already knows it. Self-hosted providers
        override because omp cannot resolve ``--model`` for a server it has
        never heard of. The codex analog is ``codex_config_overrides``.

        ``context_window`` is passed in rather than resolved here because
        resolving it can probe the live server, and the caller already holds the
        run's cached profile.
        """
        return None

    @classmethod
    def validate_model_format(cls, model: str | None) -> str | None:
        """Error message if ``model`` does not match this provider's naming
        convention, else None."""
        return None

    @staticmethod
    def model_format_error(model: str | None, pattern: str, description: str) -> str | None:
        """None if ``model`` is unset or matches ``pattern``, else a uniform
        mismatch message naming ``description``."""
        if not model or re.match(pattern, model):
            return None
        return (
            f"OPENSCIENTIST_MODEL={model!r} does not look like {description}. "
            "Either change the model id or change OPENSCIENTIST_PROVIDER."
        )


class ClaudeCompatible(Provider, abc.ABC):
    """Provider that speaks the Anthropic Messages API and can be driven
    by the Claude Code agent."""

    #: CLAUDE_CODE_USE_* mode flag this provider drives the Claude CLI under,
    #: or None for providers with no routing flag (direct API, CBORG).
    mode_flag: ClassVar[str | None] = None

    #: Whether the platform streams a tool's input as the model writes it
    #: (``eager_input_streaming``). Claude Code asks for it on its own only for
    #: platforms it reaches without a custom base URL, which the LLM proxy is.
    streams_tool_input: ClassVar[bool] = False

    #: Model fallback when OPENSCIENTIST_MODEL is unset.
    default_claude_model: ClassVar[str] = "claude-sonnet-5-5"

    #: Description of a valid model id, for validate_model_format.
    model_format_description: ClassVar[str] = (
        "an Anthropic model name (expected to start with 'claude-')"
    )

    @classmethod
    def setup_questions(cls) -> tuple[SetupQuestion, ...]:
        return (
            SetupQuestion(
                "OPENSCIENTIST_MODEL",
                help=f"model to use (defaults to {cls.default_claude_model})",
            ),
        )

    @classmethod
    def validate_model_format(cls, model: str | None) -> str | None:
        return cls.model_format_error(model, r"^claude-", cls.model_format_description)

    def _set_own_flag(self) -> None:
        """Set the provider's own mode flag, if it has one. Vertex keeps its
        flag from the environment, so the default is a no-op."""

    def _conflicting_env_vars(self) -> tuple[str, ...]:
        """Env vars setup_environment clears after the mode flags."""
        return ()

    def setup_environment(self) -> None:
        """Claude CLI env setup. Sets the provider's own mode flag
        (``_set_own_flag``), clears the conflicting mode flags (keeping
        ``mode_flag``) and the vars from ``_conflicting_env_vars``.
        Subclasses that finish the setup (auth, logging) call this first."""
        self._set_own_flag()
        clear_provider_mode_flags(logger, active_flag=self.mode_flag)
        clear_env_vars(logger, self._conflicting_env_vars())

    @abc.abstractmethod
    def claude_sdk_env(self) -> dict[str, str]:
        """Environment variables the claude-agent-sdk CLI must see
        (e.g., ANTHROPIC_API_KEY, ANTHROPIC_BASE_URL, AWS_REGION)."""

    def claude_model_name(self) -> str:
        """Model name to pass to ClaudeAgentOptions.model."""
        return self.settings.model or self.default_claude_model

    def _validate_optional_config(self) -> list[str]:
        if not self.settings.model:
            return [f"OPENSCIENTIST_MODEL not set (will use {self.default_claude_model})"]
        return []

    def effective_model_name(self) -> str | None:
        return self.claude_model_name()


class OpenAiWireCompatible(Provider, abc.ABC):
    """Provider reachable over the OpenAI wire, drivable by a generic harness.

    Speaking this wire does not make a provider a Codex backend. Codex needs the
    extra contract in ``CodexCompatible`` and, in practice, tolerant handling of
    non-gptoss models. A self-hosted server that omp drives happily belongs here
    rather than there.
    """

    @abc.abstractmethod
    def effective_model_name(self) -> str | None:
        """The model id sent to the server, or None to let the harness decide."""

    def harness_env(self, *, proxy: str | None) -> dict[str, str]:
        # OpenAI-family harnesses read OPENAI_BASE_URL; point it at the proxy
        # when active (codex uses config.toml instead, so this is omp's path).
        return {"OPENAI_BASE_URL": proxy} if proxy else {}


class SelfHostedOpenAiWire(OpenAiWireCompatible, abc.ABC):
    """Shared plumbing for a self-hosted OpenAI-wire server driven by omp (vLLM, llama.cpp).

    A subclass supplies its identity, its two settings fields, and the context probe.
    """

    server_name: ClassVar[str]
    base_url_env: ClassVar[str]
    api_key_env: ClassVar[str]

    @classmethod
    @abc.abstractmethod
    def _base_url_of(cls, provider: ProviderSettings) -> str:
        """The configured server base URL."""

    @classmethod
    @abc.abstractmethod
    def _api_key_of(cls, provider: ProviderSettings) -> str | None:
        """The configured API key, or None for a keyless server."""

    @classmethod
    def served_models(cls, provider: ProviderSettings, timeout: float) -> frozenset[str] | None:
        api_key = cls._api_key_of(provider)
        headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        return listed_model_ids(
            f"{cls._base_url_of(provider).rstrip('/')}/models", headers, timeout
        )

    @staticmethod
    @abc.abstractmethod
    def _probe_context_tokens(base_url: str, model_id: str, api_key: str | None) -> int | None:
        """Read the launched context window from the live server, or None."""

    @classmethod
    def setup_questions(cls) -> tuple[SetupQuestion, ...]:
        return (
            SetupQuestion(
                cls.base_url_env,
                help=(
                    f"{cls.server_name} endpoint, "
                    f"e.g. http://host.docker.internal:<port>/v1 for a host server"
                ),
            ),
            SetupQuestion(
                cls.api_key_env,
                kind="secret",
                help="only if the server was launched with an API key",
            ),
            SetupQuestion(
                "OPENSCIENTIST_MODEL",
                help=f"the model the {cls.server_name} server serves",
            ),
        )

    def _base_url(self) -> str:
        return self._base_url_of(self.settings)

    def _api_key(self) -> str | None:
        return self._api_key_of(self.settings)

    @classmethod
    def container_env(cls, provider: ProviderSettings) -> dict[str, str]:
        return env_from_pairs(
            [
                (cls.base_url_env, cls._base_url_of(provider)),
                (cls.api_key_env, cls._api_key_of(provider)),
            ]
        )

    def harness_env(self, *, proxy: str | None) -> dict[str, str]:
        if proxy:
            return super().harness_env(proxy=proxy)
        # OpenAI clients require a non-empty key, so a keyless server gets a dummy.
        return {"OPENAI_BASE_URL": self._base_url(), "OPENAI_API_KEY": self._api_key() or self.id}

    @classmethod
    def required_config_errors(cls, provider: ProviderSettings) -> list[str]:
        # One server serves one model, so it must be named.
        if provider.model:
            return []
        return [f"OPENSCIENTIST_MODEL must name the model the {cls.server_name} server serves."]

    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        # No per-call cost, so report zero spend and keep budget checks quiet.
        return CostInfo(
            provider_name=self.display_name,
            month_spend_usd=0.0,
            recent_spend_usd=0.0,
            recent_period_hours=lookback_hours,
            data_lag_note=f"Self-hosted {self.server_name} inference incurs no API cost.",
        )

    def llm_upstream(self) -> LlmUpstream | None:
        key = self._api_key()
        headers = {"authorization": f"Bearer {key}"} if key else {}
        return LlmUpstream(self._base_url(), StaticHeadersSigning(headers))

    def proxy_env_overrides(self, *, proxy_base_url: str, placeholder: str) -> dict[str, str]:
        # omp reads OPENAI_API_KEY, which the proxy swaps for the real key.
        env = {"OPENAI_API_KEY": placeholder, LLM_PROXY_URL_ENV: proxy_base_url}
        if self._api_key():
            # Never ship the real key into the container.
            env[self.api_key_env] = placeholder
        return env

    @classmethod
    def airgap_posture(cls, provider: ProviderSettings) -> AirgapPosture:
        # Self-hosted servers always route through the proxy.
        return AirgapPosture(AirgapEgress.PROXY)

    def _endpoint(self) -> tuple[str, str | None]:
        """Base URL and key to reach the server, the proxy and placeholder when
        proxied, else the real values."""
        proxy = os.environ.get(LLM_PROXY_URL_ENV)
        if proxy:
            return proxy, os.environ.get("OPENAI_API_KEY")
        return self._base_url(), self._api_key()

    def effective_model_name(self) -> str | None:
        return self.settings.model or None

    def probe_context_window(self) -> int | None:
        # Probe the real server directly, since the proxy cannot forward a root /props.
        model = self.effective_model_name()
        if not model:
            return None
        return self._probe_context_tokens(self._base_url(), model, self._api_key())

    def model_profile(self) -> ModelProfile:
        # Probe the live window, not the trained maximum. The launcher normally
        # resolves it app-side, so this proxied probe is a fallback.
        base_url, key = self._endpoint()
        return probed_model_profile(
            model_id=self.effective_model_name(),
            override=self.settings.model_context_tokens,
            probe=lambda mid: self._probe_context_tokens(base_url, mid, key),
            server_name=self.server_name,
            provider_logger=logging.getLogger(type(self).__module__),
        )

    def omp_model_catalog(self, *, context_window: int) -> OmpModelCatalog | None:
        model_id = self.effective_model_name()
        if not model_id:
            return None
        base_url, key = self._endpoint()
        return self_hosted_omp_model_catalog(
            provider_id=self.id,
            name=self.display_name,
            base_url=base_url,
            model_id=model_id,
            context_window=context_window,
            api_key=key,
        )


class CodexCompatible(OpenAiWireCompatible, abc.ABC):
    """Provider that speaks the OpenAI Responses API and can be driven by
    the Codex agent."""

    @abc.abstractmethod
    def codex_config_overrides(self) -> list[str]:
        """TOML lines for the per-job ``$CODEX_HOME/config.toml``, typically a
        ``[model_providers.<id>]`` table. The SDK has no programmatic override."""

    @abc.abstractmethod
    def codex_model_name(self) -> str | None:
        """Model for ``thread_start(model=...)``, or None to use codex's account
        default (some accounts reject an explicit id, e.g. ChatGPT-auth)."""

    @abc.abstractmethod
    def codex_model_provider_id(self) -> str:
        """The ``model_providers.<id>`` key, written as the top-level
        ``model_provider = "<id>"`` in config.toml to select this
        provider."""

    @abc.abstractmethod
    def codex_sdk_env(self) -> dict[str, str]:
        """Auth env for the codex child, at minimum the secret named by this
        provider's ``model_providers.<id>.env_key``. Codex analog of ``claude_sdk_env``."""

    def effective_model_name(self) -> str | None:
        return self.codex_model_name()
