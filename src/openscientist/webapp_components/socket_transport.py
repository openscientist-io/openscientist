"""Handle requests for disconnected browser transports."""

import logging

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)


class DisconnectedSessionMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "").removeprefix(scope.get("root_path", ""))
        if scope["type"] != "http" or not path.startswith("/_nicegui_ws/"):
            await self.app(scope, receive, send)
            return

        response_started = False

        async def track_response(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, track_response)
        except KeyError as exception:
            if (
                type(exception) is not KeyError
                or exception.args != ("Session is disconnected",)
                or response_started
            ):
                raise
            logger.debug("Browser transport disconnected")
            await PlainTextResponse("Session is disconnected", status_code=400)(
                scope, receive, send
            )
