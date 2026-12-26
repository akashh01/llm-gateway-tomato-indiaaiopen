"""Logging setup.

Rule for every log line: never include message content, tool arguments, API keys or
text a provider sent back, because any of them can hold customer data. Personal data is
also redacted from every line, in case one breaks that rule.
"""

import logging
import time
import uuid
from contextvars import ContextVar

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tomato.shared.pii import redact

logger = logging.getLogger(__name__)

request_id: ContextVar[str] = ContextVar("request_id", default="-")


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get()
        return True


class _RedactingFormatter(logging.Formatter):
    def formatMessage(self, record: logging.LogRecord) -> str:
        record.message = redact(record.message)
        return super().formatMessage(record)

    def formatException(self, ei) -> str:
        return redact(super().formatException(ei))


def configure_logging(level: str) -> None:
    root = logging.getLogger("tomato")
    root.setLevel(level.upper())
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.addFilter(_RequestIdFilter())
        handler.setFormatter(
            _RedactingFormatter("%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s")
        )
        root.addHandler(handler)
    # Replaced by our own "request finished" line, which has the request id and duration.
    logging.getLogger("uvicorn.access").disabled = True


class RequestLogMiddleware:
    """Gives each request an id, returned as x-request-id, and logs how it ended.

    Plain ASGI, so streamed replies pass straight through and are timed to the last byte.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        rid = uuid.uuid4().hex[:20]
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
