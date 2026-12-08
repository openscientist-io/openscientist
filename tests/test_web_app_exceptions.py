import logging
from uuid import uuid4

import pytest
from engineio.async_socket import AsyncSocket  # type: ignore[import-untyped]
from httpx import ASGITransport, AsyncClient
from nicegui import core
from starlette.requests import Request
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from openscientist import web_app
from openscientist.web_app import app
from tests.helpers import isolate_nicegui_app_setup


@pytest.fixture(autouse=True)
def nicegui_app_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """NiceGUI's app with the error page and middleware the web app adds at startup."""
    isolate_nicegui_app_setup(monkeypatch)
    web_app._configure_nicegui_app()


@pytest.mark.parametrize("root_path", ["", "/science"])
async def test_disconnected_transport_returns_bad_request(
    caplog: pytest.LogCaptureFixture, root_path: str
) -> None:
    server = core.sio.eio
    socket = AsyncSocket(server, str(uuid4()))
    socket.closed = True
    server.sockets[socket.sid] = socket
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=True, root_path=root_path),
            base_url="http://test",
        ) as browser:
            with caplog.at_level(logging.DEBUG):
                response = await browser.post(
                    f"{root_path}/_nicegui_ws/socket.io/?EIO=4&transport=polling&sid={socket.sid}"
                )
        assert response.status_code == 400
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert not [record for record in caplog.records if record.exc_info]
    finally:
        server.sockets.pop(socket.sid, None)


@pytest.mark.parametrize(
    "exception",
    [
        ValueError("transport failed"),
        KeyError("Session not found"),
        KeyError("Session is disconnected", "another argument"),
        ValueError("Session is disconnected"),
    ],
)
async def test_other_transport_errors_propagate(
    exception: Exception, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(scope: Scope, receive: Receive, send: Send) -> None:
        raise exception

    monkeypatch.setattr(core.sio.eio, "handle_request", fail)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=True), base_url="http://test"
    ) as browser:
        with pytest.raises(type(exception)) as propagated:
            await browser.post("/_nicegui_ws/socket.io/?EIO=4&transport=polling")
    assert propagated.value is exception
    records = [record for record in caplog.records if record.name == "openscientist.web_app"]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is exception


async def test_disconnection_after_response_started_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exception = KeyError("Session is disconnected")

    async def fail(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise exception

    monkeypatch.setattr(core.sio.eio, "handle_request", fail)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=True), base_url="http://test"
    ) as browser:
        with pytest.raises(KeyError) as propagated:
            await browser.post("/_nicegui_ws/socket.io/?EIO=4&transport=polling")
    assert propagated.value is exception


async def test_page_key_error_is_not_treated_as_transport_disconnection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exception = KeyError("Session is disconnected")

    async def fail(request: Request) -> None:
        raise exception

    monkeypatch.setattr(app.router, "routes", [*app.routes, Route("/broken-page", fail)])
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=True), base_url="http://test"
    ) as browser:
        with pytest.raises(KeyError) as propagated:
            await browser.get("/broken-page")
    assert propagated.value is exception
