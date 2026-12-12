"""Each provider's served-models listing, against a real local HTTP server."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from openscientist.providers import openai as openai_module
from openscientist.providers import provider_class
from openscientist.providers.base import ServedModelsError
from openscientist.settings import ProviderSettings


@dataclass
class _Listing:
    """What the server answers, and the requests it saw."""

    status: int = 200
    body: bytes = b"{}"
    requests: list[tuple[str, dict[str, list[str]], dict[str, str]]] = field(default_factory=list)
    url: str = ""

    def answer(self, status: int, payload: object) -> None:
        self.status = status
        self.body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()


@pytest.fixture
def listing() -> Iterator[_Listing]:
    state = _Listing()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            headers = {name.lower(): value for name, value in self.headers.items()}
            state.requests.append((parts.path, parse_qs(parts.query), headers))
            self.send_response(state.status)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(state.body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _settings(provider_id: str, **values: str) -> ProviderSettings:
    return ProviderSettings.model_validate({"OPENSCIENTIST_PROVIDER": provider_id, **values})


def _served(settings: ProviderSettings) -> frozenset[str] | None:
    return provider_class(settings.provider_id).served_models(settings, 5.0)


def _models(*ids: str) -> dict[str, list[dict[str, str]]]:
    return {"data": [{"id": model, "object": "model"} for model in ids]}


@pytest.mark.parametrize(
    ("provider_id", "base_url_key", "api_key_key"),
    [
        ("vllm", "VLLM_BASE_URL", "VLLM_API_KEY"),
        ("llamacpp", "LLAMACPP_BASE_URL", "LLAMACPP_API_KEY"),
    ],
)
def test_a_self_hosted_server_lists_its_models_with_its_key(
    listing: _Listing, provider_id: str, base_url_key: str, api_key_key: str
) -> None:
    listing.answer(200, _models("Qwen/Qwen3-32B"))
    settings = _settings(
        provider_id, **{base_url_key: f"{listing.url}/v1/", api_key_key: "sk-local"}
    )

    assert _served(settings) == {"Qwen/Qwen3-32B"}
    ((path, _, headers),) = listing.requests
    assert (path, headers["authorization"]) == ("/v1/models", "Bearer sk-local")


def test_a_keyless_self_hosted_server_gets_no_authorization(listing: _Listing) -> None:
    listing.answer(200, _models("llama"))

    assert _served(_settings("llamacpp", LLAMACPP_BASE_URL=f"{listing.url}/v1")) == {"llama"}
    ((_, _, headers),) = listing.requests
    assert "authorization" not in headers


def test_ollama_serves_an_untagged_name_through_its_latest_tag(listing: _Listing) -> None:
    listing.answer(200, _models("llama3:latest", "qwen3:8b"))

    served = _served(_settings("ollama", OLLAMA_BASE_URL=f"{listing.url}/v1"))

    assert served is not None
    assert {"llama3", "llama3:latest", "qwen3:8b"} <= served
    assert "qwen3" not in served


def test_anthropic_lists_with_its_api_key(listing: _Listing) -> None:
    listing.answer(200, _models("claude-sonnet-4-5", "claude-haiku-4-5"))
    settings = _settings(
        "anthropic", ANTHROPIC_API_KEY="sk-ant-key", ANTHROPIC_BASE_URL=listing.url
    )

    assert _served(settings) == {"claude-sonnet-4-5", "claude-haiku-4-5"}
    ((path, query, headers),) = listing.requests
    assert (path, query["limit"]) == ("/v1/models", ["1000"])
    assert (headers["x-api-key"], headers["anthropic-version"]) == ("sk-ant-key", "2023-06-01")
    assert "authorization" not in headers


def test_anthropic_lists_with_its_oauth_token(listing: _Listing) -> None:
    listing.answer(200, _models("claude-sonnet-4-5"))
    settings = _settings(
        "anthropic", CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat-token", ANTHROPIC_BASE_URL=listing.url
    )

    assert _served(settings) == {"claude-sonnet-4-5"}
    ((_, _, headers),) = listing.requests
    assert headers["authorization"] == "Bearer sk-ant-oat-token"
    assert headers["anthropic-beta"] == "oauth-2025-04-20"
    assert "x-api-key" not in headers


def test_cborg_lists_with_its_gateway_token(listing: _Listing) -> None:
    listing.answer(200, _models("anthropic/claude-sonnet"))
    settings = _settings(
        "cborg", ANTHROPIC_BASE_URL=listing.url, ANTHROPIC_AUTH_TOKEN="cborg-token"
    )

    assert _served(settings) == {"anthropic/claude-sonnet"}
    ((path, _, headers),) = listing.requests
    assert (path, headers["authorization"]) == ("/v1/models", "Bearer cborg-token")


def test_openai_lists_with_its_api_key(listing: _Listing, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(openai_module, "_OPENAI_BASE_URL", f"{listing.url}/v1")
    listing.answer(200, _models("gpt-5"))

    assert _served(_settings("openai", OPENAI_API_KEY="sk-openai")) == {"gpt-5"}
    ((path, _, headers),) = listing.requests
    assert (path, headers["authorization"]) == ("/v1/models", "Bearer sk-openai")


@pytest.mark.parametrize(
    "settings",
    [
        _settings("anthropic", OMP_AUTH_HOST_PATH="/srv/omp"),
        _settings("openai"),
        _settings("cborg", ANTHROPIC_BASE_URL="http://127.0.0.1:9"),
        _settings(
            "azure-openai",
            AZURE_OPENAI_RESOURCE="lab",
            AZURE_OPENAI_API_KEY="azure-key",
            OPENSCIENTIST_MODEL="research-gpt",
        ),
    ],
    ids=["anthropic-vault-only", "openai-chatgpt-login", "cborg-without-token", "azure-openai"],
)
def test_a_profile_without_a_usable_listing_is_not_listed(
    listing: _Listing, settings: ProviderSettings
) -> None:
    assert _served(settings) is None
    assert listing.requests == []


def test_a_refused_listing_gives_the_status_and_hides_the_key(listing: _Listing) -> None:
    listing.answer(401, {"error": {"message": "invalid x-api-key sk-ant-secret-key"}})
    settings = _settings(
        "anthropic", ANTHROPIC_API_KEY="sk-ant-secret-key", ANTHROPIC_BASE_URL=listing.url
    )

    with pytest.raises(ServedModelsError) as refused:
        _served(settings)

    assert str(refused.value) == "HTTP 401 (invalid x-api-key <redacted>)"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"<html>gateway</html>", "the listing is not JSON"),
        (b'{"models": []}', "the listing holds no model list"),
    ],
)
def test_a_listing_without_a_model_list_fails(listing: _Listing, body: bytes, reason: str) -> None:
    listing.answer(200, body)

    with pytest.raises(ServedModelsError, match=reason):
        _served(_settings("vllm", VLLM_BASE_URL=f"{listing.url}/v1"))


def test_an_unreachable_server_fails_the_listing() -> None:
    unreachable = _settings("vllm", VLLM_BASE_URL="http://127.0.0.1:9/v1")

    with pytest.raises(ServedModelsError, match="127.0.0.1"):
        _served(unreachable)
