"""Logging setup.

Rule for every log line: never include message content, tool arguments, API keys or
text a provider sent back, because any of them can hold customer data.
"""

import logging
from contextvars import ContextVar

request_id: ContextVar[str] = ContextVar("request_id", default="-")


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get()
        return True


def configure_logging(level: str) -> None:
    logger = logging.getLogger("tomato")
    logger.setLevel(level.upper())
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.addFilter(_RequestIdFilter())
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s")
        )
        logger.addHandler(handler)
    # Replaced by our own "request finished" line, which has the request id and duration.
    logging.getLogger("uvicorn.access").disabled = True
