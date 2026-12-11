"""A fake OpenAI API for driving the real Codex and omp CLIs in tests.

Codex speaks the Responses wire (``POST /responses``) and omp, with a
self-hosted model, the Chat Completions wire (``POST /chat/completions``). Each
streamed request is answered from a script, as in ``fake_anthropic_api``: a tool
call the model "decides" to make, or a closing text. The server records every
request body, whichever wire it came in on, so a test can see what the CLI sent.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.agent.fake_anthropic_api import CallTool, Say

#: The reply to one request, from the request body.
Reply = Callable[[dict[str, object]], "CallTool | Say"]

#: The context window the fake reports for its one model, to a probe of ``/models``.
MODEL_ID = "fake-model"
CONTEXT_WINDOW = 65536


def _namespace_of(body: dict[str, object], name: str) -> str | None:
    """The namespace the request offers tool ``name`` in, which a Responses call to
    it has to carry."""
    tools = body.get("tools")
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict) or tool.get("type") != "namespace":
            continue
        inner = tool.get("tools")
        if any(isinstance(t, dict) and t.get("name") == name for t in inner or []):
            return str(tool.get("name"))
    return None


def _responses_events(
    reply: CallTool | Say, number: int, body: dict[str, object]
) -> list[tuple[str, dict[str, object]]]:
    if isinstance(reply, CallTool):
        item: dict[str, object] = {
            "type": "function_call",
            "id": f"fc_fake_{number}",
            "call_id": f"call_fake_{number}",
            "name": reply.name,
            "arguments": json.dumps(reply.arguments),
        }
        namespace = _namespace_of(body, reply.name)
        if namespace is not None:
            item["namespace"] = namespace
    else:
        item = {
            "type": "message",
            "id": f"msg_fake_{number}",
            "role": "assistant",
            "content": [{"type": "output_text", "text": reply.text}],
        }
    usage = {
        "input_tokens": 1,
        "input_tokens_details": None,
        "output_tokens": 1,
        "output_tokens_details": None,
        "total_tokens": 2,
    }
    response_id = f"resp_fake_{number}"
    return [
        ("response.created", {"type": "response.created", "response": {"id": response_id}}),
        ("response.output_item.done", {"type": "response.output_item.done", "item": item}),
        (
            "response.completed",
            {"type": "response.completed", "response": {"id": response_id, "usage": usage}},
        ),
    ]


def _chunk(delta: dict[str, object], finish: str | None) -> dict[str, object]:
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": MODEL_ID,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _chat_chunks(reply: CallTool | Say, number: int) -> list[dict[str, object]]:
    if isinstance(reply, CallTool):
        call = {
            "index": 0,
            "id": f"call_fake_{number}",
            "type": "function",
            "function": {"name": reply.name, "arguments": json.dumps(reply.arguments)},
        }
        chunks = [_chunk({"role": "assistant", "tool_calls": [call]}, None)]
        finish = "tool_calls"
    else:
        chunks = [_chunk({"role": "assistant", "content": reply.text}, None)]
        finish = "stop"
    chunks.append(_chunk({}, finish))
    usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    chunks.append({**_chunk({}, None), "choices": [], "usage": usage})
    return chunks


def _texts(content: object) -> str:
    """The text a message or tool output holds, whether a string or a list of parts."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        part.get("text", "") if isinstance(part, dict) else str(part) for part in content
    )


def tool_names(body: dict[str, object]) -> list[str]:
    """The names of the tools the request offers the model, on either wire. A
    Responses request may nest tools in a namespace, which is not part of the name."""
    names: list[str] = []

    def collect(tools: object) -> None:
        for tool in tools if isinstance(tools, list) else []:
            if not isinstance(tool, dict):
                continue
            function = tool.get("function")
            name = function.get("name") if isinstance(function, dict) else tool.get("name")
            if tool.get("type") == "namespace":
                collect(tool.get("tools"))
            elif isinstance(name, str):
                names.append(name)

    collect(body.get("tools"))
    return names


def tool_results(body: dict[str, object]) -> list[str]:
    """The text of every tool result the request carries, oldest first, on either wire."""
    results: list[str] = []
    for key in ("input", "messages"):
        entries = body.get(key)
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") == "function_call_output" or entry.get("role") == "tool":
                results.append(_texts(entry.get("output", entry.get("content"))))
    return results


def request_text(body: dict[str, object]) -> str:
    """Everything the request tells the model, tools left out, on either wire."""
    return json.dumps({key: value for key, value in body.items() if key != "tools"})


class FakeOpenAiApi:
    def __init__(self, reply: Reply) -> None:
        self.reply = reply
        self.requests: list[dict[str, object]] = []

    def handler(self) -> type[BaseHTTPRequestHandler]:
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                path = self.path.split("?")[0]
                if path.endswith("/models"):
                    model = {
                        "id": MODEL_ID,
                        "object": "model",
                        "max_model_len": CONTEXT_WINDOW,
                        "context_length": CONTEXT_WINDOW,
                    }
                    self._json({"object": "list", "data": [model]})
                    return
                # codex asks for its websocket and plugin lists first, and falls back.
                self.send_response(404)
                self.send_header("content-length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
                path = self.path.split("?")[0]
                responses = path.endswith("/responses")
                if not (responses or path.endswith("/chat/completions")):
                    self.send_response(404)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return
                api.requests.append(body)
                reply = api.reply(body)
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                if responses:
                    for name, event in _responses_events(reply, len(api.requests), body):
                        self._write(f"event: {name}\ndata: {json.dumps(event)}\n\n")
                    return
                for chunk in _chat_chunks(reply, len(api.requests)):
                    self._write(f"data: {json.dumps(chunk)}\n\n")
                self._write("data: [DONE]\n\n")

            def _write(self, text: str) -> None:
                self.wfile.write(text.encode())
                self.wfile.flush()

            def _json(self, payload: dict[str, object]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler


@contextmanager
def serving(reply: Reply) -> Iterator[tuple[str, FakeOpenAiApi]]:
    """The fake API on a free loopback port, as its ``/v1`` base URL and the api."""
    api = FakeOpenAiApi(reply)
    server = ThreadingHTTPServer(("127.0.0.1", 0), api.handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", api
    finally:
        server.shutdown()
        server.server_close()
