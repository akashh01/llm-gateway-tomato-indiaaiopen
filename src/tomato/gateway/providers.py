"""Provider adapters.

OpenAI, Groq and Gemini all accept OpenAI-format requests, so they share one
adapter. What differs between them lives in a small `prepare_*` function each.
"""

import copy
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from tomato.gateway.errors import ErrorKind, ProviderError
from tomato.shared.config import Settings

Payload = dict[str, Any]


def _tool_calls(payload: Payload) -> list[list[dict]]:
    """Tool calls of each assistant message that made any."""
    return [m["tool_calls"] for m in payload["messages"] if m.get("tool_calls")]


def _drop_gemini_signatures(payload: Payload) -> None:
    for calls in _tool_calls(payload):
        for call in calls:
            call.pop("extra_content", None)


def prepare_openai(payload: Payload) -> None:
    _drop_gemini_signatures(payload)
    if "max_tokens" in payload:  # rejected by OpenAI's reasoning models
        payload.setdefault("max_completion_tokens", payload["max_tokens"])
        del payload["max_tokens"]
    if payload["model"] == "gpt-6-luna":
        # Luna reasons by default, which spends the caller's max_tokens on hidden
        # tokens. On this endpoint it also refuses tools unless reasoning is off.
        if payload.get("tools"):
            payload["reasoning_effort"] = "none"
        else:
            payload.setdefault("reasoning_effort", "none")


def prepare_groq(payload: Payload) -> None:
    _drop_gemini_signatures(payload)
    for field in ("logprobs", "top_logprobs", "logit_bias"):  # Groq answers 400 to these
        payload.pop(field, None)
    for message in payload["messages"]:
        message.pop("name", None)


def prepare_gemini(payload: Payload) -> None:
    # Gemini signs its tool calls and rejects a history whose signature is missing.
    # OpenAI clients may drop it, and calls made by another provider never had one,
    # so fill gaps with the placeholder Google documents for this case.
    for calls in _tool_calls(payload):
        google = calls[0].setdefault("extra_content", {}).setdefault("google", {})
        google.setdefault("thought_signature", "skip_thought_signature_validator")


class Provider:
    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str,
        prepare: Callable[[Payload], None],
        client: httpx.AsyncClient,
    ):
        self.name = name
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._prepare = prepare
        self._client = client
        self.configured = bool(api_key)

    async def complete(self, payload: Payload) -> dict:
        async with self._send(payload) as response:
            await response.aread()
            try:
                return response.json()
            except ValueError:
                raise self._error(ErrorKind.SERVER_ERROR, "returned invalid JSON") from None

    async def stream(self, payload: Payload) -> AsyncIterator[dict]:
        """Yield OpenAI-format chunks. Raises ProviderError at any point."""
        async with self._send(payload) as response:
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

    def _send(self, payload: Payload) -> "_Call":
        payload = copy.deepcopy(payload)  # a fallback must see the original request
        self._prepare(payload)
        request = self._client.build_request(
            "POST", self._url, headers=self._headers, json=payload
        )
        return _Call(self, request)

    def _error(self, kind: ErrorKind, detail: str) -> ProviderError:
        return ProviderError(kind, self.name, f"{self.name} {detail}")

    def _http_error(self, status: int, body: bytes) -> ProviderError:
        message = _upstream_message(body)
        # Gemini reports a bad key as a 400. Auth messages can echo part of our key,
        # so they are never passed on.
        if status in (401, 403) or (status == 400 and "api key" in message.lower()):
            return self._error(ErrorKind.AUTH, "rejected the gateway's credentials")
        if status == 429:
            return self._error(ErrorKind.RATE_LIMITED, "is rate limiting requests")
        if status == 408:
            return self._error(ErrorKind.TIMEOUT, "timed out")
        if status >= 500:
            return self._error(ErrorKind.SERVER_ERROR, f"failed with status {status}")
        return self._error(ErrorKind.BAD_REQUEST, f"rejected the request: {message}")


class _Call:
    """One HTTP call to a provider, turning every failure into a ProviderError."""

    def __init__(self, provider: Provider, request: httpx.Request):
        self._provider = provider
        self._request = request
        self._response: httpx.Response | None = None

    async def __aenter__(self) -> httpx.Response:
        try:
            self._response = await self._provider._client.send(self._request, stream=True)
            if self._response.is_success:
                return self._response
            body = await self._response.aread()
        except httpx.HTTPError as exc:
            await self._close()
            raise self._translate(exc) from exc
        await self._close()
        raise self._provider._http_error(self._response.status_code, body)

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self._close()
        if isinstance(exc, httpx.HTTPError):  # the connection broke mid-body
            raise self._translate(exc) from exc

    async def _close(self) -> None:
        if self._response is not None:
            await self._response.aclose()

    def _translate(self, exc: httpx.HTTPError) -> ProviderError:
        if isinstance(exc, httpx.TimeoutException):
            return self._provider._error(ErrorKind.TIMEOUT, "timed out")
        return self._provider._error(ErrorKind.SERVER_ERROR, "could not be reached")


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


def build_providers(settings: Settings, client: httpx.AsyncClient) -> dict[str, Provider]:
    specs = [
        ("openai", settings.openai_base_url, settings.openai_api_key, prepare_openai),
        ("gemini", settings.gemini_base_url, settings.gemini_api_key, prepare_gemini),
        ("groq", settings.groq_base_url, settings.groq_api_key, prepare_groq),
    ]
    return {
        name: Provider(name, url, key.get_secret_value(), prepare, client)
        for name, url, key, prepare in specs
    }
