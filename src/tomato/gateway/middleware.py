import logging
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tomato.shared.logs import request_id

logger = logging.getLogger(__name__)


class RequestLogMiddleware:
    """Gives each request an id, returned as x-request-id, and logs how it ended.

    Plain ASGI, so streamed replies pass straight through and are timed to the last byte.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        rid = uuid.uuid4().hex[:12]
        request_id.set(rid)
        start = time.perf_counter()
        status = 500  # what the caller gets if the app crashes before replying

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["x-request-id"] = rid
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            logger.info(
                "request finished method=%s path=%r status=%d ms=%.0f",
                scope["method"], scope["path"], status, (time.perf_counter() - start) * 1000,
            )
