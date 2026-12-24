"""Tests run the real gateway over real sockets, against a fake provider."""

import asyncio
import json
import threading
import time

import openai
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from tomato.gateway.app import create_app
from tomato.shared.config import Settings

CHUNK_GAP_S = 0.15


def _reply(message: dict, finish: str = "stop") -> dict:
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "fake",
        "choices": [{"index": 0, "message": {"role": "assistant", **message},
                     "finish_reason": finish}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    }


def _chunk(delta: dict, finish: str | None = None) -> str:
    data = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "fake",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _call(arguments: str) -> dict:
    return {"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]}


class FakeProvider:
    """The last user message picks the behaviour, e.g. "status:500"."""

    def __init__(self):
        self.requests: list[dict] = []
        self.closed_early = threading.Event()
        self.app = FastAPI()
        self.app.post("/{provider}/chat/completions")(self.handle)

    async def handle(self, provider: str, request: Request):
        body = await request.json()
        self.requests.append({"provider": provider, "auth": request.headers["authorization"],
                              **body})
        command = body["messages"][-1]["content"]
        if command.startswith("status:"):
            error = {"error": {"message": "upstream says no"}}
            return JSONResponse(error, status_code=int(command.split(":")[1]))
        if command == "gemini bad key":
            return JSONResponse([{"error": {"message": "API key not valid: AIza-secret"}}], 400)
        if command == "slow":
            await asyncio.sleep(3)
        if body.get("stream"):
            return StreamingResponse(self.stream(command, bool(body.get("tools"))),
                                     media_type="text/event-stream")
        if body.get("tools"):
            call = {"id": "call_1", "type": "function",
                    "function": {"name": "get_order", "arguments": '{"id": 42}'}}
            return _reply({"content": None, "tool_calls": [call]}, "tool_calls")
        return _reply({"content": f"hello from {provider}"})

    async def stream(self, command: str, tools: bool):
        if command == "empty":
            yield "data: [DONE]\n\n"
            return
        if tools:
            yield _chunk({"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call_1", "type": "function",
                "function": {"name": "get_order", "arguments": ""}}]})
            yield _chunk(_call('{"id"'))
            yield _chunk(_call(": 42}"))
            yield _chunk({}, "tool_calls")
            yield "data: [DONE]\n\n"
            return
        try:
            for i in range(100 if command == "endless" else 4):
                yield _chunk({"content": f"नमस्ते\u2028{i} "})
                await asyncio.sleep(CHUNK_GAP_S)
                if command == "drop":
                    return
        except asyncio.CancelledError:
            self.closed_early.set()
            raise
        yield _chunk({}, "stop")
        yield "data: [DONE]\n\n"


def _serve(app: FastAPI):
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{port}", server, thread


@pytest.fixture(scope="session")
def _servers():
    fake = FakeProvider()
    fake_url, *fake_server = _serve(fake.app)
    settings = Settings(
        _env_file=None,
        openai_api_key="key-openai", openai_base_url=f"{fake_url}/openai",
        gemini_api_key="key-gemini", gemini_base_url=f"{fake_url}/gemini",
        groq_api_key="key-groq", groq_base_url=f"{fake_url}/groq",
        read_timeout_s=1,
    )
    url, *gateway_server = _serve(create_app(settings))
    yield fake, url
    for server, thread in (gateway_server, fake_server):
        server.should_exit = True
        thread.join(5)


@pytest.fixture
def fake(_servers) -> FakeProvider:
    provider = _servers[0]
    provider.requests.clear()
    provider.closed_early.clear()
    return provider


@pytest.fixture
def client(_servers, fake) -> openai.OpenAI:
    """The official OpenAI client, pointed at the gateway."""
    return openai.OpenAI(base_url=f"{_servers[1]}/v1", api_key="unused-for-now", max_retries=0)
