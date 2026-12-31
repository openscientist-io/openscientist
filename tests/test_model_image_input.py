"""Whether a self-hosted model is declared to omp as one that reads images."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from openscientist.providers import get_provider
from openscientist.settings import clear_settings_cache

MODEL = "served-model"
VARIABLE = "OPENSCIENTIST_MODEL_IMAGE_INPUT"
WINDOW = {"n_ctx": 8192}


class _ModelServer(ThreadingHTTPServer):
    """Answers each path with its JSON reply and any other path with 404."""

    replies: dict[str, object]
    requests: list[tuple[str, str | None, bytes]]


class _Handler(BaseHTTPRequestHandler):
    server: _ModelServer

    def _reply(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.server.requests.append((self.path, self.headers.get("authorization"), body))
        known = self.path in self.server.replies
        payload = json.dumps(self.server.replies.get(self.path)).encode()
        self.send_response(200 if known else 404)
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._reply()

    def do_POST(self) -> None:
        self._reply()

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output free of access logs."""


@pytest.fixture
def model_server() -> Iterator[_ModelServer]:
    server = _ModelServer(("127.0.0.1", 0), _Handler)
    server.replies, server.requests = {}, []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(VARIABLE, raising=False)
    monkeypatch.delenv("OPENSCIENTIST_LLM_PROXY_URL", raising=False)
    clear_settings_cache()
    yield
    clear_settings_cache()


def _configure(monkeypatch: pytest.MonkeyPatch, provider: str, server: _ModelServer) -> None:
    monkeypatch.setenv("OPENSCIENTIST_PROVIDER", provider)
    monkeypatch.setenv("OPENSCIENTIST_MODEL", MODEL)
    monkeypatch.setenv(
        f"{provider.upper()}_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}/v1"
    )
    clear_settings_cache()


@pytest.mark.parametrize(
    ("provider", "path", "reply", "expected"),
    [
        ("ollama", "/api/show", {"capabilities": ["completion", "vision"]}, "true"),
        ("ollama", "/api/show", {"capabilities": ["completion", "tools"]}, "false"),
        ("ollama", "/api/show", {"details": {}}, None),
        ("ollama", "/api/show", ["not", "a", "dict"], None),
        ("ollama", "/other", {}, None),
        (
            "llamacpp",
            "/props",
            {"default_generation_settings": WINDOW, "modalities": {"vision": True}},
            "true",
        ),
        (
            "llamacpp",
            "/props",
            {"default_generation_settings": WINDOW, "modalities": {"vision": False}},
            "false",
        ),
        ("llamacpp", "/props", {"default_generation_settings": WINDOW}, None),
        ("llamacpp", "/props", ["not", "a", "dict"], None),
        ("llamacpp", "/other", {}, None),
        ("vllm", "/v1/models", {"data": [{"id": MODEL, "max_model_len": 8192}]}, None),
    ],
)
def test_the_launch_passes_on_what_the_server_says(
    monkeypatch: pytest.MonkeyPatch,
    model_server: _ModelServer,
    provider: str,
    path: str,
    reply: object,
    expected: str | None,
) -> None:
    model_server.replies[path] = reply
    _configure(monkeypatch, provider, model_server)

    assert get_provider().prelaunch_model_env().get(VARIABLE) == expected


def test_ollama_is_asked_about_the_configured_model(
    monkeypatch: pytest.MonkeyPatch, model_server: _ModelServer
) -> None:
    _configure(monkeypatch, "ollama", model_server)
    get_provider().probe_image_input()
    path, _, body = model_server.requests[-1]
    assert (path, json.loads(body)) == ("/api/show", {"model": MODEL})


def test_a_keyed_llama_cpp_server_is_asked_with_its_key(
    monkeypatch: pytest.MonkeyPatch, model_server: _ModelServer
) -> None:
    monkeypatch.setenv("LLAMACPP_API_KEY", "server-key")
    _configure(monkeypatch, "llamacpp", model_server)
    get_provider().probe_image_input()
    assert model_server.requests[-1][:2] == ("/props", "Bearer server-key")


@pytest.mark.parametrize("pinned", ["true", "false"])
def test_the_operator_setting_wins_over_the_server(
    monkeypatch: pytest.MonkeyPatch, model_server: _ModelServer, pinned: str
) -> None:
    says_the_opposite = {"capabilities": ["completion"] if pinned == "true" else ["vision"]}
    model_server.replies["/api/show"] = says_the_opposite
    monkeypatch.setenv(VARIABLE, pinned)
    _configure(monkeypatch, "ollama", model_server)

    assert get_provider().prelaunch_model_env()[VARIABLE] == pinned


@pytest.mark.parametrize("provider", ["ollama", "llamacpp", "vllm"])
@pytest.mark.parametrize(
    ("setting", "declared"),
    [("true", ["text", "image"]), ("false", ["text"]), (None, ["text"])],
)
def test_omp_is_told_which_input_the_model_takes(
    monkeypatch: pytest.MonkeyPatch,
    model_server: _ModelServer,
    provider: str,
    setting: str | None,
    declared: list[str],
) -> None:
    if setting is not None:
        monkeypatch.setenv(VARIABLE, setting)
    _configure(monkeypatch, provider, model_server)

    catalog = get_provider().omp_model_catalog(context_window=8192)

    assert catalog is not None
    assert catalog["providers"][provider]["models"][0]["input"] == declared
