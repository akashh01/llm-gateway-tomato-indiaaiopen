"""What every provider shares: sending the request, streaming, and error handling.

All current providers accept OpenAI-format requests, so a provider file only has to
adjust the request in `prepare`. One that needs a different format or endpoint can
override `complete` and `stream`; nothing outside its own file changes.
"""

import copy
import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, ClassVar

import httpx

from tomato.gateway.errors import ErrorKind, ProviderError

logger = logging.getLogger(__name__)

Payload = dict[str, Any]


class Provider(ABC):
    name: ClassVar[str]

    def __init__(self, base_url: str, api_key: str, client: httpx.AsyncClient):
        self.configured = bool(api_key)
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._client = client

    @abstractmethod
    def prepare(self, payload: Payload) -> None:
        """Adjust an OpenAI-format request, in place, to this provider's rules."""

    async def complete(self, payload: Payload) -> dict:
        async with self._post(payload) as response:
            await response.aread()
            try:
                return response.json()
            except ValueError:
                raise self._error(ErrorKind.SERVER_ERROR, "returned invalid JSON") from None

    async def stream(self, payload: Payload) -> AsyncIterator[dict]:
        """Yield OpenAI-format chunks. Raises ProviderError at any point."""
        async with self._post(payload) as response:
            async for data in _sse_data(response):
                if data == b"[DONE]":
                    return
                try:
                    chunk = json.loads(data)
                except ValueError:
                    raise self._error(ErrorKind.SERVER_ERROR, "sent an invalid chunk") from None
                if "error" in chunk:
                    raise self._error(ErrorKind.SERVER_ERROR, "failed while streaming")
                yield chunk
            # Without this, a dropped connection would look like a complete answer.
            raise self._error(ErrorKind.SERVER_ERROR, "ended the stream early")

    @asynccontextmanager
    async def _post(self, payload: Payload) -> AsyncIterator[httpx.Response]:
        """Send the request, turning every HTTP failure into a ProviderError."""
        payload = copy.deepcopy(payload)  # a fallback must see the original request
        self.prepare(payload)
        start = time.perf_counter()
        logger.debug("provider call provider=%s model=%s", self.name, payload["model"])
        try:
            async with self._client.stream(
                "POST", self._url, headers=self._headers, json=payload
            ) as response:
                logger.info(
                    "provider responded provider=%s model=%s status=%d ms=%.0f",
                    self.name, payload["model"], response.status_code,
                    (time.perf_counter() - start) * 1000,
                )
                if not response.is_success:
                    raise self._http_error(
                        response.status_code, await response.aread(),
                        response.headers.get("retry-after"),
                    )
                yield response
        except httpx.TimeoutException as exc:
            raise self._error(ErrorKind.TIMEOUT, "timed out") from exc
        except httpx.HTTPError as exc:
            raise self._error(ErrorKind.SERVER_ERROR, "could not be reached") from exc

    def _error(self, kind: ErrorKind, detail: str) -> ProviderError:
        return ProviderError(kind, self.name, f"{self.name} {detail}")

    def _http_error(
        self, status: int, body: bytes, retry_after: str | None = None
    ) -> ProviderError:
        message = _upstream_message(body)
        # Gemini reports a bad key as a 400. Auth messages can echo part of our key,
        # so they are never passed on.
        if status in (401, 403) or (status == 400 and "api key" in message.lower()):
            return self._error(ErrorKind.AUTH, "rejected the gateway's credentials")
        # 413 is Groq's answer to a request larger than our per-minute token allowance.
        if status in (413, 429):
            error = self._error(ErrorKind.RATE_LIMITED, "is rate limiting requests")
            error.retry_after_s = _seconds(retry_after)
            return error
        if status == 404:  # the model was retired, or our account cannot use it
            return self._error(ErrorKind.SERVER_ERROR, "does not offer this model")
        if status == 408:
            return self._error(ErrorKind.TIMEOUT, "timed out")
        if status >= 500:
            return self._error(ErrorKind.SERVER_ERROR, f"failed with status {status}")
        return self._error(ErrorKind.BAD_REQUEST, f"rejected the request: {message}")


def tool_calls(payload: Payload) -> list[list[dict]]:
    """Tool calls of each assistant message that made any."""
    return [m["tool_calls"] for m in payload["messages"] if m.get("tool_calls")]


def drop_gemini_signatures(payload: Payload) -> None:
    for calls in tool_calls(payload):
        for call in calls:
            call.pop("extra_content", None)


async def _sse_data(response: httpx.Response) -> AsyncIterator[bytes]:
    """Payload of each `data:` line.

    Splits on newline bytes only: httpx's aiter_lines also splits on characters
    such as U+2028, which may appear inside the JSON.
    """
    buffer = b""
    async for part in response.aiter_bytes():
        buffer += part
        *lines, buffer = buffer.split(b"\n")
        for line in lines:
            if line.startswith(b"data:"):
                yield line[5:].strip()
    if buffer.startswith(b"data:"):
        yield buffer[5:].strip()


def _upstream_message(body: bytes) -> str:
    try:
        data = json.loads(body)
        if isinstance(data, list):  # Gemini sometimes wraps its error in a list
            data = data[0]
        return str(data["error"]["message"])
    except (ValueError, LookupError, TypeError):
        return "no details given"


def _seconds(retry_after: str | None) -> float | None:
    try:
        return max(0.0, float(retry_after))
    except (TypeError, ValueError):  # missing, or given as a date
        return None
